"""Small speech-to-text client for two kinds of services. No URLs, identifiers or raw errors leave this boundary.

* ``google``: Google AI Studio (Gemini API) through its OpenAI-compatible chat endpoint. The audio goes in the
  chat message as base64 ``input_audio`` and the model returns the transcript as text.
* ``openai``: any OpenAI-compatible ``/audio/transcriptions`` endpoint (OpenAI, NanoGPT, Groq, a local server...).

The endpoint, key and model come from the owner's .env (see bot/config.py, AI_*). Requests use verified TLS, no
proxies and no redirects; responses are size-capped and only the transcript text is kept.
"""

from __future__ import annotations

import base64
import json
import secrets
import socket
import ssl
import time
import urllib.error
import urllib.request
from pathlib import Path

# Conservative direct-upload limit (the audio is a 32 kbit/s mono MP3, so this is ~12 minutes), incl. overhead.
MAX_UPLOAD = 3 * 1024 * 1024
MAX_RESPONSE = 1_000_000
USER_AGENT = "Fetchling/1.0 (speech transcription)"
PROMPT = (
    "Transcribe this audio exactly as spoken, in the language it is spoken in. Return only the transcript "
    "text: no timestamps, speaker labels, translation or commentary. If there is no speech, return nothing."
)


class APIError(Exception):
    def __init__(self, status=0, *, uploaded=True):
        self.status = status if isinstance(status, int) else 0
        self.uploaded = bool(uploaded)
        super().__init__("Speech service unavailable")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def configured(cfg) -> bool:
    """True when an AI provider, key, https endpoint and model are all set."""
    return (
        getattr(cfg, "ai_provider", "") in ("google", "openai")
        and bool(getattr(cfg, "stt_api_key", ""))
        and str(getattr(cfg, "stt_api_url", "")).startswith("https://")
        and bool(getattr(cfg, "stt_model", ""))
    )


def _read_audio(source: Path) -> bytes:
    with source.open("rb") as file:
        audio = file.read(MAX_UPLOAD + 1)
    if not audio or len(audio) > MAX_UPLOAD - 4096:
        raise APIError(uploaded=False)
    return audio


def multipart(source: Path, model: str) -> tuple[bytes, str]:
    """OpenAI-style form: generated filename only, just three fields."""
    audio = _read_audio(source)
    boundary = "stt-" + secrets.token_hex(24)
    parts = []
    for name, value in (("model", model), ("response_format", "json")):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts += [
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.mp3"\r\n'
        "Content-Type: audio/mpeg\r\n\r\n".encode(),
        audio,
        f"\r\n--{boundary}--\r\n".encode(),
    ]
    body = b"".join(parts)
    if len(body) > MAX_UPLOAD:
        raise APIError(uploaded=False)
    return body, f"multipart/form-data; boundary={boundary}"


def chat_audio(source: Path, model: str) -> tuple[bytes, str]:
    """Google AI Studio (OpenAI-compatible chat): the MP3 as base64 input_audio plus a transcription prompt."""
    audio = _read_audio(source)
    payload = {
        "model": model,
        "temperature": 0,
        "max_tokens": 8192,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": PROMPT},
                    {
                        "type": "input_audio",
                        "input_audio": {"data": base64.b64encode(audio).decode("ascii"), "format": "mp3"},
                    },
                ],
            }
        ],
    }
    return json.dumps(payload).encode(), "application/json"


def request_body(cfg, source: Path) -> tuple[bytes, str]:
    if cfg.ai_provider == "google":
        return chat_audio(source, cfg.stt_model)
    return multipart(source, cfg.stt_model)


def _parse(cfg, raw: bytes) -> dict:
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise APIError()
    if cfg.ai_provider == "google":
        try:
            text = result["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise APIError() from None
        if text is None:
            text = ""
        if not isinstance(text, str):
            raise APIError()
        return {"text": text.strip()}
    if not isinstance(result.get("text"), str):
        raise APIError()
    # Never retain arbitrary provider fields in the bot.
    safe = {"text": result["text"]}
    if isinstance(result.get("duration"), (int, float)):
        safe["duration"] = result["duration"]
    return safe


def upload(cfg, body: bytes, content_type: str) -> dict:
    """One attempt, verified TLS, no proxies/redirects, capped response. Never stringify upstream errors."""
    attempted = False
    try:
        if not configured(cfg):
            raise APIError(uploaded=False)
        request = urllib.request.Request(
            cfg.stt_api_url,
            data=body,
            method="POST",
            headers={
                "Authorization": "Bearer " + cfg.stt_api_key,
                "Content-Type": content_type,
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            NoRedirect(),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        )
        deadline = time.monotonic() + min(120, max(60, cfg.stt_timeout))
        attempted = True
        with opener.open(request, timeout=min(120, max(60, cfg.stt_timeout))) as response:
            if response.status != 200:
                raise APIError(response.status)
            raw = bytearray()
            while True:
                if time.monotonic() >= deadline:
                    raise APIError()
                chunk = response.read1(min(65536, MAX_RESPONSE - len(raw) + 1))
                if time.monotonic() >= deadline:
                    raise APIError()
                if not chunk:
                    break
                raw.extend(chunk)
                if len(raw) > MAX_RESPONSE:
                    raise APIError()
            return _parse(cfg, bytes(raw))
    except urllib.error.HTTPError as exc:
        status = exc.code
        exc.close()
        raise APIError(status) from None
    except urllib.error.URLError as exc:
        # These two failures prove no connection (and thus no audio upload) was possible.
        preupload = isinstance(exc.reason, (socket.gaierror, ConnectionRefusedError))
        raise APIError(uploaded=not preupload) from None
    except APIError as exc:
        raise APIError(exc.status, uploaded=exc.uploaded) from None
    except Exception:
        # Some transports put request headers/body in exception strings. Discard all of them.
        raise APIError(uploaded=attempted) from None

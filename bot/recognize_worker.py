"""Optional ShazamIO worker: import/Rust CPU work live in a killable child process."""

import asyncio
import json
import sys
import urllib.request

from .music_http import allowed
from .netguard import guard_url


class RecognitionHTTP:
    """ShazamIO's injected transport: one bounded fixed-host POST, no redirects/retry storm."""

    async def request(self, method: str, url: str, **kwargs):
        return await asyncio.to_thread(self._post, method, url, kwargs)

    @staticmethod
    def _post(method: str, url: str, kwargs: dict) -> dict:
        if method != "POST" or not allowed(url, {"amp.shazam.com"}) or kwargs.get("proxy"):
            raise ValueError("recognition host/method refused")
        guard_url(url)

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None

        headers = dict(kwargs.get("headers") or {})
        headers.update({"Accept-Encoding": "identity", "Content-Type": "application/json"})
        payload = json.dumps(kwargs["json"]).encode("utf-8")
        if len(payload) > 100_000:
            raise ValueError("signature too large")
        req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
        with urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect).open(req, timeout=15) as response:
            body = response.read(1_000_001)
            if len(body) > 1_000_000:
                raise ValueError("recognition response too large")
            data = json.loads(body)
            if not isinstance(data, dict):
                raise ValueError("invalid recognition response")
            return data

    async def request_text(self, *args, **kwargs):
        raise ValueError("only recognition JSON is supported")


async def main(path: str) -> dict:
    try:
        from shazamio import Shazam
    except ImportError:
        return {"unavailable": True}
    async with Shazam(http_client=RecognitionHTTP()) as client:
        result = await client.recognize(path)
    if not result.get("matches"):
        return {}
    track = result.get("track") or {}
    if not track.get("title") or not track.get("subtitle"):
        return {}
    album = ""
    for section in track.get("sections", []):
        # Never retain lyrics, only song identity metadata.
        if section.get("type") == "SONG":
            for entry in section.get("metadata", []):
                if entry.get("title") == "Album":
                    album = entry.get("text", "")
    return {
        "title": track["title"][:300],
        "artist": track["subtitle"][:300],
        "album": album[:300],
        "id": str(track.get("key", ""))[:80],
        "url": str(track.get("url", ""))[:1000],
        "cover": str((track.get("images") or {}).get("coverart", ""))[:1000],
    }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(main(sys.argv[1]))))

"""One-shot optional STT worker. Exiting after each job frees model/native allocator RAM immediately."""
from __future__ import annotations

import json
import os
import sys
import wave


def main():
    os.environ['OMP_NUM_THREADS'] = '1'
    os.environ['OPENBLAS_NUM_THREADS'] = '1'
    try:
        from faster_whisper import WhisperModel
        import numpy as np
        source, size, cache = sys.argv[1:4]
        if size not in ('tiny', 'base', 'tiny.en', 'base.en'):
            raise ValueError('only bounded tiny/base models are supported')
        model = WhisperModel(size, device='cpu', compute_type='int8', cpu_threads=1, num_workers=1,
                             download_root=cache)
        # ffmpeg has already produced bounded mono 16k PCM. Avoid PyAV's changing decode API entirely.
        with wave.open(source, 'rb') as audio:
            if audio.getnchannels() != 1 or audio.getframerate() != 16000 or audio.getsampwidth() != 2:
                raise ValueError('expected mono PCM16 16kHz')
            samples = np.frombuffer(audio.readframes(audio.getnframes()), dtype=np.int16).astype(np.float32) / 32768
        segments, _info = model.transcribe(samples, beam_size=1, vad_filter=False, condition_on_previous_text=False)
        result = []
        length = 0
        for seg in segments:
            length += len(seg.text)
            if len(result) >= 10_000 or length > 300_000:
                raise ValueError('too much transcript output')
            result.append({'start': seg.start, 'end': seg.end, 'text': seg.text.strip()})
        print(json.dumps(result, ensure_ascii=False))
    except Exception:
        print(json.dumps({'unavailable': True}))


if __name__ == '__main__':
    main()

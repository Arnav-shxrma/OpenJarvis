"""Isolated wake-word test, independent of the Jarvis server and UI.

  python scripts/wake_mic_test.py live [seconds]   # you speak; prints detections
  python scripts/wake_mic_test.py offline          # synthetic voices, no mic
  python scripts/wake_mic_test.py speaker          # synthetic voices played out
                                                   # loud and caught by the mic

offline/speaker synthesise positive phrases ("Hey Jarvis", "Jarvis") and
negative phrases with free Microsoft neural voices (edge-tts, no API key).
"""

from __future__ import annotations

import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from openjarvis.wake.detector import FRAME, SAMPLE_RATE, WakeDetector, rms  # noqa: E402

POSITIVE = [
    "Hey Jarvis.",
    "Jarvis.",
    "Jarvis, open Notepad.",
    "Hey Jarvis, what's the weather like?",
]
NEGATIVE = [
    "Hey Travis, how are you?",
    "I bought a jar of honey yesterday.",
    "The service was really good today.",
    "Let's harvest the garden this weekend.",
]
# Free Microsoft neural voices via edge-tts (no key, no quota): several
# accents, male and female, so the test isn't tuned to one speaker.
VOICES = {"ryan-uk": "en-GB-RyanNeural", "prabhat-in": "en-IN-PrabhatNeural",
          "neerja-in": "en-IN-NeerjaNeural", "guy-us": "en-US-GuyNeural",
          "jenny-us": "en-US-JennyNeural"}


def whisper():
    from openjarvis.speech.faster_whisper import FasterWhisperBackend

    be = FasterWhisperBackend("small", device="cuda")

    def transcribe(wav: bytes, hint: bool = True) -> str:
        return be.transcribe(wav, format="wav", language="en",
                             hotwords="Jarvis" if hint else None).text

    return transcribe


def run_pipeline(pcm: np.ndarray, transcribe, threshold: float) -> list[dict]:
    """Push audio through the real listener logic (both stages), no mic."""
    from openjarvis.wake.listener import WakeListener

    rng = np.random.default_rng(0)
    noise = lambda n: (rng.normal(0, 60, n)).astype(np.int16)  # quiet room
    audio = np.concatenate([noise(SAMPLE_RATE), pcm, noise(SAMPLE_RATE * 7)])
    events: list[dict] = []
    lst = WakeListener(transcribe=transcribe, threshold=threshold)
    lst.require_subscriber = False
    lst._emit = lambda e: events.append(e) if e["type"] != "level" else None  # type: ignore[method-assign]
    for i in range(0, audio.size - FRAME, FRAME):
        lst._frames.put(audio[i : i + FRAME])
    lst._next_frame = lambda: lst._frames.get_nowait()  # type: ignore[method-assign]
    try:
        lst._loop(WakeDetector(threshold=threshold))
    except Exception:
        pass  # queue exhausted
    return events


CACHE = os.path.join(os.path.expanduser("~"), ".openjarvis", "wake-test-cache")


def synth(text: str, voice: str) -> np.ndarray:
    """16 kHz mono int16 speech, cached on disk."""
    import hashlib

    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, hashlib.sha1(f"{voice}|{text}".encode()).hexdigest() + ".pcm")
    if os.path.exists(path):
        return np.fromfile(path, dtype=np.int16)
    pcm = _synth(text, voice)
    pcm.tofile(path)
    return pcm


def _synth(text: str, voice: str) -> np.ndarray:
    import asyncio
    import io

    import av
    import edge_tts

    async def fetch() -> bytes:
        out = bytearray()
        async for c in edge_tts.Communicate(text, voice).stream():
            if c.get("type") == "audio":
                out.extend(c["data"])
        return bytes(out)

    mp3 = asyncio.run(fetch())
    container = av.open(io.BytesIO(mp3))
    res = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
    chunks = []
    for frame in container.decode(audio=0):
        for f in res.resample(frame):
            chunks.append(f.to_ndarray().reshape(-1))
    return np.concatenate(chunks).astype(np.int16)


def max_score(det: WakeDetector, pcm: np.ndarray) -> tuple[float, bool]:
    det.reset()
    pad = np.zeros(SAMPLE_RATE, dtype=np.int16)
    audio = np.concatenate([pad, pcm, pad])
    best, fired = 0.0, False
    det._last_fire = -1e9
    for i in range(0, audio.size - FRAME, FRAME):
        frame = audio[i : i + FRAME]
        score = det.scorer(frame)  # type: ignore[misc]
        best = max(best, score)
        fired = fired or score >= det.threshold
    return best, fired


def offline(threshold: float) -> int:
    transcribe = whisper()
    fails = 0
    for name, vid in VOICES.items():
        for text, want in [(t, True) for t in POSITIVE] + [(t, False) for t in NEGATIVE]:
            events = run_pipeline(synth(text, vid), transcribe, threshold)
            woke = any(e["type"] == "wake" for e in events)
            cmd = next((e["text"] for e in events if e["type"] == "command"), "")
            ok = woke == want
            fails += not ok
            print(f"{'PASS' if ok else 'FAIL'}  {name:7s} {'wake ' if want else 'quiet'}  "
                  f"{text:40s} -> command: {cmd!r}")
    print(f"\n{fails} failure(s)")
    return fails


def live(seconds: float, threshold: float, playback: list[np.ndarray] | None = None) -> int:
    import sounddevice as sd

    from openjarvis.wake.listener import WakeListener

    events: list[dict] = []
    lst = WakeListener(transcribe=whisper(), threshold=threshold)
    lst.require_subscriber = False
    lst._emit = lambda e: events.append(e) if e["type"] != "level" else None  # type: ignore[method-assign]
    lst.start()
    time.sleep(1.5)
    print(f"Mic state: {lst.state}  {lst.last_error}")
    t0 = time.time()
    if playback:
        for clip in playback:
            sd.play(clip, SAMPLE_RATE, blocking=True)
            time.sleep(6.5)  # let the listener finish its capture window
    else:
        print(f"Listening for {seconds:.0f}s. Say 'Hey Jarvis' or 'Jarvis'...")
        seen = 0
        while time.time() - t0 < seconds:
            time.sleep(0.2)
            for e in events[seen:]:
                if e["type"] == "wake":
                    print("  >>> WAKE")
                elif e["type"] == "command":
                    print(f"      command: {e['text']!r}")
                elif e["type"] == "unheard" and e.get("raw"):
                    print(f"      (not a command: {e['raw']!r})")
            seen = len(events)
    lst.stop()
    wakes = [e for e in events if e["type"] == "wake"]
    for e in events:
        if e["type"] in ("command", "unheard"):
            print(f"  {e['type']}: {e.get('text') or e.get('raw') or ''!r}")
    errors = [e for e in events if e.get("state") == "error"]
    print(f"Detections: {len(wakes)}  errors: {len(errors)}")
    return len(wakes)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "live"
    thr = float(os.environ.get("JARVIS_WAKE_THRESHOLD", "0.8"))
    if mode == "offline":
        sys.exit(1 if offline(thr) else 0)
    elif mode == "speaker":
        pos = [synth(t, VOICES["prabhat-in"]) for t in ["Hey Jarvis.", "Jarvis, what time is it?"]]
        neg = [synth(t, VOICES["prabhat-in"]) for t in ["The service was really good today."]]
        n_pos = live(0, thr, playback=pos)
        n_neg = live(0, thr, playback=neg)
        print(f"speaker test: positives {n_pos}/2 woke, negatives {n_neg}/1 woke")
        sys.exit(0 if n_pos == 2 and n_neg == 0 else 1)
    else:
        live(float(sys.argv[2]) if len(sys.argv) > 2 else 30, thr)

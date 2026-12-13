"""Profile the voice pipeline stage by stage with the real components.

  python scripts/perf_profile.py [--skip-llm] [--skip-tts]

1. Wake + endpointing: real listener logic fed synthetic speech mixed with
   room noise (quiet / keyboard typing / background music). Reports whether it
   woke and the delay from the end of speech to the command being emitted.
2. Whisper (GPU) transcription time of a spoken command.
3. Router: live qwen3.5:4b turns for read-only / chat requests.
4. TTS: Microsoft (edge) fallback synthesis time, and ElevenLabs time-to-fail.
Nothing on the PC is changed (only read-only tools run).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import statistics
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from wake_mic_test import synth, whisper  # noqa: E402

from openjarvis.wake.detector import FRAME, SAMPLE_RATE, WakeDetector  # noqa: E402


def p95(xs):
    xs = sorted(xs)
    return xs[max(0, int(round(0.95 * len(xs))) - 1)] if xs else 0.0


def noise(kind: str, n: int, rng) -> np.ndarray:
    base = rng.normal(0, 40, n)
    if kind == "typing":  # sharp clicks ~8 per second
        for i in rng.integers(0, n, size=int(8 * n / SAMPLE_RATE)):
            base[i:i + 200] += rng.normal(0, 2500, min(200, n - i)) * np.exp(-np.arange(min(200, n - i)) / 40)
    elif kind == "music":  # broadband tonal background at a moderate level
        t = np.arange(n) / SAMPLE_RATE
        base += 900 * np.sin(2 * np.pi * 220 * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 0.5 * t))
        base += 500 * np.sin(2 * np.pi * 330 * t + 1) + rng.normal(0, 300, n)
    return np.clip(base, -32768, 32767).astype(np.int16)


def wake_endpoint(transcribe, kind: str, phrase: str, voice: str):
    from openjarvis.wake.listener import WakeListener

    rng = np.random.default_rng(1)
    pcm = synth(phrase, voice)
    lead, tail = SAMPLE_RATE * 2, SAMPLE_RATE * 16
    audio = noise(kind, lead + pcm.size + tail, rng).astype(np.int32)
    audio[lead:lead + pcm.size] += pcm
    audio = np.clip(audio, -32768, 32767).astype(np.int16)
    speech_end = (lead + pcm.size) / SAMPLE_RATE
    events = []
    lst = WakeListener(transcribe=transcribe)
    lst.require_subscriber = False
    pos = {"i": 0}
    frames = [audio[i:i + FRAME] for i in range(0, audio.size - FRAME, FRAME)]

    def nxt():
        if pos["i"] >= len(frames):
            raise RuntimeError("end")
        pos["i"] += 1
        return frames[pos["i"] - 1]

    lst._next_frame = nxt
    lst._emit = lambda e: events.append((pos["i"] * FRAME / SAMPLE_RATE, e)) if e["type"] != "level" else None
    t0 = time.time()
    try:
        lst._loop(lst._factory())
    except Exception:
        pass
    wall = time.time() - t0
    woke = any(e["type"] == "wake" for _, e in events)
    cmd = next(((t, e) for t, e in events if e["type"] == "command"), None)
    delay = (cmd[0] - speech_end) if cmd else None
    return woke, (cmd[1]["text"] if cmd else ""), delay, wall


async def router_turns(model: str, ollama: str):
    from openjarvis.pc_control import context, router

    asks = ["What's my CPU usage right now?", "How much VRAM am I using?", "What windows do I have open?",
            "Who wrote Pride and Prejudice?", "What's the weather like on Mars, roughly?"]
    out = []
    for a in asks:
        s = context.Session()
        t = time.time()
        reply, tr = await router.run_turn(a, [{"role": "user", "content": a}], model=model, ollama=ollama,
                                          facts=[], session=s, window="")
        out.append((time.time() - t, a, [x["name"] for x in tr.tools], reply[:60]))
    return out


async def tts_times():
    from openjarvis.speech import edge_fallback

    text = "Your CPU is at twelve percent and memory use is moderate, sir."
    edge = []
    for _ in range(3):
        t = time.time()
        await edge_fallback.synthesize_mp3(text)
        edge.append(time.time() - t)
    el = None
    key = os.environ.get("ELEVENLABS_API_KEY")
    if key:
        import httpx

        t = time.time()
        try:
            httpx.post("https://api.elevenlabs.io/v1/text-to-speech/onwK4e9ZLuTAKqWW03F9", headers={"xi-api-key": key},
                       json={"text": "Hi.", "model_id": "eleven_turbo_v2_5"}, timeout=20)
        except Exception:
            pass
        el = time.time() - t
    return edge, el


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-llm", action="store_true")
    ap.add_argument("--skip-tts", action="store_true")
    a = ap.parse_args()
    tr = whisper()
    tr(__import__("openjarvis.wake.listener", fromlist=["x"]).pcm_to_wav(np.zeros(16000, np.int16)))  # warm

    print("== 1. Wake + end-of-speech (audio seconds after you stop talking) ==")
    delays, woke_n, total = [], 0, 0
    for kind in ("quiet", "typing", "music"):
        for voice in ("en-IN-PrabhatNeural", "en-GB-RyanNeural"):
            for phrase in ("Jarvis, what's my CPU usage?", "Jarvis.", "Hey Jarvis, open Notepad."):
                woke, cmd, delay, wall = wake_endpoint(tr, kind, phrase, voice)
                total += 1
                woke_n += woke
                if delay is not None:
                    delays.append(delay)
                print(f"  {kind:6s} {voice[6:13]:7s} {phrase:28s} woke={woke!s:5s} delay={delay if delay is None else round(delay, 2)!s:5s} cmd={cmd!r}")
    print(f"  woke {woke_n}/{total}; command delay avg {statistics.mean(delays) if delays else float('nan'):.2f}s "
          f"p95 {p95(delays):.2f}s (n={len(delays)})")

    print("== 2. Whisper (GPU) ==")
    from openjarvis.wake.listener import pcm_to_wav

    wav = pcm_to_wav(synth("Jarvis, open Notepad and turn the volume up.", "en-IN-PrabhatNeural"))
    ws = []
    for _ in range(6):
        t = time.time()
        tr(wav)
        ws.append(time.time() - t)
    print(f"  avg {statistics.mean(ws):.3f}s p95 {p95(ws):.3f}s")

    if not a.skip_llm:
        print("== 3. Router (live Qwen) ==")
        rows = asyncio.run(router_turns("qwen3.5:4b", "http://127.0.0.1:11434"))
        for dt, q, tools, rep in rows:
            print(f"  {dt:5.2f}s {q:40s} tools={tools} {rep!r}")
        ds = [r[0] for r in rows]
        print(f"  avg {statistics.mean(ds):.2f}s p95 {p95(ds):.2f}s")
    if not a.skip_tts:
        print("== 4. TTS ==")
        edge, el = asyncio.run(tts_times())
        print(f"  Microsoft voice synth avg {statistics.mean(edge):.2f}s p95 {p95(edge):.2f}s; "
              f"ElevenLabs request {el if el is None else round(el, 2)}s (quota exhausted -> fails)")


if __name__ == "__main__":
    main()

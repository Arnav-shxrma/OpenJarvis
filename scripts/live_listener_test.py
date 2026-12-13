"""Live test against a running Jarvis server (real microphone, real speakers).

  python scripts/live_listener_test.py [cycles]

1. Listener status (running, VAD, no page required).
2. Event stream: disconnect / reconnect while the listener keeps running.
3. Foreground changes: opens Notepad and File Explorer (its own processes,
   closed afterwards) and checks the mic keeps delivering audio meanwhile.
4. Speak/resume cycles: real TTS from the server, played on the speakers; at
   the real end of playback the "ended" signal is sent like the page does.
   Measures how long until the server reports it is listening again.
5. Safety net: TTS without any "ended" signal -> the server's own expiry.
6. TTS provider fallback in use (ElevenLabs quota -> Microsoft voice).
"""

from __future__ import annotations

import io
import json
import statistics
import subprocess
import sys
import threading
import time

import httpx

BASE = "http://127.0.0.1:8000"
H = {"Content-Type": "application/json", "X-Jarvis-Action": "wake"}


def status():
    return httpx.get(f"{BASE}/v1/wake/status", timeout=5).json()


def level_events(seconds: float) -> int:
    """Count mic level events on the SSE stream (proves audio keeps flowing)."""
    n = 0
    end = time.time() + seconds
    with httpx.stream("GET", f"{BASE}/v1/wake/events", timeout=seconds + 5) as r:
        for line in r.iter_lines():
            if line.startswith("data:") and '"level"' in line:
                n += 1
            if time.time() > end:
                break
    return n


def play(audio: bytes) -> float:
    import av
    import numpy as np
    import sounddevice as sd

    c = av.open(io.BytesIO(audio))
    res = av.AudioResampler(format="flt", layout="mono", rate=24000)
    pcm = np.concatenate([f.to_ndarray().reshape(-1) for fr in c.decode(audio=0) for f in res.resample(fr)])
    sd.play(pcm, 24000, blocking=True)
    return pcm.size / 24000


def main() -> None:
    cycles = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    st = status()
    print("1. status:", {k: st.get(k) for k in ("available", "running", "state", "vad", "require_page", "restarts")})

    print("2. event stream disconnect/reconnect:")
    for i in range(3):
        n = level_events(2.0)  # connect, read, drop
        print(f"   connection {i + 1}: {n} mic level events in 2 s; listener state after drop: {status()['state']}")

    print("3. foreground changes:")
    sys.path.insert(0, r"D:\jarvis\src\src")
    from openjarvis.pc_control import winapi

    note = subprocess.Popen(["notepad.exe"])
    for label, opener in (("Notepad", None), ("File Explorer", ["explorer.exe", r"D:\jarvis\logs"])):
        before = level_events(1.5)
        if opener:
            subprocess.Popen(opener)
        time.sleep(2.5)
        fg = winapi.foreground_title()
        after = level_events(2.0)
        print(f"   {label} in front ('{fg[:40]}'): mic level events {before} -> {after}, state {status()['state']}")
    note.terminate()
    for w in winapi.list_windows():  # close only the Explorer window this test opened
        if w.process.lower() == "explorer.exe" and w.title.strip().lower() == "logs":
            winapi.close_window(w.hwnd)

    print(f"4. speak/resume cycles x{cycles}:")
    texts = ["Notepad is open, sir.", "Volume up, sir.", "Your CPU is at twelve percent, sir.", "Done, sir."]
    resume, synth_t, fallback = [], [], 0
    for i in range(cycles):
        t = time.time()
        r = httpx.post(f"{BASE}/v1/speech/synthesize", json={"text": texts[i % len(texts)]}, timeout=30)
        synth_t.append(time.time() - t)
        fallback += r.headers.get("X-Voice-Fallback") == "1"
        marked = status()["speaking"]
        httpx.post(f"{BASE}/v1/wake/speaking", headers=H, json={"speaking": True}, timeout=5)
        dur = play(r.content)
        end = time.time()
        httpx.post(f"{BASE}/v1/wake/speaking", headers=H, json={"speaking": False}, timeout=5)
        while status()["speaking"] and time.time() - end < 10:
            time.sleep(0.01)
        resume.append(time.time() - end)
        print(f"   cycle {i + 1:2d}: speaking flagged at synthesis={marked}  audio {dur:.1f}s  "
              f"ready {resume[-1] * 1000:.0f} ms after playback ended  state={status()['state']}")
    print(f"   ready after playback: avg {statistics.mean(resume) * 1000:.0f} ms, "
          f"p95 {sorted(resume)[int(0.95 * len(resume)) - 1] * 1000:.0f} ms (includes 2 local HTTP calls)")
    print(f"   TTS synthesis avg {statistics.mean(synth_t):.2f}s p95 {sorted(synth_t)[int(0.95 * len(synth_t)) - 1]:.2f}s; "
          f"Microsoft fallback used {fallback}/{cycles}")

    print("5. no 'ended' signal (page frozen/closed):")
    r = httpx.post(f"{BASE}/v1/speech/synthesize", json={"text": "This is a test of the safety expiry, sir."}, timeout=30)
    t = time.time()
    while status()["speaking"] and time.time() - t < 60:
        time.sleep(0.05)
    print(f"   speaking flag cleared by the server after {time.time() - t:.1f}s (audio length + 2 s allowance)")
    print("final status:", {k: status().get(k) for k in ("state", "restarts", "detections", "checks")})


if __name__ == "__main__":
    main()

"""Automated conversation-cycle test (real listener logic, VAD and Whisper; synthetic audio).

  python scripts/conversation_cycle_test.py [cycles]

Each cycle: Jarvis "speaks" (its voice leaks into the mic at low volume, like
a speaker would), playback ends, and the user immediately (50-300 ms later)
says "Jarvis, <command>". Checks:
  * Jarvis's own voice never triggers a wake or command,
  * every immediate user command is heard (no lost speech after playback),
  * no stale audio from Jarvis's reply ends up in the user's command,
  * how fast the listener is ready again after playback ends.
"""

from __future__ import annotations

import statistics
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from wake_mic_test import synth, whisper  # noqa: E402

from openjarvis.wake.detector import FRAME, SAMPLE_RATE  # noqa: E402
from openjarvis.wake.listener import WakeListener  # noqa: E402

REPLIES = ["Notepad is open, sir.", "Your CPU is at twelve percent, sir.", "Volume up, sir.",
           "Jarvis here, the weather looks fine today, sir."]  # last one says "Jarvis" on purpose
COMMANDS = ["Jarvis, what time is it?", "Jarvis, open Notepad.", "Jarvis, turn the volume down.",
            "Jarvis, what's my CPU usage?", "Hey Jarvis, close Chrome."]


def main() -> None:
    cycles = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    tr = whisper()
    rng = np.random.default_rng(7)
    replies = [synth(r, "en-GB-RyanNeural") for r in REPLIES]
    cmds = [(c, synth(c, "en-IN-PrabhatNeural")) for c in COMMANDS]
    lst = WakeListener(transcribe=tr)
    lst.require_subscriber = False
    events: list = []
    lst._emit = lambda e: events.append((clock["t"], e)) if e["type"] != "level" else None
    frames: list = []
    clock = {"t": 0.0}
    marks: list = []  # (frame_index, action)

    def add(pcm):
        for i in range(0, pcm.size - FRAME + 1, FRAME):
            frames.append(pcm[i:i + FRAME])

    def room(sec):
        add((rng.normal(0, 30, int(SAMPLE_RATE * sec))).astype(np.int16))

    plan = []
    room(1.0)
    for c in range(cycles):
        reply = replies[c % len(replies)]
        leak = (reply.astype(np.float32) * 0.15).astype(np.int16)  # speaker echo after AEC
        start = len(frames)
        add(leak)
        end = len(frames)
        gap = rng.uniform(0.05, 0.3)
        room(gap)
        text, pcm = cmds[c % len(cmds)]
        cstart = len(frames)
        add(pcm)
        room(2.5)
        plan.append({"speak_start": start, "speak_end": end, "cmd_start": cstart, "cmd": text})

    pos = {"i": 0}
    speak_on = {p["speak_start"]: True for p in plan}
    speak_off = {p["speak_end"]: True for p in plan}

    def nxt():
        i = pos["i"]
        if i >= len(frames):
            raise RuntimeError("end")
        if i in speak_on:
            lst.set_speaking(True, ttl=30)
        if i in speak_off:
            lst.set_speaking(False)  # the page's "playback ended" signal
        pos["i"] += 1
        clock["t"] = i * FRAME / SAMPLE_RATE
        return frames[i]

    lst._next_frame = nxt
    t0 = time.time()
    try:
        lst._loop(lst._factory())
    except Exception:
        pass
    wall = time.time() - t0

    sec = lambda f: f * FRAME / SAMPLE_RATE  # noqa: E731
    heard, self_trig, stale, resume = 0, 0, 0, []
    for k, p in enumerate(plan):
        s0, s1, c0 = sec(p["speak_start"]), sec(p["speak_end"]), sec(p["cmd_start"])
        nxt_start = sec(plan[k + 1]["speak_start"]) if k + 1 < len(plan) else 1e9
        during = [e for t, e in events if s0 <= t < s1 and e["type"] in ("wake", "command")]
        self_trig += bool(during)
        res = [t for t, e in events if e.get("resumed") and s1 - 0.01 <= t <= c0 + 0.5]
        if res:
            resume.append(res[0] - s1)
        cmd = next((e for t, e in events if c0 <= t < nxt_start and e["type"] == "command"), None)
        if cmd:
            heard += 1
            if any(w in cmd["text"].lower() for w in ("sir", "notepad is open", "percent, sir")) and "notepad" not in p["cmd"].lower():
                stale += 1
        print(f"cycle {k + 1:2d}: gap {c0 - s1:.2f}s  self-trigger={'YES' if during else 'no '}  "
              f"command={cmd['text']!r}" if cmd else f"cycle {k + 1:2d}: gap {c0 - s1:.2f}s  MISSED  ({p['cmd']})")
    print(f"\nheard {heard}/{cycles} immediate commands; Jarvis's own voice triggered {self_trig}/{cycles}; "
          f"stale-audio commands {stale}")
    if resume:
        print(f"ready again after playback end: avg {statistics.mean(resume) * 1000:.0f} ms, "
              f"max {max(resume) * 1000:.0f} ms (one 80 ms frame = the listener's resolution)")
    print(f"(processed {len(frames) * FRAME / SAMPLE_RATE:.0f}s of audio in {wall:.0f}s)")


if __name__ == "__main__":
    main()

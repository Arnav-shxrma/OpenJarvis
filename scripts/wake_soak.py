"""Real-microphone soak test of the background wake listener (acts on nothing).

  python scripts/wake_soak.py [minutes]

Runs the real WakeListener (Silero VAD + wake model + Whisper checks) on the
default microphone in this separate process, with no page connected, and
reports every 30 s: state, mic restarts, Whisper checks triggered by ambient
sound, wake detections, and this process's CPU use. Commands are only logged.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import psutil  # noqa: E402

from openjarvis.wake.listener import WakeListener  # noqa: E402
from wake_mic_test import whisper  # noqa: E402


def main() -> None:
    minutes = float(sys.argv[1]) if len(sys.argv) > 1 else 5
    events = []
    lst = WakeListener(transcribe=whisper())
    lst._emit = lambda e: events.append((time.time(), e)) if e["type"] != "level" else None
    lst.start()
    proc = psutil.Process(os.getpid())
    proc.cpu_percent(None)
    t0 = time.time()
    levels = []
    print(f"soak {minutes} min, require_page={lst.require_subscriber}, vad={lst._vad is not None}")
    while time.time() - t0 < minutes * 60:
        time.sleep(30)
        st = lst.status()
        wakes = [e for _, e in events if e["type"] == "wake"]
        cmds = [e.get("text") for _, e in events if e["type"] == "command"]
        errs = [e.get("error") for _, e in events if e.get("state") == "error"]
        print(f"{(time.time() - t0) / 60:4.1f} min  state={st['state']:10s} restarts={st['restarts']} "
              f"checks={st['checks']} wakes={len(wakes)} cmds={cmds[-2:]} errors={errs[-1:]} "
              f"cpu={proc.cpu_percent(None) / psutil.cpu_count():.1f}%", flush=True)
    lst.stop()
    print("final:", lst.status())


if __name__ == "__main__":
    main()

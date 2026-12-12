"""Always-on local wake word ("Jarvis") for the Windows desktop build.

The detector runs a tiny openWakeWord model on the CPU over 80 ms frames of
microphone audio. Whisper only runs *after* the wake word is heard, on the
command that follows it, so nothing heavy runs while Jarvis is idle.
"""

from openjarvis.wake.detector import WakeDetector
from openjarvis.wake.listener import WakeListener

__all__ = ["WakeDetector", "WakeListener"]

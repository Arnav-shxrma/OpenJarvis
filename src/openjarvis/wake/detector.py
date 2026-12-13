"""Frame-level wake-word scoring with debounce.

Pure logic over int16 audio frames, no microphone, so it is unit-testable and
reused by both the live listener and the isolated mic test script.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np

SAMPLE_RATE = 16000
FRAME = 1280  # 80 ms, what openWakeWord expects


@dataclass
class Detection:
    score: float
    at: float
    # "strong": fire immediately. "candidate": weak score, needs a quick
    # Whisper check of the last ~2 s before it counts.
    kind: str = "strong"


@dataclass
class WakeDetector:
    """Score frames and decide when the wake word fired.

    * ``threshold``: score needed to fire (0..1). Lower = more sensitive.
    * ``speaking_threshold``: stricter threshold used while Jarvis is talking,
      so its own voice through the speakers does not wake it.
    * ``patience``: consecutive frames above threshold required.
    * ``cooldown_s``: refractory period after a detection, so one "Jarvis"
      never fires twice.
    """

    threshold: float = 0.8
    candidate_threshold: float = 0.05
    speaking_threshold: float = 0.9
    patience: int = 1
    cooldown_s: float = 2.0
    model_name: str = "hey_jarvis"
    scorer: Optional[Callable[[np.ndarray], float]] = None
    _streak: int = field(default=0, init=False)
    _last_fire: float = field(default=-1e9, init=False)
    _last_candidate: float = field(default=-1e9, init=False)
    _model: object = field(default=None, init=False)
    peak: float = field(default=0.0, init=False)
    last_score: float = field(default=0.0, init=False)

    def __post_init__(self) -> None:
        if self.scorer is None:
            from openwakeword.model import Model

            self._model = Model(
                wakeword_models=[self.model_name], inference_framework="onnx"
            )
            key = self.model_name

            def _score(frame: np.ndarray) -> float:
                out = self._model.predict(frame)  # type: ignore[attr-defined]
                return float(out.get(key, max(out.values()) if out else 0.0))

            self.scorer = _score

    def reset(self) -> None:
        self._streak = 0
        if self._model is not None:
            self._model.reset()  # type: ignore[attr-defined]

    def process(
        self, frame: np.ndarray, *, speaking: bool = False, now: float | None = None
    ) -> Optional[Detection]:
        """Feed one 1280-sample int16 frame; return a Detection when it fires."""
        now = time.monotonic() if now is None else now
        score = self.scorer(frame)  # type: ignore[misc]
        self.last_score = score
        self.peak = max(self.peak * 0.97, score)
        limit = self.speaking_threshold if speaking else self.threshold
        if score >= limit:
            self._streak += 1
        else:
            self._streak = 0
        if self._streak >= self.patience and now - self._last_fire >= self.cooldown_s:
            self._last_fire = now
            self._streak = 0
            return Detection(score=score, at=now)
        if (
            not speaking
            and self.candidate_threshold < self.threshold
            and score >= self.candidate_threshold
            and now - self._last_fire >= self.cooldown_s
            and now - self._last_candidate >= 1.5
        ):
            self._last_candidate = now
            return Detection(score=score, at=now, kind="candidate")
        return None


def to_16k_mono(block: np.ndarray, rate: int) -> np.ndarray:
    """Convert a captured block (any rate, 1+ channels) to 16 kHz mono int16."""
    a = block.astype(np.float32)
    if a.ndim == 2:
        a = a.mean(axis=1)
    if rate != SAMPLE_RATE:
        from math import gcd

        from scipy.signal import resample_poly

        g = gcd(SAMPLE_RATE, rate)
        a = resample_poly(a, SAMPLE_RATE // g, rate // g)
    return np.clip(a, -32768, 32767).astype(np.int16)


def rms(frame: np.ndarray) -> float:
    """Root-mean-square level of an int16 frame, scaled to 0..1."""
    if frame.size == 0:
        return 0.0
    return float(np.sqrt(np.mean((frame.astype(np.float32) / 32768.0) ** 2)))


_NAME_START = set("jgcdyz")


def _edit_distance(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _jarvis_core(w: str) -> bool:
    return 5 <= len(w) <= 8 and w[0] in _NAME_START and _edit_distance(w, "jarvis") <= 2


def sounds_like_jarvis(word: str) -> bool:
    w = re.sub(r"[^a-z]", "", word.lower())
    if _jarvis_core(w):
        return True
    # "Hey Jarvis" run together by Whisper: "kjrvis", "heyjarvis", "okjarvis".
    for pre in ("hey", "hi", "ok", "k", "h", "a"):
        if w.startswith(pre) and _jarvis_core(w[len(pre):]):
            return True
    return False


def mentions_jarvis(text: str) -> bool:
    """True if a transcript contains "Jarvis" or a close mishearing of it."""
    words = re.findall(r"[A-Za-z']+", text)
    for i, w in enumerate(words):
        if sounds_like_jarvis(w):
            return True
        if i + 1 < len(words) and sounds_like_jarvis(w + words[i + 1]):
            return True  # "jar vis"
    return False

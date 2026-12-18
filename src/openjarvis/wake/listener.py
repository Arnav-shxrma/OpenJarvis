"""Background microphone listener: wake word -> record command -> transcribe.

One daemon thread owns the microphone. It never dies on an exception: any
audio error (device unplugged, driver hiccup) is logged, the state goes to
``error`` and the stream is reopened after a short back-off.

States published to subscribers:
  listening     waiting for "Jarvis" (cheap: tiny CPU model only)
  awake         wake word heard (or follow-up requested), recording command
  transcribing  Whisper is turning the command into text
  error         microphone unavailable; retrying
  off           disabled

Events: {"type": "state"|"wake"|"command"|"unheard"|"level", ...}
"""

from __future__ import annotations

import asyncio
import io
import logging
import queue
import re
import threading
import time
import wave
from typing import Any, Callable, Optional

import numpy as np

from openjarvis.wake.detector import (
    FRAME,
    SAMPLE_RATE,
    WakeDetector,
    mentions_jarvis,
    rms,
    to_16k_mono,
)

log = logging.getLogger(__name__)

_LEADING_WAKE = re.compile(
    r"^\W*(?:(?:hey|hi|ok|okay|yo)\W+)?(?:jarvis|jarvi|jarv\w*|j\.?a\.?r\.?v\w*)\b\W*",
    re.IGNORECASE,
)


def strip_wake(text: str) -> str:
    """Remove a leading "(hey) Jarvis," from a transcript.

    Whisper sometimes renders "Hey" as "K", "A" or "Hi", so any jarvis-like
    word within the first three words ends the wake phrase.
    """
    t = _LEADING_WAKE.sub("", text.strip(), count=1).strip()
    if t != text.strip():
        return t
    from openjarvis.wake.detector import sounds_like_jarvis

    words = list(re.finditer(r"[A-Za-z']+", text))
    for m in words[:3]:
        if sounds_like_jarvis(m.group(0)):
            return re.sub(r"^\W+", "", text[m.end():]).strip()
    return text.strip()


def speech_gate(noise_floor: float) -> float:
    """Level that counts as speech: well above the room's own hum.

    Raw laptop-mic capture has no automatic gain (the browser adds that), so
    voices can arrive as quietly as 0.005 RMS. A fixed floor would miss them.
    """
    return min(0.08, max(0.0035, noise_floor * 3.5))


def normalize(pcm: np.ndarray, target_peak: float = 0.6) -> np.ndarray:
    """Boost quiet recordings before Whisper (capped at 20x)."""
    peak = float(np.abs(pcm).max()) if pcm.size else 0.0
    if peak <= 0:
        return pcm
    gain = min(20.0, target_peak * 32767 / peak)
    return np.clip(pcm.astype(np.float32) * gain, -32768, 32767).astype(np.int16)


def pcm_to_wav(pcm: np.ndarray, rate: int = SAMPLE_RATE) -> bytes:
    pcm = normalize(pcm)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.astype(np.int16).tobytes())
    return buf.getvalue()


class _Endpointer:
    """Decide when a spoken command has ended, adapting to room noise."""

    def __init__(self, noise_floor: float, *, end_silence_s: float, no_speech_s: float,
                 max_s: float) -> None:
        self.threshold = speech_gate(noise_floor)
        self.end_frames = int(end_silence_s * SAMPLE_RATE / FRAME)
        self.no_speech_frames = int(no_speech_s * SAMPLE_RATE / FRAME)
        self.max_frames = int(max_s * SAMPLE_RATE / FRAME)
        self.frames = 0
        self.speech_frames = 0
        self.silence = 0

    def feed(self, level: float, is_speech: Optional[bool] = None) -> Optional[str]:
        """Return None to keep recording, else 'done' or 'no_speech'.

        ``is_speech`` (from the voice-activity model) overrides the volume
        test, so typing, fans and music don't keep a command "open".
        """
        self.frames += 1
        if (level >= self.threshold) if is_speech is None else is_speech:
            self.speech_frames += 1
            self.silence = 0
        else:
            self.silence += 1
        heard = self.speech_frames >= 3  # ~240 ms of voice
        if heard and self.silence >= self.end_frames:
            return "done"
        if not heard and self.frames >= self.no_speech_frames:
            return "no_speech"
        if self.frames >= self.max_frames:
            return "done" if heard else "no_speech"
        return None


class WakeListener:
    def __init__(
        self,
        transcribe: Optional[Callable[..., str]] = None,
        *,
        threshold: float = 0.8,
        device: Any = None,
        detector_factory: Optional[Callable[[], WakeDetector]] = None,
    ) -> None:
        self._transcribe = transcribe
        self._device = device
        self._factory = detector_factory or (lambda: WakeDetector(threshold=threshold))
        self.threshold = threshold
        self.state = "off"
        self.last_error = ""
        self.last_transcript = ""
        self.detections = 0
        self.checks = 0  # stage-2 Whisper wake checks run (cost of ambient speech/noise)
        self.restarts = 0
        self.speaking = False
        # Listen whenever enabled, page or not: a background, minimised or
        # frozen browser tab must not make Jarvis deaf. (JARVIS_WAKE_REQUIRE_PAGE=1
        # restores the old "only while a page is open" behaviour.)
        import os as _os

        self.require_subscriber = _os.environ.get("JARVIS_WAKE_REQUIRE_PAGE") == "1"
        self._subs: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []
        self._subs_lock = threading.Lock()
        self._frames: "queue.Queue[np.ndarray]" = queue.Queue(maxsize=200)
        self._stop = threading.Event()
        self._followup = threading.Event()
        self._cancel = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._noise = 0.01
        self._last_level_emit = 0.0
        self._vad = None
        self.vad_threshold = 0.5
        self.speaking_until = 0.0  # server-side expiry of the "Jarvis is talking" flag
        self.resumed_at = 0.0
        try:
            from openwakeword.vad import VAD

            self._vad = VAD()
        except Exception as exc:  # fall back to the volume gate
            log.info("Voice-activity model unavailable (%s); using volume gate", exc)

    # ---- pub/sub ------------------------------------------------------
    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        with self._subs_lock:
            self._subs.append((asyncio.get_running_loop(), q))
        q.put_nowait({"type": "state", "state": self.state})
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        with self._subs_lock:
            self._subs = [s for s in self._subs if s[1] is not q]

    def _emit(self, event: dict) -> None:
        with self._subs_lock:
            subs = list(self._subs)
        for loop, q in subs:
            def _put(q=q, event=event):
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                q.put_nowait(event)
            try:
                loop.call_soon_threadsafe(_put)
            except RuntimeError:
                pass  # loop closed

    def _set_state(self, state: str, **extra: Any) -> None:
        if state != self.state or extra:
            self.state = state
            self._emit({"type": "state", "state": state, **extra})

    # ---- control ------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="jarvis-wake", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
        self._set_state("off")

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def listen_now(self) -> None:
        """Record a command without the wake word (hands-free follow-up)."""
        self._followup.set()

    def cancel(self) -> None:
        self._cancel.set()

    def status(self) -> dict:
        return {
            "running": self.running,
            "state": self.state,
            "threshold": self.threshold,
            "speaking": self.is_speaking,
            "detections": self.detections,
            "checks": self.checks,
            "restarts": self.restarts,
            "vad": self._vad is not None,
            "require_page": self.require_subscriber,
            "last_error": self.last_error,
            "last_transcript": self.last_transcript,
        }

    # ---- audio thread ---------------------------------------------------
    def _open_stream(self):
        import sounddevice as sd

        pending = np.zeros(0, dtype=np.int16)
        rate_box = {"rate": SAMPLE_RATE}

        def callback(indata, frames, time_info, status):  # audio thread
            nonlocal pending
            mono = to_16k_mono(indata.copy(), rate_box["rate"])
            pending = np.concatenate([pending, mono])
            while pending.size >= FRAME:
                frame, pending = pending[:FRAME], pending[FRAME:]
                try:
                    self._frames.put_nowait(frame)
                except queue.Full:
                    pass  # consumer stalled (e.g. Whisper busy); drop

        for rate in (SAMPLE_RATE, None):
            try:
                if rate is None:
                    info = sd.query_devices(self._device, kind="input")
                    rate = int(info["default_samplerate"])
                rate_box["rate"] = rate
                stream = sd.InputStream(
                    samplerate=rate, channels=1, dtype="int16", device=self._device,
                    blocksize=int(rate * 0.08), callback=callback,
                )
                stream.start()
                log.info("Wake listener mic open at %s Hz", rate)
                return stream
            except Exception as exc:  # try the device's native rate next
                last = exc
        raise last  # type: ignore[possibly-undefined]

    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            stream = None
            try:
                detector = self._factory()
                stream = self._open_stream()
                self.last_error = ""
                backoff = 1.0
                self._set_state("listening")
                self._loop(detector)
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.warning("Wake listener error, retrying: %s", self.last_error)
                self.restarts += 1
                self._set_state("error", error=self.last_error)
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 15.0)
            finally:
                if stream is not None:
                    try:
                        stream.stop()
                        stream.close()
                    except Exception:
                        pass
        self._set_state("off")

    def _next_frame(self) -> np.ndarray:
        try:
            return self._frames.get(timeout=2.0)
        except queue.Empty:
            raise RuntimeError("microphone stopped delivering audio")

    def _loop(self, detector: WakeDetector) -> None:
        """Two-stage detection.

        Stage 1 (cheap, every 80 ms frame): an energy voice-activity gate
        notices the *start* of each utterance, and the openWakeWord model
        scores every frame. Either one opens a short check window.
        Stage 2 (once per utterance, GPU): Whisper reads the first ~1.6 s and
        we look for "Jarvis" in its first few words. Whisper never runs on
        silence or in the middle of a sentence, and never while Jarvis is
        talking unless the model is very confident.
        """
        preroll: list[np.ndarray] = []
        silent_run = 99
        win: Optional[dict] = None
        last_check = 0.0
        was_speaking = False
        while not self._stop.is_set():
            if self._followup.is_set():
                self._followup.clear()
                win = None
                self._capture(detector, preroll=[], reason="followup")
                continue
            frame = self._next_frame()
            level = rms(frame)
            # Noise floor: follow quiet moments down fast, rise slowly.
            self._noise = level if level < self._noise else self._noise * 0.995 + level * 0.005
            self._maybe_level(level)
            if self.require_subscriber and not self._subs:
                win = None
                continue  # opt-in privacy mode: only act while a Jarvis page is open
            preroll.append(frame)
            if len(preroll) > 32:  # ~2.5 s
                preroll.pop(0)
            speaking = self.is_speaking
            if was_speaking and not speaking:
                # Jarvis just finished talking: forget its voice so it can't
                # trigger anything, and treat the next speech as a fresh start
                # (the user may talk the instant playback ends).
                preroll.clear()
                win = None
                detector.reset()
                self._reset_vad()
                silent_run = 99
                self.resumed_at = time.monotonic()
                self._emit({"type": "state", "state": "listening", "resumed": True})
            was_speaking = speaking
            speech = self._is_speech(frame, level)
            hit = detector.process(frame, speaking=speaking)
            if win is None:
                onset = speech and silent_run >= 5 and not speaking
                if onset or (hit and (not speaking or hit.kind == "strong")):
                    win = {"frames": 1, "speech": int(speech), "sil": 0,
                           "score": hit.score if hit else 0.0}
            else:
                win["frames"] += 1
                if speech:
                    win["speech"] += 1
                    win["sil"] = 0
                else:
                    win["sil"] += 1
                if hit:
                    win["score"] = max(win["score"], hit.score)
                ended = win["speech"] >= 3 and win["sil"] >= 4  # a short word, then a pause
                if win["frames"] >= 20 or ended or (win["speech"] < 2 and win["sil"] >= 6):
                    w, win = win, None
                    now = time.monotonic()
                    rearm = ended  # a pause ended this window: next speech is a fresh start ("Hey... Jarvis")
                    if w["speech"] >= 2 and now - last_check >= 0.4:
                        last_check = now
                        window = preroll[-min(len(preroll), w["frames"] + 4):]
                        if self._is_addressed(window):
                            self.detections += 1
                            log.info("Wake word detected (model score %.2f)", w["score"])
                            self._emit({"type": "wake", "score": round(w["score"], 3)})
                            self._capture(detector, preroll=list(window), reason="wake")
                            preroll.clear()
                            silent_run = 0
                            continue
                    if rearm:
                        silent_run = 99
                        continue
            silent_run = 0 if speech else silent_run + 1

    def _is_addressed(self, window: list) -> bool:
        """Stage 2: does this utterance start with "(hey) Jarvis"?"""
        if self._transcribe is None:
            return False
        self.checks += 1
        try:
            # No "Jarvis" hint here: the hint makes Whisper hallucinate the
            # name in noise ("service" -> "Jarvis").
            heard = self._transcribe(pcm_to_wav(np.concatenate(window)), hint=False)
        except Exception as exc:
            log.debug("Wake check failed: %s", exc)
            return False
        head = " ".join(re.findall(r"[A-Za-z']+", heard)[:4])
        ok = mentions_jarvis(head)
        log.debug("Wake check %s: %r", "accepted" if ok else "rejected", heard)
        return ok

    def _is_speech(self, frame: np.ndarray, level: float) -> bool:
        """Human voice in this frame? Silero VAD (~0.5 ms) with a volume floor."""
        if level < 0.0015:
            return False
        if self._vad is None:
            return level >= speech_gate(self._noise)
        try:
            return float(self._vad.predict(frame)) >= self.vad_threshold
        except Exception:
            return level >= speech_gate(self._noise)

    def _reset_vad(self) -> None:
        try:
            if self._vad is not None and hasattr(self._vad, "reset_states"):
                self._vad.reset_states()
        except Exception:
            pass

    @property
    def is_speaking(self) -> bool:
        if self.speaking and time.monotonic() > self.speaking_until:
            self.speaking = False  # the page never said it finished: don't stay deaf
        return self.speaking

    def set_speaking(self, on: bool, ttl: float = 45.0) -> None:
        self.speaking = on
        self.speaking_until = time.monotonic() + ttl if on else 0.0

    def _maybe_level(self, level: float) -> None:
        now = time.monotonic()
        if now - self._last_level_emit >= 0.1:
            self._last_level_emit = now
            self._emit({"type": "level", "v": round(min(1.0, level * 12), 3)})

    def _capture(self, detector: WakeDetector, *, preroll: list, reason: str) -> None:
        self._cancel.clear()
        self._set_state("awake", reason=reason)
        ep = _Endpointer(
            self._noise, end_silence_s=0.8 if self._vad is not None else 1.1,
            no_speech_s=5.0 if reason == "wake" else 7.0, max_s=15.0,
        )
        chunks = list(preroll)
        # A command spoken in the same breath as "Jarvis" counts as speech.
        if reason == "wake":
            ep.speech_frames = 3
            ep.silence = 0
        result = None
        while result is None and not self._stop.is_set():
            if self._cancel.is_set():
                result = "cancel"
                break
            frame = self._next_frame()
            chunks.append(frame)
            level = rms(frame)
            self._maybe_level(level)
            result = ep.feed(level, self._is_speech(frame, level) if self._vad is not None else None)
        detector.reset()
        if result in ("cancel", None):
            self._set_state("listening")
            return
        if result == "no_speech" or self._transcribe is None:
            self._emit({"type": "unheard", "reason": reason})
            self._set_state("listening")
            return
        self._set_state("transcribing")
        try:
            raw = self._transcribe(pcm_to_wav(np.concatenate(chunks)))
        except Exception as exc:
            log.warning("Wake transcription failed: %s", exc)
            raw = ""
        text = strip_wake(raw)
        self.last_transcript = raw
        if text and len(re.sub(r"\W", "", text)) >= 2:
            import uuid as _uuid

            self._emit({"type": "command", "id": _uuid.uuid4().hex[:12], "text": text, "raw": raw,
                        "reason": reason})
        elif reason == "wake":
            # Just "Jarvis" on its own: now listen for the actual command.
            self._capture(detector, preroll=[], reason="command")
            return
        else:
            self._emit({"type": "unheard", "reason": reason, "raw": raw})
        self._drain()
        detector.reset()
        self._set_state("listening")

    def _drain(self) -> None:
        while True:
            try:
                self._frames.get_nowait()
            except queue.Empty:
                return

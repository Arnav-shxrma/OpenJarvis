"""Free fallback voice when the primary TTS (ElevenLabs) fails.

ElevenLabs' free plan has a monthly character quota; once it is spent every
request fails and Jarvis would go silent. This falls back to Microsoft's
neural voices through ``edge-tts`` (no API key, no local model download).
A circuit breaker skips the primary for a while after it fails, so replies
don't wait on a request that is bound to fail.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time

log = logging.getLogger(__name__)

VOICE = os.environ.get("JARVIS_FALLBACK_VOICE", "en-GB-RyanNeural")
_SKIP_PRIMARY_S = 15 * 60
_primary_failed_at = 0.0


_skip_for = _SKIP_PRIMARY_S


def primary_recently_failed() -> bool:
    return time.monotonic() - _primary_failed_at < _skip_for


def mark_primary_failed(error: object = None) -> None:
    """Skip the primary voice for a while. Quota/auth errors (HTTP 401/429)
    won't fix themselves in minutes, so those skip it for 6 hours."""
    global _primary_failed_at, _skip_for
    _primary_failed_at = time.monotonic()
    _skip_for = 6 * 3600 if error is not None and any(c in str(error) for c in ("401", "429", "quota")) \
        else _SKIP_PRIMARY_S


def available() -> bool:
    try:
        import edge_tts  # noqa: F401
    except ImportError:
        return False
    return True


async def synthesize_mp3(text: str, speed: float = 1.0) -> bytes:
    import edge_tts

    rate = f"{round((speed - 1.0) * 100):+d}%"
    audio = bytearray()
    async for chunk in edge_tts.Communicate(text, VOICE, rate=rate).stream():
        if chunk.get("type") == "audio":
            audio.extend(chunk["data"])
    if not audio:
        raise RuntimeError("fallback voice returned no audio")
    return bytes(audio)


def synthesize_mp3_sync(text: str, speed: float = 1.0) -> bytes:
    return asyncio.run(synthesize_mp3(text, speed))

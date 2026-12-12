"""Always-on wake word, served to the reactor UI.

The listener runs inside the API server process (not the browser), so it
keeps working when the Jarvis tab is in the background or not focused.

  GET  /v1/wake/events   Server-Sent Events: state, wake, command, unheard, level
  GET  /v1/wake/status
  POST /v1/wake/config   {"enabled": bool, "threshold": float}
  POST /v1/wake/speaking {"speaking": bool}  UI reports Jarvis talking (echo guard)
  POST /v1/wake/listen   record one command without the wake word (follow-up)
  POST /v1/wake/cancel

Loopback clients only. POSTs also need ``X-Jarvis-Action: wake`` (forces a
CORS preflight so other websites cannot drive the microphone).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

log = logging.getLogger(__name__)
wake_router = APIRouter(prefix="/v1/wake", tags=["wake"])
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}
_lock = threading.Lock()


def _check(request: Request, *, post: bool) -> None:
    host = request.client.host if request.client else ""
    if host not in _LOOPBACK:
        raise HTTPException(403, "Local clients only")
    if post and request.headers.get("x-jarvis-action") != "wake":
        raise HTTPException(403, "Missing X-Jarvis-Action header")


def _listener(request: Request):
    lst = getattr(request.app.state, "wake_listener", None)
    if lst is None:
        raise HTTPException(503, "Wake word is not available on this system")
    return lst


def build_listener(speech_backend):
    """Create the listener, sharing the server's Whisper model (GPU)."""
    from openjarvis.wake import WakeListener

    tlock = threading.Lock()

    def transcribe(wav: bytes, hint: bool = True) -> str:
        if speech_backend is None:
            return ""
        with tlock:
            res = speech_backend.transcribe(
                wav, format="wav", language="en", hotwords="Jarvis" if hint else None
            )
        return getattr(res, "text", "") or ""

    threshold = float(os.environ.get("JARVIS_WAKE_THRESHOLD", "0.8"))
    device = os.environ.get("JARVIS_MIC") or None
    return WakeListener(transcribe, threshold=threshold, device=device)


def install(app, speech_backend) -> None:
    """Attach the listener to the app; start it unless JARVIS_WAKE=0."""
    try:
        lst = build_listener(speech_backend)
    except Exception as exc:  # openwakeword/sounddevice missing
        log.info("Wake word unavailable: %s", exc)
        app.state.wake_listener = None
        return
    app.state.wake_listener = lst
    if os.environ.get("JARVIS_WAKE", "1") != "0":
        lst.start()

    @app.on_event("shutdown")
    async def _stop_wake() -> None:
        lst.stop()


@wake_router.get("/status")
async def status(request: Request) -> dict:
    _check(request, post=False)
    lst = getattr(request.app.state, "wake_listener", None)
    if lst is None:
        return {"available": False}
    return {"available": True, **lst.status()}


@wake_router.get("/events")
async def events(request: Request):
    _check(request, post=False)
    lst = _listener(request)
    q = lst.subscribe()

    async def gen():
        try:
            yield "retry: 2000\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15)
                    yield f"data: {json.dumps(ev)}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            lst.unsubscribe(q)

    return StreamingResponse(
        gen(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@wake_router.post("/config")
async def config(request: Request) -> dict:
    _check(request, post=True)
    lst = _listener(request)
    body = await request.json()
    with _lock:
        if "threshold" in body:
            thr = max(0.3, min(0.99, float(body["threshold"])))
            lst.threshold = thr
            lst._factory = lambda: __import__(
                "openjarvis.wake", fromlist=["WakeDetector"]
            ).WakeDetector(threshold=thr)
            if lst.running:  # restart so the detector picks it up
                await asyncio.to_thread(lst.stop)
                lst.start()
        if "enabled" in body:
            if body["enabled"] and not lst.running:
                lst.start()
            elif not body["enabled"] and lst.running:
                await asyncio.to_thread(lst.stop)
    return lst.status()


@wake_router.post("/speaking")
async def speaking(request: Request) -> dict:
    _check(request, post=True)
    lst = _listener(request)
    body = await request.json()
    lst.speaking = bool(body.get("speaking"))
    return {"speaking": lst.speaking}


@wake_router.post("/listen")
async def listen(request: Request) -> dict:
    _check(request, post=True)
    lst = _listener(request)
    if not lst.running:
        raise HTTPException(409, "Wake listener is off")
    lst.listen_now()
    return {"ok": True}


@wake_router.post("/cancel")
async def cancel(request: Request) -> dict:
    _check(request, post=True)
    _listener(request).cancel()
    return {"ok": True}

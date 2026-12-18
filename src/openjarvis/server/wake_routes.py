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
    app.state.wake_pending = {}
    try:  # warm system telemetry so "why is my PC slow?" answers instantly
        from openjarvis.pc_control import sysmon

        sysmon.start_sampler()
    except Exception:
        pass
    if os.environ.get("JARVIS_WAKE", "1") != "0":
        lst.start()

    @app.on_event("startup")
    async def _start_dispatcher() -> None:
        app.state.wake_dispatcher = asyncio.create_task(_dispatch_loop(app, lst))
        _start_stall_watchdog(asyncio.get_running_loop())

    @app.on_event("shutdown")
    async def _stop_wake() -> None:
        task = getattr(app.state, "wake_dispatcher", None)
        if task:
            task.cancel()
        lst.stop()


# --- headless handling: commands no page picked up ---------------------------------

ACK_WAIT_S = float(os.environ.get("JARVIS_WAKE_ACK_S", "1.5"))


async def _dispatch_loop(app, lst) -> None:
    """Watch heard commands; if no page claims one quickly, handle it here.

    A Jarvis tab that is in the background, minimised, frozen by Chrome or
    closed must not make voice commands disappear.
    """
    q = lst.subscribe()
    while True:
        ev = await q.get()
        if ev.get("type") == "command" and ev.get("id"):
            app.state.wake_pending[ev["id"]] = "waiting"
            asyncio.create_task(_maybe_handle_here(app, lst, ev))


async def _maybe_handle_here(app, lst, ev) -> None:
    await asyncio.sleep(ACK_WAIT_S)
    pend = app.state.wake_pending
    if pend.get(ev["id"]) != "waiting":
        pend.pop(ev["id"], None)
        return  # a page took it
    pend[ev["id"]] = "server"
    try:
        await _run_headless(app, lst, ev["text"])
    except Exception:
        log.exception("Headless voice command failed")
    finally:
        pend.pop(ev["id"], None)


def _port(app) -> int:
    try:
        return int(app.state.config.server.port)
    except Exception:
        return int(os.environ.get("JARVIS_PORT", "8000"))


async def _run_headless(app, lst, text: str) -> None:
    import httpx

    base = f"http://127.0.0.1:{_port(app)}"
    lst._emit({"type": "server_turn", "phase": "thinking", "text": text})
    async with httpx.AsyncClient(timeout=300) as c:
        r = await c.post(f"{base}/v1/chat/completions", json={
            "model": app.state.model, "stream": False,
            "messages": [{"role": "user", "content": text}]})
        r.raise_for_status()
        reply = r.json()["choices"][0]["message"]["content"] or ""
        lst._emit({"type": "server_reply", "text": text, "reply": reply})
        if not reply.strip():
            return
        t = await c.post(f"{base}/v1/speech/synthesize", json={"text": reply[:1500]})
        audio = t.content if t.status_code == 200 else b""
    if audio:
        lst.set_speaking(True, ttl=120)
        try:
            await asyncio.to_thread(_play, audio)  # returns when playback really ends
        finally:
            lst.set_speaking(False)
    if reply.rstrip().endswith("?"):
        lst.listen_now()  # e.g. "Shall I close Notepad, sir?" -> hear the yes/no


def _play(audio: bytes) -> None:
    """Decode WAV/MP3 bytes and play them on the default output device."""
    import io

    import av
    import numpy as np
    import sounddevice as sd

    container = av.open(io.BytesIO(audio))
    res = av.AudioResampler(format="flt", layout="mono", rate=24000)
    chunks = [f.to_ndarray().reshape(-1) for fr in container.decode(audio=0) for f in res.resample(fr)]
    if chunks:
        sd.play(np.concatenate(chunks), 24000, blocking=True)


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
    lst.set_speaking(bool(body.get("speaking")))
    return {"speaking": lst.speaking}


@wake_router.post("/ack")
async def ack(request: Request) -> dict:
    """A page claims a heard command. False = the server already took it."""
    _check(request, post=True)
    body = await request.json()
    pend = getattr(request.app.state, "wake_pending", {})
    cid = str(body.get("id", ""))
    if pend.get(cid) == "waiting":
        pend[cid] = "page"
        return {"ok": True}
    return {"ok": cid not in pend and False}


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


def _start_stall_watchdog(loop, threshold: float = 0.5) -> None:
    """Log every thread's stack when the server's event loop stops responding.

    A blocked loop delays everything (voice commands, "playback ended",
    the HUD). This finds the culprit in the real app: ~/.openjarvis/stalls.log.
    """
    import sys
    import threading
    import time
    import traceback
    from pathlib import Path

    path = Path.home() / ".openjarvis" / "stalls.log"
    state = {"ok": time.monotonic(), "last_dump": 0.0}

    def ping() -> None:
        state["ok"] = time.monotonic()

    def watch() -> None:
        while True:
            time.sleep(0.1)
            try:
                loop.call_soon_threadsafe(ping)
            except RuntimeError:
                return  # loop closed
            lag = time.monotonic() - state["ok"]
            if lag > threshold and time.monotonic() - state["last_dump"] > 5:
                state["last_dump"] = time.monotonic()
                names = {t.ident: t.name for t in threading.enumerate()}
                lines = [f"=== {time.strftime('%H:%M:%S')} event loop blocked {lag:.2f}s"]
                for ident, frame in sys._current_frames().items():
                    lines.append(f"--- {names.get(ident, ident)}")
                    lines.extend(x.rstrip() for x in traceback.format_stack(frame)[-8:])
                try:
                    with open(path, "a", encoding="utf-8") as fh:
                        fh.write("\n".join(lines) + "\n")
                except OSError:
                    pass

    threading.Thread(target=watch, name="jarvis-stall-watchdog", daemon=True).start()

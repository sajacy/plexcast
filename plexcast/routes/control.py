"""Playback state, queue mutation, transport control, and WebSocket hub routes."""

from __future__ import annotations

import json
import random

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from plexcast.auth import AuthManager
from plexcast.config import logger
from plexcast.dj import normalize_voice_style, synthesize_dj_shoutout
from plexcast.providers.plex import PlexClient
from plexcast.streamer import HubState


def make_control_router(auth: AuthManager, hub: HubState, provider: PlexClient) -> APIRouter:
    router = APIRouter()
    guard = [Depends(auth.require_session)]

    @router.get("/car/state", dependencies=guard)
    async def get_state() -> JSONResponse:
        return JSONResponse(hub.data)

    @router.post("/car/api/radio/from-seeds", dependencies=guard)
    async def api_radio_from_seeds(request: Request) -> JSONResponse:
        tracks = await provider.build_seed_radio((await request.json()).get("seeds") or [], count=25)
        if not tracks:
            raise HTTPException(status_code=404, detail="Could not build radio from seeds")
        await hub.set_queue(tracks, 0, "Auto Radio · Based on recent tracks")
        return JSONResponse({"ok": True, "state": hub.data})

    @router.post("/car/api/play", dependencies=guard)
    async def api_play(request: Request) -> JSONResponse:
        body = await request.json()
        provided = body.get("tracks")
        if isinstance(provided, list) and provided:
            tracks = list(provided)
        else:
            tid = str(body.get("track_id") or "")
            if not tid:
                raise HTTPException(status_code=400, detail="Missing track_id")
            tracks = await provider.expand_tracks(tid, str(body.get("kind", "track")))
        if not tracks:
            raise HTTPException(status_code=404, detail="No tracks found")
        shuffle = bool(body.get("shuffle", False))
        if shuffle:
            random.shuffle(tracks)
        start = 0 if shuffle else int(body.get("start_index", 0) or 0)
        if 0 < start < len(tracks):
            tracks = tracks[start:]
        title = str(body.get("title", ""))
        mode = str(body.get("mode", "queue")).lower()
        if mode == "play_now":
            await hub.play_now_tracks(tracks, f"Playing {title}" if title else "")
        elif mode == "replace":
            await hub.set_queue(tracks, 0, f"Playing {title}" if title else "")
        else:
            await hub.enqueue_tracks(tracks, f"Queued {title}" if title else "")
        return JSONResponse({"ok": True, "state": hub.data})

    @router.post("/car/api/control", dependencies=guard)
    async def api_control(request: Request) -> JSONResponse:
        body = await request.json()
        await hub.apply_control(
            str(body.get("action", "")),
            int(body.get("index", 0) or 0),
            int(body.get("position_ms", 0) or 0),
        )
        return JSONResponse({"ok": True, "state": hub.data})

    @router.post("/car/api/shoutout", dependencies=guard)
    async def api_shoutout(request: Request) -> JSONResponse:
        body = await request.json()
        text = str(body.get("text", "")).strip()[:180]
        sender = (str(body.get("sender", "Remote")).strip() or "Remote")[:32]
        if not text:
            raise HTTPException(status_code=400, detail="Missing shoutout text")
        voice_style = normalize_voice_style(body.get("voice_style"))
        voiced = False
        voice_reason = "off" if voice_style == "off" else "no_listeners"
        if voice_style != "off" and hub.belt.has_listeners:
            pcm, voice_reason = await synthesize_dj_shoutout(
                provider.http,
                hub.cfg,
                text=text,
                sender=sender,
                voice_style=voice_style,
            )
            if pcm:
                hub.voiceover.enqueue(pcm)
                voiced = True
        await hub.broadcast_shoutout(text, sender)
        return JSONResponse({"ok": True, "voiced": voiced, "voice_style": voice_style, "voice_reason": voice_reason})

    @router.post("/car/api/queue/remove", dependencies=guard)
    async def api_queue_remove(request: Request) -> JSONResponse:
        body = await request.json()
        if "expected_rev" not in body or "index" not in body:
            raise HTTPException(status_code=400, detail="Missing expected_rev or index")
        ok, reason = await hub.propose_remove_queue_item(
            int(body["expected_rev"]),
            int(body["index"]),
            str(body.get("track_id", "")),
        )
        return JSONResponse(
            {"ok": ok, "detail": reason, "state": hub.data},
            status_code=200 if ok else 409,
        )

    @router.post("/car/api/queue/clear", dependencies=guard)
    async def api_queue_clear(request: Request) -> JSONResponse:
        body = await request.json()
        if "expected_rev" not in body:
            raise HTTPException(status_code=400, detail="Missing expected_rev")
        ok, reason = await hub.propose_clear_queue(int(body["expected_rev"]))
        return JSONResponse(
            {"ok": ok, "detail": reason, "state": hub.data},
            status_code=200 if ok else 409,
        )

    @router.websocket("/car/ws")
    async def websocket_endpoint(ws: WebSocket, token: str = "", role: str = "", fft: int = 0) -> None:
        host = ws.client.host if ws.client else ""
        if not auth.has_valid_session(ws.cookies, ws.headers, host, token):
            await ws.close(code=4401)
            return
        await ws.accept()
        hub.room.clients.add(ws)
        if fft:
            hub.room.fft_subs.add(ws)
        is_player = role == "player"
        if is_player:
            hub.room.players.add(ws)
            await hub.broadcast()
        try:
            hub.data["player_connected"] = hub.room.has_player
            await ws.send_text(json.dumps({"type": "state", "state": hub.data}))
            while True:
                try:
                    msg = json.loads(await ws.receive_text())
                except json.JSONDecodeError:
                    continue
                kind = msg.get("type")
                if kind == "play":
                    tracks = await provider.expand_tracks(str(msg.get("track_id", "")), str(msg.get("kind", "track")))
                    if tracks:
                        if msg.get("mode") == "play_now":
                            await hub.play_now_tracks(tracks)
                        else:
                            await hub.enqueue_tracks(tracks)
                elif kind == "now_playing" and isinstance(msg.get("track"), dict):
                    tid = str(msg["track"].get("track_id", "")).strip()
                    if tid.isdigit():
                        resolved = await provider.expand_tracks(tid, "track")
                        if resolved:
                            await hub.set_override_track(resolved[0], playing=bool(msg.get("playing", True)))
                elif kind == "auto_radio":
                    tracks = await provider.build_seed_radio(msg.get("seeds") or [], count=25)
                    if tracks:
                        await hub.set_queue(tracks, 0, "Auto Radio · Based on recent tracks")
                elif kind == "control":
                    await hub.apply_control(
                        str(msg.get("action", "")),
                        int(msg.get("index", 0) or 0),
                        int(msg.get("position_ms", 0) or 0),
                    )
                elif kind == "fft_sub":
                    if msg.get("enabled"):
                        hub.room.fft_subs.add(ws)
                    else:
                        hub.room.fft_subs.discard(ws)
                elif kind == "player_error":
                    logger.warning(
                        "Player audio event: event=%s code=%s msg=%s gen=%s",
                        str(msg.get("event", ""))[:32],
                        msg.get("code"),
                        str(msg.get("message", ""))[:320],
                        msg.get("gen"),
                    )
                elif kind == "viz_diag":
                    logger.info(
                        "Viz diag: mode=%s src=%s fps=%.1f raf=%.1f data=%.1f "
                        "rafDt=%.1f/%.1fms drawDt=%.1f/%.1fms jank=%d rafLag=%.1f/%.1fms "
                        "sample=%.2fms draw=%.2f/%.2f/%.2fms lt=%d/%.0fms heap=%dMB "
                        "canvas=%sx%s css=%sx%s win=%sx%s fs=%s desync=%s dpr=%s cores=%s "
                        "lat=%.0f+%.0fms off=%sms err=%sms gpu=%s",
                        str(msg.get("mode", ""))[:16],
                        str(msg.get("source", ""))[:12],
                        float(msg.get("fps") or 0.0),
                        float(msg.get("rafFps") or 0.0),
                        float(msg.get("dataFps") or 0.0),
                        float(msg.get("rafDtP95Ms") or 0.0),
                        float(msg.get("rafDtMaxMs") or 0.0),
                        float(msg.get("drawDtP95Ms") or 0.0),
                        float(msg.get("drawDtMaxMs") or 0.0),
                        int(msg.get("jankFrames") or 0),
                        float(msg.get("rafLagAvgMs") or 0.0),
                        float(msg.get("rafLagMaxMs") or 0.0),
                        float(msg.get("sampleAvgMs") or 0.0),
                        float(msg.get("drawAvgMs") or 0.0),
                        float(msg.get("drawP95Ms") or 0.0),
                        float(msg.get("drawMaxMs") or 0.0),
                        int(msg.get("ltCount") or 0),
                        float(msg.get("ltMaxMs") or 0.0),
                        int(msg.get("heapMB") or 0),
                        int(msg.get("canvasW") or 0),
                        int(msg.get("canvasH") or 0),
                        int(msg.get("cssW") or 0),
                        int(msg.get("cssH") or 0),
                        int(msg.get("winW") or 0),
                        int(msg.get("winH") or 0),
                        int(msg.get("fs") or 0),
                        int(msg.get("desync") or 0),
                        msg.get("dpr"),
                        msg.get("cores"),
                        float(msg.get("baseLatMs") or 0.0),
                        float(msg.get("outLatMs") or 0.0),
                        int(msg.get("offsetMs") or 0),
                        msg.get("syncErrMs"),
                        str(msg.get("gpu", ""))[:48],
                    )
        except WebSocketDisconnect:
            pass
        finally:
            hub.room.discard(ws)
            if is_player:
                await hub.broadcast()

    return router

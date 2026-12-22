"""Library browsing, search, insights, artwork proxy, and live fMP4/AAC stream routes."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from plexcast.auth import AuthManager
from plexcast.providers.plex import PlexClient
from plexcast.streamer import INITIAL_RING_FRAGS, HubState


def make_media_router(auth: AuthManager, hub: HubState, provider: PlexClient) -> APIRouter:
    router = APIRouter()
    guard = [Depends(auth.require_session)]

    @router.get("/car/api/home", dependencies=guard)
    async def api_home() -> JSONResponse:
        return JSONResponse({"shelves": await provider.home_shelves()})

    @router.get("/car/api/browse", dependencies=guard)
    async def api_browse(tab: str = "albums", start: int = 0, size: int = 60) -> JSONResponse:
        return JSONResponse(await provider.browse(tab=tab, start=start, size=size))

    @router.get("/car/api/search", dependencies=guard)
    async def api_search(q: str = "") -> JSONResponse:
        q = q.strip()
        if not q:
            return JSONResponse({"artists": [], "albums": [], "playlists": [], "tracks": [], "items": []})
        return JSONResponse(await provider.search(q))

    @router.get("/car/api/detail", dependencies=guard)
    async def api_detail(track_id: str = "", kind: str = "album") -> JSONResponse:
        if not track_id:
            raise HTTPException(status_code=400, detail="Missing track_id")
        tracks = await provider.expand_tracks(track_id, kind)
        return JSONResponse({"tracks": tracks, "count": len(tracks)})

    @router.get("/car/api/track-insights/{track_id}", dependencies=guard)
    async def api_track_insights(track_id: str) -> JSONResponse:
        return JSONResponse(await provider.track_insights(track_id))

    @router.get("/car/art", dependencies=guard)
    async def proxy_art(path: str = Query(...)) -> Response:
        content, media_type = await provider.fetch_art(path)
        return Response(content=content, media_type=media_type, headers={"Cache-Control": "public, max-age=86400"})

    @router.get("/car/stream/live.mp4", dependencies=guard)
    async def live_mp4_stream(request: Request, g: int = -1, since_ms: int = -1) -> Response:
        """Chunked live fMP4/AAC-LC stream for MSE with seamless ?since_ms= resume."""
        if g >= 0 and hub.belt.enc is not None and g != int(hub.data.get("stream_gen", 0)):
            return Response(status_code=409, content="Stream generation changed")
        q: asyncio.Queue[tuple[int, bytes] | None] = asyncio.Queue(maxsize=48)
        belt = hub.belt

        async def gen():
            belt.subs.add(q)
            hub.event().set()
            hub.event().clear()
            resuming = since_ms >= 0
            sent_hdr = resuming
            last_sent_ms = since_ms if resuming else -1
            try:
                ring_snap = list(belt.ring)
                initial = [(t, f) for t, f in ring_snap if t >= since_ms - 50] if resuming else ring_snap[-INITIAL_RING_FRAGS:]
                for ts_ms, frag in initial:
                    if not sent_hdr and belt.header:
                        yield belt.header
                        sent_hdr = True
                    yield frag
                    last_sent_ms = ts_ms
                while not await request.is_disconnected():
                    try:
                        item = await asyncio.wait_for(q.get(), timeout=2.0)
                    except asyncio.TimeoutError:
                        continue
                    if item is None:
                        break
                    ts_ms, frag = item
                    if last_sent_ms >= 0 and ts_ms <= last_sent_ms:
                        continue
                    if not sent_hdr and belt.header:
                        yield belt.header
                        sent_hdr = True
                    yield frag
                    last_sent_ms = ts_ms
            finally:
                belt.subs.discard(q)

        return StreamingResponse(
            gen(),
            media_type="audio/mp4",
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "X-Accel-Buffering": "no",
                "icy-name": "PlexCast",
                "X-PlexCast-Stream-Gen": str(hub.data.get("stream_gen", 0)),
            },
        )

    @router.get("/car/stream/{track_id}", dependencies=guard)
    async def proxy_stream(track_id: str, request: Request) -> StreamingResponse:
        status, media_type, fwd, chunks = await provider.open_direct_stream(track_id, request.headers.get("range"))
        return StreamingResponse(chunks, status_code=status, media_type=media_type, headers=fwd)

    return router

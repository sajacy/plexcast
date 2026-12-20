"""FastAPI application factory wiring static assets and domain routers."""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles

from plexcast.assets import build_visualizer_bundle, compute_asset_version, render_static_html
from plexcast.auth import AuthManager
from plexcast.config import FAVICON_SIZES, STATIC_DIR, Settings, logger
from plexcast.providers.plex import PlexClient
from plexcast.routes.auth import make_auth_router
from plexcast.routes.control import make_control_router
from plexcast.routes.media import make_media_router
from plexcast.streamer import HubState

__all__ = [
    "build_visualizer_bundle",
    "compute_asset_version",
    "create_app",
    "render_static_html",
]


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or Settings()
    auth = AuthManager(cfg)
    provider = PlexClient(cfg)
    hub = HubState(cfg=cfg, provider=provider)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await provider.start()
        hub.start()
        logger.info("Started PlexCast (Plex=%s section=%s, Opus=%s)", cfg.plex_url, cfg.plex_section, cfg.stream_bitrate)
        try:
            yield
        finally:
            await hub.stop()
            await provider.stop()

    app = FastAPI(title="PlexCast", lifespan=lifespan)

    @app.get("/car/visualizers.bundle.js")
    async def visualizers_bundle() -> Response:
        return Response(
            content=build_visualizer_bundle(),
            media_type="application/javascript",
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )

    if STATIC_DIR.exists():
        app.mount("/car/static", StaticFiles(directory=str(STATIC_DIR)), name="car-static")

    @app.get("/car/player")
    async def player_page(token: str = "", diag: int = 0) -> HTMLResponse:
        resp = HTMLResponse(
            render_static_html("player.html", include_diag=(diag == 1)),
            headers={"Cache-Control": "no-cache"},
        )
        if token and token == cfg.player_token:
            resp.set_cookie("car_token", token, httponly=True, samesite="lax", max_age=86400 * 30)
        return resp

    @app.get("/car/remote")
    async def remote_page(request: Request, token: str = "") -> HTMLResponse:
        auth.require_session(request, token)
        resp = HTMLResponse(render_static_html("remote.html"), headers={"Cache-Control": "no-cache"})
        if token and token == cfg.player_token:
            resp.set_cookie("car_token", token, httponly=True, samesite="lax", max_age=86400 * 30)
        return resp

    @app.get("/car/manifest.webmanifest")
    async def manifest() -> FileResponse:
        return FileResponse(STATIC_DIR / "manifest.webmanifest", media_type="application/manifest+json")

    @app.get("/car/jsQR.js")
    async def jsqr_lib() -> FileResponse:
        return FileResponse(STATIC_DIR / "jsQR.js", media_type="application/javascript")

    @app.get("/car/favicon.ico")
    async def favicon_ico() -> FileResponse:
        return FileResponse(STATIC_DIR / "favicon.ico", media_type="image/x-icon", headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/car/favicon-{size}.png")
    async def favicon_png(size: str) -> FileResponse:
        if size not in FAVICON_SIZES:
            raise HTTPException(status_code=404, detail="Not found")
        return FileResponse(STATIC_DIR / f"favicon-{size}.png", media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})

    app.include_router(make_auth_router(cfg, auth))
    app.include_router(make_media_router(auth, hub, provider))
    app.include_router(make_control_router(auth, hub, provider))
    return app

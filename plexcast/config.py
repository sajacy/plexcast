"""Configuration and shared constants for PlexCast."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("plexcast")

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
BROWSER_SAFE_CONTAINERS = {"mp3", "mp4", "m4a", "aac", "ogg", "wav"}
FAVICON_SIZES = {"16x16", "32x32", "48x48", "64x64", "180x180", "192x192", "512x512"}


@dataclass(frozen=True)
class Settings:
    plex_url: str = os.environ.get("PLEX_URL", "http://localhost:32400").rstrip("/")
    plex_token: str = os.environ.get("PLEX_TOKEN", "")
    plex_section: str = os.environ.get("PLEX_MUSIC_SECTION", "1")
    player_token: str = os.environ.get("CAR_PLAYER_TOKEN", "")
    rp_id: str = os.environ.get("RP_ID", "localhost")
    rp_origin: str = os.environ.get("RP_ORIGIN", "") or f"https://{os.environ.get('RP_ID', 'localhost')}"
    passkeys_file: Path = Path(os.environ.get("PASSKEYS_FILE", "/etc/plexcast/passkeys.json"))
    history_file: Path = Path(os.environ.get("HISTORY_FILE", "/etc/plexcast/history.json"))
    queue_file: Path = Path(os.environ.get("QUEUE_FILE", "/etc/plexcast/queue.json"))
    passkey_user: str = os.environ.get("PASSKEY_USER", "plexcast")
    lan_prefixes: tuple[str, ...] = tuple(
        p.strip() for p in os.environ.get("LAN_PREFIXES", "127.,192.168.,10.").split(",") if p.strip()
    )
    trusted_proxies: tuple[str, ...] = tuple(
        p.strip() for p in os.environ.get("TRUSTED_PROXIES", "127.0.0.1,::1").split(",") if p.strip()
    )
    pair_ttl_s: float = float(os.environ.get("PAIR_TTL_S", "120"))
    session_ttl_s: float = float(os.environ.get("SESSION_TTL_S", "86400"))
    stream_bitrate: str = os.environ.get("STREAM_BITRATE", "192k")
    insights_provider: str = os.environ.get("INSIGHTS_PROVIDER", "auto").strip().lower()
    gemini_tts_model: str = os.environ.get("GEMINI_TTS_MODEL", "gemini-3.8-flash-lite-tts").strip() or "gemini-3.8-flash-lite-tts"

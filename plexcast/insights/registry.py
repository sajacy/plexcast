"""Pluggable insights provider registry, auto-discovery, shared prompt, and grounded fallback."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import importlib
import json
import os
from pathlib import Path
import pkgutil
import random
from typing import Any, Protocol

import httpx

from plexcast.config import Settings, logger


class InsightsProvider(Protocol):
    """Minimal async interface every insights plugin must implement."""

    name: str

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> InsightsProvider | None: ...

    async def generate(self, http: httpx.AsyncClient, prompt: str) -> list[str]: ...


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    cls: type[Any]
    aliases: tuple[str, ...]
    priority: int


_REGISTRY: dict[str, ProviderSpec] = {}
_ALIASES: dict[str, str] = {}
_DISCOVERED = False


def register_insights_provider(
    name: str,
    *,
    aliases: tuple[str, ...] = (),
    priority: int = 50,
):
    """Class decorator that registers an insights provider plugin."""
    canonical = name.strip().lower()
    clean_aliases = tuple(a.strip().lower() for a in aliases if a.strip())

    def decorator(cls: type[Any]) -> type[Any]:
        cls.name = canonical
        spec = ProviderSpec(name=canonical, cls=cls, aliases=clean_aliases, priority=priority)
        _REGISTRY[canonical] = spec
        _ALIASES[canonical] = canonical
        for alias in clean_aliases:
            _ALIASES[alias] = canonical
        return cls

    return decorator


def discover_providers() -> None:
    """Auto-import all sibling provider modules in plexcast.insights once."""
    global _DISCOVERED
    if _DISCOVERED:
        return
    pkg_dir = Path(__file__).resolve().parent
    for mod in pkgutil.iter_modules([str(pkg_dir)]):
        if mod.name.startswith("_") or mod.name == "registry":
            continue
        importlib.import_module(f"plexcast.insights.{mod.name}")
    _DISCOVERED = True


def all_registered_providers() -> list[ProviderSpec]:
    """Return all discovered provider specs ordered by auto-mode priority."""
    discover_providers()
    return sorted(_REGISTRY.values(), key=lambda s: (s.priority, s.name))


def parse_bubbles(raw: str) -> list[str]:
    """Parse JSON (or fenced JSON) returning a cleaned list of trivia strings."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:].strip()
    parsed = json.loads(text or "{}")
    if isinstance(parsed, dict):
        seq = parsed.get("bubbles") or []
    elif isinstance(parsed, list):
        seq = parsed
    else:
        seq = []
    return [str(b).strip() for b in seq if str(b).strip()]


def resolve_insights_providers(
    cfg: Settings,
    env: Mapping[str, str] | None = None,
) -> list[InsightsProvider]:
    """Resolve the ordered list of active insights providers for this request.

    Supports:
      - 'none' / 'off' / 'disabled' -> []
      - 'auto' -> all configured providers sorted by priority
      - single name or comma-separated fallback chain, e.g. 'gemini,openrouter,ollama'
    """
    discover_providers()
    src = os.environ if env is None else env
    raw_mode = (cfg.insights_provider or "auto").strip().lower()
    if raw_mode in ("none", "off", "disabled"):
        return []

    if raw_mode == "auto":
        specs = all_registered_providers()
    else:
        specs = []
        seen: set[str] = set()
        for token in raw_mode.split(","):
            key = _ALIASES.get(token.strip().lower())
            if key and key not in seen:
                seen.add(key)
                specs.append(_REGISTRY[key])

    active: list[InsightsProvider] = []
    for spec in specs:
        inst = spec.cls.from_env(src)
        if inst is not None:
            active.append(inst)
    return active


def resolve_insights_provider(
    cfg: Settings,
    env: Mapping[str, str] | None = None,
) -> InsightsProvider | None:
    """Return the primary active insights provider, or None."""
    providers = resolve_insights_providers(cfg, env=env)
    return providers[0] if providers else None


def _build_prompt(
    *,
    title: str,
    artist: str,
    album: str,
    year: Any,
    studio: str,
    genres: list[str],
    styles: list[str],
    context: str,
) -> str:
    pun_hint = (
        " Include one clever, lighthearted music pun related to the song or artist among the bubbles."
        if random.random() < 0.2
        else ""
    )
    return (
        f"You are writing fun, punchy music trivia nuggets for a car music player.\n"
        f"Song: {title}\nArtist: {artist}\nAlbum: {album}\nYear: {year or 'Unknown'}\n"
        f"Label: {studio or 'Unknown'}\nGenres/Styles: {', '.join(genres + styles) or 'Unknown'}\n"
        f"Context:\n{context or 'No extra bio available.'}\n\n"
        f"Return ONLY valid JSON of the form {{\"bubbles\": [\"fact 1\", \"fact 2\", ...]}} with 4 to 7 short, "
        f"engaging, accurate trivia/context nuggets (each 1-2 short sentences, max 140 chars, no numbering, no emojis). "
        f"Stick to grounded facts from the metadata/context and family-friendly trivia. {pun_hint}"
    )


def _fallback_bubbles(
    *,
    title: str,
    artist: str,
    album: str,
    year: Any,
    studio: str,
    genres: list[str],
    styles: list[str],
    fmt: str,
    context: str,
) -> list[str]:
    fb: list[str] = []
    if album and year:
        fb.append(f'"{title}" appears on {artist}\'s {year} album {album}.')
    elif album:
        fb.append(f"Featured on the album {album} by {artist}.")
    if studio:
        fb.append(f"Released under {studio}.")
    if genres or styles:
        fb.append(f"Tagged under {', '.join((genres + styles)[:4])}.")
    if fmt:
        fb.append(f"Source file in your Plex library: {fmt}.")
    if context:
        first_sent = context.split(".")[0].strip()
        if len(first_sent) > 25:
            fb.append(first_sent[:150] + ".")
    while len(fb) < 3:
        fb.append("Streaming live via PlexCast AAC audio from your home Plex server.")
    return fb[:9]


async def generate_vh1_bubbles(
    http: httpx.AsyncClient,
    cfg: Settings,
    *,
    title: str,
    artist: str,
    album: str,
    year: Any,
    studio: str,
    genres: list[str],
    styles: list[str],
    fmt: str,
    context: str,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Generate 3-9 trivia bubbles via configured provider(s), falling back to metadata-grounded facts."""
    providers = resolve_insights_providers(cfg, env=env)
    if providers:
        prompt = _build_prompt(
            title=title,
            artist=artist,
            album=album,
            year=year,
            studio=studio,
            genres=genres,
            styles=styles,
            context=context,
        )
        for provider in providers:
            try:
                items = await provider.generate(http, prompt)
                if len(items) >= 3:
                    return items[:9]
                logger.info("%s insights returned %d bubble(s) for %s; trying next provider", provider.name, len(items), title)
            except Exception as exc:
                logger.info("%s insights fallback for %s: %s", provider.name, title, exc)

    return _fallback_bubbles(
        title=title,
        artist=artist,
        album=album,
        year=year,
        studio=studio,
        genres=genres,
        styles=styles,
        fmt=fmt,
        context=context,
    )

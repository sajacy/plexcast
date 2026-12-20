"""Plex Media Server music library provider."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator
import posixpath
import random
from typing import Any

import httpx
from fastapi import HTTPException

from plexcast.config import BROWSER_SAFE_CONTAINERS, Settings, logger
from plexcast.insights import generate_vh1_bubbles

ART_MAX_PX = 400


class PlexClient:
    """Thin async Plex Music API wrapper implementing MusicProvider."""

    def __init__(self, settings: Settings) -> None:
        self.cfg = settings
        self.http: httpx.AsyncClient | None = None
        self._machine_id: str = ""
        self.insights_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()

    @property
    def headers(self) -> dict[str, str]:
        return {"Accept": "application/json", "X-Plex-Token": self.cfg.plex_token}

    async def start(self) -> None:
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(45.0, connect=6.0))

    async def stop(self) -> None:
        if self.http:
            await self.http.aclose()

    def _require_http(self) -> httpx.AsyncClient:
        if self.http is None:
            raise RuntimeError("PlexClient has not been started")
        return self.http

    async def get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        http = self._require_http()
        resp = await http.get(f"{self.cfg.plex_url}{path}", headers=self.headers, params=params)
        resp.raise_for_status()
        return resp.json().get("MediaContainer", {})

    async def machine_id(self) -> str:
        if not self._machine_id:
            self._machine_id = (await self.get_json("/")).get("machineIdentifier", "")
        return self._machine_id

    def track_item(self, m: dict[str, Any], token: str = "") -> dict[str, Any]:
        rk = str(m.get("ratingKey", ""))
        media = (m.get("Media") or [{}])[0]
        part = (media.get("Part") or [{}])[0]
        thumb = m.get("thumb") or m.get("parentThumb") or m.get("grandparentThumb") or ""
        tok_qs = f"?token={token}" if token else ""
        art_tok = f"&token={token}" if token else ""
        return {
            "track_id": rk,
            "kind": "track",
            "title": m.get("title", "Unknown Track"),
            "artist": m.get("grandparentTitle") or m.get("originalTitle") or "",
            "album": m.get("parentTitle") or "",
            "subtitle": " · ".join(x for x in (m.get("grandparentTitle"), m.get("parentTitle")) if x),
            "duration_ms": m.get("duration", 0),
            "part_key": part.get("key", ""),
            "container": str(media.get("container", "")).lower(),
            "thumb": f"/car/art?path={thumb}{art_tok}" if thumb else "",
            "stream_url": f"/car/stream/{rk}{tok_qs}",
        }

    def card_item(self, m: dict[str, Any], kind: str) -> dict[str, Any]:
        if kind == "track":
            return self.track_item(m)
        thumb = m.get("thumb") or m.get("parentThumb") or ""
        sub_map = {
            "album": m.get("parentTitle") or "",
            "artist": "Artist",
            "playlist": f"Playlist ({m.get('leafCount', '')} tracks)",
        }
        return {
            "track_id": str(m.get("ratingKey", "")),
            "kind": kind,
            "title": m.get("title", "Untitled"),
            "artist": m.get("parentTitle") or m.get("title", ""),
            "album": m.get("title", "") if kind == "album" else "",
            "subtitle": sub_map.get(kind, kind.title()),
            "thumb": f"/car/art?path={thumb}" if thumb else "",
            "stream_url": "",
        }

    def station_item(self, m: dict[str, Any]) -> dict[str, Any]:
        thumb = m.get("thumb") or m.get("art") or ""
        return {
            "track_id": str(m.get("key", "")),
            "kind": "station",
            "title": m.get("title", "Station"),
            "subtitle": "Plexamp Station",
            "thumb": f"/car/art?path={thumb}" if thumb else "",
        }

    async def home_shelves(self) -> list[dict[str, Any]]:
        sec = self.cfg.plex_section

        async def _recent_artists() -> list[dict[str, Any]]:
            try:
                rmc = await self.get_json(
                    f"/library/sections/{sec}/all",
                    {"type": 8, "sort": "lastViewedAt:desc", "X-Plex-Container-Start": 0, "X-Plex-Container-Size": 14},
                )
                return [self.card_item(m, "artist") for m in rmc.get("Metadata", []) if m.get("lastViewedAt")]
            except Exception as exc:
                logger.debug("Live recently played artists lookup failed: %s", exc)
                return []

        mc, recent_items = await asyncio.gather(
            self.get_json(f"/hubs/sections/{sec}", {"includeStations": 1, "count": 14}),
            _recent_artists(),
        )
        shelves = []
        replaced_recent = False
        for h in mc.get("Hub", []):
            metas = h.get("Metadata") or []
            hid = (h.get("hubIdentifier") or "").lower()
            if recent_items and "recent.played" in hid:
                shelves.append({"title": h.get("title", "Recently Played Music"), "id": hid, "items": recent_items})
                replaced_recent = True
                continue
            items = [
                self.station_item(m)
                if ("station" in hid or str(m.get("key", "")).startswith(f"/library/sections/{sec}/stations/"))
                else self.card_item(m, m.get("type") or "album")
                for m in metas
                if ("station" in hid or (m.get("type") or "album") in ("artist", "album", "track", "playlist"))
            ]
            if items:
                shelves.append({"title": h.get("title", "Mix"), "id": hid, "items": items})
        if recent_items and not replaced_recent:
            shelves.insert(0, {"title": "Recently Played Music", "id": "music.recent.played", "items": recent_items})
        return shelves

    async def browse(self, tab: str, start: int = 0, size: int = 60) -> dict[str, Any]:
        sec = self.cfg.plex_section
        if tab in ("artists", "albums"):
            ptype, sort, kind = (8, "titleSort", "artist") if tab == "artists" else (9, "addedAt:desc", "album")
            mc = await self.get_json(
                f"/library/sections/{sec}/all",
                {"type": ptype, "sort": sort, "X-Plex-Container-Start": start, "X-Plex-Container-Size": size},
            )
            items = [self.card_item(m, kind) for m in mc.get("Metadata", [])]
            return {"items": items, "total": mc.get("totalSize", len(items))}
        if tab == "playlists":
            mc = await self.get_json("/playlists", {"playlistType": "audio"})
            items = [self.card_item(m, "playlist") for m in mc.get("Metadata", [])]
            return {"items": items, "total": len(items)}
        if tab == "radios":
            hub_mc = await self.get_json(f"/hubs/sections/{sec}", {"includeStations": 1, "count": 12})
            stations = [
                self.station_item(m)
                for h in hub_mc.get("Hub", [])
                if "station" in (h.get("hubIdentifier") or "").lower()
                for m in h.get("Metadata", [])
            ]
            gen_mc = await self.get_json(f"/library/sections/{sec}/genre")
            genres = [
                {"track_id": str(g.get("key", "")), "kind": "genre", "title": g.get("title", "Genre"), "subtitle": "Genre Radio", "thumb": ""}
                for g in gen_mc.get("Directory", [])
            ]
            return {"stations": stations, "genres": genres}
        raise HTTPException(status_code=400, detail="Unknown tab")

    async def expand_tracks(self, track_id: str, kind: str) -> list[dict[str, Any]]:
        http = self._require_http()
        sec, tok = self.cfg.plex_section, self.cfg.player_token
        if kind == "station":
            ident = await self.machine_id()
            path = track_id if track_id.startswith("/") else f"/library/sections/{sec}/stations/{track_id}"
            resp = await http.post(
                f"{self.cfg.plex_url}/playQueues",
                headers={**self.headers, "X-Plex-Client-Identifier": "plexcast"},
                params={
                    "type": "audio",
                    "uri": f"server://{ident}/com.plexapp.plugins.library{path}",
                    "continuous": "1",
                    "shuffle": "0",
                    "repeat": "0",
                },
            )
            resp.raise_for_status()
            metas = resp.json().get("MediaContainer", {}).get("Metadata", [])
            return [self.track_item(m, tok) for m in metas[:100]]

        if kind == "genre":
            # Plex lists artist/album genres under /genre, so query track-level first
            # then fall back/top up from album.genre and artist.genre to avoid empty radios.
            seen: dict[str, dict[str, Any]] = {}
            for param in ("genre", "album.genre", "artist.genre"):
                if len(seen) >= 40:
                    break
                mc = await self.get_json(
                    f"/library/sections/{sec}/all",
                    {"type": 10, param: track_id, "sort": "random", "X-Plex-Container-Start": 0, "X-Plex-Container-Size": 40},
                )
                for m in mc.get("Metadata", []):
                    item = self.track_item(m, tok)
                    if item["track_id"] and item["track_id"] not in seen:
                        seen[item["track_id"]] = item
                    if len(seen) >= 40:
                        break
            return list(seen.values())

        url_map = {
            "track": f"/library/metadata/{track_id}",
            "album": f"/library/metadata/{track_id}/children",
            "artist": f"/library/metadata/{track_id}/allLeaves",
            "playlist": f"/playlists/{track_id}/items",
        }
        mc = await self.get_json(url_map.get(kind, f"/library/metadata/{track_id}/children"))
        return [self.track_item(m, tok) for m in mc.get("Metadata", [])[:100]]

    async def search(self, query: str) -> dict[str, list[dict[str, Any]]]:
        sec = self.cfg.plex_section
        q_low = query.lower()

        async def search_kind(kind: str, ptype: int, limit: int) -> list[dict[str, Any]]:
            try:
                mc = await self.get_json(f"/library/sections/{sec}/search", {"type": ptype, "query": query})
                return [self.card_item(m, kind) for m in mc.get("Metadata", [])[:limit]]
            except Exception as exc:
                logger.warning("Plex search failed (%s, q=%r): %s", kind, query, exc)
                return []

        async def search_playlists() -> list[dict[str, Any]]:
            try:
                mc = await self.get_json("/playlists", {"playlistType": "audio"})
                return [
                    self.card_item(m, "playlist")
                    for m in mc.get("Metadata", [])
                    if q_low in str(m.get("title", "")).lower()
                ][:10]
            except Exception as exc:
                logger.warning("Plex playlist search failed (q=%r): %s", query, exc)
                return []

        artists, albums, playlists, tracks = await asyncio.gather(
            search_kind("artist", 8, 12),
            search_kind("album", 9, 12),
            search_playlists(),
            search_kind("track", 10, 16),
        )
        return {
            "artists": artists,
            "albums": albums,
            "playlists": playlists,
            "tracks": tracks,
            "items": artists + albums + playlists + tracks,
        }

    async def resolve_stream_source(self, trk: dict[str, Any]) -> tuple[str, dict[str, str]]:
        part_key = trk.get("part_key") or ""
        if not part_key:
            tid = trk.get("track_id") or ""
            metas = (await self.get_json(f"/library/metadata/{tid}")).get("Metadata", [])
            if metas:
                media = (metas[0].get("Media") or [{}])[0]
                part_key = ((media.get("Part") or [{}])[0]).get("key", "")
        url = f"{self.cfg.plex_url}{part_key}" if part_key else ""
        return url, {"X-Plex-Token": self.cfg.plex_token}

    @staticmethod
    def validate_art_path(path: str) -> str:
        if not path or any(c in path for c in ("?", "#", "\\", "\r", "\n", "\x00")):
            raise HTTPException(status_code=400, detail="Invalid artwork path")
        norm = posixpath.normpath(path)
        if not norm.startswith("/library/") or ".." in norm.split("/"):
            raise HTTPException(status_code=400, detail="Invalid artwork path")
        return norm

    async def fetch_art(self, path: str) -> tuple[bytes, str]:
        safe_path = self.validate_art_path(path)
        if self.http is None:
            raise HTTPException(status_code=503, detail="Provider not started")
        resp = await self.http.get(
            f"{self.cfg.plex_url}/photo/:/transcode",
            headers={"X-Plex-Token": self.cfg.plex_token},
            params={
                "url": safe_path,
                "width": ART_MAX_PX,
                "height": ART_MAX_PX,
                "minSize": 1,
                "upscale": 0,
            },
        )
        if resp.status_code != 200:
            raise HTTPException(status_code=resp.status_code, detail="Artwork fetch failed")
        return resp.content, resp.headers.get("content-type", "image/jpeg")

    async def open_direct_stream(
        self, track_id: str, range_header: str | None = None
    ) -> tuple[int, str, dict[str, str], AsyncIterator[bytes]]:
        if self.http is None:
            raise HTTPException(status_code=503, detail="Provider not started")
        if not track_id.isdigit():
            raise HTTPException(status_code=400, detail="Invalid track_id")
        metas = (await self.get_json(f"/library/metadata/{track_id}")).get("Metadata", [])
        if not metas:
            raise HTTPException(status_code=404, detail="Track not found")
        media = (metas[0].get("Media") or [{}])[0]
        part_key = ((media.get("Part") or [{}])[0]).get("key", "")
        container = str(media.get("container", "")).lower()

        if container in BROWSER_SAFE_CONTAINERS and part_key:
            url, params = f"{self.cfg.plex_url}{part_key}", None
        else:
            url = f"{self.cfg.plex_url}/music/:/transcode/universal/start.mp3"
            params = {
                "path": f"/library/metadata/{track_id}",
                "mediaIndex": "0",
                "partIndex": "0",
                "protocol": "http",
                "audioCodec": "mp3",
                "maxAudioBitrate": "320",
            }

        hdrs = {"X-Plex-Token": self.cfg.plex_token}
        if range_header:
            hdrs["Range"] = range_header
        up = await self.http.send(self.http.build_request("GET", url, headers=hdrs, params=params), stream=True)
        fwd = {h: up.headers[h] for h in ("content-length", "content-range", "accept-ranges") if h in up.headers}

        async def chunks() -> AsyncIterator[bytes]:
            try:
                async for chunk in up.aiter_bytes(chunk_size=65536):
                    yield chunk
            finally:
                await up.aclose()

        return up.status_code, up.headers.get("content-type", "audio/mpeg"), fwd, chunks()

    async def scrobble(self, track_id: str) -> None:
        """Record a completed/qualified play back to Plex (updates play count & Recently Played)."""
        if not self.http or not track_id or not str(track_id).isdigit():
            return
        try:
            resp = await self.http.get(
                f"{self.cfg.plex_url}/:/scrobble",
                headers={**self.headers, "X-Plex-Client-Identifier": "plexcast"},
                params={"key": str(track_id), "identifier": "com.plexapp.plugins.library"},
                timeout=8.0,
            )
            if resp.status_code == 200:
                logger.info("Scrobbled track %s to Plex", track_id)
            else:
                logger.warning("Plex scrobble failed for %s: HTTP %s", track_id, resp.status_code)
        except Exception as exc:
            logger.warning("Plex scrobble error for %s: %s", track_id, exc)

    async def track_insights(self, track_id: str) -> dict[str, Any]:
        """Gather Plex rich metadata, internet artwork fallback, and 3-9 VH1 trivia bubbles."""
        if track_id in self.insights_cache:
            self.insights_cache.move_to_end(track_id)
            return self.insights_cache[track_id]

        http = self._require_http()

        async def fetch_meta(rk: str) -> dict[str, Any]:
            if not rk:
                return {}
            try:
                ms = (await self.get_json(f"/library/metadata/{rk}")).get("Metadata", [])
                return ms[0] if ms else {}
            except Exception as exc:
                logger.debug("Plex metadata lookup failed for %s: %s", rk, exc)
                return {}

        tm = await fetch_meta(track_id)
        if not tm:
            raise HTTPException(status_code=404, detail="Track not found")

        am, arm = await asyncio.gather(
            fetch_meta(str(tm.get("parentRatingKey", ""))),
            fetch_meta(str(tm.get("grandparentRatingKey", ""))),
        )

        title = tm.get("title") or "Unknown Track"
        artist = tm.get("grandparentTitle") or arm.get("title") or ""
        album = tm.get("parentTitle") or am.get("title") or ""
        year = tm.get("year") or am.get("year") or None
        released = am.get("originallyAvailableAt") or ""
        studio = am.get("studio") or ""
        genres = [g.get("tag", "") for g in (am.get("Genre") or arm.get("Genre") or []) if g.get("tag")][:4]
        styles = [s.get("tag", "") for s in (am.get("Style") or arm.get("Style") or []) if s.get("tag")][:4]

        media = (tm.get("Media") or [{}])[0]
        stream = ((media.get("Part") or [{}])[0].get("Stream") or [{}])[0]
        codec = str(media.get("audioCodec") or media.get("container") or "").upper()
        bitrate = media.get("bitrate") or 0
        sample_rate = stream.get("samplingRate") or 0
        fmt_parts = [p for p in (codec, f"{bitrate} kbps" if bitrate else "", f"{sample_rate/1000:.1f} kHz" if sample_rate else "") if p]

        thumb_path = tm.get("thumb") or tm.get("parentThumb") or am.get("thumb") or arm.get("thumb") or ""
        art_url = f"/car/art?path={thumb_path}" if thumb_path else ""
        if not art_url and (artist or title):
            try:
                r = await http.get(
                    "https://itunes.apple.com/search",
                    params={"term": f"{artist} {title}".strip(), "entity": "song", "limit": 1},
                    timeout=5.0,
                )
                if r.status_code == 200:
                    res = r.json().get("results") or []
                    if res and res[0].get("artworkUrl100"):
                        art_url = res[0]["artworkUrl100"].replace("100x100bb", f"{ART_MAX_PX}x{ART_MAX_PX}bb")
            except Exception as exc:
                logger.debug("iTunes artwork fallback failed for %s - %s: %s", artist, title, exc)

        album_summary = (am.get("summary") or "").strip()
        artist_summary = (arm.get("summary") or "").strip()
        flavor = album_summary or artist_summary
        if len(flavor) > 900:
            cut = flavor[:900]
            end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
            if end > 200:
                flavor = cut[: end + 1].strip()

        wiki_extract = ""
        if len(album_summary) + len(artist_summary) < 160 and artist:
            try:
                slug = artist.replace(" ", "_")
                wr = await http.get(
                    f"https://en.wikipedia.org/api/rest_v1/page/summary/{slug}",
                    headers={"User-Agent": "PlexCast/1.0"},
                    timeout=4.0,
                )
                if wr.status_code == 200:
                    wiki_extract = (wr.json().get("extract") or "")[:900]
            except Exception as exc:
                logger.debug("Wikipedia summary lookup failed for %s: %s", artist, exc)

        bubbles = await generate_vh1_bubbles(
            self.http,
            self.cfg,
            title=title,
            artist=artist,
            album=album,
            year=year,
            studio=studio,
            genres=genres,
            styles=styles,
            fmt=" · ".join(fmt_parts),
            context="\n\n".join(x for x in (album_summary[:1000], artist_summary[:1000], wiki_extract) if x),
        )

        result = {
            "track_id": track_id,
            "title": title,
            "artist": artist,
            "album": album,
            "year": year,
            "released": released,
            "studio": studio,
            "track_num": tm.get("index"),
            "disc_num": tm.get("parentIndex"),
            "duration_ms": tm.get("duration") or 0,
            "genres": genres,
            "styles": styles,
            "audio_format": " · ".join(fmt_parts),
            "art_url": art_url,
            "flavor": flavor,
            "bubbles": bubbles,
        }
        self.insights_cache[track_id] = result
        while len(self.insights_cache) > 50:
            self.insights_cache.popitem(last=False)
        return result

    async def build_seed_radio(self, seed_ids: list[str], count: int = 25) -> list[dict[str, Any]]:
        sec, tok = self.cfg.plex_section, self.cfg.player_token
        clean = [str(k) for k in seed_ids if str(k).isdigit()][-10:]
        seed_set = set(clean)

        async def fetch_one(rk: str) -> dict[str, Any] | None:
            try:
                ms = (await self.get_json(f"/library/metadata/{rk}")).get("Metadata", [])
                return ms[0] if ms else None
            except Exception as exc:
                logger.debug("Seed radio metadata lookup failed for %s: %s", rk, exc)
                return None

        t_metas = [m for m in await asyncio.gather(*(fetch_one(k) for k in clean)) if m]
        artist_rks = list(dict.fromkeys(str(m.get("grandparentRatingKey", "")) for m in t_metas if m.get("grandparentRatingKey")))
        a_metas = [m for m in await asyncio.gather(*(fetch_one(a) for a in artist_rks[:6])) if m]

        genre_ids = list(dict.fromkeys(str(g.get("id", "")) for a in a_metas for g in a.get("Genre", []) if g.get("id")))
        sim_names = list(dict.fromkeys(str(s.get("tag", "")).strip() for a in a_metas for s in a.get("Similar", []) if s.get("tag")))
        random.shuffle(sim_names)

        candidates: dict[str, dict[str, Any]] = {}

        async def collect(path: str, params: dict[str, Any] | None = None, limit: int = 12) -> None:
            try:
                for m in (await self.get_json(path, params)).get("Metadata", [])[:limit]:
                    rk = str(m.get("ratingKey", ""))
                    if rk and rk not in seed_set and rk not in candidates:
                        candidates[rk] = self.track_item(m, tok)
            except Exception as exc:
                logger.debug("Seed radio collect failed (%s): %s", path, exc)

        async def collect_similar(name: str) -> None:
            try:
                ms = (await self.get_json(f"/library/sections/{sec}/search", {"type": 8, "query": name})).get("Metadata", [])
                if ms and ms[0].get("ratingKey"):
                    await collect(f"/library/metadata/{ms[0]['ratingKey']}/allLeaves", limit=6)
            except Exception as exc:
                logger.debug("Seed radio similar-artist lookup failed (%s): %s", name, exc)

        tasks = (
            [
                collect(
                    f"/library/sections/{sec}/all",
                    {"type": 10, "genre": gid, "sort": "random", "X-Plex-Container-Start": 0, "X-Plex-Container-Size": 20},
                    20,
                )
                for gid in genre_ids[:4]
            ]
            + [collect_similar(n) for n in sim_names[:6]]
            + [collect(f"/library/metadata/{ark}/allLeaves", limit=8) for ark in artist_rks[:4]]
        )
        if tasks:
            await asyncio.gather(*tasks)

        pool = list(candidates.values())
        if len(pool) < 5:
            try:
                for t in await self.expand_tracks(f"/library/sections/{sec}/stations/1", "station"):
                    if t["track_id"] not in seed_set and t["track_id"] not in candidates:
                        pool.append(t)
            except Exception as exc:
                logger.warning("Seed radio station fallback failed: %s", exc)

        random.shuffle(pool)
        ordered, deferred = [], []
        for trk in pool:
            (deferred if ordered and trk.get("artist") == ordered[-1].get("artist") else ordered).append(trk)
        return (ordered + deferred)[:count]

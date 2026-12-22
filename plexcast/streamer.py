"""Shared playback state, WebSocket room, and continuous fMP4/AAC audio belt.

Concepts:
  - ClientHub  : Connected WebSocket clients & players; fans out JSON/FFT frames and prunes dead sockets.
  - AudioBelt  : Persistent fMP4/AAC-LC ffmpeg encoder, ISO BMFF fragment ring/fanout, and monotonic belt clock.
  - HubState   : Coordinates the playback deck (queue, history, OCC queue_rev, auto-radio) with Room + Belt.
"""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
import json
from pathlib import Path
import struct
import time
from typing import Any

from fastapi import WebSocket

from plexcast.config import Settings, logger
from plexcast.dj import VoiceoverMixer
from plexcast.fft import FftAnalyzer
from plexcast.providers.base import MusicProvider

PCM_RATE_BPS = 192000                                 # 48kHz * 2ch * 2B (s16le)
PCM_CHUNK_BYTES = PCM_RATE_BPS // 10                  # 100ms decode slice
PCM_SILENCE_CHUNK = b"\x00" * (PCM_RATE_BPS // 5)     # 200ms silence while paused
FMP4_HEADER_MAX_BYTES = 262144                        # Guard against broken ffmpeg output
FMP4_BOX_MAX_BYTES = 2 * 1024 * 1024                  # Safety ceiling for a single ISO BMFF box
FMP4_INIT_BOXES = {b"ftyp", b"moov", b"free", b"skip", b"styp"}
BELT_RING_MAX_FRAGS = 40                              # ~20s of 500ms fragments for seamless ?since_ms= resume
INITIAL_RING_FRAGS = 4                                # ~2s initial burst window for fresh joins
TARGET_LEAD_MS = 2000                                 # Keep ~2.0s buffered ahead of real-time across tracks & cuts
HEARTBEAT_INTERVAL_S = 7.5
IDLE_GRACE_S = 5.0                                    # Keep encoder & decoder alive across brief reconnects
MAX_HISTORY = 100
MAX_QUEUE = 500
_HIST_KEYS = ("track_id", "kind", "title", "artist", "album", "subtitle", "duration_ms", "thumb", "stream_url", "part_key")


def _valid_tracks(items: Any, limit: int) -> list[dict[str, Any]]:
    return [x for x in items[:limit] if isinstance(x, dict) and x.get("track_id")] if isinstance(items, list) else []


def _write_json_atomic(path: Path, payload: Any, label: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        logger.debug("Could not persist %s to %s: %s", label, path, exc)


def _kill_nowait(proc: asyncio.subprocess.Process | None) -> None:
    if proc and proc.returncode is None:
        with suppress(ProcessLookupError):
            proc.kill()


async def _kill_proc(proc: asyncio.subprocess.Process | None) -> None:
    if proc and proc.returncode is None:
        _kill_nowait(proc)
        with suppress(Exception):
            await proc.wait()


def _extract_tfdt_ms(moof: bytes, timescale: int = 48000) -> int | None:
    """Read baseMediaDecodeTime from moof->traf->tfdt and convert to milliseconds."""
    def _scan(data: bytes) -> int | None:
        i = 0
        while i + 8 <= len(data):
            sz, typ = struct.unpack(">I4s", data[i : i + 8])
            if sz < 8 or i + sz > len(data):
                break
            if typ == b"traf":
                res = _scan(data[i + 8 : i + sz])
                if res is not None:
                    return res
            elif typ == b"tfdt" and sz >= 16:
                ver = data[i + 8]
                if ver == 1 and sz >= 20:
                    return int((struct.unpack(">Q", data[i + 12 : i + 20])[0] * 1000) / timescale)
                if ver == 0:
                    return int((struct.unpack(">I", data[i + 12 : i + 16])[0] * 1000) / timescale)
            i += sz
        return None

    return _scan(moof[8:]) if len(moof) > 8 else None


@dataclass
class ClientHub:
    """WebSocket room managing connected players, remotes, and opt-in FFT subscribers."""

    clients: set[WebSocket] = field(default_factory=set)
    players: set[WebSocket] = field(default_factory=set)
    fft_subs: set[WebSocket] = field(default_factory=set)

    @property
    def has_player(self) -> bool:
        return bool(self.players)

    @property
    def has_fft_subs(self) -> bool:
        return bool(self.fft_subs)

    def discard(self, ws: WebSocket) -> None:
        self.clients.discard(ws)
        self.players.discard(ws)
        self.fft_subs.discard(ws)

    async def send_all(self, msg: dict[str, Any]) -> None:
        if not self.clients:
            return
        payload = json.dumps(msg)
        dead: list[WebSocket] = []
        for ws in list(self.clients):
            try:
                await ws.send_text(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.discard(ws)

    async def send_fft(self, frames: list[bytes]) -> None:
        if not self.fft_subs or not frames:
            return
        dead: list[WebSocket] = []
        for ws in list(self.fft_subs):
            try:
                for frame in frames:
                    await ws.send_bytes(frame)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.discard(ws)


@dataclass
class AudioBelt:
    """Continuous fMP4/AAC-LC ffmpeg encoder, ISO BMFF fragment fanout, and monotonic belt clock."""

    bitrate: str
    subs: set[asyncio.Queue[tuple[int, bytes] | None]] = field(default_factory=set)
    ring: deque[tuple[int, bytes]] = field(default_factory=lambda: deque(maxlen=BELT_RING_MAX_FRAGS))
    header: bytes = b""
    enc: asyncio.subprocess.Process | None = None
    reader_task: asyncio.Task[Any] | None = None
    pace_t0: float | None = None
    pace_origin_ms: int = 0
    last_listener_at: float = 0.0
    pcm_bytes: int = 0

    @property
    def has_listeners(self) -> bool:
        return bool(self.subs)

    @property
    def belt_ms(self) -> int:
        return int((self.pcm_bytes * 1000) / float(PCM_RATE_BPS))

    def reset_pacing(self) -> None:
        self.pace_t0 = None
        self.pace_origin_ms = 0

    def _clear_state(self) -> None:
        self.pcm_bytes = 0
        self.ring.clear()
        self.header = b""
        self.reset_pacing()
        self.last_listener_at = 0.0

    def is_within_grace(self, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        if self.has_listeners:
            self.last_listener_at = t
            return True
        return self.enc is not None and self.last_listener_at > 0.0 and (t - self.last_listener_at) < IDLE_GRACE_S

    def grace_remaining_s(self, now: float | None = None) -> float:
        if self.has_listeners or self.enc is None:
            return 0.0
        if self.last_listener_at <= 0.0:
            return IDLE_GRACE_S
        return max(0.0, IDLE_GRACE_S - ((time.monotonic() if now is None else now) - self.last_listener_at))

    def current_lead_ms(self, now: float | None = None) -> int:
        if self.pace_t0 is None:
            return 0
        lead = (self.belt_ms - self.pace_origin_ms) - ((time.monotonic() if now is None else now) - self.pace_t0) * 1000.0
        return max(0, min(TARGET_LEAD_MS, int(lead)))

    def pace_sleep_s(self, now: float | None = None) -> float:
        t = time.monotonic() if now is None else now
        if self.pace_t0 is not None:
            lead_ms = (self.belt_ms - self.pace_origin_ms) - (t - self.pace_t0) * 1000.0
            if lead_ms >= 0.0:
                sleep_ms = lead_ms - TARGET_LEAD_MS
                return sleep_ms / 1000.0 if sleep_ms > 5.0 else 0.0
        # Initial anchor or safety clamp after a long stall / Plex outage (never burst >TARGET_LEAD_MS).
        self.pace_t0 = t
        self.pace_origin_ms = self.belt_ms
        return 0.0

    def push(self, item: tuple[int, bytes], cache: bool = True) -> None:
        if cache:
            self.ring.append(item)
        for q in list(self.subs):
            if q.full():
                with suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            with suppress(asyncio.QueueFull):
                q.put_nowait(item)

    def close_stale_subs(self) -> None:
        """Close current listeners with a None EOF sentinel so dying connections terminate cleanly."""
        stale = list(self.subs)
        self.subs.clear()
        for q in stale:
            while not q.empty():
                with suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            with suppress(asyncio.QueueFull):
                q.put_nowait(None)

    def reset_nowait(self) -> None:
        """Synchronously invalidate belt buffers, listeners, and encoder on stream generation bump."""
        self._clear_state()
        self.close_stale_subs()
        _kill_nowait(self.enc)

    async def stop(self) -> None:
        if self.reader_task and not self.reader_task.done():
            self.reader_task.cancel()
            with suppress(asyncio.CancelledError):
                await self.reader_task
        await _kill_proc(self.enc)
        self.enc = None
        self._clear_state()

    async def read_fragments(self, enc: asyncio.subprocess.Process) -> None:
        """Split persistent fMP4/AAC encoder stdout into init segment (ftyp+moov) + moof+mdat fragments."""
        if enc.stdout is None:
            return
        buf, init_parts, got_header, pending_moof = bytearray(), bytearray(), False, None
        while self.enc is enc:
            chunk = await enc.stdout.read(8192)
            if not chunk or self.enc is not enc:
                break
            buf += chunk
            while self.enc is enc and len(buf) >= 8:
                box_size, box_type = struct.unpack(">I4s", buf[:8])
                hdr_len = 8
                if box_size == 1:
                    if len(buf) < 16:
                        break
                    hdr_len, box_size = 16, struct.unpack(">Q", buf[8:16])[0]
                if box_size < hdr_len or box_size > FMP4_BOX_MAX_BYTES:
                    logger.warning("fMP4 encoder produced invalid box %r size=%s; aborting reader", box_type, box_size)
                    return
                if len(buf) < box_size:
                    break
                box = bytes(buf[:box_size])
                del buf[:box_size]
                if not got_header:
                    if box_type == b"moof":
                        logger.warning("fMP4 encoder emitted moof before moov; aborting reader")
                        return
                    if box_type in FMP4_INIT_BOXES:
                        init_parts += box
                        if len(init_parts) > FMP4_HEADER_MAX_BYTES:
                            logger.warning("fMP4 encoder produced >256KB init segment without moov; aborting reader")
                            return
                        if box_type == b"moov":
                            if self.enc is enc:
                                self.header = bytes(init_parts)
                            got_header = True
                elif box_type == b"moof":
                    pending_moof = box
                elif box_type == b"mdat" and pending_moof is not None:
                    tfdt_ms = _extract_tfdt_ms(pending_moof)
                    frag, pending_moof = pending_moof + box, None
                    if self.enc is enc:
                        self.push((self.belt_ms if tfdt_ms is None else tfdt_ms, frag), cache=True)
                else:
                    pending_moof = None

    async def ensure_encoder(self) -> asyncio.subprocess.Process:
        if self.enc and self.enc.returncode is None:
            return self.enc
        self.header, _ = b"", self.ring.clear()
        self.enc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-fflags", "+nobuffer", "-flags", "+low_delay",
            "-probesize", "32", "-analyzeduration", "0",
            "-f", "s16le", "-ar", "48000", "-ac", "2", "-i", "pipe:0",
            "-c:a", "aac", "-profile:a", "aac_low", "-b:a", self.bitrate,
            "-movflags", "frag_keyframe+empty_moov+default_base_moof+omit_tfhd_offset",
            "-frag_duration", "500000", "-flush_packets", "1", "-f", "mp4", "pipe:1",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        self.reader_task = asyncio.create_task(self.read_fragments(self.enc))
        return self.enc

    async def write_pcm(self, pcm: bytes) -> int:
        enc = await self.ensure_encoder()
        if enc.stdin is None:
            raise RuntimeError("fMP4 encoder stdin unavailable")
        enc.stdin.write(pcm)
        await enc.stdin.drain()
        self.pcm_bytes += len(pcm)
        return self.belt_ms


@dataclass
class HubState:
    """Backend-mastered playback deck coordinating ClientHub (WS room) and AudioBelt (fMP4/AAC)."""

    cfg: Settings
    provider: MusicProvider
    room: ClientHub = field(default_factory=ClientHub)
    belt: AudioBelt = field(init=False)
    active_decoder: asyncio.subprocess.Process | None = None
    producer_task: asyncio.Task[Any] | None = None
    _stream_event: asyncio.Event | None = None
    _state_lock: asyncio.Lock | None = None
    _scrobbled_token: str = ""
    data: dict[str, Any] = field(
        default_factory=lambda: {
            "carousel": [], "current_track": None, "queue": [], "history": [],
            "current_index": 0, "override_track": None, "playing": False,
            "player_connected": False, "stream_gen": 0, "track_gen": 0,
            "cut_stream_ms": None, "queue_rev": 0, "stream_audio_ms": 0,
            "track_start_stream_ms": 0, "track_offset_ms": 0, "track_started_at": 0.0,
            "status_text": "Ready", "updated_at": time.time(),
        }
    )

    def __post_init__(self) -> None:
        self.belt = AudioBelt(bitrate=self.cfg.stream_bitrate)
        self.fft = FftAnalyzer()
        self.voiceover = VoiceoverMixer()
        self.data["history"] = self._load_json_items(self.cfg.history_file, "history")
        cur, q = self._load_queue()
        self.data.update(current_track=cur, queue=q, carousel=([cur] if cur else []) + q[:17])
        if cur:
            self.data["status_text"] = f"Paused {cur.get('title', 'Track')}"

    def _load_json_items(self, path: Path, label: str) -> list[dict[str, Any]]:
        if not path.exists():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                return _valid_tracks(raw[-MAX_HISTORY:], MAX_HISTORY)
        except Exception as exc:
            logger.warning("Failed to load %s from %s: %s", label, path, exc)
        return []

    def _load_queue(self) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        path = self.cfg.queue_file
        if not path.exists():
            return None, []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                return None, _valid_tracks(raw, MAX_QUEUE)
            if isinstance(raw, dict):
                cur_raw = raw.get("current_track")
                cur = cur_raw if isinstance(cur_raw, dict) and cur_raw.get("track_id") else None
                return cur, _valid_tracks(raw.get("queue"), MAX_QUEUE)
        except Exception as exc:
            logger.warning("Failed to load queue from %s: %s", path, exc)
        return None, []

    def _save_history(self) -> None:
        _write_json_atomic(self.cfg.history_file, self.data["history"][-MAX_HISTORY:], "history")

    def _save_queue(self) -> None:
        _write_json_atomic(
            self.cfg.queue_file,
            {"current_track": self.data.get("current_track"), "queue": self.data["queue"][:MAX_QUEUE]},
            "queue",
        )

    def lock(self) -> asyncio.Lock:
        if self._state_lock is None:
            self._state_lock = asyncio.Lock()
        return self._state_lock

    def event(self) -> asyncio.Event:
        if self._stream_event is None:
            self._stream_event = asyncio.Event()
        return self._stream_event

    def _signal(self) -> None:
        ev = self.event()
        ev.set()
        ev.clear()

    async def _wait_event(self, timeout: float) -> None:
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self.event().wait(), timeout=timeout)

    def start(self) -> None:
        self.producer_task = asyncio.create_task(self._run_belt_producer())

    async def stop(self) -> None:
        if self.producer_task and not self.producer_task.done():
            self.producer_task.cancel()
            with suppress(asyncio.CancelledError):
                await self.producer_task
        await _kill_proc(self.active_decoder)
        self.active_decoder = None
        await self.belt.stop()

    def bump_stream(self) -> None:
        self.data.update(
            stream_gen=int(self.data.get("stream_gen", 0)) + 1,
            track_gen=int(self.data.get("track_gen", 0)) + 1,
            cut_stream_ms=None,
            stream_audio_ms=0,
            track_start_stream_ms=-int(self.data.get("track_offset_ms", 0) or 0),
        )
        self.fft.reset()
        self.belt.reset_nowait()
        _kill_nowait(self.active_decoder)
        self._signal()

    def switch_track(self) -> None:
        """Restart only the PCM decoder when the belt is live so minimized browsers never pause or drop <audio>."""
        enc = self.belt.enc
        if enc is not None and enc.returncode is None and self.belt.has_listeners and self.data.get("playing"):
            belt_ms = self.belt.belt_ms
            self.data.update(
                track_gen=int(self.data.get("track_gen", 0)) + 1,
                cut_stream_ms=belt_ms,
                track_start_stream_ms=belt_ms - int(self.data.get("track_offset_ms", 0) or 0),
                updated_at=time.time(),
            )
            self.belt.reset_pacing()
            _kill_nowait(self.active_decoder)
            self._signal()
            return
        self.bump_stream()

    def record_history(self, trk: dict[str, Any] | None) -> None:
        if not trk or not trk.get("track_id"):
            return
        hist = self.data["history"]
        if hist and hist[-1].get("track_id") == trk["track_id"]:
            return
        hist.append({k: trk.get(k, "") for k in _HIST_KEYS})
        if len(hist) > MAX_HISTORY:
            self.data["history"] = hist[-MAX_HISTORY:]
        self._save_history()

    def _maybe_scrobble(self, trk: dict[str, Any] | None, token: str) -> None:
        if trk and trk.get("track_id") and token and self._scrobbled_token != token:
            self._scrobbled_token = token
            asyncio.create_task(self.provider.scrobble(str(trk["track_id"])))

    def current_track(self) -> dict[str, Any] | None:
        return self.data.get("override_track") or self.data.get("current_track")

    def current_position_ms(self) -> int:
        off = int(self.data.get("track_offset_ms", 0) or 0)
        if self.data.get("playing") and self.data.get("track_started_at"):
            off += int((time.time() - float(self.data["track_started_at"])) * 1000)
        dur = int((self.current_track() or {}).get("duration_ms", 0) or 0)
        return max(0, min(off, dur)) if dur > 0 else max(0, off)

    def _reset_clock(self, offset_ms: int = 0, playing: bool = True) -> None:
        self.data["track_offset_ms"] = max(0, int(offset_ms))
        self.data["track_started_at"] = time.time() if playing else 0.0

    def _bump_queue_rev(self) -> int:
        self.data["queue_rev"] = int(self.data.get("queue_rev", 0)) + 1
        self._save_queue()
        return self.data["queue_rev"]

    async def broadcast_heartbeat(self, position_ms: int) -> None:
        cur = self.current_track()
        dur = int((cur or {}).get("duration_ms", 0) or 0)
        pos = max(0, min(position_ms, dur)) if dur > 0 else max(0, position_ms)
        await self.room.send_all({
            "type": "heartbeat",
            "track_id": (cur or {}).get("track_id", ""),
            "position_ms": pos,
            "duration_ms": dur,
            "stream_gen": int(self.data.get("stream_gen", 0)),
            "stream_audio_ms": int(self.data.get("stream_audio_ms", 0)),
            "track_start_stream_ms": int(self.data.get("track_start_stream_ms", 0)),
            "playing": bool(self.data.get("playing")),
            "server_now": time.time(),
        })

    async def broadcast(self) -> None:
        now = time.time()
        self.data.update(player_connected=self.room.has_player, server_now=now, updated_at=now)
        await self.room.send_all({"type": "state", "state": self.data})

    async def broadcast_shoutout(self, text: str, sender: str = "Remote") -> None:
        await self.room.send_all({"type": "shoutout", "text": text, "sender": sender, "ts": time.time()})

    # --- Deck Mutations (OCC Proposals & Queue Controls) ---

    async def propose_remove_queue_item(self, expected_rev: int, index: int, track_id: str = "") -> tuple[bool, str]:
        async with self.lock():
            if expected_rev != int(self.data.get("queue_rev", 0)):
                return (False, "Queue changed — refreshed")
            q = self.data["queue"]
            if index < 0 or index >= len(q):
                return (False, "Track no longer in queue")
            if track_id and str(q[index].get("track_id", "")) != str(track_id):
                return (False, "Queue order changed — refreshed")
            q.pop(index)
            self._bump_queue_rev()
            await self.broadcast()
            return (True, "")

    async def propose_clear_queue(self, expected_rev: int) -> tuple[bool, str]:
        async with self.lock():
            if expected_rev != int(self.data.get("queue_rev", 0)):
                return (False, "Queue changed — refreshed")
            if self.data["queue"]:
                self.data["queue"] = []
                self._bump_queue_rev()
                await self.broadcast()
            return (True, "")

    async def enqueue_tracks(self, tracks: list[dict[str, Any]], status: str = "") -> None:
        if not tracks:
            return
        async with self.lock():
            if not self.current_track():
                await self._set_queue_locked(tracks, start_index=0, status=status, bump=True)
                return
            self.data["queue"].extend(tracks)
            self._bump_queue_rev()
            self.data["status_text"] = status or f"Queued {tracks[0].get('title', 'tracks')}"
            await self.broadcast()

    async def play_now_tracks(self, tracks: list[dict[str, Any]], status: str = "") -> None:
        if not tracks:
            return
        async with self.lock():
            prev = self.current_track()
            if prev and not self.data.get("override_track"):
                self.record_history(prev)
            self.data.update(override_track=None, current_track=tracks[0], playing=True)
            if len(tracks) > 1:
                self.data["queue"] = list(tracks[1:]) + self.data["queue"]
                self._bump_queue_rev()
            else:
                self._save_queue()
            self.data["status_text"] = status or f"Playing {tracks[0].get('title', 'Track')}"
            self._reset_clock(0, playing=True)
            self.switch_track()
            await self.broadcast()

    async def set_queue(self, tracks: list[dict[str, Any]], start_index: int = 0, status: str = "", bump: bool = True) -> None:
        async with self.lock():
            await self._set_queue_locked(tracks, start_index=start_index, status=status, bump=bump)

    async def _set_queue_locked(self, tracks: list[dict[str, Any]], start_index: int = 0, status: str = "", bump: bool = True) -> None:
        prev = self.current_track()
        if prev and not self.data.get("override_track"):
            self.record_history(prev)
        idx = max(0, min(start_index, len(tracks) - 1))
        active = tracks[idx]
        self.data.update(
            current_track=active, queue=tracks[idx + 1 :], carousel=tracks[:18],
            current_index=0, override_track=None, playing=True,
            status_text=status or f"Playing {active['title']}",
        )
        self._bump_queue_rev()
        self._reset_clock(0, playing=True)
        if bump:
            self.switch_track()
        else:
            self.data.update(
                cut_stream_ms=None,
                track_gen=int(self.data.get("track_gen", 0)) + 1,
                track_start_stream_ms=int(self.data.get("stream_audio_ms", 0)),
            )
        await self.broadcast()

    async def set_override_track(self, trk: dict[str, Any], playing: bool = True) -> None:
        async with self.lock():
            self.data.update(
                override_track=trk, playing=playing,
                status_text=("Playing " if playing else "Paused ") + str(trk.get("title", "Track")),
            )
            self._reset_clock(0, playing=playing)
            self.switch_track() if playing else self.bump_stream()
            await self.broadcast()

    async def _start_auto_radio_locked(self, bump: bool) -> bool:
        seeds = [t["track_id"] for t in self.data["history"][-10:] if t.get("track_id")]
        cur = self.current_track()
        if cur and cur.get("track_id") and (not seeds or seeds[-1] != cur["track_id"]):
            seeds = (seeds + [cur["track_id"]])[-10:]
        tracks = await self.provider.build_seed_radio(seeds, count=25)
        if tracks:
            await self._set_queue_locked(tracks, 0, "Auto Radio · Based on recent tracks", bump=bump)
            return True
        return False

    async def _advance_locked(self, *, bump: bool) -> bool:
        """Advance past override/current track to next queued item or auto-radio. Returns True if already broadcast."""
        need_next = True
        if self.data.get("override_track"):
            self.data["override_track"] = None
            need_next = not self.data.get("current_track")
        else:
            self.record_history(self.data.get("current_track"))
        if need_next:
            q = self.data["queue"]
            if q:
                self.data["current_track"] = q.pop(0)
                self._bump_queue_rev()
            elif await self._start_auto_radio_locked(bump=bump):
                return True
            else:
                self.data["playing"] = False
                self._reset_clock(0, playing=False)
                return False
        self.data["playing"] = True
        self._reset_clock(0, playing=True)
        return False

    async def apply_control(self, action: str, index: int = 0, position_ms: int = 0) -> None:
        async with self.lock():
            q = self.data["queue"]
            if action == "play":
                if not self.data["playing"]:
                    self._reset_clock(self.data.get("track_offset_ms", 0), playing=True)
                self.data["playing"] = True
            elif action == "pause":
                if self.data["playing"]:
                    self._reset_clock(self.current_position_ms(), playing=False)
                self.data["playing"] = False
            elif action == "seek":
                dur = int((self.current_track() or {}).get("duration_ms", 0) or 0)
                pos = max(0, min(int(position_ms), dur)) if dur > 0 else max(0, int(position_ms))
                self._reset_clock(pos, playing=bool(self.data["playing"]))
            elif action == "next":
                if await self._advance_locked(bump=True):
                    return
            elif action == "prev":
                self.data["override_track"] = None
                hist = self.data["history"]
                if hist:
                    if self.data.get("current_track"):
                        q.insert(0, self.data["current_track"])
                        self._bump_queue_rev()
                    self.data["current_track"] = hist.pop()
                    self._save_history()
                    self._save_queue()
                    self.data["playing"] = True
                    self._reset_clock(0, playing=True)
            elif action == "clear_history":
                self.data["history"] = []
                self._save_history()
                await self.broadcast()
                return
            elif action in ("queue_pick", "track_index") and 0 <= index < len(q):
                if not self.data.get("override_track"):
                    self.record_history(self.data.get("current_track"))
                self.data.update(override_track=None, current_track=q[index], queue=q[index + 1 :], playing=True)
                self._bump_queue_rev()
                self._reset_clock(0, playing=True)
            if action in ("next", "prev", "seek", "queue_pick", "track_index") and self.data["playing"]:
                self.switch_track()
            else:
                self.bump_stream()
            cur = self.current_track()
            if cur:
                self.data["status_text"] = ("Playing " if self.data["playing"] else "Paused ") + cur["title"]
            await self.broadcast()

    async def advance_after_track_end(self) -> None:
        async with self.lock():
            if await self._advance_locked(bump=False):
                return
            self.data.update(
                cut_stream_ms=None,
                track_gen=int(self.data.get("track_gen", 0)) + 1,
                track_start_stream_ms=int(self.data.get("stream_audio_ms", 0)),
            )
            cur = self.current_track()
            if cur and self.data["playing"]:
                self.data["status_text"] = f"Playing {cur['title']}"
            await self.broadcast()

    # --- Background Belt Producer ---

    async def _run_belt_producer(self) -> None:
        """Single background PCM decoder -> persistent fMP4/AAC belt shared by all listeners."""
        while True:
            try:
                if not self.belt.is_within_grace():
                    if self.belt.enc is not None:
                        rem = self.belt.grace_remaining_s()
                        if rem > 0.0:
                            await self._wait_event(rem)
                        if self.belt.has_listeners:
                            continue
                        await self.belt.stop()
                        self.data.update(stream_audio_ms=0, stream_gen=int(self.data.get("stream_gen", 0)) + 1)
                        await self.broadcast()
                        continue
                    await self._wait_event(1.0)
                    continue

                trk = self.current_track()
                if not self.data["playing"] or not trk:
                    self.belt.reset_pacing()
                    mixed = self.voiceover.mix(PCM_SILENCE_CHUNK)
                    self.data["stream_audio_ms"] = await self.belt.write_pcm(mixed)
                    if self.room.has_fft_subs:
                        await self.room.send_fft(self.fft.analyze_pcm(mixed, self.data["stream_audio_ms"]))
                    await self._wait_event(0.2)
                    continue

                gen, tgen = self.data["stream_gen"], self.data["track_gen"]
                src_url, src_headers = await self.provider.resolve_stream_source(trk)
                if not src_url:
                    await self.advance_after_track_end()
                    continue

                start_ms = int(self.data.get("track_offset_ms", 0) or 0)
                hdr_str = "".join(f"{k}: {v}\r\n" for k, v in src_headers.items())
                ff_args = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
                if hdr_str:
                    ff_args += ["-headers", hdr_str]
                ff_args += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "2"]
                if start_ms > 500:
                    ff_args += ["-ss", f"{start_ms / 1000.0:.2f}"]
                ff_args += ["-i", src_url, "-vn", "-f", "s16le", "-ar", "48000", "-ac", "2", "pipe:1"]

                dec = await asyncio.create_subprocess_exec(
                    *ff_args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
                )
                self.active_decoder = dec
                interrupted, pcm_bytes, last_hb = False, 0, 0.0
                play_token = f"{gen}:{tgen}:{trk.get('track_id', '')}"
                dur_ms = int(trk.get("duration_ms", 0) or 0)
                scrobble_at_ms = min(90000, dur_ms // 2) if dur_ms > 0 else 60000
                still_current = lambda: (
                    self.data["stream_gen"] == gen and self.data["track_gen"] == tgen and bool(self.data["playing"])
                )

                try:
                    if dec.stdout is None:
                        raise RuntimeError("Audio decoder stdout unavailable")
                    while self.belt.is_within_grace() and still_current():
                        pcm = await dec.stdout.read(PCM_CHUNK_BYTES)
                        if not pcm or not still_current():
                            break
                        if pcm_bytes == 0:
                            last_hb = time.monotonic()
                            if self.belt.pace_t0 is None:
                                self.belt.pace_t0, self.belt.pace_origin_ms = last_hb, self.belt.belt_ms
                            self.data["track_start_stream_ms"] = self.belt.belt_ms - start_ms
                            self._reset_clock(start_ms, playing=True)
                            await self.broadcast_heartbeat(start_ms)
                        mixed = self.voiceover.mix(pcm)
                        self.data["stream_audio_ms"] = await self.belt.write_pcm(mixed)
                        pcm_bytes += len(pcm)
                        if self.room.has_fft_subs:
                            await self.room.send_fft(self.fft.analyze_pcm(mixed, self.data["stream_audio_ms"]))
                        sleep_s = self.belt.pace_sleep_s()
                        if sleep_s > 0.0:
                            await asyncio.sleep(sleep_s)
                        if not still_current():
                            break
                        now = time.monotonic()
                        if now - last_hb >= HEARTBEAT_INTERVAL_S:
                            last_hb = now
                            audio_ms = (pcm_bytes * 1000) / float(PCM_RATE_BPS)
                            lead_ms = self.belt.current_lead_ms(now)
                            heard_ms = start_ms + max(0, int(audio_ms - lead_ms))
                            self._reset_clock(heard_ms, playing=True)
                            await self.broadcast_heartbeat(heard_ms)
                            if (audio_ms - lead_ms) >= scrobble_at_ms:
                                self._maybe_scrobble(trk, play_token)
                    if not still_current():
                        interrupted = True
                    elif not self.belt.is_within_grace():
                        interrupted = True
                        if pcm_bytes > 0:
                            heard_ms = start_ms + max(0, int((pcm_bytes * 1000) / float(PCM_RATE_BPS) - self.belt.current_lead_ms()))
                            self._reset_clock(heard_ms, playing=True)
                finally:
                    await _kill_proc(dec)
                    if self.active_decoder is dec:
                        self.active_decoder = None

                if not interrupted and still_current() and self.belt.is_within_grace():
                    self._maybe_scrobble(trk, play_token)
                    await self.advance_after_track_end()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("fMP4 belt producer error: %s", exc)
                await asyncio.sleep(0.5)

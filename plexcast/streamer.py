"""Shared playback state, WebSocket room, and continuous WebM/Opus audio belt.

Concepts:
  - ClientHub  : Connected WebSocket clients & players; fans out JSON events and prunes dead sockets.
  - AudioBelt  : Persistent WebM/Opus ffmpeg encoder, EBML Cluster ring/fanout, and monotonic belt clock.
  - HubState   : Coordinates the playback deck (queue, history, OCC queue_rev, auto-radio) with Room + Belt.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import json
from pathlib import Path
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
WEBM_CLUSTER_ID = b"\x1f\x43\xb6\x75"                 # EBML Cluster element ID
WEBM_HEADER_MAX_BYTES = 262144                        # Guard against broken ffmpeg output
PREROLL_BURST_MS = 1800                               # Initial burst so MSE fills buffer in ~100ms
HEARTBEAT_INTERVAL_S = 7.5
IDLE_GRACE_S = 5.0                                    # Keep encoder alive across brief reconnects
MAX_HISTORY = 100
MAX_QUEUE = 500


def _write_json_atomic(path: Path, payload: Any, label: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        logger.debug("Could not persist %s to %s: %s", label, path, exc)


async def _kill_proc(proc: asyncio.subprocess.Process | None) -> None:
    if proc and proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.wait()
        except Exception as exc:
            logger.debug("Subprocess wait error: %s", exc)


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
            except Exception as exc:
                logger.debug("Dropping dead WebSocket client: %s", exc)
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
            except Exception as exc:
                logger.debug("Dropping dead FFT WebSocket client: %s", exc)
                dead.append(ws)
        for ws in dead:
            self.discard(ws)


@dataclass
class AudioBelt:
    """Continuous WebM/Opus ffmpeg encoder, EBML Cluster fanout, and monotonic belt clock."""

    bitrate: str
    subs: set[asyncio.Queue[bytes]] = field(default_factory=set)
    ring: deque[bytes] = field(default_factory=lambda: deque(maxlen=4))
    header: bytes = b""
    enc: asyncio.subprocess.Process | None = None
    reader_task: asyncio.Task[Any] | None = None
    primed: bool = False
    pcm_bytes: int = 0

    @property
    def has_listeners(self) -> bool:
        return bool(self.subs)

    @property
    def belt_ms(self) -> int:
        return int((self.pcm_bytes * 1000) / float(PCM_RATE_BPS))

    def push(self, chunk: bytes, cache: bool = True) -> None:
        if cache:
            self.ring.append(chunk)
        for q in list(self.subs):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(chunk)
            except asyncio.QueueFull:
                pass

    def close_stale_subs(self) -> None:
        """Close current listeners with an EOF sentinel so new tracks never bleed into dying connections."""
        stale = list(self.subs)
        self.subs.clear()
        for q in stale:
            while not q.empty():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    break
            try:
                q.put_nowait(b"")
            except asyncio.QueueFull:
                pass

    def reset_nowait(self) -> None:
        """Synchronously invalidate belt buffers, listeners, and encoder on stream generation bump."""
        self.pcm_bytes = 0
        self.ring.clear()
        self.header = b""
        self.close_stale_subs()
        if self.enc and self.enc.returncode is None:
            try:
                self.enc.kill()
            except ProcessLookupError:
                pass

    async def stop(self) -> None:
        if self.reader_task and not self.reader_task.done():
            self.reader_task.cancel()
            try:
                await self.reader_task
            except asyncio.CancelledError:
                pass
        await _kill_proc(self.enc)
        self.enc = None
        self.primed = False
        self.pcm_bytes = 0

    async def read_clusters(self, enc: asyncio.subprocess.Process) -> None:
        """Split persistent WebM/Opus encoder stdout into Init Segment + EBML Clusters."""
        if enc.stdout is None:
            return
        buf = b""
        got_header = False
        while self.enc is enc:
            chunk = await enc.stdout.read(8192)
            if not chunk or self.enc is not enc:
                break
            buf += chunk
            while self.enc is enc:
                if not got_header:
                    idx = buf.find(WEBM_CLUSTER_ID)
                    if idx < 0:
                        if len(buf) > WEBM_HEADER_MAX_BYTES:
                            logger.warning("WebM encoder produced >256KB without Cluster ID; aborting reader")
                            return
                        break
                    if idx > 0 and self.enc is enc:
                        self.header = buf[:idx]
                        got_header = True
                    buf = buf[idx:]
                nxt = buf.find(WEBM_CLUSTER_ID, 4)
                if nxt < 0:
                    break
                cluster = buf[:nxt]
                buf = buf[nxt:]
                if self.enc is enc:
                    self.push(cluster, cache=True)

    async def ensure_encoder(self) -> asyncio.subprocess.Process:
        if self.enc and self.enc.returncode is None:
            return self.enc
        self.header = b""
        self.ring.clear()
        enc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-fflags", "+nobuffer", "-flags", "+low_delay",
            "-probesize", "32", "-analyzeduration", "0",
            "-f", "s16le", "-ar", "48000", "-ac", "2", "-i", "pipe:0",
            "-c:a", "libopus", "-b:a", self.bitrate, "-vbr", "on", "-application", "audio",
            "-cluster_time_limit", "500", "-cluster_size_limit", "65536", "-live", "1",
            "-flush_packets", "1", "-f", "webm", "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self.enc = enc
        self.reader_task = asyncio.create_task(self.read_clusters(enc))
        return enc

    async def write_pcm(self, pcm: bytes) -> int:
        enc = await self.ensure_encoder()
        if enc.stdin is None:
            raise RuntimeError("WebM encoder stdin unavailable")
        enc.stdin.write(pcm)
        await enc.stdin.drain()
        self.pcm_bytes += len(pcm)
        return self.belt_ms


@dataclass
class HubState:
    """Backend-mastered playback deck coordinating ClientHub (WS room) and AudioBelt (WebM/Opus)."""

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
            "carousel": [],
            "current_track": None,
            "queue": [],
            "history": [],
            "current_index": 0,
            "override_track": None,
            "playing": False,
            "player_connected": False,
            "stream_gen": 0,
            "queue_rev": 0,
            "stream_audio_ms": 0,
            "track_start_stream_ms": 0,
            "track_offset_ms": 0,
            "track_started_at": 0.0,
            "status_text": "Ready",
            "updated_at": time.time(),
        }
    )

    def __post_init__(self) -> None:
        self.belt = AudioBelt(bitrate=self.cfg.stream_bitrate)
        self.fft = FftAnalyzer()
        self.voiceover = VoiceoverMixer()
        self.data["history"] = self._load_history()
        cur, q = self._load_queue()
        self.data["current_track"] = cur
        self.data["queue"] = q
        self.data["carousel"] = ([cur] if cur else []) + q[:17]
        if cur:
            self.data["status_text"] = f"Paused {cur.get('title', 'Track')}"

    def _load_history(self) -> list[dict[str, Any]]:
        path = self.cfg.history_file
        if not path.exists():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                return [x for x in raw[-MAX_HISTORY:] if isinstance(x, dict) and x.get("track_id")]
        except Exception as exc:
            logger.warning("Failed to load history from %s: %s", path, exc)
        return []

    def _save_history(self) -> None:
        _write_json_atomic(self.cfg.history_file, self.data["history"][-MAX_HISTORY:], "history")

    def _load_queue(self) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        path = self.cfg.queue_file
        if not path.exists():
            return None, []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                items = [x for x in raw[:MAX_QUEUE] if isinstance(x, dict) and x.get("track_id")]
                return None, items
            if isinstance(raw, dict):
                cur_raw = raw.get("current_track")
                cur = cur_raw if isinstance(cur_raw, dict) and cur_raw.get("track_id") else None
                q_raw = raw.get("queue")
                q = [x for x in q_raw[:MAX_QUEUE] if isinstance(x, dict) and x.get("track_id")] if isinstance(q_raw, list) else []
                return cur, q
        except Exception as exc:
            logger.warning("Failed to load queue from %s: %s", path, exc)
        return None, []

    def _save_queue(self) -> None:
        _write_json_atomic(
            self.cfg.queue_file,
            {"current_track": self.data.get("current_track"), "queue": self.data["queue"][:MAX_QUEUE]},
            "queue",
        )

    # Convenience aliases for routes & tests
    @property
    def ws_clients(self) -> set[WebSocket]:
        return self.room.clients

    @property
    def ws_players(self) -> set[WebSocket]:
        return self.room.players

    @property
    def stream_subs(self) -> set[asyncio.Queue[bytes]]:
        return self.belt.subs

    @property
    def stream_ring(self) -> deque[bytes]:
        return self.belt.ring

    @property
    def webm_header(self) -> bytes:
        return self.belt.header

    @webm_header.setter
    def webm_header(self, val: bytes) -> None:
        self.belt.header = val

    @property
    def encoder_proc(self) -> asyncio.subprocess.Process | None:
        return self.belt.enc

    @encoder_proc.setter
    def encoder_proc(self, val: asyncio.subprocess.Process | None) -> None:
        self.belt.enc = val

    async def _read_webm_clusters(self, enc: asyncio.subprocess.Process) -> None:
        await self.belt.read_clusters(enc)

    def has_listeners(self) -> bool:
        return self.belt.has_listeners

    def lock(self) -> asyncio.Lock:
        if self._state_lock is None:
            self._state_lock = asyncio.Lock()
        return self._state_lock

    def event(self) -> asyncio.Event:
        if self._stream_event is None:
            self._stream_event = asyncio.Event()
        return self._stream_event

    def start(self) -> None:
        self.producer_task = asyncio.create_task(self._run_belt_producer())

    async def stop(self) -> None:
        if self.producer_task and not self.producer_task.done():
            self.producer_task.cancel()
            try:
                await self.producer_task
            except asyncio.CancelledError:
                pass
        await _kill_proc(self.active_decoder)
        self.active_decoder = None
        await self.belt.stop()

    def bump_stream(self) -> None:
        self.data["stream_gen"] = int(self.data.get("stream_gen", 0)) + 1
        self.data["stream_audio_ms"] = 0
        self.data["track_start_stream_ms"] = -int(self.data.get("track_offset_ms", 0) or 0)
        self.fft.reset()
        self.belt.reset_nowait()
        if self.active_decoder and self.active_decoder.returncode is None:
            try:
                self.active_decoder.kill()
            except ProcessLookupError:
                pass
        ev = self.event()
        ev.set()
        ev.clear()

    def record_history(self, trk: dict[str, Any] | None) -> None:
        if not trk or not trk.get("track_id"):
            return
        hist = self.data["history"]
        if hist and hist[-1].get("track_id") == trk["track_id"]:
            return
        keys = ("track_id", "kind", "title", "artist", "album", "subtitle", "duration_ms", "thumb", "stream_url", "part_key")
        hist.append({k: trk.get(k, "") for k in keys})
        if len(hist) > MAX_HISTORY:
            self.data["history"] = hist[-MAX_HISTORY:]
        self._save_history()

    def _maybe_scrobble(self, trk: dict[str, Any] | None, token: str) -> None:
        if not trk or not trk.get("track_id") or not token or self._scrobbled_token == token:
            return
        self._scrobbled_token = token
        asyncio.create_task(self.provider.scrobble(str(trk["track_id"])))

    def current_track(self) -> dict[str, Any] | None:
        return self.data.get("override_track") or self.data.get("current_track")

    def current_position_ms(self) -> int:
        off = int(self.data.get("track_offset_ms", 0) or 0)
        if self.data.get("playing") and self.data.get("track_started_at"):
            off += int((time.time() - float(self.data["track_started_at"])) * 1000)
        cur = self.current_track()
        dur = int((cur or {}).get("duration_ms", 0) or 0)
        return max(0, min(off, dur)) if dur > 0 else max(0, off)

    def _reset_clock(self, offset_ms: int = 0, playing: bool = True) -> None:
        self.data["track_offset_ms"] = max(0, int(offset_ms))
        self.data["track_started_at"] = time.time() if playing else 0.0

    def _bump_queue_rev(self) -> int:
        self.data["queue_rev"] = int(self.data.get("queue_rev", 0)) + 1
        self._save_queue()
        return self.data["queue_rev"]

    async def broadcast_heartbeat(self, position_ms: int) -> None:
        """Emit a lightweight belt-clock heartbeat so player & remote timelines stay sample-accurate."""
        cur = self.current_track()
        dur = int((cur or {}).get("duration_ms", 0) or 0)
        pos = max(0, min(position_ms, dur)) if dur > 0 else max(0, position_ms)
        await self.room.send_all(
            {
                "type": "heartbeat",
                "track_id": (cur or {}).get("track_id", ""),
                "position_ms": pos,
                "duration_ms": dur,
                "stream_gen": int(self.data.get("stream_gen", 0)),
                "stream_audio_ms": int(self.data.get("stream_audio_ms", 0)),
                "track_start_stream_ms": int(self.data.get("track_start_stream_ms", 0)),
                "playing": bool(self.data.get("playing")),
                "server_now": time.time(),
            }
        )

    async def broadcast(self) -> None:
        now = time.time()
        self.data["player_connected"] = self.room.has_player
        self.data["server_now"] = now
        self.data["updated_at"] = now
        await self.room.send_all({"type": "state", "state": self.data})

    async def broadcast_shoutout(self, text: str, sender: str = "Remote") -> None:
        await self.room.send_all({"type": "shoutout", "text": text, "sender": sender, "ts": time.time()})

    # --- Deck Mutations (OCC Proposals & Queue Controls) ---

    async def propose_remove_queue_item(self, expected_rev: int, index: int, track_id: str = "") -> tuple[bool, str]:
        """Optimistic concurrency proposal: delete a single queued item only if rev and identity match."""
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
        """Optimistic concurrency proposal: clear upcoming queue only if caller observed latest rev."""
        async with self.lock():
            if expected_rev != int(self.data.get("queue_rev", 0)):
                return (False, "Queue changed — refreshed")
            if self.data["queue"]:
                self.data["queue"] = []
                self._bump_queue_rev()
                await self.broadcast()
            return (True, "")

    async def enqueue_tracks(self, tracks: list[dict[str, Any]], status: str = "") -> None:
        """Append tracks to the backend-mastered queue; auto-start if nothing is currently playing."""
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
        """Force an immediate 'next'-style transition to play tracks now while preserving the existing queue."""
        if not tracks:
            return
        async with self.lock():
            prev = self.current_track()
            if prev and not self.data.get("override_track"):
                self.record_history(prev)
            self.data["override_track"] = None
            self.data["current_track"] = tracks[0]
            if len(tracks) > 1:
                self.data["queue"] = list(tracks[1:]) + self.data["queue"]
                self._bump_queue_rev()
            else:
                self._save_queue()
            self.data["playing"] = True
            self.data["status_text"] = status or f"Playing {tracks[0].get('title', 'Track')}"
            self._reset_clock(0, playing=True)
            self.bump_stream()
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
            current_track=active,
            queue=tracks[idx + 1 :],
            carousel=tracks[:18],
            current_index=0,
            override_track=None,
            playing=True,
            status_text=status or f"Playing {active['title']}",
        )
        self._bump_queue_rev()
        self._reset_clock(0, playing=True)
        if bump:
            self.bump_stream()
        else:
            self.data["track_start_stream_ms"] = int(self.data.get("stream_audio_ms", 0))
        await self.broadcast()

    async def set_override_track(self, trk: dict[str, Any], playing: bool = True) -> None:
        async with self.lock():
            self.data["override_track"] = trk
            self.data["playing"] = playing
            self._reset_clock(0, playing=playing)
            self.data["status_text"] = ("Playing " if playing else "Paused ") + str(trk.get("title", "Track"))
            self.bump_stream()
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
        q = self.data["queue"]
        if self.data.get("override_track"):
            self.data["override_track"] = None
            if not self.data.get("current_track"):
                if q:
                    self.data["current_track"] = q.pop(0)
                    self._bump_queue_rev()
                elif await self._start_auto_radio_locked(bump=bump):
                    return True
                else:
                    self.data["playing"] = False
                    self._reset_clock(0, playing=False)
                    return False
        else:
            self.record_history(self.data.get("current_track"))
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
                cur = self.current_track()
                dur = int((cur or {}).get("duration_ms", 0) or 0)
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
            elif action in ("queue_pick", "track_index") and q and 0 <= index < len(q):
                if not self.data.get("override_track"):
                    self.record_history(self.data.get("current_track"))
                self.data["override_track"] = None
                self.data["current_track"] = q[index]
                self.data["queue"] = q[index + 1 :]
                self._bump_queue_rev()
                self.data["playing"] = True
                self._reset_clock(0, playing=True)
            self.bump_stream()
            cur = self.current_track()
            if cur:
                self.data["status_text"] = ("Playing " if self.data["playing"] else "Paused ") + cur["title"]
            await self.broadcast()

    async def advance_after_track_end(self) -> None:
        """Called by the belt producer when the current track finishes naturally."""
        async with self.lock():
            if await self._advance_locked(bump=False):
                return
            self.data["track_start_stream_ms"] = int(self.data.get("stream_audio_ms", 0))
            cur = self.current_track()
            if cur and self.data["playing"]:
                self.data["status_text"] = f"Playing {cur['title']}"
            await self.broadcast()

    # --- Background Belt Producer ---

    async def _run_belt_producer(self) -> None:
        """Single background PCM decoder -> persistent WebM/Opus belt shared by all listeners."""
        while True:
            try:
                if not self.belt.has_listeners:
                    # Keep encoder alive for IDLE_GRACE_S so brief reconnects rejoin without resetting the belt.
                    if self.belt.enc is not None:
                        try:
                            await asyncio.wait_for(self.event().wait(), timeout=IDLE_GRACE_S)
                        except asyncio.TimeoutError:
                            pass
                        if self.belt.has_listeners:
                            continue
                        await self.belt.stop()
                        self.data["stream_audio_ms"] = 0
                        self.data["stream_gen"] = int(self.data.get("stream_gen", 0)) + 1
                        await self.broadcast()
                        continue
                    try:
                        await asyncio.wait_for(self.event().wait(), timeout=1.0)
                    except asyncio.TimeoutError:
                        pass
                    continue

                trk = self.current_track()
                if not self.data["playing"] or not trk:
                    mixed = self.voiceover.mix(PCM_SILENCE_CHUNK)
                    self.data["stream_audio_ms"] = await self.belt.write_pcm(mixed)
                    if self.room.has_fft_subs:
                        await self.room.send_fft(self.fft.analyze_pcm(mixed, self.data["stream_audio_ms"]))
                    try:
                        await asyncio.wait_for(self.event().wait(), timeout=0.2)
                    except asyncio.TimeoutError:
                        pass
                    continue

                gen = self.data["stream_gen"]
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
                    *ff_args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                self.active_decoder = dec
                interrupted = False
                pcm_bytes = 0
                burst_ms = 0 if self.belt.primed else PREROLL_BURST_MS
                pace_t0 = 0.0
                last_hb = 0.0
                play_token = f"{gen}:{trk.get('track_id', '')}"
                dur_ms = int(trk.get("duration_ms", 0) or 0)
                scrobble_at_ms = min(90000, dur_ms // 2) if dur_ms > 0 else 60000

                def still_current() -> bool:
                    return self.data["stream_gen"] == gen and bool(self.data["playing"])

                try:
                    if dec.stdout is None:
                        raise RuntimeError("Audio decoder stdout unavailable")
                    while self.belt.has_listeners and still_current():
                        pcm = await dec.stdout.read(PCM_CHUNK_BYTES)
                        if not pcm or not still_current():
                            break
                        if pcm_bytes == 0:
                            pace_t0 = time.monotonic()
                            last_hb = pace_t0
                            self.data["track_start_stream_ms"] = self.belt.belt_ms - start_ms
                            self._reset_clock(start_ms, playing=True)
                            await self.broadcast_heartbeat(start_ms)
                        mixed = self.voiceover.mix(pcm)
                        self.data["stream_audio_ms"] = await self.belt.write_pcm(mixed)
                        pcm_bytes += len(pcm)
                        if self.room.has_fft_subs:
                            await self.room.send_fft(self.fft.analyze_pcm(mixed, self.data["stream_audio_ms"]))

                        audio_ms = (pcm_bytes * 1000) / float(PCM_RATE_BPS)
                        if burst_ms and audio_ms >= burst_ms:
                            self.belt.primed = True
                        sleep_s = max(0.0, (audio_ms - burst_ms) / 1000.0) - (time.monotonic() - pace_t0)
                        if sleep_s > 0.005:
                            await asyncio.sleep(sleep_s)
                        if not still_current():
                            break

                        now = time.monotonic()
                        if now - last_hb >= HEARTBEAT_INTERVAL_S:
                            last_hb = now
                            heard_ms = start_ms + max(0, int(audio_ms - burst_ms))
                            self._reset_clock(heard_ms, playing=True)
                            await self.broadcast_heartbeat(heard_ms)
                            if (audio_ms - burst_ms) >= scrobble_at_ms:
                                self._maybe_scrobble(trk, play_token)
                    if not still_current():
                        interrupted = True
                    elif not self.belt.has_listeners:
                        interrupted = True
                        if pcm_bytes > 0:
                            heard_ms = start_ms + max(0, int((pcm_bytes * 1000) / float(PCM_RATE_BPS) - burst_ms))
                            self._reset_clock(heard_ms, playing=True)
                finally:
                    await _kill_proc(dec)
                    if self.active_decoder is dec:
                        self.active_decoder = None

                if not interrupted and still_current() and self.belt.has_listeners:
                    self._maybe_scrobble(trk, play_token)
                    await self.advance_after_track_end()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("WebM belt producer error: %s", exc)
                await asyncio.sleep(0.5)

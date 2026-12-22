"""Unit tests for PlexCast security, provider validation, playback state machine, and Ogg framing."""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from typing import Any

from fastapi import HTTPException

from plexcast.auth import AuthManager
from plexcast.config import STATIC_DIR, Settings
from plexcast.insights import (
    all_registered_providers,
    generate_vh1_bubbles,
    resolve_insights_provider,
    resolve_insights_providers,
)
from plexcast.providers.plex import PlexClient
from plexcast.routes import build_visualizer_bundle, compute_asset_version, render_static_html
from plexcast.streamer import HubState


class _StubProvider:
    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def home_shelves(self) -> list[dict[str, Any]]: return []
    async def browse(self, tab: str, start: int = 0, size: int = 60) -> dict[str, Any]: return {}
    async def search(self, query: str) -> dict[str, list[dict[str, Any]]]: return {}
    async def expand_tracks(self, track_id: str, kind: str) -> list[dict[str, Any]]: return []
    async def track_insights(self, track_id: str) -> dict[str, Any]: return {}
    async def build_seed_radio(self, seed_ids: list[str], count: int = 25) -> list[dict[str, Any]]:
        return [{"track_id": "900", "title": "Radio Track", "artist": "Auto", "duration_ms": 180000}]
    async def resolve_stream_source(self, trk: dict[str, Any]) -> tuple[str, dict[str, str]]: return ("", {})
    async def scrobble(self, track_id: str) -> None: ...
    async def fetch_art(self, path: str) -> tuple[bytes, str]: return (b"", "image/jpeg")
    async def open_direct_stream(self, track_id: str, range_header: str | None = None): raise NotImplementedError


class _FakeStdout:
    """Minimal async stream reader for testing _read_stream_fragments framing."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)

    async def read(self, _n: int) -> bytes:
        return self._chunks.pop(0) if self._chunks else b""


class AuthSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = Settings(
            lan_prefixes=("127.", "192.168.", "10."),
            trusted_proxies=("127.0.0.1", "::1"),
            pair_ttl_s=60.0,
        )
        self.auth = AuthManager(self.cfg)

    def test_empty_ip_is_never_treated_as_lan(self) -> None:
        self.assertFalse(self.auth.is_lan_ip(""))
        self.assertFalse(self.auth.has_valid_session({}, {}, client_host=""))

    def test_xff_ignored_from_untrusted_peer(self) -> None:
        ip = self.auth.client_ip({"x-forwarded-for": "127.0.0.1"}, client_host="203.0.113.9")
        self.assertEqual(ip, "203.0.113.9")
        self.assertFalse(self.auth.is_lan_ip(ip))

    def test_xff_rightmost_non_proxy_hop_prevents_spoof(self) -> None:
        ip = self.auth.client_ip({"x-forwarded-for": "127.0.0.1, 203.0.113.9"}, client_host="127.0.0.1")
        self.assertEqual(ip, "203.0.113.9")
        self.assertFalse(self.auth.is_lan_ip(ip))

    def test_xff_from_trusted_proxy_allows_real_lan_client(self) -> None:
        ip = self.auth.client_ip({"x-forwarded-for": "192.168.4.55"}, client_host="127.0.0.1")
        self.assertEqual(ip, "192.168.4.55")
        self.assertTrue(self.auth.is_lan_ip(ip))

    def test_session_cookie_validity_and_expiry(self) -> None:
        self.auth.active_sessions["good"] = time.time() + 60
        self.auth.active_sessions["old"] = time.time() - 5
        self.assertTrue(self.auth.has_valid_session({"car_session": "good"}, {}, client_host="203.0.113.9"))
        self.assertFalse(self.auth.has_valid_session({"car_session": "old"}, {}, client_host="203.0.113.9"))
        self.assertNotIn("old", self.auth.active_sessions)

    def test_qr_pair_creation_and_token_parsing(self) -> None:
        pid, ttl = self.auth.new_pair()
        self.assertEqual(ttl, 60)
        self.assertIn(pid, self.auth.pair_challenges)
        code = self.auth.pair_challenges[pid]["code"]

        self.assertEqual(
            AuthManager.parse_pair_token(f"https://music.example.com/car/remote?pair={pid}:{code}"),
            (pid, code),
        )
        self.assertEqual(AuthManager.parse_pair_token(f"{pid}:{code}"), (pid, code))
        with self.assertRaises(HTTPException):
            AuthManager.parse_pair_token("malformed-no-colon")

    def test_webauthn_challenge_multi_slot_and_expiry(self) -> None:
        c1 = self.auth.store_webauthn_challenge("auth", b"chal-1", ttl_s=60.0)
        c2 = self.auth.store_webauthn_challenge("auth", b"chal-2", ttl_s=60.0)
        self.assertEqual(self.auth.pop_webauthn_challenge("auth", c1), b"chal-1")
        self.assertIsNone(self.auth.pop_webauthn_challenge("auth", c1))
        self.assertEqual(self.auth.pop_webauthn_challenge("auth", c2), b"chal-2")

        expired = self.auth.store_webauthn_challenge("reg", b"old", ttl_s=-1.0)
        self.assertIsNone(self.auth.pop_webauthn_challenge("reg", expired))

    def test_corrupt_passkeys_file_returns_empty_list(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "passkeys.json"
            p.write_text("{not valid json", encoding="utf-8")
            auth = AuthManager(Settings(passkeys_file=p))
            self.assertEqual(auth.load_passkeys(), [])


class PlexProviderTests(unittest.TestCase):
    def test_art_path_validation_blocks_traversal_and_query_injection(self) -> None:
        self.assertEqual(PlexClient.validate_art_path("/library/metadata/123/thumb/456"), "/library/metadata/123/thumb/456")
        for bad in (
            "",
            "/status/sessions",
            "/library/../status/sessions",
            "/library/metadata/123?X-Plex-Token=leak",
            "/library/metadata/123#frag",
            "/library/metadata/123\r\nX-Inject: 1",
        ):
            with self.assertRaises(HTTPException):
                PlexClient.validate_art_path(bad)

    def test_require_http_raises_runtime_error_when_not_started(self) -> None:
        client = PlexClient(Settings())
        with self.assertRaises(RuntimeError):
            client._require_http()

    def test_track_item_formatting(self) -> None:
        client = PlexClient(Settings())
        item = client.track_item(
            {
                "ratingKey": 123,
                "title": "Song",
                "grandparentTitle": "Artist",
                "parentTitle": "Album",
                "duration": 210000,
                "thumb": "/library/metadata/123/thumb/1",
                "Media": [{"container": "flac", "Part": [{"key": "/library/parts/1/file.flac"}]}],
            }
        )
        self.assertEqual(item["track_id"], "123")
        self.assertNotIn("ratingKey", item)
        self.assertEqual(item["subtitle"], "Artist · Album")
        self.assertEqual(item["container"], "flac")
        self.assertEqual(item["stream_url"], "/car/stream/123")

    def test_fetch_art_uses_plex_transcode_400_no_upscale(self) -> None:
        calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

        class _FakeHTTP:
            async def get(self, url: str, headers: dict[str, Any], params: dict[str, Any]):
                calls.append((url, headers, params))
                return SimpleNamespace(
                    status_code=200,
                    content=b"jpeg-bytes",
                    headers={"content-type": "image/jpeg"},
                )

        client = PlexClient(Settings(plex_url="http://plex.local:32400", plex_token="tok"))
        client.http = _FakeHTTP()  # type: ignore[assignment]
        content, media_type = asyncio.run(client.fetch_art("/library/metadata/123/thumb/456"))

        self.assertEqual((content, media_type), (b"jpeg-bytes", "image/jpeg"))
        self.assertEqual(len(calls), 1)
        url, headers, params = calls[0]
        self.assertEqual(url, "http://plex.local:32400/photo/:/transcode")
        self.assertEqual(headers, {"X-Plex-Token": "tok"})
        self.assertEqual(
            params,
            {
                "url": "/library/metadata/123/thumb/456",
                "width": 400,
                "height": 400,
                "minSize": 1,
                "upscale": 0,
            },
        )

    def test_static_html_injects_asset_hash_and_uses_defer(self) -> None:
        ver = compute_asset_version()
        self.assertEqual(len(ver), 8)
        html = render_static_html("player.html")
        self.assertIn('<symbol id="ic-play"', html)
        self.assertNotIn("{{INLINE_ICONS}}", html)
        self.assertIn(f'href="/car/static/css/player.css?v={ver}"', html)
        self.assertIn(f'<script defer src="/car/static/js/dom.js?v={ver}"></script>', html)
        self.assertIn(f'<script defer src="/car/static/js/stream_sync.js?v={ver}"></script>', html)
        self.assertIn(f'<script defer src="/car/static/js/player.js?v={ver}"></script>', html)
        self.assertIn(f'<script defer src="/car/visualizers.bundle.js?v={ver}"></script>', html)
        self.assertNotIn("viz_diag.js", html)
        self.assertNotIn("{{DIAG_SCRIPTS}}", html)

        diag_html = render_static_html("player.html", include_diag=True)
        self.assertIn(f'<script defer src="/car/static/js/viz_diag.js?v={ver}"></script>', diag_html)
        self.assertNotIn("{{DIAG_SCRIPTS}}", diag_html)

    def test_visualizer_plugins_are_encapsulated_and_concat_safe(self) -> None:
        viz_dir = STATIC_DIR / "js" / "visualizers"
        plugins = sorted(p for p in viz_dir.glob("*.js") if p.name != "engine.js")
        self.assertGreaterEqual(len(plugins), 11)

        # 1. Static IIFE encapsulation check on every plugin file
        strip_comments = re.compile(r"^\s*(?:/\*.*?\*/\s*|//[^\n]*\n\s*)*", re.S)
        for p in plugins:
            src = p.read_text(encoding="utf-8")
            body = strip_comments.sub("", src).strip()
            self.assertTrue(
                body.startswith("(() => {") or body.startswith("(function"),
                f"{p.name} must be wrapped in an IIFE so concat cannot leak declarations",
            )
            self.assertTrue(
                body.endswith("})();"),
                f"{p.name} must terminate its IIFE with '}})();' for safe concatenation",
            )
            self.assertEqual(
                len(re.findall(r"\bregisterVisualizer\s*\(", src)),
                1,
                f"{p.name} must call registerVisualizer() exactly once",
            )

        # 2. Bundle contains engine + every plugin in deterministic order
        bundle = build_visualizer_bundle()
        self.assertIn("function registerVisualizer", bundle)
        for p in plugins:
            self.assertIn(f"/* --- {p.name} --- */", bundle)

        # 3. Runtime VM isolation & concat collision test (when Node.js is available)
        if shutil.which("node"):
            probe = r"""
const fs = require('fs');
const vm = require('vm');
const vizDir = process.argv[1];
const files = fs.readdirSync(vizDir).filter(f => f.endsWith('.js') && f !== 'engine.js').sort();

// Concat all plugins in forward + reverse order to catch any top-level const/let/function collisions
const concat = files.concat([...files].reverse())
  .map(f => fs.readFileSync(vizDir + '/' + f, 'utf8'))
  .join('\n;\n');

const registered = [];
const store = Object.create(null);
const sandbox = {
  registerVisualizer: (id, plugin) => {
    if (typeof id !== 'string' || !plugin || typeof plugin.draw !== 'function') {
      throw new Error('Invalid plugin registration: ' + id);
    }
    registered.push(id);
  },
  localStorage: { getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = String(v); } },
  Float32Array, Uint8Array, Uint16Array, Math, Object, Array, Number, String,
};
const baseline = new Set(Object.keys(sandbox));
vm.runInNewContext(concat, sandbox, { filename: 'visualizers.concat.js' });

const leaked = Object.keys(sandbox).filter(k => !baseline.has(k));
if (leaked.length) throw new Error('Visualizer plugins leaked globals: ' + leaked.join(', '));
const unique = new Set(registered);
if (unique.size !== files.length) {
  throw new Error(`Expected ${files.length} unique visualizers, got ${unique.size}`);
}
"""
            res = subprocess.run(["node", "-e", probe, str(viz_dir)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"Node encapsulation check failed:\n{res.stderr}")


class HubStateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._history_file = Path(self._tmp.name) / "history.json"
        self._queue_file = Path(self._tmp.name) / "queue.json"

    def _hub(self) -> HubState:
        return HubState(
            cfg=Settings(history_file=self._history_file, queue_file=self._queue_file),
            provider=_StubProvider(),
        )

    async def test_broadcast_shoutout_sends_message_to_clients(self) -> None:
        hub = self._hub()
        sent: list[str] = []

        class _DummyWS:
            async def send_text(self, payload: str) -> None:
                sent.append(payload)

        hub.room.clients.add(_DummyWS())  # type: ignore[arg-type]
        await hub.broadcast_shoutout("Coffee stop at exit 42?", "Car 1")

        self.assertEqual(len(sent), 1)
        msg = __import__("json").loads(sent[0])
        self.assertEqual(msg["type"], "shoutout")
        self.assertEqual(msg["text"], "Coffee stop at exit 42?")
        self.assertEqual(msg["sender"], "Car 1")
        self.assertIn("ts", msg)

    async def test_queue_next_prev_and_auto_radio(self) -> None:
        hub = self._hub()
        t1 = {"track_id": "1", "title": "One", "artist": "A", "duration_ms": 100000}
        t2 = {"track_id": "2", "title": "Two", "artist": "B", "duration_ms": 100000}

        await hub.set_queue([t1, t2], bump=False)
        self.assertEqual(hub.current_track()["track_id"], "1")
        self.assertEqual(len(hub.data["queue"]), 1)

        await hub.apply_control("next")
        self.assertEqual(hub.current_track()["track_id"], "2")
        self.assertEqual([h["track_id"] for h in hub.data["history"]], ["1"])

        await hub.apply_control("prev")
        self.assertEqual(hub.current_track()["track_id"], "1")
        self.assertEqual(hub.data["queue"][0]["track_id"], "2")

        await hub.apply_control("next")
        await hub.apply_control("next")
        self.assertEqual(hub.current_track()["track_id"], "900")

    async def test_queue_pick_drops_skipped_items_and_seek_clamps(self) -> None:
        hub = self._hub()
        tracks = [{"track_id": str(i), "title": f"T{i}", "duration_ms": 60000} for i in range(1, 5)]
        await hub.set_queue(tracks, bump=False)

        await hub.apply_control("queue_pick", index=1)  # picks T3, drops T2
        self.assertEqual(hub.current_track()["track_id"], "3")
        self.assertEqual([t["track_id"] for t in hub.data["queue"]], ["4"])
        self.assertEqual(hub.data["track_offset_ms"], 0)
        self.assertEqual(hub.data["track_start_stream_ms"], 0)

        await hub.apply_control("seek", position_ms=999999)
        self.assertEqual(hub.data["track_offset_ms"], 60000)
        await hub.apply_control("seek", position_ms=-500)
        self.assertEqual(hub.data["track_offset_ms"], 0)

    async def test_override_track_preserves_queue_and_resumes_after_end(self) -> None:
        hub = self._hub()
        t1 = {"track_id": "1", "title": "Main", "duration_ms": 100000}
        t2 = {"track_id": "2", "title": "NextUp", "duration_ms": 100000}
        hist_pick = {"track_id": "77", "title": "OldFav", "duration_ms": 100000}

        await hub.set_queue([t1, t2], bump=False)
        await hub.set_override_track(hist_pick, playing=True)
        self.assertEqual(hub.current_track()["track_id"], "77")

        await hub.advance_after_track_end()
        self.assertIsNone(hub.data["override_track"])
        self.assertEqual(hub.current_track()["track_id"], "1")
        self.assertEqual([t["track_id"] for t in hub.data["queue"]], ["2"])
        self.assertEqual(hub.data["track_start_stream_ms"], hub.data["stream_audio_ms"])

    async def test_history_persists_across_restarts_and_clears_via_control(self) -> None:
        hub = self._hub()
        t1 = {"track_id": "42", "title": "Saved Track", "duration_ms": 100000}
        t2 = {"track_id": "43", "title": "Next Track", "duration_ms": 100000}
        await hub.set_queue([t1, t2], bump=False)
        await hub.apply_control("next")
        self.assertEqual([h["track_id"] for h in hub.data["history"]], ["42"])

        # Fresh HubState simulates service restart — reloads history from disk
        restarted = self._hub()
        self.assertEqual([h["track_id"] for h in restarted.data["history"]], ["42"])

        # clear_history clears both memory and disk without bumping stream_gen
        gen = restarted.data["stream_gen"]
        await restarted.apply_control("clear_history")
        self.assertEqual(restarted.data["history"], [])
        self.assertEqual(restarted.data["stream_gen"], gen)
        self.assertEqual(self._hub().data["history"], [])

    async def test_queue_and_current_track_persist_across_restarts_and_mutations(self) -> None:
        hub = self._hub()
        tracks = [{"track_id": str(i), "title": f"Q{i}", "duration_ms": 100000} for i in range(1, 5)]
        await hub.enqueue_tracks(tracks)
        self.assertEqual(hub.current_track()["track_id"], "1")
        self.assertEqual([t["track_id"] for t in hub.data["queue"]], ["2", "3", "4"])

        # Fresh HubState simulates restart: restores current_track + queue, paused
        restarted = self._hub()
        self.assertFalse(restarted.data["playing"])
        self.assertEqual(restarted.current_track()["track_id"], "1")
        self.assertEqual([t["track_id"] for t in restarted.data["queue"]], ["2", "3", "4"])
        self.assertEqual(restarted.data["status_text"], "Paused Q1")

        # Remove item persists
        ok, _ = await restarted.propose_remove_queue_item(restarted.data["queue_rev"], 1, "3")
        self.assertTrue(ok)
        self.assertEqual([t["track_id"] for t in self._hub().data["queue"]], ["2", "4"])

        # Single-track play_now persists new current_track without losing queue
        await restarted.play_now_tracks([{"track_id": "99", "title": "Now", "duration_ms": 100000}])
        after_play_now = self._hub()
        self.assertEqual(after_play_now.current_track()["track_id"], "99")
        self.assertEqual([t["track_id"] for t in after_play_now.data["queue"]], ["2", "4"])

        # Clear queue persists empty queue while preserving current_track
        ok, _ = await restarted.propose_clear_queue(restarted.data["queue_rev"])
        self.assertTrue(ok)
        after_clear = self._hub()
        self.assertEqual(after_clear.current_track()["track_id"], "99")
        self.assertEqual(after_clear.data["queue"], [])

        # Corrupt queue.json falls back cleanly to (None, [])
        self._queue_file.write_text("{not valid json", encoding="utf-8")
        corrupt = self._hub()
        self.assertIsNone(corrupt.current_track())
        self.assertEqual(corrupt.data["queue"], [])

    async def test_bump_stream_sends_eof_sentinel_to_stale_subs(self) -> None:
        hub = self._hub()
        q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=4)
        q.put_nowait(b"old-audio")
        hub.belt.subs.add(q)
        hub.bump_stream()
        self.assertEqual(len(hub.belt.subs), 0)
        self.assertIsNone(q.get_nowait())

    @staticmethod
    def _mp4_box(typ: bytes, payload: bytes) -> bytes:
        import struct

        return struct.pack(">I4s", 8 + len(payload), typ) + payload

    async def test_read_fmp4_fragments_splits_init_segment_and_fragments(self) -> None:
        hub = self._hub()
        q: asyncio.Queue[tuple[int, bytes] | None] = asyncio.Queue(maxsize=8)
        hub.belt.subs.add(q)

        ftyp = self._mp4_box(b"ftyp", b"isom\x00\x00\x02\x00")
        moov = self._mp4_box(b"moov", b"track_init_data")
        init_seg = ftyp + moov
        tfdt1 = self._mp4_box(b"tfdt", b"\x00\x00\x00\x00\x00\x00\xbb\x80")  # 48000 ticks = 1000ms
        tfdt2 = self._mp4_box(b"tfdt", b"\x00\x00\x00\x00\x00\x01\x77\x00")  # 96000 ticks = 2000ms
        f1 = self._mp4_box(b"moof", self._mp4_box(b"traf", tfdt1)) + self._mp4_box(b"mdat", b"audio_payload_one")
        f2 = self._mp4_box(b"moof", self._mp4_box(b"traf", tfdt2)) + self._mp4_box(b"mdat", b"audio_payload_two")
        fake_enc = SimpleNamespace(
            stdout=_FakeStdout([init_seg + f1[:10], f1[10:] + f2]),
            returncode=0,
        )
        hub.belt.enc = fake_enc  # type: ignore[assignment]

        await hub.belt.read_fragments(fake_enc)  # type: ignore[arg-type]

        self.assertEqual(hub.belt.header, init_seg)
        self.assertEqual(q.get_nowait(), (1000, f1))
        self.assertEqual(q.get_nowait(), (2000, f2))
        self.assertEqual(list(hub.belt.ring), [(1000, f1), (2000, f2)])
        self.assertTrue(q.empty())

        # stop() must clear stale ring & header so resume never mixes old timestamps with 0.0s
        await hub.belt.stop()
        self.assertEqual(hub.belt.header, b"")
        self.assertEqual(len(hub.belt.ring), 0)

    async def test_read_fmp4_fragments_ignores_superseded_encoder(self) -> None:
        hub = self._hub()
        q: asyncio.Queue[tuple[int, bytes] | None] = asyncio.Queue(maxsize=8)
        hub.belt.subs.add(q)

        init_seg = self._mp4_box(b"ftyp", b"isom") + self._mp4_box(b"moov", b"hdr")
        f1 = self._mp4_box(b"moof", b"mf1") + self._mp4_box(b"mdat", b"d1")
        stale_enc = SimpleNamespace(stdout=_FakeStdout([init_seg + f1]))
        hub.belt.enc = SimpleNamespace(stdout=None)  # type: ignore[assignment]

        await hub.belt.read_fragments(stale_enc)  # type: ignore[arg-type]

        self.assertEqual(hub.belt.header, b"")
        self.assertTrue(q.empty())

    async def test_read_fmp4_fragments_handles_split_box_and_garbage_cap(self) -> None:
        hub = self._hub()
        q: asyncio.Queue[tuple[int, bytes] | None] = asyncio.Queue(maxsize=8)
        hub.belt.subs.add(q)

        # Split an 8-byte ISO BMFF box header right across two reads
        init_seg = self._mp4_box(b"ftyp", b"isom") + self._mp4_box(b"moov", b"init")
        f1 = self._mp4_box(b"moof", b"meta") + self._mp4_box(b"mdat", b"payload")
        fake_enc = SimpleNamespace(stdout=_FakeStdout([init_seg + f1[:4], f1[4:]]))
        hub.belt.enc = fake_enc  # type: ignore[assignment]
        await hub.belt.read_fragments(fake_enc)  # type: ignore[arg-type]
        self.assertEqual(hub.belt.header, init_seg)
        self.assertEqual(q.get_nowait(), (0, f1))

        # Corrupt huge box size aborts cleanly
        hub2 = self._hub()
        bad_enc = SimpleNamespace(stdout=_FakeStdout([b"X" * 150_000, b"Y" * 150_000]))
        hub2.belt.enc = bad_enc  # type: ignore[assignment]
        await hub2.belt.read_fragments(bad_enc)  # type: ignore[arg-type]
        self.assertEqual(hub2.belt.header, b"")

        # Valid 'free' boxes exceeding 256KB without moov abort cleanly
        hub3 = self._hub()
        huge_free = self._mp4_box(b"free", b"0" * 150_000)
        bad_enc2 = SimpleNamespace(stdout=_FakeStdout([huge_free, huge_free]))
        hub3.belt.enc = bad_enc2  # type: ignore[assignment]
        await hub3.belt.read_fragments(bad_enc2)  # type: ignore[arg-type]
        self.assertEqual(hub3.belt.header, b"")

    async def test_switch_track_keeps_stream_gen_and_sets_cut_stream_ms(self) -> None:
        hub = self._hub()
        t1 = {"track_id": "1", "title": "One", "duration_ms": 180000}
        t2 = {"track_id": "2", "title": "Two", "duration_ms": 180000}
        await hub.set_queue([t1, t2], bump=False)
        q: asyncio.Queue[tuple[int, bytes] | None] = asyncio.Queue(maxsize=4)
        hub.belt.subs.add(q)
        hub.belt.enc = SimpleNamespace(returncode=None, kill=lambda: None)  # type: ignore[assignment]
        hub.belt.pcm_bytes = 192000 * 10  # 10s
        gen_before = hub.data["stream_gen"]
        tgen_before = hub.data["track_gen"]

        await hub.apply_control("next")
        self.assertEqual(hub.data["stream_gen"], gen_before)
        self.assertEqual(hub.data["track_gen"], tgen_before + 1)
        self.assertEqual(hub.data["cut_stream_ms"], 10000)
        self.assertIn(q, hub.belt.subs)

        await hub.apply_control("seek", position_ms=30000)
        self.assertEqual(hub.data["stream_gen"], gen_before)
        self.assertEqual(hub.data["track_gen"], tgen_before + 2)
        self.assertEqual(hub.data["cut_stream_ms"], 10000)
        self.assertEqual(hub.data["track_start_stream_ms"], -20000)

        await hub.apply_control("prev")
        self.assertEqual(hub.data["stream_gen"], gen_before)
        self.assertEqual(hub.data["track_gen"], tgen_before + 3)

        hub.data["queue"].append({"track_id": "3", "title": "Three", "duration_ms": 180000})
        await hub.apply_control("queue_pick", index=0)
        self.assertEqual(hub.data["stream_gen"], gen_before)
        self.assertEqual(hub.data["track_gen"], tgen_before + 4)

    async def test_bump_stream_resets_monotonic_clock_and_closes_subs(self) -> None:
        hub = self._hub()
        q: asyncio.Queue[tuple[int, bytes] | None] = asyncio.Queue(maxsize=4)
        q.put_nowait((0, b"stale-fragment"))
        hub.belt.subs.add(q)
        hub.data["stream_audio_ms"] = 99000
        hub.data["track_offset_ms"] = 15000

        hub.bump_stream()

        self.assertEqual(len(hub.belt.subs), 0)
        self.assertIsNone(q.get_nowait())
        self.assertEqual(hub.data["stream_audio_ms"], 0)
        self.assertEqual(hub.data["track_start_stream_ms"], -15000)

    async def test_heartbeat_includes_monotonic_stream_clock_fields(self) -> None:
        hub = self._hub()
        sent: list[str] = []

        class _DummyWS:
            async def send_text(self, payload: str) -> None:
                sent.append(payload)

        hub.room.clients.add(_DummyWS())  # type: ignore[arg-type]
        hub.data["current_track"] = {"track_id": "42", "title": "Song", "duration_ms": 200000}
        hub.data["playing"] = True
        hub.data["stream_gen"] = 3
        hub.data["stream_audio_ms"] = 20001000
        hub.data["track_start_stream_ms"] = 19950000

        await hub.broadcast_heartbeat(51000)

        self.assertEqual(len(sent), 1)
        hb = __import__("json").loads(sent[0])
        self.assertEqual(hb["type"], "heartbeat")
        self.assertEqual(hb["stream_gen"], 3)
        self.assertEqual(hb["stream_audio_ms"], 20001000)
        self.assertEqual(hb["track_start_stream_ms"], 19950000)
        self.assertEqual(hb["position_ms"], 51000)

    def test_stream_sync_js_smooth_policy_and_monotonic_math(self) -> None:
        if not shutil.which("node"):
            self.skipTest("Node.js not available")
        sync_js = STATIC_DIR / "js" / "stream_sync.js"
        probe = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const sandbox = { window: {}, Number, Math };
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), sandbox, { filename: 'stream_sync.js' });
const S = sandbox.window.PlexCastStreamSync;
assert.ok(S && typeof S.planBufferAction === 'function');
assert.strictEqual(S.CATCHUP_RATE, undefined, 'No playbackRate catch-up should exist');
assert.strictEqual(S.MAX_LATENCY_S, undefined, 'No skip-forward ceiling should exist');

// 1. Late joiner steps onto belt once
let r = S.planBufferAction({ currentTime: 0, ranges: [[120, 122]], joined: false });
assert.strictEqual(r.seekTo, 120);
assert.strictEqual(r.joined, true);

// 2. Large buffer cushion (15s ahead) is kept untouched — never skips ahead
r = S.planBufferAction({ currentTime: 100, ranges: [[95, 115]], joined: true });
assert.strictEqual(r.seekTo, null);
assert.strictEqual(r.cutApplied, false);

// 3. Explicit track cut jumps once buffered, ignores while unbuffered
r = S.planBufferAction({ currentTime: 100, ranges: [[95, 105]], joined: true, pendingCutS: 108 });
assert.strictEqual(r.seekTo, null);
assert.strictEqual(r.cutApplied, false);
r = S.planBufferAction({ currentTime: 100, ranges: [[95, 110]], joined: true, pendingCutS: 108 });
assert.strictEqual(r.seekTo, 108);
assert.strictEqual(r.cutApplied, true);

// 4. Sliding-window eviction respects cooldown
r = S.planBufferAction({ currentTime: 40, ranges: [[0, 42]], joined: true });
assert.strictEqual(r.evictTo, 28);
r = S.planBufferAction({ currentTime: 40.5, ranges: [[23.5, 42.5]], joined: true, lastEvictAtS: 40 });
assert.strictEqual(r.evictTo, null);

// 5. Disjoint gap jump prevents silent stall
r = S.planBufferAction({ currentTime: 39.95, ranges: [[0, 40.0], [40.2, 42.0]], joined: true });
assert.strictEqual(r.seekTo, 40.2);

// 6. Stranded behind window snaps onto belt
r = S.planBufferAction({ currentTime: 40.0, ranges: [[41.2, 43.0]], joined: true });
assert.strictEqual(r.seekTo, 41.2);

// 7. Monotonic track position + pre-roll clamp to 0
assert.strictEqual(
  S.computeMonotonicTrackPosMs({
    mseJoined: true, streamHasStarted: true,
    audioCurrentTimeS: 20000, trackStartStreamMs: 19950000,
    fallbackPosMs: 51000, durationMs: 210000,
  }),
  50000
);
assert.strictEqual(
  S.computeMonotonicTrackPosMs({
    mseJoined: true, streamHasStarted: true,
    audioCurrentTimeS: 19948.5, trackStartStreamMs: 19950000,
    fallbackPosMs: 1800, durationMs: 210000,
  }),
  0
);
"""
        res = subprocess.run(["node", "-e", probe, str(sync_js)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"stream_sync.js test failed:\n{res.stderr}")

    def test_live_stream_network_chaos_simulations(self) -> None:
        """Pressure-test createLiveStream() for in-place ?since_ms= resume, soft cuts, 409, Quota, and backpressure."""
        if not shutil.which("node"):
            self.skipTest("Node.js not available")
        sync_js = STATIC_DIR / "js" / "stream_sync.js"
        chaos_probe = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');

function makeHarness(fetchImpl, opts = {}) {
  let fakeNow = 100000;
  const timers = [];
  let nextTid = 1;
  const reports = [];
  const fetchCalls = [];
  let newGens = 0;
  let revoked = 0;
  let pauses = 0;
  let msCount = 0;
  const listeners = Object.create(null);

  const audio = {
    src: '', paused: true, ended: false, readyState: 0, currentTime: 0, error: null,
    buffered: { length: 0, start: () => 0, end: () => 0 },
    pause() { this.paused = true; pauses++; },
    removeAttribute(k) { if (k === 'src') this.src = ''; },
    play() { this.paused = false; return Promise.resolve(); },
    addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
    emit(ev) { (listeners[ev] || []).forEach(fn => fn()); },
  };

  let lastSB = null;
  let lastMS = null;
  class FakeSourceBuffer {
    constructor() {
      this.mode = 'segments';
      this.updating = false;
      this._ranges = [];
      this._ev = Object.create(null);
      this.appended = [];
      this.removed = [];
      this.buffered = {
        get length() { return lastSB._ranges.length; },
        start: (i) => lastSB._ranges[i][0],
        end: (i) => lastSB._ranges[i][1],
      };
      lastSB = this;
    }
    addEventListener(ev, fn) { (this._ev[ev] ||= []).push(fn); }
    emit(ev) { (this._ev[ev] || []).forEach(fn => fn()); }
    appendBuffer(chunk) {
      if (opts.onAppend) opts.onAppend(this, chunk);
      this.appended.push(chunk);
      if (opts.manualUpdateEnd) { this.updating = true; return; }
      this.updating = true;
      queueMicrotask(() => { this.updating = false; this.emit('updateend'); });
    }
    remove(s, e) {
      this.removed.push([s, e]);
      this.updating = true;
      queueMicrotask(() => { this.updating = false; this.emit('updateend'); });
    }
  }

  class FakeMediaSource {
    constructor() { msCount++; this.readyState = 'closed'; this._ev = Object.create(null); lastMS = this; }
    static isTypeSupported(m) { return m === 'audio/mp4; codecs="mp4a.40.2"'; }
    addEventListener(ev, fn) { (this._ev[ev] ||= []).push(fn); }
    addSourceBuffer() { return new FakeSourceBuffer(); }
    endOfStream() { this.readyState = 'ended'; }
    open() { this.readyState = 'open'; (this._ev.sourceopen || []).forEach(fn => fn()); }
  }

  const sandbox = {
    window: {}, Number, Math, Array, Promise, Error, JSON, AbortController,
    Date: { now: () => fakeNow },
    MediaSource: FakeMediaSource,
    URL: { createObjectURL: () => 'blob:fake', revokeObjectURL: () => { revoked++; } },
    fetch: (url, init) => { fetchCalls.push(url); return fetchImpl(url, init, fetchCalls.length); },
    setTimeout: (fn, ms) => { const id = nextTid++; timers.push({ id, at: fakeNow + ms, fn, cleared: false }); return id; },
    clearTimeout: (id) => { const t = timers.find(x => x.id === id); if (t) t.cleared = true; },
  };
  vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), sandbox, { filename: 'stream_sync.js' });
  const S = sandbox.window.PlexCastStreamSync;
  const live = S.createLiveStream(audio, {
    urlFor: (g, sinceMs) => `/car/stream/live.mp4?g=${g}${sinceMs >= 0 ? '&since_ms=' + sinceMs : ''}`,
    onReport: (ev, msg) => reports.push({ ev, msg }),
    onNewGen: () => { newGens++; },
  });
  live.bindAudioEvents(() => true);

  return {
    S, live, audio, reports, fetchCalls,
    getSB: () => lastSB, getMS: () => lastMS,
    getNewGens: () => newGens, getRevoked: () => revoked,
    getPauses: () => pauses, getMsCount: () => msCount,
    advance(ms) {
      fakeNow += ms;
      for (const t of timers.filter(x => !x.cleared && x.at <= fakeNow)) { t.cleared = true; t.fn(); }
    },
  };
}

const flush = () => new Promise(r => setImmediate(r));

(async () => {
  // Scenario 1: In-place network drop retries with ?since_ms= without pausing <audio> or recreating MediaSource
  {
    let attempt = 0;
    const h = makeHarness(async () => {
      attempt++;
      if (attempt === 1) {
        let sent = false;
        return {
          ok: true, status: 200,
          body: { getReader: () => ({ read: async () => (!sent ? ((sent = true), { done: false, value: new Uint8Array([1]) }) : (() => { throw new Error('network error'); })()) }) },
        };
      }
      return {
        ok: true, status: 200,
        body: { getReader: () => ({ read: () => new Promise(() => {}) }) },
      };
    }, { onAppend: (sb) => { sb._ranges = [[10, 15.5]]; } });

    h.live.start(7);
    const pausesAfterStart = h.getPauses();
    h.getMS().open();
    await flush(); await flush(); await flush();
    assert.strictEqual(h.fetchCalls[0], '/car/stream/live.mp4?g=7');
    assert.strictEqual(h.live.diag().mseJoined, true);

    h.advance(450);
    await flush(); await flush();
    assert.strictEqual(h.fetchCalls[1], '/car/stream/live.mp4?g=7&since_ms=15500');
    assert.strictEqual(h.getPauses(), pausesAfterStart, 'In-place retry must NEVER pause <audio>');
    assert.strictEqual(h.getMsCount(), 1, 'In-place retry must reuse the same MediaSource');
    assert.strictEqual(h.getNewGens(), 0);
    h.live.stop();
    assert.strictEqual(h.getRevoked(), 1);
  }

  // Scenario 2: Soft seekToCut() seeks inside live SourceBuffer without pausing or recreating MediaSource
  {
    const h = makeHarness(async () => ({
      ok: true, status: 200,
      body: { getReader: () => ({ read: () => new Promise(() => {}) }) },
    }), { onAppend: (sb) => { sb._ranges = [[10, 20]]; } });
    h.live.start(3);
    const pausesAfterStart = h.getPauses();
    h.getMS().open();
    await flush();
    h.getSB()._ranges = [[10, 20]];
    h.audio.currentTime = 11;
    h.getSB().emit('updateend'); // first fragment appended -> joins belt
    assert.strictEqual(h.live.diag().mseJoined, true);
    h.live.seekToCut(16500);
    assert.strictEqual(h.audio.currentTime, 16.5);
    assert.strictEqual(h.getPauses(), pausesAfterStart);
    assert.strictEqual(h.getMsCount(), 1);
    h.live.stop();
  }

  // Scenario 3: HTTP 409 triggers onNewGen()
  {
    const h = makeHarness(async () => ({ ok: false, status: 409, body: null }));
    h.live.start(2);
    h.getMS().open();
    await flush(); await flush();
    assert.strictEqual(h.getNewGens(), 1);
    assert.ok(h.reports.some(r => r.ev === 'mse_gen_mismatch'));
    h.live.stop();
  }

  // Scenario 4: Persistent QuotaExceededError evicts from 0 and calls onNewGen after retries
  {
    let reads = 0;
    const h = makeHarness(async () => ({
      ok: true, status: 200,
      body: { getReader: () => ({ read: async () => (reads++ === 0 ? { done: false, value: new Uint8Array([9]) } : new Promise(() => {})) }) },
    }), {
      onAppend: (sb) => {
        sb._ranges = [[10, 30]];
        const err = new Error('quota full'); err.name = 'QuotaExceededError'; throw err;
      },
    });
    h.live.start(2);
    h.getMS().open();
    h.audio.currentTime = 20;
    await flush(); await flush(); await flush(); await flush();
    assert.strictEqual(h.getSB().removed[0][0], 0, 'Eviction must start from 0 to clear orphan frames');
    assert.strictEqual(h.getNewGens(), 1);
    assert.ok(h.reports.some(r => r.ev === 'mse_append_err'));
    h.live.stop();
  }

  // Scenario 5: TCP backpressure pauses reader at high-water mark (16)
  {
    let readCount = 0;
    const h = makeHarness(async () => ({
      ok: true, status: 200,
      body: { getReader: () => ({ read: async () => ({ done: false, value: new Uint8Array([++readCount]) }) }) },
    }), { manualUpdateEnd: true });
    h.live.start(4);
    h.getMS().open();
    for (let i = 0; i < 30; i++) await flush();
    assert.strictEqual(h.live.diag().pending, 16);
    h.live.stop();
    assert.strictEqual(h.live.isMseActive(), false);
  }

  console.log('CHAOS_SIMULATIONS_OK');
})().catch(e => { console.error(e); process.exit(1); });
"""
        res = subprocess.run(["node", "-e", chaos_probe, str(sync_js)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"MSE chaos simulations failed:\n{res.stderr}")

    async def test_enqueue_defaults_to_append_and_autoplays_only_when_idle(self) -> None:
        hub = self._hub()
        t1 = {"track_id": "1", "title": "First", "duration_ms": 100000}
        t2 = {"track_id": "2", "title": "Second", "duration_ms": 100000}
        t3 = {"track_id": "3", "title": "Third", "duration_ms": 100000}

        # Nothing playing -> auto-starts first track, queues rest
        await hub.enqueue_tracks([t1, t2])
        self.assertEqual(hub.current_track()["track_id"], "1")
        self.assertEqual([t["track_id"] for t in hub.data["queue"]], ["2"])
        gen_after_start = hub.data["stream_gen"]

        # Track already playing -> appends to queue without bumping stream
        await hub.enqueue_tracks([t3])
        self.assertEqual(hub.current_track()["track_id"], "1")
        self.assertEqual([t["track_id"] for t in hub.data["queue"]], ["2", "3"])
        self.assertEqual(hub.data["stream_gen"], gen_after_start)

    async def test_play_now_forces_next_and_preserves_existing_queue(self) -> None:
        hub = self._hub()
        t1 = {"track_id": "1", "title": "Current", "duration_ms": 100000}
        t2 = {"track_id": "2", "title": "Queued", "duration_ms": 100000}
        t9 = {"track_id": "9", "title": "Interrupt", "duration_ms": 100000}

        await hub.enqueue_tracks([t1, t2])
        gen_before = hub.data["stream_gen"]

        await hub.play_now_tracks([t9])
        self.assertEqual(hub.current_track()["track_id"], "9")
        self.assertEqual([h["track_id"] for h in hub.data["history"]], ["1"])
        self.assertEqual([t["track_id"] for t in hub.data["queue"]], ["2"])
        self.assertGreater(hub.data["stream_gen"], gen_before)

    async def test_queue_remove_proposal_occ_and_identity_guards(self) -> None:
        hub = self._hub()
        tracks = [{"track_id": str(i), "title": f"T{i}", "duration_ms": 60000} for i in range(1, 5)]
        await hub.set_queue(tracks, bump=False)  # current=1, queue=[2,3,4]
        rev = hub.data["queue_rev"]
        gen = hub.data["stream_gen"]

        # Wrong track_id at index 1 fails safely without mutating
        ok, _ = await hub.propose_remove_queue_item(rev, 1, "999")
        self.assertFalse(ok)
        self.assertEqual([t["track_id"] for t in hub.data["queue"]], ["2", "3", "4"])

        # Valid proposal removes T3 (index 1), increments rev, does not interrupt stream
        ok, _ = await hub.propose_remove_queue_item(rev, 1, "3")
        self.assertTrue(ok)
        self.assertEqual([t["track_id"] for t in hub.data["queue"]], ["2", "4"])
        self.assertEqual(hub.data["queue_rev"], rev + 1)
        self.assertEqual(hub.data["stream_gen"], gen)

        # Stale proposal using old rev fails safely (would otherwise delete T4!)
        ok, _ = await hub.propose_remove_queue_item(rev, 1, "4")
        self.assertFalse(ok)
        self.assertEqual([t["track_id"] for t in hub.data["queue"]], ["2", "4"])

    async def test_queue_clear_proposal_occ_and_preserves_current_track(self) -> None:
        hub = self._hub()
        tracks = [{"track_id": str(i), "title": f"T{i}", "duration_ms": 60000} for i in range(1, 4)]
        await hub.set_queue(tracks, bump=False)  # current=1, queue=[2,3]
        stale_rev = hub.data["queue_rev"]
        await hub.enqueue_tracks([{"track_id": "4", "title": "T4", "duration_ms": 60000}])
        fresh_rev = hub.data["queue_rev"]
        gen = hub.data["stream_gen"]

        # Stale clear fails safely so newly enqueued T4 isn't wiped
        ok, _ = await hub.propose_clear_queue(stale_rev)
        self.assertFalse(ok)
        self.assertEqual([t["track_id"] for t in hub.data["queue"]], ["2", "3", "4"])

        # Fresh clear empties upcoming queue without interrupting current track
        ok, _ = await hub.propose_clear_queue(fresh_rev)
        self.assertTrue(ok)
        self.assertEqual(hub.data["queue"], [])
        self.assertEqual(hub.current_track()["track_id"], "1")
        self.assertEqual(hub.data["stream_gen"], gen)
        self.assertEqual(hub.data["queue_rev"], fresh_rev + 1)

    def test_belt_pacing_refills_after_swap_and_clamps_long_stall(self) -> None:
        from plexcast.streamer import AudioBelt, PCM_CHUNK_BYTES, TARGET_LEAD_MS

        belt = AudioBelt("192k")
        t = 100.0
        # Anchor pacing clock before first write, just like _run_belt_producer
        belt.pace_t0 = t
        belt.pace_origin_ms = 0

        # Initial 40 x 100ms chunks (= TARGET_LEAD_MS) burst with zero sleep
        for _ in range(TARGET_LEAD_MS // 100):
            belt.pcm_bytes += PCM_CHUNK_BYTES
            self.assertEqual(belt.pace_sleep_s(now=t), 0.0)
        # Next chunk exceeds TARGET_LEAD_MS -> sleeps ~100ms
        belt.pcm_bytes += PCM_CHUNK_BYTES
        self.assertAlmostEqual(belt.pace_sleep_s(now=t), 0.1, places=3)

        # Simulate a 400ms track-swap stall: wall time advances 0.5s (0.1s sleep + 0.4s swap)
        t += 0.5
        self.assertEqual(belt.current_lead_ms(now=t), TARGET_LEAD_MS - 400)
        for _ in range(4):
            belt.pcm_bytes += PCM_CHUNK_BYTES
            self.assertEqual(belt.pace_sleep_s(now=t), 0.0)
        # Cushion is refilled back to TARGET_LEAD_MS -> next chunk sleeps ~100ms again
        belt.pcm_bytes += PCM_CHUNK_BYTES
        self.assertAlmostEqual(belt.pace_sleep_s(now=t), 0.1, places=3)

        # reset_pacing() (soft cut) bursts a fresh TARGET_LEAD_MS window
        belt.reset_pacing()
        self.assertEqual(belt.current_lead_ms(now=t), 0)
        belt.pace_t0 = t
        belt.pace_origin_ms = belt.belt_ms
        for _ in range(TARGET_LEAD_MS // 100):
            belt.pcm_bytes += PCM_CHUNK_BYTES
            self.assertEqual(belt.pace_sleep_s(now=t), 0.0)
        belt.pcm_bytes += PCM_CHUNK_BYTES
        self.assertAlmostEqual(belt.pace_sleep_s(now=t), 0.1, places=3)

        # Safety clamp: after a 10s Plex outage, re-anchors instead of bursting 10s
        t += 10.0
        belt.pcm_bytes += PCM_CHUNK_BYTES
        self.assertEqual(belt.pace_sleep_s(now=t), 0.0)
        self.assertEqual(belt.pace_t0, t)
        self.assertEqual(belt.pace_origin_ms, belt.belt_ms)
        for _ in range(TARGET_LEAD_MS // 100):
            belt.pcm_bytes += PCM_CHUNK_BYTES
            self.assertEqual(belt.pace_sleep_s(now=t), 0.0)
        belt.pcm_bytes += PCM_CHUNK_BYTES
        self.assertAlmostEqual(belt.pace_sleep_s(now=t), 0.1, places=3)

    def test_belt_idle_grace_keeps_decoder_active_across_brief_disconnect(self) -> None:
        from plexcast.streamer import AudioBelt, IDLE_GRACE_S

        belt = AudioBelt("192k")
        # Cold idle (no encoder, no listeners) -> False
        self.assertFalse(belt.is_within_grace(now=10.0))

        # Active listener records last_listener_at and returns True
        q: asyncio.Queue[tuple[int, bytes] | None] = asyncio.Queue()
        belt.subs.add(q)
        belt.enc = SimpleNamespace(returncode=None)  # type: ignore[assignment]
        self.assertTrue(belt.is_within_grace(now=10.0))
        self.assertEqual(belt.grace_remaining_s(now=10.0), 0.0)

        # Brief disconnect: stays within grace for < IDLE_GRACE_S while encoder is alive
        belt.subs.discard(q)
        self.assertTrue(belt.is_within_grace(now=10.0 + IDLE_GRACE_S - 0.5))
        self.assertAlmostEqual(belt.grace_remaining_s(now=10.0 + IDLE_GRACE_S - 0.5), 0.5, places=3)

        # Past IDLE_GRACE_S -> exits grace so producer tears down decoder & encoder
        self.assertFalse(belt.is_within_grace(now=10.0 + IDLE_GRACE_S))
        self.assertEqual(belt.grace_remaining_s(now=10.0 + IDLE_GRACE_S), 0.0)

        # No encoder -> never stays within grace without listeners
        belt.enc = None
        self.assertFalse(belt.is_within_grace(now=10.5))


class InsightsProviderTests(unittest.IsolatedAsyncioTestCase):
    def test_discovered_plugins_satisfy_contract(self) -> None:
        specs = all_registered_providers()
        names = [s.name for s in specs]
        self.assertGreaterEqual(len(specs), 4)
        for expected in ("gemini", "openrouter", "claude", "ollama"):
            self.assertIn(expected, names)
        for spec in specs:
            self.assertTrue(callable(getattr(spec.cls, "from_env", None)), f"{spec.name} missing from_env()")
            self.assertTrue(
                inspect.iscoroutinefunction(getattr(spec.cls, "generate", None)),
                f"{spec.name} missing async generate()",
            )

    def test_provider_resolution_modes_and_chains(self) -> None:
        self.assertEqual(
            resolve_insights_provider(Settings(insights_provider="auto"), env={}).name,
            "ollama",
        )
        self.assertEqual(
            [p.name for p in resolve_insights_providers(
                Settings(insights_provider="auto"),
                env={"GEMINI_API_KEY": "g", "OPEN_ROUTER_KEY": "o", "ANTHROPIC_API_KEY": "a"},
            )],
            ["gemini", "openrouter", "claude", "ollama"],
        )
        self.assertEqual(
            resolve_insights_provider(
                Settings(insights_provider="openrouter"),
                env={"GEMINI_API_KEY": "g", "OPEN_ROUTER_KEY": "o"},
            ).name,
            "openrouter",
        )
        self.assertEqual(
            resolve_insights_provider(
                Settings(insights_provider="anthropic"),
                env={"ANTHROPIC_API_KEY": "a"},
            ).name,
            "claude",
        )
        self.assertEqual(
            [p.name for p in resolve_insights_providers(
                Settings(insights_provider="claude,open_router,ollama"),
                env={"OPEN_ROUTER_KEY": "o", "ANTHROPIC_API_KEY": "a"},
            )],
            ["claude", "openrouter", "ollama"],
        )
        self.assertIsNone(resolve_insights_provider(Settings(insights_provider="gemini"), env={}))
        self.assertIsNone(resolve_insights_provider(Settings(insights_provider="none"), env={"GEMINI_API_KEY": "g"}))

    async def test_gemini_provider_calls_api_with_header_and_parses_bubbles(self) -> None:
        calls: list[dict[str, Any]] = []

        class _FakeHTTP:
            async def post(self, url: str, **kwargs: Any) -> Any:
                calls.append({"url": url, **kwargs})
                return SimpleNamespace(
                    status_code=200,
                    text="",
                    json=lambda: {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "text": '{"bubbles": ["Fact one.", "Fact two.", "Fact three."]}'
                                        }
                                    ]
                                }
                            }
                        ]
                    },
                )

        bubbles = await generate_vh1_bubbles(
            _FakeHTTP(),  # type: ignore[arg-type]
            Settings(insights_provider="gemini"),
            env={"GEMINI_API_KEY": "secret-key", "GEMINI_MODEL": "gemini-3.5-flash-lite"},
            title="Track",
            artist="Artist",
            album="Album",
            year=1999,
            studio="Label",
            genres=["Rock"],
            styles=[],
            fmt="FLAC",
            context="Bio",
        )
        self.assertEqual(bubbles, ["Fact one.", "Fact two.", "Fact three."])
        self.assertEqual(len(calls), 1)
        self.assertIn("/models/gemini-3.5-flash-lite:generateContent", calls[0]["url"])
        self.assertEqual(calls[0]["headers"]["x-goog-api-key"], "secret-key")
        self.assertEqual(calls[0]["json"]["generationConfig"]["responseMimeType"], "application/json")

    async def test_openrouter_claude_and_fallback_chain(self) -> None:
        calls: list[dict[str, Any]] = []

        class _FakeHTTP:
            async def post(self, url: str, **kwargs: Any) -> Any:
                calls.append({"url": url, **kwargs})
                if "generativelanguage" in url:
                    return SimpleNamespace(status_code=429, text="rate limited", json=lambda: {})
                if "openrouter.ai" in url:
                    return SimpleNamespace(
                        status_code=200,
                        text="",
                        json=lambda: {
                            "choices": [{"message": {"content": '{"bubbles": ["O1.", "O2.", "O3."]}'}}]
                        },
                    )
                return SimpleNamespace(
                    status_code=200,
                    text="",
                    json=lambda: {
                        "content": [{"type": "text", "text": '```json\n{"bubbles": ["C1.", "C2.", "C3."]}\n```'}]
                    },
                )

        common = dict(
            title="Track", artist="Artist", album="Album", year=1999,
            studio="Label", genres=["Rock"], styles=[], fmt="FLAC", context="Bio",
        )
        # Fallback chain: gemini 429s (retries once) -> automatically fails over to openrouter
        from unittest.mock import AsyncMock, patch
        with patch("plexcast.insights.gemini.asyncio.sleep", new=AsyncMock()):
            o_bubbles = await generate_vh1_bubbles(
                _FakeHTTP(),  # type: ignore[arg-type]
                Settings(insights_provider="gemini,openrouter"),
                env={"GEMINI_API_KEY": "g-key", "OPEN_ROUTER_KEY": "sk-or-test"},
                **common,
            )
        c_bubbles = await generate_vh1_bubbles(
            _FakeHTTP(),  # type: ignore[arg-type]
            Settings(insights_provider="claude"),
            env={"ANTHROPIC_API_KEY": "sk-ant"},
            **common,
        )
        self.assertEqual(o_bubbles, ["O1.", "O2.", "O3."])
        self.assertEqual(len(calls), 4)  # gemini (429 x2), openrouter (200), claude (200)
        self.assertEqual(calls[2]["headers"]["Authorization"], "Bearer sk-or-test")
        self.assertEqual(calls[2]["json"]["model"], "openrouter/free")
        self.assertEqual(c_bubbles, ["C1.", "C2.", "C3."])
        self.assertEqual(calls[3]["headers"]["x-api-key"], "sk-ant")
        self.assertEqual(calls[3]["headers"]["anthropic-version"], "2023-06-01")

    async def test_gemini_retries_once_on_503(self) -> None:
        attempts = 0

        class _FlakyHTTP:
            async def post(self, _url: str, **_kwargs: Any) -> Any:
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    return SimpleNamespace(status_code=503, text="high demand", json=lambda: {})
                return SimpleNamespace(
                    status_code=200,
                    text="",
                    json=lambda: {
                        "candidates": [{"content": {"parts": [{"text": '{"bubbles": ["R1.", "R2.", "R3."]}'}]}}]
                    },
                )

        from unittest.mock import AsyncMock, patch
        with patch("plexcast.insights.gemini.asyncio.sleep", new=AsyncMock()):
            bubbles = await generate_vh1_bubbles(
                _FlakyHTTP(),  # type: ignore[arg-type]
                Settings(insights_provider="gemini"),
                env={"GEMINI_API_KEY": "g-key"},
                title="Track",
                artist="Artist",
                album="Album",
                year=2020,
                studio="Label",
                genres=["Pop"],
                styles=[],
                fmt="MP3",
                context="",
            )
        self.assertEqual(attempts, 2)
        self.assertEqual(bubbles, ["R1.", "R2.", "R3."])

    async def test_insights_none_skips_http_and_uses_grounded_fallback(self) -> None:
        class _ExplodingHTTP:
            async def post(self, *_args: Any, **_kwargs: Any) -> Any:
                raise AssertionError("HTTP should not be called when insights_provider=none")

        bubbles = await generate_vh1_bubbles(
            _ExplodingHTTP(),  # type: ignore[arg-type]
            Settings(insights_provider="none"),
            env={"GEMINI_API_KEY": "g-key"},
            title="Track",
            artist="Artist",
            album="Album",
            year=2001,
            studio="Label",
            genres=["Jazz"],
            styles=[],
            fmt="FLAC",
            context="",
        )
        self.assertGreaterEqual(len(bubbles), 3)
        self.assertTrue(any("Album" in b for b in bubbles))


class ServerFftTests(unittest.IsolatedAsyncioTestCase):
    def test_fft_analyzer_packs_binary_frames_and_detects_tone(self) -> None:
        import math
        import struct
        from plexcast.fft import FRAME_BYTES, NUM_BARS, SAMPLE_RATE, WAVE_LEN, FftAnalyzer

        an = FftAnalyzer()
        # 100ms of silence -> zero bars and centered (128) stereo waveforms
        silent = an.analyze_pcm(b"\x00" * (4800 * 4), belt_ms=1000)
        self.assertEqual(len(silent), 2)
        self.assertTrue(all(len(f) == FRAME_BYTES for f in silent))
        ts0, ts1 = struct.unpack("<I", silent[0][:4])[0], struct.unpack("<I", silent[1][:4])[0]
        # 100ms chunk ending at belt_ms=1000 -> base_ms=900; N=1024 @ 48kHz midpoint = 10ms
        self.assertEqual(ts0, 910)
        self.assertEqual(ts1, 960)
        self.assertEqual(max(silent[1][4 : 4 + NUM_BARS]), 0)
        self.assertTrue(all(b == 128 for b in silent[1][4 + NUM_BARS :]))

        # 100ms of 1000 Hz stereo sine -> strong peak around bar 24 and active L/R waveform
        buf = bytearray()
        for i in range(4800):
            v = int(16000 * math.sin(2.0 * math.pi * 1000.0 * i / SAMPLE_RATE))
            buf += struct.pack("<hh", v, v)
        pcm = bytes(buf)
        for _ in range(4):
            frames = an.analyze_pcm(pcm, belt_ms=5000)
        bars = list(frames[-1][4 : 4 + NUM_BARS])
        peak_bar = max(range(NUM_BARS), key=lambda i: bars[i])
        self.assertGreater(bars[peak_bar], 150)
        self.assertTrue(20 <= peak_bar <= 28, f"Expected 1kHz peak near bar 24, got {peak_bar}")
        wave_l = list(frames[-1][4 + NUM_BARS : 4 + NUM_BARS + WAVE_LEN])
        self.assertGreater(max(wave_l) - min(wave_l), 80)

        an.reset()
        self.assertEqual(max(an.analyze_pcm(b"\x00" * (4800 * 4), belt_ms=200)[0][4 : 4 + NUM_BARS]), 0)

    async def test_client_hub_send_fft_is_opt_in_and_prunes_dead(self) -> None:
        from plexcast.streamer import ClientHub

        room = ClientHub()
        received: list[bytes] = []
        non_sub_received: list[bytes] = []

        class _GoodWS:
            def __init__(self, sink: list[bytes]) -> None:
                self.sink = sink

            async def send_bytes(self, data: bytes) -> None:
                self.sink.append(data)

        class _DeadWS:
            async def send_bytes(self, _data: bytes) -> None:
                raise RuntimeError("socket closed")

        sub = _GoodWS(received)
        other = _GoodWS(non_sub_received)
        dead = _DeadWS()
        room.clients.update({sub, other, dead})  # type: ignore[arg-type]
        room.fft_subs.update({sub, dead})  # type: ignore[arg-type]

        await room.send_fft([b"frame1", b"frame2"])

        self.assertEqual(received, [b"frame1", b"frame2"])
        self.assertEqual(non_sub_received, [])
        self.assertNotIn(dead, room.fft_subs)
        self.assertNotIn(dead, room.clients)

    def test_engine_js_interpolation_sync_offset_and_diag(self) -> None:
        if not shutil.which("node"):
            self.skipTest("Node.js not available")
        engine_js = STATIC_DIR / "js" / "visualizers" / "engine.js"
        diag_js = STATIC_DIR / "js" / "viz_diag.js"
        engine_probe = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');

const engineSrc = fs.readFileSync(process.argv[1], 'utf8');
const diagSrc = fs.readFileSync(process.argv[2], 'utf8');

function makeEnv(search) {
  const store = Object.create(null);
  const btn = { textContent: '0ms', classList: { toggled: false, toggle(cls, v) { this.toggled = !!v; } } };
  const sent = [];
  let now = 1000;
  const sandbox = {
    location: { search },
    URL,
    URLSearchParams,
    localStorage: { getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = String(v); } },
    document: {
      hidden: false,
      getElementById: id => (id === 'vizSyncBtn' ? btn : null),
      querySelectorAll: () => [],
      addEventListener: () => {},
    },
    window: { devicePixelRatio: 2, addEventListener: () => {} },
    navigator: { hardwareConcurrency: 4 },
    performance: { now: () => now },
    audio: { paused: false, currentTime: 1.05, readyState: 4, addEventListener: () => {} },
    wsSend: msg => sent.push(msg),
    showToast: () => {},
    DataView, ArrayBuffer, Uint8Array, Uint16Array, Float32Array, Set, Math, Object, Array, Number, String, Date,
    isFinite: Number.isFinite,
  };
  const ctx = vm.createContext(sandbox);
  vm.runInContext(engineSrc, ctx, { filename: 'engine.js' });
  return { sandbox, ctx, store, btn, sent, setNow: (t) => { now = t; } };
}

function makeFrame(beltMs, barVal, waveVal) {
  const buf = new ArrayBuffer(4 + 48 + 256 * 2);
  new DataView(buf).setUint32(0, beltMs, true);
  const bytes = new Uint8Array(buf);
  bytes.fill(barVal, 4, 52);
  bytes.fill(waveVal, 52, 564);
  return buf;
}

// 1. Standalone engine without viz_diag.js (no telemetry globals leaked)
{
  const env = makeEnv('?fft=1');
  const vizCtx = vm.runInContext('vizCtx', env.ctx);
  assert.strictEqual(vm.runInContext('typeof vizProf', env.ctx), 'undefined');
  assert.strictEqual(typeof env.sandbox.window.PlexCastVizEngine, 'object');

  // Feed two bracketing frames at 1000ms (val=40) and 1100ms (val=140); speaker is at 1050ms -> expect 90
  env.sandbox.onServerFftFrame(makeFrame(1000, 40, 100));
  env.sandbox.onServerFftFrame(makeFrame(1100, 140, 200));
  env.sandbox.sampleFreqBars();
  assert.strictEqual(vizCtx.bars[0], 90);
  assert.strictEqual(vizCtx.bars[47], 90);

  // Wave snaps to nearest frame without crossfading
  env.sandbox.audio.currentTime = 1.02;
  env.sandbox.sampleWave();
  assert.strictEqual(vizCtx.wave[0], 100);
  env.sandbox.audio.currentTime = 1.08;
  env.sandbox.sampleWave();
  assert.strictEqual(vizCtx.wave[0], 200);

  // Sync offset button cycles and shifts targetMs
  env.sandbox.cycleVizSyncOffset();
  assert.strictEqual(env.btn.textContent, '+50ms');
  assert.strictEqual(env.btn.classList.toggled, true);
  assert.strictEqual(env.store.plexcast_viz_offset_ms, '50');
  env.sandbox.audio.currentTime = 1.10;
  env.sandbox.sampleFreqBars();
  assert.strictEqual(vizCtx.bars[0], 90);

  // Loading viz_diag.js without diag=1 leaves it dormant (no auto-attach)
  vm.runInContext(diagSrc, env.ctx, { filename: 'viz_diag.js' });
  assert.strictEqual(env.sandbox.window.PlexCastVizDiag.snapshot(), null);
}

// 2. Opt-in ?diag=1 auto-attaches, wraps sampling cleanly, records metrics, flushes, and detaches
{
  const env = makeEnv('?fft=1&diag=1');
  const engine = env.sandbox.window.PlexCastVizEngine;
  const origSampleBars = engine.vizCtx.sampleBars;
  vm.runInContext(diagSrc, env.ctx, { filename: 'viz_diag.js' });
  assert.notStrictEqual(engine.vizCtx.sampleBars, origSampleBars);

  // Capture observer installed by auto-attach
  let capturedObs = null;
  const origSetObs = engine.setObserver;
  engine.setObserver = (obs) => { capturedObs = obs; origSetObs(obs); };
  const handle = env.sandbox.window.PlexCastVizDiag.attach(engine);
  assert.ok(capturedObs);

  const plugin = { draw: (v) => { v.sampleBars(); } };
  handle.reset(1000);
  // Frame 1: bar=40
  env.sandbox.onServerFftFrame(makeFrame(1000, 40, 100));
  env.sandbox.onServerFftFrame(makeFrame(1100, 40, 100));
  env.setNow(1002);
  capturedObs.onRaf(1000, true);
  capturedObs.runDraw(plugin, engine.vizCtx, true);
  // Frame 2: unchanged signature
  env.setNow(1054);
  capturedObs.onRaf(1050, true);
  capturedObs.runDraw(plugin, engine.vizCtx, true);
  // Frame 3: changed signature (bar=140 at 1200/1300ms), dt=101ms -> jank
  env.sandbox.audio.currentTime = 1.25;
  env.sandbox.onServerFftFrame(makeFrame(1200, 140, 100));
  env.sandbox.onServerFftFrame(makeFrame(1300, 140, 100));
  env.setNow(1155);
  capturedObs.onRaf(1150, true);
  capturedObs.runDraw(plugin, engine.vizCtx, true);

  const diag = env.sandbox.window.PlexCastVizDiag.snapshot(2000);
  assert.strictEqual(diag.source, 'server_fft');
  assert.strictEqual(diag.dpr, 2);
  assert.strictEqual(diag.cores, 4);
  assert.strictEqual(diag.syncErrMs, 0);
  assert.strictEqual(diag.rafFps, 3.0);
  assert.strictEqual(diag.fps, 3.0);
  assert.strictEqual(diag.dataFps, 2.0);
  assert.strictEqual(diag.jankFrames, 1);
  assert.strictEqual(typeof diag.drawDtP95Ms, 'number');
  assert.strictEqual(typeof diag.rafDtP95Ms, 'number');
  assert.strictEqual(typeof diag.rafLagAvgMs, 'number');
  assert.strictEqual(typeof diag.desync, 'number');
  assert.strictEqual(typeof diag.gpu, 'string');

  // Verify flush sends viz_diag payload when MIN_FRAMES (10) reached
  for (let i = 0; i < 8; i++) {
    env.setNow(1200 + i * 42);
    capturedObs.onRaf(1198 + i * 42, true);
    capturedObs.runDraw(plugin, engine.vizCtx, true);
  }
  handle.flush(2000);
  assert.strictEqual(env.sent.length, 1);
  assert.strictEqual(env.sent[0].type, 'viz_diag');

  // Verify detach restores original sampleBars
  handle.detach();
  assert.strictEqual(engine.vizCtx.sampleBars, origSampleBars);
  assert.strictEqual(env.sandbox.window.PlexCastVizDiag.snapshot(), null);
}

// 3. YouTube redirect retains existing query string while adding fft=1
{
  const ytTarget = new URL('https://host/car/player?diag=1&token=abc');
  ytTarget.searchParams.set('fft', '1');
  assert.strictEqual(ytTarget.searchParams.get('diag'), '1');
  assert.strictEqual(ytTarget.searchParams.get('token'), 'abc');
  assert.strictEqual(ytTarget.searchParams.get('fft'), '1');
}

console.log('ENGINE_PROBE_OK');
"""
        res = subprocess.run(["node", "-e", engine_probe, str(engine_js), str(diag_js)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"engine.js VM check failed:\n{res.stderr}")
        self.assertIn("ENGINE_PROBE_OK", res.stdout)


class DjVoiceoverTests(unittest.IsolatedAsyncioTestCase):
    def test_voice_style_catalog_and_prompt_generation(self) -> None:
        from plexcast.dj import (
            DJ_VOICE_STYLES,
            build_director_prompt,
            build_tts_payload,
            fallback_spoken_line,
            normalize_voice_style,
        )

        self.assertEqual(
            set(DJ_VOICE_STYLES.keys()),
            {"male_deep", "male_quippy", "female_smoky", "female_chipper"},
        )
        self.assertEqual(normalize_voice_style("off"), "off")
        self.assertEqual(normalize_voice_style("female_smoky"), "female_smoky")
        self.assertEqual(normalize_voice_style("unknown"), "male_deep")

        p_default = build_director_prompt("Coffee stop ahead!", "Remote", "male_deep")
        self.assertIn("Coffee stop ahead!", p_default)
        self.assertNotIn("Sender: Remote", p_default)
        self.assertEqual(fallback_spoken_line("Coffee stop ahead!", "Remote"), "Coffee stop ahead!")

        p_named = build_director_prompt("Happy birthday!", "Alex", "female_chipper")
        self.assertIn("Sender: Alex", p_named)
        self.assertIn("Happy birthday!", p_named)
        self.assertEqual(
            fallback_spoken_line("Happy birthday!", "Alex"),
            "Shoutout from Alex! <short pause> Happy birthday!",
        )

        # Gemini 3.8 payload separates verbatim text from speechMetadata.style and uses voiceConfig.voice
        for m38 in ("gemini-3.8-flash-lite-tts", "gemini-3.8-flash-tts"):
            p38 = build_tts_payload(m38, "Aoede", "Hey <short pause> drive safe!", "warm, smoky")
            part38 = p38["contents"][0]["parts"][0]
            self.assertEqual(part38["text"], "Hey <short pause> drive safe!")
            self.assertEqual(part38["speechMetadata"], {"style": "warm, smoky"})
            self.assertEqual(p38["generationConfig"]["speechConfig"]["voiceConfig"], {"voice": "Aoede"})

        # Pre-3.8 models strip inline tags and use prebuiltVoiceConfig
        for m_old in ("gemini-3.1-flash-tts-preview", "gemini-2.5-flash-preview-tts"):
            p_old = build_tts_payload(m_old, "Aoede", "Hey <short pause> drive safe!", "warm, smoky")
            part_old = p_old["contents"][0]["parts"][0]
            self.assertNotIn("<short pause>", part_old["text"])
            self.assertNotIn("speechMetadata", part_old)
            self.assertEqual(
                p_old["generationConfig"]["speechConfig"]["voiceConfig"],
                {"prebuiltVoiceConfig": {"voiceName": "Aoede"}},
            )

    def test_trim_and_normalize_pcm_trims_silence_and_normalizes_peak(self) -> None:
        from array import array
        from plexcast.dj import trim_and_normalize_pcm

        lead = [0, 0] * 12000      # 250ms silence
        tone = [1000, -1000] * 4800  # 100ms quiet tone
        tail = [0, 0] * 12000      # 250ms silence
        raw = array("h", lead + tone + tail).tobytes()

        out = trim_and_normalize_pcm(raw)
        self.assertTrue(out)
        # Expect ~100ms + 40ms pad each side = ~180ms (8640 stereo frames * 4 = 34560 bytes)
        self.assertLess(len(out), len(raw))
        self.assertGreater(len(out), 4800 * 4)
        samples = array("h")
        samples.frombytes(out)
        peak = max(abs(x) for x in samples)
        self.assertGreater(peak, 3500)  # normalized upward (clamped at 4x = 4000)

    def test_voiceover_mixer_idle_passthrough_and_ducking_envelope(self) -> None:
        from array import array
        from plexcast.dj import (
            DUCK_GAIN,
            FADE_DOWN_FRAMES,
            FADE_UP_FRAMES,
            HOLD_TAIL_FRAMES,
            INTER_CLIP_GAP_FRAMES,
            VoiceoverMixer,
        )

        mixer = VoiceoverMixer()
        music_100ms = array("h", [10000, 10000] * 4800).tobytes()
        # Idle fast path returns exact bytes object
        self.assertIs(mixer.mix(music_100ms), music_100ms)

        clip_a = array("h", [5000, -5000] * 2400).tobytes()   # 50ms voice
        clip_b = array("h", [4000, 4000] * 2400).tobytes()    # 50ms voice
        mixer.enqueue(clip_a)
        mixer.enqueue(clip_b)

        # Feed enough music to cover fade-down + clip A + gap + clip B + hold + fade-up
        total_frames = FADE_DOWN_FRAMES + 2400 + INTER_CLIP_GAP_FRAMES + 2400 + HOLD_TAIL_FRAMES + FADE_UP_FRAMES + 4800
        music = array("h", [10000, 10000] * total_frames).tobytes()
        out_bytes = mixer.mix(music)
        out = array("h")
        out.frombytes(out_bytes)

        # Start is near 10000, end returns to 10000
        self.assertGreater(out[0], 9900)
        self.assertEqual(out[-1], 10000)

        # Gap between clip A and clip B stays ducked (no pumping back to 1.0)
        gap_mid_frame = FADE_DOWN_FRAMES + 2400 + INTER_CLIP_GAP_FRAMES // 2
        expected_ducked = int(10000 * DUCK_GAIN)
        self.assertAlmostEqual(out[gap_mid_frame * 2], expected_ducked, delta=10)

        # During clip A, voice is mixed cleanly without wraparound
        speak_frame = FADE_DOWN_FRAMES + 100
        self.assertGreater(out[speak_frame * 2], expected_ducked + 3000)
        self.assertLess(out[speak_frame * 2 + 1], 0)
        self.assertEqual(mixer._state, "idle")

    async def test_synthesize_dj_shoutout_payload_and_fallback(self) -> None:
        import base64
        import json as _json
        import os
        from unittest.mock import patch
        from plexcast import dj

        expected_order = [
            "gemini-3.8-flash-lite-tts",
            "gemini-3.8-flash-tts",
            "gemini-3.1-flash-tts-preview",
            "gemini-2.5-flash-preview-tts",
        ]
        self.assertEqual(dj.DEFAULT_TTS_MODEL, expected_order[0])
        self.assertEqual(list(dj.FALLBACK_TTS_MODELS), expected_order[1:])
        audio_b64 = base64.b64encode(b"\x00\x00" * 100).decode("ascii")

        def _make_dir_resp(style: str, text: str):
            return SimpleNamespace(
                status_code=200,
                text="",
                json=lambda: {
                    "candidates": [
                        {"content": {"parts": [{"text": _json.dumps({"style": style, "text": text})}]}}
                    ]
                },
            )

        def _make_ok_resp(mime: str = "audio/wav"):
            return SimpleNamespace(
                status_code=200,
                text="",
                json=lambda: {
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {"parts": [{"inlineData": {"mimeType": mime, "data": audio_b64}}]},
                        }
                    ]
                },
            )

        async def _fake_decode(raw: bytes, mime: str) -> bytes:
            return b"\x01\x00\x01\x00" * 48

        # Case 1: Director ok -> 3.8-lite empty 200 -> 3.8-flash 429 -> 3.1 timeout -> 2.5 ok
        calls_chain: list[tuple[str, dict[str, Any]]] = []

        class _ChainHTTP:
            async def post(self, url: str, headers: dict[str, Any], json: dict[str, Any], timeout: float):
                calls_chain.append((url, json))
                if len(calls_chain) == 1:
                    return _make_dir_resp("warm, smoky, slow", "Hey Sam! <short pause> Nice drive!")
                if len(calls_chain) == 2:
                    return SimpleNamespace(
                        status_code=200,
                        text="",
                        json=lambda: {"candidates": [{"finishReason": "OTHER", "content": {"parts": []}}]},
                    )
                if len(calls_chain) == 3:
                    return SimpleNamespace(status_code=429, text="quota", json=lambda: {})
                if len(calls_chain) == 4:
                    raise TimeoutError("timed out")
                return _make_ok_resp()

        # Case 2: All TTS models return 429 -> (None, "rate_limited")
        class _AllRateLimitedHTTP:
            async def post(self, url: str, headers: dict[str, Any], json: dict[str, Any], timeout: float):
                if "generateContent" in url and dj.DEFAULT_DIRECTOR_MODEL in url:
                    return _make_dir_resp("warm, smoky", "Hi!")
                return SimpleNamespace(status_code=429, text="quota", json=lambda: {})

        # Case 3: All TTS models time out -> (None, "timeout")
        class _AllTimeoutHTTP:
            async def post(self, url: str, headers: dict[str, Any], json: dict[str, Any], timeout: float):
                if dj.DEFAULT_DIRECTOR_MODEL in url:
                    raise RuntimeError("director down")
                raise TimeoutError("timed out")

        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}), patch.object(dj, "decode_to_belt_pcm", _fake_decode):
            pcm1, reason1 = await dj.synthesize_dj_shoutout(
                _ChainHTTP(),  # type: ignore[arg-type]
                Settings(),
                text="Nice drive!",
                sender="Sam",
                voice_style="female_smoky",
            )
            pcm2, reason2 = await dj.synthesize_dj_shoutout(
                _AllRateLimitedHTTP(),  # type: ignore[arg-type]
                Settings(),
                text="Nice drive!",
                sender="Sam",
                voice_style="female_smoky",
            )
            pcm3, reason3 = await dj.synthesize_dj_shoutout(
                _AllTimeoutHTTP(),  # type: ignore[arg-type]
                Settings(),
                text="Nice drive!",
                sender="Sam",
                voice_style="female_smoky",
            )

        self.assertEqual((pcm1, reason1), (b"\x01\x00\x01\x00" * 48, ""))
        self.assertEqual((pcm2, reason2), (None, "rate_limited"))
        self.assertEqual((pcm3, reason3), (None, "timeout"))

        # Verify exact model order across the chain
        self.assertEqual(len(calls_chain), 5)
        self.assertIn(f"{dj.DEFAULT_DIRECTOR_MODEL}:generateContent", calls_chain[0][0])
        for idx, model in enumerate(expected_order, start=1):
            self.assertIn(f"{model}:generateContent", calls_chain[idx][0])
        self.assertEqual(
            calls_chain[1][1]["contents"][0]["parts"][0]["speechMetadata"],
            {"style": "warm, smoky, slow"},
        )
        self.assertEqual(
            calls_chain[2][1]["contents"][0]["parts"][0]["speechMetadata"],
            {"style": "warm, smoky, slow"},
        )
        self.assertNotIn("<short pause>", calls_chain[3][1]["contents"][0]["parts"][0]["text"])
        self.assertNotIn("<short pause>", calls_chain[4][1]["contents"][0]["parts"][0]["text"])


if __name__ == "__main__":
    unittest.main()

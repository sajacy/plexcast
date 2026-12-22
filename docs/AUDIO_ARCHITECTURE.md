# PlexCast Audio Architecture & State Machine

Technical reference for PlexCast's backend/frontend audio architecture (`exp/fmp4-aac` branch), exact state variables and wire layouts, UML-style sequence diagrams, and a worked toy walkthrough tracing every field from `T0` through `T6`.

> **Source files documented:**
> - Backend: [streamer.py](../plexcast/streamer.py), [media.py](../plexcast/routes/media.py), [control.py](../plexcast/routes/control.py), [dj.py](../plexcast/dj.py), [fft.py](../plexcast/fft.py)
> - Frontend: [player.js](../static/js/player.js), [stream_sync.js](../static/js/stream_sync.js), [engine.js](../static/js/visualizers/engine.js)

---

## 1. Mental Model, Functional Areas & Key Terms

Before diving into wire formats and state tables, think of PlexCast as **one shared radio station running inside your server**: one song plays at a time on a continuous broadcast conveyor belt, and every phone, dashboard, and TV tunes into that same station.

### 1.1 Abstracted Functional Areas

PlexCast splits audio delivery into five logical layers — three on the server and two in the browser:

```text
  SERVER
  +------------------------------------------------------------------------------------+
  | 1. Deck & Room (Control Plane)                                                     |
  |    Owns "what should play next" (current song, queue, history, playing/paused).    |
  |    Coordinates concurrent edits and broadcasts JSON state snapshots to browsers.   |
  +-----------------------------------------+------------------------------------------+
                                            | starts / swaps / stops decoding
                                            v
  +------------------------------------------------------------------------------------+
  | 2. Decode, Mix & Analyze (PCM Pipeline)                                            |
  |    Turns any Plex audio file (FLAC/MP3/M4A) into uniform 48kHz stereo raw audio    |
  |    (PCM), optionally ducks music to mix a DJ shoutout, and computes FFT bars.      |
  +-----------------------------------------+------------------------------------------+
                                            | continuous raw PCM stream
                                            v
  +------------------------------------------------------------------------------------+
  | 3. Continuous Audio Belt (Media Broadcast)                                         |
  |    One persistent AAC encoder turns PCM into 500ms streamable MP4 fragments on a   |
  |    running clock and keeps the last ~20s in memory for drop-proof reconnects.      |
  +-----------------------------------------+------------------------------------------+
                                            | HTTP chunked fMP4/AAC  (+ optional WS FFT)
  BROWSER                                   v
  +------------------------------------------------------------------------------------+
  | 4. MSE Receiver (Client Transport)                                                 |
  |    Fetches fragments, feeds them to <audio> via Media Source Extensions (MSE),     |
  |    reconnects invisibly on network drops, and trims old audio to bound memory.     |
  +-----------------------------------------+------------------------------------------+
                                            | plays at strict 1.0x
                                            v
  +------------------------------------------------------------------------------------+
  | 5. Player UI, Car Controls & Visualizers (Presentation)                            |
  |    Shows song progress ("1:23 / 3:45"), binds steering-wheel MediaSession buttons, |
  |    and renders 24 FPS Canvas visualizers synced to the sound coming out.           |
  +------------------------------------------------------------------------------------+
```

### 1.2 Key Terms & How They Relate

| Term | Code Identifier | Plain-English Meaning |
|---|---|---|
| **Deck** | `HubState.data` | The shared "DJ turntable" state: active song (`current_track` or one-shot `override_track`), upcoming `queue`, played `history`, `playing` flag, and clock fields. Every browser displays this same deck. |
| **Locks** | `HubState.lock()` & `queue_rev` | Two safeguards against simultaneous remote/car taps racing each other. `HubState.lock()` is an `asyncio.Lock` mutex ensuring only one server state change runs at a time. `queue_rev` is an optimistic concurrency counter: remote queue edits (remove/clear) must include the `queue_rev` the phone last saw, or the server rejects the stale edit (`409`). |
| **Belt & `belt_ms`** | `AudioBelt`, `AudioBelt.belt_ms` | The continuous live audio broadcast conveyor belt running through one persistent `ffmpeg` AAC encoder. `belt_ms` is its **monotonic millisecond odometer** (`0, 100, 200, ...`): it keeps counting upward across song endings, skips, seeks, and DJ shoutouts, resetting to `0` only when the encoder itself is stopped and restarted. |
| **ISO BMFF / fMP4** | `audio/mp4; codecs="mp4a.40.2"` | *ISO Base Media File Format* (the container standard behind MP4), specifically **fragmented MP4 (fMP4)**. Normal MP4 files store metadata at the end so they can't be live-streamed; fMP4 sends one tiny setup header (`ftyp+moov`, cached in `belt.header`) followed by independent, self-contained chunks (`moof+mdat`) that MSE can append on the fly. |
| **`frag_duration`** | `-frag_duration 500000` | An `ffmpeg` flag (in **microseconds**, so `500000` = **`500 ms`**) telling the encoder to seal and emit a playable `moof+mdat` fragment every half second — balancing low start/skip latency against container overhead. |
| **`tfdt`** | `_extract_tfdt_ms()` | *Track Fragment Decode Time* — a timestamp inside each `moof` header (measured in 48 kHz samples) that marks exactly where that 500 ms fragment sits on the belt clock. Both server reconnects (`?since_ms=`) and MSE's `SourceBuffer` rely on `tfdt` to stitch chunks together without gaps or drift. |
| **Hard Reset** | `bump_stream()` / `stream_gen` | **Stops and rebuilds the entire belt from `0.0s`**: kills both the decoder and the persistent AAC encoder, clears the fragment ring/header, bumps `stream_gen`, and closes existing HTTP listeners. Used when pausing/stopping or after idle timeout (`IDLE_GRACE_S = 5s`). |
| **Soft Track Switch & Cut** | `switch_track()` / `track_gen` / `cut_stream_ms` | **Changes the song without stopping the belt**: kills *only* the Plex decoder, spawns the new song's decoder into the **same** live AAC encoder, keeps `stream_gen` unchanged, bumps `track_gen`, and records `cut_stream_ms` (the exact belt timestamp where the new song begins). On the client, that timestamp is the **cut** — `stream_sync.js` jumps `audio.currentTime` directly to `cut_stream_ms` once buffered, without pausing `<audio>`, so minimized Tesla tabs keep `MediaSession` audio focus. |
| **Track Origin** | `track_start_stream_ms` | The belt timestamp that corresponds to `0:00` of the current song (`belt_ms - track_offset_ms`). Lets the UI turn the ever-growing belt clock into a song clock: `song_pos_ms = audio.currentTime * 1000 - track_start_stream_ms`. When you seek forward mid-song, this origin shifts backward — and can legitimately be **negative**. |
| **Target Lead & Smoothness Cushion** | `TARGET_LEAD_MS` (`4000ms`) | A belt-wide pacing clock (`pace_t0`, `pace_origin_ms`) keeps `AudioBelt` `~4.0s` ahead of real-time across **all** tracks, refilling automatically after song swaps and soft cuts (with a safety clamp after long stalls so it never bursts more than `4.0s`). |
| **Sliding Window & Eviction** | `SourceBuffer`, `KEEP_BEHIND_S` (`12s`) | Because the belt can run for hours, the browser keeps only recent history (`12s` behind `audio.currentTime`) and periodically deletes older audio (`sb.remove(0, evictTo)`) so memory stays flat. |

### How the Concepts Connect

```text
  [Deck + Lock]  (HubState.data, asyncio.Lock, queue_rev)
        |
        +--- pause / stop / idle -----> bump_stream()  --> stream_gen++   (NEW belt @ 0.0s)
        |
        +--- next / prev / seek ------> switch_track() --> track_gen++    (SAME belt)
                                                       --> cut_stream_ms  (where new song starts)
                                                       --> track_start_stream_ms (origin for 0:00)
        |
        v
  [AudioBelt]  (persistent AAC encoder, monotonic belt_ms odometer)
        |  emits ISO BMFF / fMP4 every frag_duration = 500ms
        |  each fragment stamped with tfdt (exact belt ms)
        v
  [HTTP /car/stream/live.mp4?g=<stream_gen>&since_ms=<last_tfdt_ms>]
        |  server returns 409 if g != stream_gen (prevents mixing two belts!)
        v
  [Browser SourceBuffer Sliding Window]  (keeps 12s behind, plays at 1.0x, leaps to cut_stream_ms)
        |
        v
  [UI Song Clock]  song_pos_ms = (audio.currentTime * 1000) - track_start_stream_ms
```

---

## 2. High-Level Architecture

PlexCast separates **control & metadata** (WebSocket JSON + REST) from **continuous media** (chunked ISO BMFF fragmented MP4 carrying AAC-LC audio over HTTP) and **opt-in visualization frames** (compact binary WebSocket messages stamped with the same monotonic belt clock).

```text
+======================================================================================+
|                                 PLEXCAST BACKEND                                     |
|                                                                                      |
|  [CONTROL & METADATA PLANE]                                                          |
|   REST /car/api/*  (play, control, shoutout, queue/remove, queue/clear)              |
|   WS   /car/ws     <-- JSON {control, play, now_playing, fft_sub, player_error}      |
|                    --> JSON {state, heartbeat, shoutout}                             |
|         |                                                                            |
|         v                                                                            |
|   +------------------------------------------+                                       |
|   | HubState  (deck, queue, history, locks)  |                                       |
|   |   room: ClientHub (clients/players/fft)  |                                       |
|   +------------------------------------------+                                       |
|         |  starts/kills decoder on track switch (keeps AudioBelt.enc alive!)         |
|         v                                                                            |
|  [MEDIA PLANE]                                                                       |
|   Plex HTTP ---> [Decoder ffmpeg] ---> 48kHz s16le stereo PCM (19,200 B / 100ms)     |
|                                             |                                        |
|                                             v                                        |
|                                  [VoiceoverMixer (NumPy)]                            |
|                                  (idle zero-copy OR duck/mix DJ PCM)                 |
|                                        |               |                             |
|                 (if room.has_fft_subs) |               | mixed PCM                   |
|                                        v               v                             |
|                         [FftAnalyzer (NumPy)]   [AudioBelt ffmpeg]                   |
|                         rfft N=1024 -> 2x/100ms aac_low 192k, fMP4                   |
|                         564 B binary frame      frag_duration=500ms                  |
|                                |                       |                             |
|                                |                       v                             |
|                                |                [ISO BMFF Parser]                    |
|                                |                 ftyp+moov -> belt.header            |
|                                |                 moof+mdat -> (tfdt_ms, frag)        |
|                                |                       |                             |
|                                |                       v                             |
|                                |                [belt.ring: deque(maxlen=40)]        |
|                                |                 ~20s sliding window + subs[]        |
|                                |                       |                             |
+================================|=======================|=============================+
                                 | WS binary (20 FPS)    | HTTP GET /car/stream/live.mp4
                                 | [belt_ms|bars|L|R]    |   ?g=<gen>&since_ms=<ms>&t=<ts>
                                 v                       v
+======================================================================================+
|                           FRONTEND (Tesla / Kiosk / Desktop)                         |
|                                                                                      |
|   [player.js]  <--- state / heartbeat / shoutout (WS JSON)                           |
|       |  curStreamGen, curTrackGen, trackStartStreamMs, stateBaseOffsetMs            |
|       v                                                                              |
|   [stream_sync.js : createLiveStream()]                                              |
|       pumpStream() ---> fetch() ReadableStream ---> pending[] (HI=16 / LO=8)         |
|                                                          |                           |
|                                                          v                           |
|                                  planBufferAction() --> SourceBuffer(mode="segments")|
|                                  (1) join  (2) cut      sb.appendBuffer() / remove() |
|                                  (3) stranded (4) gap            |                   |
|                                  (5) evict [0..t-12s]            v                   |
|                                                           <audio> @ 1.0x             |
|                                                          /      |       \            |
|                             navigator.mediaSession  <---+       |        +--> speaker|
|                             (wheel next/prev/meta)              v                    |
|                                                      [visualizers/engine.js]         |
|                                                       - local Web Audio + delay ring |
|                                                       - OR serverFft queue (maxlen=140|
|                                                         bracketed by audio.currentTime|
|                                                                 |                    |
|                                                                 v                    |
|                                                       Canvas 2D @ 24 FPS (11 modes)  |
+======================================================================================+
```

### Core Design Invariants

1. **Two Clocks — Belt Clock vs. Track Clock:**
   - **Monotonic Belt Clock** (`AudioBelt.belt_ms` on server, `audio.currentTime * 1000` on client): counts continuously from `0` for the entire lifetime of the persistent `AudioBelt.enc` `ffmpeg` process, across track ends, soft skips, seeks, and DJ shoutovers.
   - **Track Clock** (`song_pos_ms`): derived strictly by subtracting the track's origin on the belt:
     ```text
     song_pos_ms = (audio.currentTime * 1000) - track_start_stream_ms
     ```
     Because `track_start_stream_ms = belt_ms - track_offset_ms`, a mid-track seek simply moves this origin backward (and it **can be negative** — see `T4` in Section 5).

2. **Two Generations — Hard Reset vs. Soft Track Switch:**
   - `stream_gen` (`?g=<gen>`): bumps **only** when `AudioBelt.enc` is torn down and restarted from `0.0s` (pause/stop, `IDLE_GRACE_S` shutdown, or fatal reset). Protects in-place reconnects with **`HTTP 409 Conflict`**.
   - `track_gen` + `cut_stream_ms`: bumps on soft transitions (`next`, `prev`, `seek`, `queue_pick`, `play_now`, playing `override`) while keeping `AudioBelt.enc` and `/car/stream/live.mp4` continuously open so minimized Tesla browsers never pause `<audio>` or drop `MediaSession` audio focus.

3. **Strict `1.0×` Natural Playback:**
   - `stream_sync.js` **never** alters `audio.playbackRate` and **never** skips forward to chase latency. Extra buffer ahead of `audio.currentTime` is pure smoothness cushion; buffering/waiting beats pitch warp, glitches, or replays.

---

## 3. State & Data-Structure Reference

### 3.1 Backend: `HubState.data` ([streamer.py](../plexcast/streamer.py#L318-L339))

Serialized verbatim in `{"type": "state", "state": HubState.data}` over `/car/ws` and `GET /car/state`.

| Field | Type | Initial | Purpose / Mutation Rule |
|---|---|---|---|
| `stream_gen` | `int` | `0` | Hard encoder timeline ID. Incremented by `bump_stream()` and idle shutdown (`IDLE_GRACE_S`). |
| `track_gen` | `int` | `0` | Track/cut version ID. Incremented on every `bump_stream()`, `switch_track()`, and natural track advance. |
| `cut_stream_ms` | `int \| None` | `None` | Belt timestamp where a soft switch (`switch_track()`) begins; `None` after hard reset or natural advance. |
| `stream_audio_ms` | `int` | `0` | Latest `AudioBelt.belt_ms` returned by `write_pcm()`. Reset to `0` on `bump_stream()` / encoder stop. |
| `track_start_stream_ms` | `int` | `0` | Belt timestamp corresponding to `0:00` of the active track (`belt_ms - track_offset_ms`). Can be negative after seeking forward. |
| `track_offset_ms` | `int` | `0` | Last committed track position in ms (at `track_started_at`). |
| `track_started_at` | `float` | `0.0` | Unix epoch seconds (`time.time()`) when `track_offset_ms` was anchored; `0.0` when paused. |
| `playing` | `bool` | `False` | Desired deck transport state. |
| `current_track` | `dict \| None` | loaded / `None` | Base deck track (persisted in `queue.json`). |
| `override_track` | `dict \| None` | `None` | Temporary one-shot track (e.g. History click); leaves `current_track` + `queue` intact. |
| `queue` | `list[dict]` | loaded / `[]` | Upcoming tracks (`MAX_QUEUE = 500`, persisted in `queue.json`). |
| `history` | `list[dict]` | loaded / `[]` | Played tracks (`MAX_HISTORY = 100`, persisted in `history.json`). |
| `current_index` | `int` | `0` | Legacy carousel index (always `0` on modern queue mutations). |
| `queue_rev` | `int` | `0` | Optimistic concurrency revision bumped on every queue mutation (`propose_remove_queue_item` / `propose_clear_queue`). |
| `carousel` | `list[dict]` | `[]` | Up to 18 tracks for display (`[cur] + queue[:17]`). |
| `player_connected` | `bool` | `False` | True when `len(room.players) > 0`. |
| `status_text` | `str` | `"Ready"` | Human-readable status line. |
| `updated_at` | `float` | `time.time()` | Epoch updated on `broadcast()` and `switch_track()`. |
| `server_now` | `float` | (set on send) | Added inside `broadcast()` so clients compute elapsed deltas without clock-skew drift. |

Heartbeat payload ([streamer.py](../plexcast/streamer.py#L532-L549)) emitted every `7.5s` (and on chunk 0 of each track):

```json
{
  "type": "heartbeat",
  "track_id": "101",
  "position_ms": 20000,
  "duration_ms": 180000,
  "stream_gen": 1,
  "stream_audio_ms": 22000,
  "track_start_stream_ms": 0,
  "playing": true,
  "server_now": 1797906020.41
}
```

### 3.2 Backend: `AudioBelt` & `ClientHub` ([streamer.py](../plexcast/streamer.py#L64-L160))

| Container | Field | Type | Meaning |
|---|---|---|---|
| `AudioBelt` | `bitrate` | `str` | AAC-LC target bitrate (`STREAM_BITRATE`, default `"192k"`). |
| `AudioBelt` | `enc` | `Process \| None` | Persistent `ffmpeg` encoding `s16le 48kHz 2ch` → fMP4/AAC-LC. |
| `AudioBelt` | `reader_task` | `Task \| None` | Runs `read_fragments(enc)` splitting stdout into ISO BMFF boxes. |
| `AudioBelt` | `header` | `bytes` | Cached `ftyp + moov` init segment sent once to fresh joins (`since_ms < 0`). |
| `AudioBelt` | `ring` | `deque[(tfdt_ms, frag)]` | `maxlen=40` (~20s of 500ms fragments) for seamless `?since_ms=` reconnects. |
| `AudioBelt` | `subs` | `set[Queue[(int, bytes) \| None]]` | One `asyncio.Queue(maxsize=48)` per HTTP stream client. `None` = EOF sentinel. |
| `AudioBelt` | `pace_t0` / `pace_origin_ms` | `None` / `0` | Belt-wide pacing anchor keeping `TARGET_LEAD_MS` (`4000ms`) ahead of real-time across tracks; cleared on `reset_nowait()`, `stop()`, and soft `switch_track()`. |
| `AudioBelt` | `last_listener_at` | `0.0` | Monotonic timestamp of last active listener; keeps **both** decoder and encoder alive for `IDLE_GRACE_S` (`5.0s`) across brief reconnects. |
| `AudioBelt` | `pcm_bytes` | `int` | Total PCM bytes written since encoder start. |
| `AudioBelt` | `belt_ms` *(prop)* | `int` | `int((pcm_bytes * 1000) / 192000.0)` — monotonic belt clock. |
| `ClientHub` | `clients` | `set[WebSocket]` | All connected WS sockets (players + remotes). |
| `ClientHub` | `players` | `set[WebSocket]` | Sockets connected with `?role=player`. |
| `ClientHub` | `fft_subs` | `set[WebSocket]` | Opt-in sockets subscribed to 564 B binary FFT frames (`?fft=1` or `fft_sub`). |

### 3.3 Backend: ISO BMFF Stream & Binary FFT Wire Layouts

**Live fMP4/AAC-LC HTTP stream (`/car/stream/live.mp4`):**

```text
Fresh join (since_ms < 0):
  [ ftyp ][ moov ]   [ moof(tfdt=20.0s) | mdat ] [ moof(tfdt=20.5s) | mdat ] ...
  <--belt.header-->  <------------- last INITIAL_RING_FRAGS (8) ------------>  <-- live -->

In-place resume (since_ms = 52000, matching stream_gen):
  (skips belt.header) [ moof(tfdt>=51.95s) | mdat ] [ moof(tfdt=52.5s) | mdat ] ...
                      <---- ring_snap replay ----->  <--- live (ts > last_sent) --->
```

*Note:* `_extract_tfdt_ms()` parses `moof -> traf -> tfdt` (version 0 `uint32` or version 1 `uint64`) divided by timescale `48000` so every fragment in `belt.ring` is indexed by its exact decode timestamp in milliseconds.

**Opt-in Server FFT WebSocket binary frame (`564 bytes`, little-endian, 20 FPS):**

```text
Offset:   0        4                         52                       308                      564
          +--------+-------------------------+------------------------+------------------------+
Field:    |belt_ms |        bars[48]         |       waveL[256]       |       waveR[256]       |
          +--------+-------------------------+------------------------+------------------------+
Type:      uint32    uint8 x 48                uint8 x 256              uint8 x 256
Meaning:   ms clock  60Hz-13.5kHz log dB       48kHz L (128 = zero)     48kHz R (128 = zero)
```

Produced by NumPy `np.fft.rfft(mono)` (`FFT_SIZE=1024`, Hann window, `SMOOTHING=0.45`, `-70..-18 dB`) in [fft.py](../plexcast/fft.py) — **2 frames per 100ms PCM chunk** (`20 FPS`), stamped at the leading FFT window midpoint (`base_ms + s * 50 + 10`).

### 3.4 Backend: `VoiceoverMixer` State Machine ([dj.py](../plexcast/dj.py#L373-L496))

NumPy-vectorized stereo PCM ducker/mixer inserted between decoder `ffmpeg` and `AudioBelt.enc` (zero-copy passthrough when `idle`).

| Field | Type | Initial | Meaning |
|---|---|---|---|
| `_queue` | `deque[ndarray<i2>]` | empty | Pending DJ clips, shape `(frames, 2)` @ 48 kHz. |
| `_clip` | `ndarray<i2> \| None` | `None` | Active clip being mixed. |
| `_pos` | `int` | `0` | Current frame offset inside `_clip`. |
| `_gain` | `float` | `1.0` | Current music gain multiplier (`DUCK_GAIN = 0.20` .. `1.0`). |
| `_state` | `str` | `"idle"` | `idle` \| `ducking` \| `speaking` \| `holding` \| `recovering`. |
| `_hold_left` | `int` | `0` | Remaining frames to stay ducked (`HOLD_TAIL_FRAMES=4800` or `INTER_CLIP_GAP_FRAMES=9600`). |

```text
Music Gain
1.00 |----\                                                               /-----
     |     \  ducking                                         recovering /
     |      \  300ms                                             500ms  /
     |       \ (14,400f)                                      (24,000f)/
0.20 |        \___[Clip A: music*0.20 + dj*1.25]__[gap]__[Clip B]___/
     |            |<---- speaking ---->|          |200ms|           |100ms|
     +------------------------------------------------------------------------->
     idle         ducking                speaking  hold   speaking   hold  rec  idle
```

### 3.5 Frontend State: `player.js`, `stream_sync.js`, `engine.js`

**`player.js` ([player.js](../static/js/player.js#L22-L36)):**

| Variable | Initial | Purpose |
|---|---|---|
| `curState` | `{}` | Latest `state` snapshot from WS. |
| `curStreamGen` | `-1` | Active `stream_gen` bound to `liveStream`. Set `-1` to force new `MediaSource`. |
| `curTrackGen` | `-1` | Last seen `track_gen`; mismatch triggers `liveStream.seekToCut(cut_stream_ms)`. |
| `trackStartStreamMs` | `0` | Mirrors `curState.track_start_stream_ms` (updated on `state` and `heartbeat`). |
| `stateBaseOffsetMs` | `0` | Server-anchored track position (ms) used as fallback before MSE joins. |
| `stateSyncedAtMs` | `Date.now()` | Local timestamp when `stateBaseOffsetMs` was recorded. |
| `streamHasStarted` | `false` | Flips `true` on first `<audio>` `playing` event after `liveStream.start()`. |
| `autoplayUnlocked` | `false` | Flips `true` on first `pointerdown` user gesture. |

**`stream_sync.js` `session` object ([stream_sync.js](../static/js/stream_sync.js#L275-L279)):**

| Field | Initial | Purpose |
|---|---|---|
| `gen` | `gen` | `stream_gen` sent in `?g=<gen>`. |
| `ac` / `fetchAc` | `AbortController` | `ac` aborts whole session; `fetchAc` aborts only the current HTTP fetch for in-place retry. |
| `ms` / `url` / `sb` | `MediaSource` / blob / `SourceBuffer` | Active MSE pipeline (`mode = 'segments'` preserves `tfdt` timestamps). |
| `pending` | `[]` | Unappended `Uint8Array` chunks (`HIGH_WATER = 16` pauses reader, `LOW_WATER = 8` resumes). |
| `joined` | `false` | Becomes `true` once `<audio>` steps onto the belt (`seekTo = start`). |
| `pendingCutS` | `null` | Target seconds for pending soft switch (`cut_stream_ms / 1000`). |
| `lastEvict` | `-Infinity` | `audio.currentTime` at last `sb.remove()` call (enforces `8.0s` cooldown). |
| `lastT` / `stallAt` | `-1` / `0` | Watchdog progress marker; aborts stalled fetch after `6000ms` if `aheadS < 0.5`. |
| `startedAt` | `Date.now()` | Initial connect watchdog (`CONNECT_TIMEOUT_MS = 12000`). |
| `quotaRetries` | `0` | Up to `2` emergency trims (`KEEP_BEHIND_S -> 2.0s`) on `QuotaExceededError`. |
| `resumeRead` | `null` | Resolver waking `pumpStream()` when `pending.length < 8`. |

**`engine.js` A/V Sync State ([engine.js](../static/js/visualizers/engine.js#L210-L320)):**
- `getTotalDelayMs() = max(0, baseLatencyMs + outputLatencyMs + userOffsetMs)` (manual nudge `±300ms` persisted in `localStorage`).
- **Local Web Audio path:** `localDelay` ring buffers (`60` bar slots ≈ 2.5s, lazy `48` wave slots ≈ 2.0s) delay analyser samples by `getTotalDelayMs()`. After `120` consecutive zero frames (~5s @ 24 FPS), automatically enables `serverFft`.
- **Server FFT path (`?fft=1` or fallback):** `serverFft.frames` (`max 140` frames ≈ 7s). Each draw computes `targetMs = audio.currentTime * 1000 - getTotalDelayMs()`, linearly interpolates bars between bracketing frames `a <= targetMs <= b`, and snaps waveforms to the nearest frame (never crossfading, avoiding phase cancellation).

### 3.6 `SourceBuffer` Sliding Window & `planBufferAction()` Priority

```text
  0.0s       start (8.0s)       evictTo (t-12s)      currentTime (20.0s)       end (22.0s)
  +============+--------------------+--------------------+-------------------------+
  |  evicted   |  played history    |   KEEP_BEHIND_S    |   smoothness cushion    |
  | (removed)  |  (trimmed when     |      (12.0s)       |  (plays at strict 1.0x) |
  +============+--------------------+--------------------+-------------------------+
  sb.remove(0, evictTo)   ^
  (from 0 to avoid 21ms   | only if t - lastEvict >= 8.0s
   orphan AAC frames!)    | AND t - start > 12.0s + 4.0s (16.0s)
```

Exact decision order in [`planBufferAction()`](../static/js/stream_sync.js#L51-L101) (returns at most one action per call):

1. **Join once (`!joined`):** if `t < start` → `seekTo = start`; set `joined = true`.
2. **Apply soft cut (`pendingCutS !== null`):** once `start <= pendingCutS <= end - 0.05` → `seekTo = pendingCutS`, `cutApplied = true`.
3. **Recover stranded playhead:** if `t < start - 0.05` → `seekTo = start`.
4. **Leap disjoint empty gap:** if `ranges.length > 1` and `endS - 0.15 <= t < nextS` → `seekTo = nextS`.
5. **Evict played history:** if `t - lastEvictAtS >= 8.0` and `t - start > 16.0` → `evictTo = max(start, t - 12.0)` (executed via `sb.remove(0, evictTo)`).

---

## 4. UML-Style Sequence Diagrams

### 4.1 Diagram A — Cold Start, Target Lead Burst (`4000ms`) & First Join

```text
User/Browser          player.js            stream_sync.js         media.py / HubState       AudioBelt / Decoder
     |                    |                      |                        |                         |
     |-- click Play ----->|                      |                        |                         |
     |                    |-- WS control(play) -------------------------->| apply_control("play")   |
     |                    |                      |                        | stream_gen: 0->1        |
     |                    |                      |                        | track_gen:  0->1        |
     |                    |<-- WS state(gen=1, tgen=1, playing=true) -----|                         |
     |                    |-- liveStream.start(gen=1) ->|                 |                         |
     |                    |                      | new MediaSource()      |                         |
     |                    |                      | sb.mode = "segments"   |                         |
     |                    |                      |-- GET /car/stream/live.mp4?g=1&t=.. ------------>|
     |                    |                      |  (no since_ms)         | belt.subs.add(q)        |
     |                    |                      |                        | event.set() ----------->| spawn dec + enc
     |                    |                      |                        |                         | burst 4000ms lead
     |                    |                      |                        |                         | anchor pace_t0
     |                    |                      |<-- 200 audio/mp4: [ftyp+moov] + 8 frags ---------|
     |                    |                      | sb.appendBuffer(...)   |                         |
     |                    |                      | planBufferAction():    |                         |
     |                    |                      |   rule #1: seekTo=0.0  |                         |
     |                    |                      |   joined: F -> T       |                         |
     |                    |<-- audio "playing" --|                        |                         |
     |                    | streamHasStarted = T |                        |<-- WS heartbeat --------|
     |                    | updateTimelineUI()   |                        | (pos=0, origin=0, g=1)  |
```

### 4.2 Diagram B — Minimized Steering-Wheel "Next Track" (Soft Switch)

```text
Steering Wheel        player.js            stream_sync.js         HubState                  Decoder / AudioBelt
     |                    |                      |                        |                         |
     |-- nexttrack ------>|                      |                        | (belt live, gen=1,      |
     | (tab minimized)    |-- WS control(next) -------------------------->|  belt_ms=32000)         |
     |                    |                      |                        | _advance_locked():      |
     |                    |                      |                        |  history.append(Song A) |
     |                    |                      |                        |  current_track=Song B   |
     |                    |                      |                        |  switch_track():        |
     |                    |                      |                        |   stream_gen stays 1    |
     |                    |                      |                        |   track_gen: 1 -> 2     |
     |                    |                      |                        |   cut_stream_ms = 32000 |
     |                    |                      |                        |   origin_ms = 32000     |
     |                    |                      |                        | kill old decoder ONLY ->| [enc stays OPEN]
     |                    |                      |                        |                         | spawn Song B dec
     |                    |<-- WS state(g=1, tgen=2, cut=32000, origin=32000)                       |
     |                    | gen===curStreamGen   |                        |                         |
     |                    | tgen !== curTrackGen |                        |                         |
     |                    |-- seekToCut(32000) ->| pendingCutS = 32.0     |                         |
     |                    |   (<audio> NOT       |                        |                         |
     |                    |    paused!)          |<-- [moof tfdt=32.0s..32.5s] ---------------------|
     |                    |                      | planBufferAction():    |                         |
     |                    |                      |   rule #2: 32.0 in buf |                         |
     |                    |                      |   audio.currentTime=32 |                         |
     |                    |                      |   pendingCutS = null   |                         |
     |                    | updateMediaSession(Song B, "playing")         |                         |
     |                    | song_pos_ms = 32000 - 32000 = 0 (0:00)        |                         |
```

### 4.3 Diagram C — Cellular Drop: `alt` In-Place Resume (`200`) vs. Encoder Restart (`409`)

```text
stream_sync.js (pumpStream)            media.py (/car/stream/live.mp4)         AudioBelt
          |                                           |                            |
          |  [TCP drop; buffered=[[40.0, 52.0]]]      |                            |
          |  <audio> keeps playing 50.0 -> 51.5s      |                            |
          |  sleepAbortable(backoffMs=400ms)          |                            |
          |-- GET live.mp4?g=1&since_ms=52000 ------->|                            |
          |                                           |                            |
  +=======|===========================================|============================|===+
  | alt   | [Server still on stream_gen == 1]         |                            |   |
  |       |                                           |-- ring_snap (maxlen=40) -->|   |
  |       |<-- 200 OK (skip header; tfdt >= 51950) ---|                            |   |
  |       | sb.appendBuffer([52.0..52.5])             |                            |   |
  |       | (zero pause, same MediaSource!)           |                            |   |
  +-------|-------------------------------------------|----------------------------|---+
  | else  | [Encoder restarted: stream_gen == 2, enc != None]                      |   |
  |       |<-- 409 Conflict "Stream generation changed"                            |   |
  |       | onNewGen(1) -> curStreamGen = -1          |                            |   |
  |       | stopMse() -> start(gen=2)                 |                            |   |
  |       |-- GET live.mp4?g=2&t=... (no since_ms) -->|                            |   |
  |       |<-- 200 OK: [new ftyp+moov] + 8 frags -----|                            |   |
  +=======|===========================================|============================|===+
```

### 4.4 Diagram D — Belt-Clocked Server FFT & Visualizer Sync (`?fft=1`)

```text
AudioBelt / FftAnalyzer            ClientHub (WS)            engine.js (serverFft)         Canvas 2D (24 FPS)
          |                              |                            |                           |
          |  [100ms PCM chunk ends at    |                            |                           |
          |   belt_ms = 22000]           |                            |                           |
          |  FftAnalyzer.analyze_pcm():  |                            |                           |
          |   slice 0 -> ts=21910ms      |                            |                           |
          |   slice 1 -> ts=21960ms      |                            |                           |
          |-- send_fft([564B, 564B]) --->|-- WS binary x2 ----------->|                           |
          |                              |                            | pushFrame(beltMs,bars,L,R)|
          |                              |                            | frames (max 140 = ~7s)    |
          |                              |                            |                           |
          |                              |                            |<-- rAF tick (41.67ms) ----|
          |                              |                            | targetMs =                |
          |                              |                            |   audio.currentTime*1000  |
          |                              |                            |   - getTotalDelayMs()     |
          |                              |                            | bracket: a <= target <= b |
          |                              |                            | bars: lerp(a, b, t)       |
          |                              |                            | wave: nearest(a, b)       |
          |                              |                            |-- draw(bars,waveL,waveR)->|
```

---

## 5. Worked Toy Example — Evolving State (`T0` through `T6`)

**Toy library:**
- Track A: `{"track_id": "101", "title": "Song A", "duration_ms": 180000}` (3:00)
- Track B: `{"track_id": "202", "title": "Song B", "duration_ms": 200000}` (3:20)

All values below show concrete snapshots immediately **after** the described event.

---

### `T0` (`0.0s`) — Cold Play of Song A

User taps **Play** on Song A. `bump_stream()` starts the first encoder (`stream_gen = 1`). Belt-wide pacing bursts up to `TARGET_LEAD_MS = 2000` ms, client fetches `/car/stream/live.mp4?g=1`, receives `ftyp+moov` + 4 fragments (`0.0s..2.0s`), and `planBufferAction()` rule #1 steps onto `0.0s`.

```text
BACKEND                                         FRONTEND
----------------------------------------------  ----------------------------------------------
HubState.data:                                  player.js:
  stream_gen            = 1                       curStreamGen       = 1
  track_gen             = 1                       curTrackGen        = 1
  cut_stream_ms         = None                    trackStartStreamMs = 0
  stream_audio_ms       = 2000                    stateBaseOffsetMs  = 0
  track_start_stream_ms = 0                       streamHasStarted   = true
  track_offset_ms       = 0
  playing               = True                  stream_sync.js (session):
  current_track         = {id:"101","Song A"}     gen         = 1
  queue                 = [{id:"202","Song B"}]   joined      = true   (rule #1: seekTo=0.0)
  history               = []                      pendingCutS = null
  queue_rev             = 1                       lastEvict   = -Infinity
                                                  pending     = []
AudioBelt:
  enc    = <ffmpeg pid=410>   pace_t0 = T0      <audio> / SourceBuffer:
  header = <ftyp+moov>        belt_ms = 2000      currentTime  = 0.000
  ring   = [(0,f0),(500,f1),(1000,f2),(1500,f3)]  playbackRate = 1.0
                                                  buffered     = [[0.0, 2.0]]
VoiceoverMixer:                                   bufferAheadS = 2.0
  _state = "idle"  _gain = 1.0  _queue = []
                                                Derived UI Clock:
                                                  song_pos_ms = 0 - 0 = 0  ("0:00 / 3:00")
```

---

### `T1` (`20.0s`) — Steady Playback & First Sliding-Window Eviction

20 seconds pass. Belt is 2 s ahead (`belt_ms = 22000`). On `updateend`, `t - start = 20.0 > 16.0` (`KEEP_BEHIND_S + EVICT_MARGIN_S`) and `20.0 - (-Infinity) >= 8.0`, so `planBufferAction()` rule #5 returns `evictTo = 20.0 - 12.0 = 8.0` and calls `sb.remove(0, 8.0)`.

```text
BACKEND                                         FRONTEND
----------------------------------------------  ----------------------------------------------
HubState.data:                                  player.js:
  stream_gen            = 1                       curStreamGen       = 1
  track_gen             = 1                       curTrackGen        = 1
  stream_audio_ms       = 22000                   trackStartStreamMs = 0
  track_start_stream_ms = 0
  track_offset_ms       = 15000 (last HB @ 15s) stream_sync.js (session):
                                                  joined      = true
AudioBelt:                                        lastEvict   = 20.0   (rule #5 ran!)
  belt_ms = 22000                                 lastT       = 20.0
  ring    = [(2000,f4) .. (21500,f43)]            stallAt     = 0
            (len = 40, maxlen reached!)
                                                <audio> / SourceBuffer:
VoiceoverMixer:                                   currentTime = 20.000
  _state = "idle"  _gain = 1.0                    buffered    = [[8.0, 22.0]]
                                                  bufferAheadS = 2.0

                                                Derived UI Clock:
                                                  song_pos_ms = 20000 - 0 = 20000 ("0:20 / 3:00")
```

---

### `T2` (`25.0s`) — Live DJ Shoutout Voiceover

Remote sends `POST /car/api/shoutout` (`"Coffee stop ahead!"`, `voice_style="male_deep"`). `synthesize_dj_shoutout()` returns 3.0 s (`144,000` frames) of normalized 48 kHz stereo PCM and enqueues it on `hub.voiceover`. **Neither `stream_gen` nor `track_gen` changes** — the voice is mixed straight into the live PCM stream.

```text
VoiceoverMixer timeline (relative to enqueue at belt_ms = 25000):

  belt_ms   _state        _gain   _pos (frames)   _hold_left   Audio written to AudioBelt
  -------   -----------   -----   -------------   ----------   ---------------------------
  25000     "ducking"     1.00    0               0            music * (1.00 -> 0.20)
  25300     "speaking"    0.20    0 -> 144000     0            music * 0.20 + dj * 1.25
  28300     "holding"     0.20    0               4800 (100ms) music * 0.20
  28400     "recovering"  0.20    0               0            music * (0.20 -> 1.00)
  28900     "idle"        1.00    0               0            music (zero-copy passthrough)
```

*(Note: `FftAnalyzer` receives the mixed PCM, so visualizers react organically to the DJ voice too.)*

---

### `T3` (`30.0s`) — Minimized "Next Track" Soft Switch to Song B

Driver clicks the steering-wheel **Next** button while Tesla's browser is minimized. `switch_track()` sees `AudioBelt.enc` is alive with listeners, so it **keeps `stream_gen = 1`**, bumps `track_gen = 2`, anchors `cut_stream_ms = 32000` and `track_start_stream_ms = 32000`, and kills only Song A's decoder.

```text
BACKEND                                         FRONTEND
----------------------------------------------  ----------------------------------------------
HubState.data:                                  player.js:
  stream_gen            = 1    (UNCHANGED!)       curStreamGen       = 1    (no MediaSource reset)
  track_gen             = 2    (1 -> 2)           curTrackGen        = 2    (triggers seekToCut)
  cut_stream_ms         = 32000                   trackStartStreamMs = 32000
  stream_audio_ms       = 32500
  track_start_stream_ms = 32000                 stream_sync.js (session):
  track_offset_ms       = 0                       gen         = 1
  current_track         = {id:"202","Song B"}     pendingCutS = 32.0 -> null (rule #2 applied!)
  queue                 = []
  history               = [{id:"101","Song A"}] <audio> / SourceBuffer:
  queue_rev             = 2                       <audio> NEVER paused -> MediaSession kept!
                                                  currentTime = 32.000
AudioBelt:                                        buffered    = [[12.0, 32.5]]
  enc    = <SAME ffmpeg pid=410>                  bufferAheadS = 0.5
  header = <SAME ftyp+moov>
  belt_ms = 32500                               Derived UI Clock:
                                                  song_pos_ms = 32000 - 32000 = 0 ("0:00 / 3:20")
```

---

### `T4` (`40.0s`) — Mid-Track Seek on Song B to `1:00` (`60000ms`)

User taps the seek bar at `1:00` (`position_ms = 60000`). Decoder restarts with `-ss 60.00`. Notice how `track_start_stream_ms` becomes **negative** (`42000 - 60000 = -18000`) so the linear formula still works without special cases!

```text
BACKEND                                         FRONTEND
----------------------------------------------  ----------------------------------------------
HubState.data:                                  player.js:
  stream_gen            = 1    (UNCHANGED!)       curStreamGen       = 1
  track_gen             = 3    (2 -> 3)           curTrackGen        = 3
  cut_stream_ms         = 42000                   trackStartStreamMs = -18000
  stream_audio_ms       = 42500
  track_start_stream_ms = -18000                stream_sync.js (session):
    (= belt_ms 42000 - offset 60000)              pendingCutS = 42.0 -> null (rule #2 applied)
  track_offset_ms       = 60000
  current_track         = {id:"202","Song B"}   <audio> / SourceBuffer:
                                                  currentTime = 42.000
AudioBelt:                                        buffered    = [[28.0, 42.5]]
  enc    = <SAME ffmpeg pid=410>
  belt_ms = 42500                               Derived UI Clock:
                                                  song_pos_ms = 42000 - (-18000)
                                                              = 60000 ("1:00 / 3:20")
```

---

### `T5` (`50.0s`) — Cellular Tunnel Drop & In-Place `?since_ms=` Resume

The HTTP connection drops when the client has buffered through `52.0s`. `<audio>` continues playing cleanly through its cushion (`50.0s -> 51.5s`). After `400ms` backoff, `pumpStream()` reconnects inside the **same `MediaSource`** with `sinceMs = Math.round(52.0 * 1000) = 52000`.

```text
CLIENT REQUEST:  GET /car/stream/live.mp4?g=1&since_ms=52000&t=1797906050400

SERVER CHECK (media.py):
  g (1) == hub.data["stream_gen"] (1)  --> OK (no 409)
  resuming = (since_ms >= 0)           --> True (sent_hdr = True -> skips ftyp+moov!)
  ring replay filter: ts_ms >= 51950   --> yields (52000, f104)
  live loop filter:   ts_ms > 52000    --> yields (52500, f105), (53000, f106), ...

RESULT:
  <audio> currentTime advances 50.0 -> 51.5 -> 52.0 -> 52.5 smoothly (ZERO pause, ZERO skip)
  SourceBuffer.buffered = [[36.0, 53.0]]
  song_pos_ms           = 52000 - (-18000) = 70000 ("1:10 / 3:20")
```

---

### `T6` (`65.0s`) — Idle Shutdown (`IDLE_GRACE_S = 5s`) & `HTTP 409` Guard

All listeners disconnect for >5 s. `_run_belt_producer()` stops `AudioBelt.enc`, clears `ring` and `header`, resets `stream_audio_ms = 0`, and bumps `stream_gen` to `2`. A stale tab then wakes up and tries its old in-place retry URL.

```text
Step 1 — Server idle shutdown (after IDLE_GRACE_S = 5.0s):
  AudioBelt:
    enc = None   header = b""   ring = deque([])   pcm_bytes = 0   belt_ms = 0
  HubState.data:
    stream_gen = 2   stream_audio_ms = 0

Step 2 — Stale client retries old timeline:
  Client -> GET /car/stream/live.mp4?g=1&since_ms=64000
  Server -> g (1) != stream_gen (2)  -->  HTTP 409 Conflict ("Stream generation changed")
            (if a new encoder has already started for g=2)

Step 3 — Client recovers cleanly:
  pumpStream() catches 409 -> calls onNewGen(1) -> curStreamGen = -1
  syncAudioStream() calls liveStream.start(gen=2) -> builds fresh MediaSource @ 0.0s
  Client -> GET /car/stream/live.mp4?g=2&t=1797906065000  (no since_ms!)
  Server -> HTTP 200 OK: [new ftyp+moov] + initial 4 fragments
```

---

## 6. Quick-Reference Constants & Failure-Mode Matrix

### Key Timing & Buffer Constants

| Constant | Value | Location | Role |
|---|---:|---|---|
| `PCM_RATE_BPS` | `192000` B/s | [streamer.py](../plexcast/streamer.py#L27) | `48000 Hz × 2 ch × 2 B (s16le)`. |
| `PCM_CHUNK_BYTES` | `19200` B | [streamer.py](../plexcast/streamer.py#L28) | `100ms` decode/mix/FFT slice. |
| `BELT_RING_MAX_FRAGS` | `40` | [streamer.py](../plexcast/streamer.py#L33) | ~20s reconnect replay window (`500ms` frags). |
| `INITIAL_RING_FRAGS` | `8` | [streamer.py](../plexcast/streamer.py#L35) | ~4s initial burst for fresh joins. |
| `TARGET_LEAD_MS` | `4000` ms | [streamer.py](../plexcast/streamer.py#L36) | Self-healing belt-wide lead across tracks and soft cuts. |
| `HEARTBEAT_INTERVAL_S` | `7.5` s | [streamer.py](../plexcast/streamer.py#L36) | Belt-clock sync heartbeat interval. |
| `IDLE_GRACE_S` | `5.0` s | [streamer.py](../plexcast/streamer.py#L37) | Encoder **and** decoder keep-alive after last listener leaves. |
| `DUCK_GAIN` / `VOICE_GAIN` | `0.20` / `1.25` | [dj.py](../plexcast/dj.py#L32-L33) | Music duck (~-14 dB) and DJ boost during voiceover. |
| `FRAME_BYTES` | `564` B | [fft.py](../plexcast/fft.py#L25) | `4 + 48 + 256 + 256` binary FFT frame @ 20 FPS. |
| `KEEP_BEHIND_S` / `EVICT_MARGIN_S` | `12.0` / `4.0` s | [stream_sync.js](../static/js/stream_sync.js#L17-L18) | Trim starts when `t - start > 16.0s`. |
| `EVICT_COOLDOWN_S` | `8.0` s | [stream_sync.js](../static/js/stream_sync.js#L19) | Minimum gap between `sb.remove()` calls. |
| `EMERGENCY_KEEP_BEHIND_S` | `2.0` s | [stream_sync.js](../static/js/stream_sync.js#L20) | Aggressive trim on `QuotaExceededError`. |
| `PENDING_HIGH_WATER` / `LOW_WATER` | `16` / `8` chunks | [stream_sync.js](../static/js/stream_sync.js#L33-L34) | `ReadableStream` backpressure bounds. |
| `STALL_TIMEOUT_MS` / `CONNECT_TIMEOUT_MS` | `6000` / `12000` ms | [stream_sync.js](../static/js/stream_sync.js#L26-L27) | Abort hung fetch and retry in-place. |
| `ZERO_ANALYSER_THRESHOLD` | `120` frames | [engine.js](../static/js/visualizers/engine.js#L15) | ~5s @ 24 FPS of silent local FFT triggers `serverFft`. |

### Failure-Mode Recovery Matrix

| Failure / Edge Case | Detection | Recovery | Audio Impact |
|---|---|---|---|
| Brief cellular / proxy drop | `reader.read()` throws or `done` | `pumpStream()` retries in-place with `?g=<gen>&since_ms=<end_ms>` (`0ms` immediately after ≥2s healthy stream, then `400ms..3s` backoff) | None while cushion > drop |
| Hung HTTP fetch (half-open TCP) | `tick()` sees no progress for `6s` & `aheadS < 0.5` | `fetchAc.abort()` triggers in-place retry | Waits cleanly, resumes seamlessly |
| Server restarted encoder while offline | `HTTP 409 Conflict` on `?g=<old>` | `onNewGen()` → fresh `MediaSource` for new `g` | Clean restart at new belt `0.0s` |
| Disjoint buffered range gap | `ranges.length > 1` and `t >= endS - 0.15` | `planBufferAction()` rule #4 sets `audio.currentTime = nextS` | Instant skip over empty hole |
| `QuotaExceededError` on append | `catch` in `drain()` | Emergency `sb.remove(0, t - 2.0)` (up to `2` retries) | None |
| 21 ms orphan AAC frame after trim | Chromium rounding artifact | Always evict from `0`: `sb.remove(0, evictTo)` | None |
| Locked-down browser zeroes Web Audio | `120` zero frames (~5s) | Auto-enables `serverFft` (`fft_sub: true`) | None (visualizers only) |
| Minimized Tesla tab skips track | `switch_track()` keeps `AudioBelt.enc` live | Soft `track_gen` + `cut_stream_ms` seek inside live `SourceBuffer` | Never pauses; focus preserved |

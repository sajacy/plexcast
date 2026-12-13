# PlexCast

Self-hosted **Plex music player for in-car & kiosk browsers (Tesla MCU2+, Nest Hub Max, LG TV)** + **mobile remote** with Face ID QR pairing, continuous WebM/Opus streaming, and 11 lightweight visualizers.

**Project Site:** https://sajacy.github.io/plexcast/

---

## How It Works

- **Live Audio Stream** — A single server-side `ffmpeg` pipeline encodes a continuous WebM/Opus broadcast (`/car/stream/live.webm`) with monotonic timestamps. Clients play it through Media Source Extensions (MSE), keeping playback synchronized, latency bounded, and tracks auto-advancing even when the browser is minimized.
- **Backend-Mastered Deck** — Queue, playback state, and 100-track listening history live on the server (history persisted to disk) and fan out over WebSockets. Remote edits apply safely against queue revisions; when the queue runs dry, Auto-Radio seeds 25 new tracks from recent listening.
- **Zero-Build Clients** — Plain HTML, CSS, and modular ES scripts with automatic content-hash cache busting and a concatenated visualizer bundle. Missing artwork falls back cleanly to the PlexCast logo.

---

## Features

- **Continuous WebM/Opus MSE Stream** — Gapless multi-client radio stream with automatic stall recovery and bounded memory
- **Native Car Integration** — `MediaSession` metadata and steering-wheel controls
- **Playing Now + Insightful Nuggets** — Artwork, audio source pill, album notes, and timed trivia bubbles via pluggable LLM providers (`gemini`, `openrouter`, `claude`, `ollama`, or fallback chains)
- **Queue-First Playback & Auto-Radio** — Taps append to the queue (auto-starting when idle), with per-song Play Now, immediate History playback, and remote queue removal/clear
- **11-Mode Canvas 2D Visualizer Drawer** — Efficient rendering built for low-power embedded browsers, with automatic opt-in server-side FFT fallback for TVs/kiosks (`WINAMP`, `SCOPE`, `VU`, `MIRROR`, `RADIAL`, `WARP`, `XY`, `TERRAIN`, `RADAR`, `RIPPLES`, `OUTRUN`)
- **Mobile & Embedded Remote (`/car/remote`)** — Plex shelves, grouped search, `Queue All` / `Queue All Shuffled`, queue/history views, live Shoutouts to player screens, and on-device QR scanner
- **QR + WebAuthn Passkey Auth** — Rotating QR codes, Face ID / Touch ID approval over LAN/VPN, `HttpOnly` session cookies, zero Plex token exposure

| Playing Now + Nuggets | 11-Mode Visualizer Drawer |
| :---: | :---: |
| ![Playing Now](docs/screenshots/playing-now.png) | ![Visualizer Drawer](docs/screenshots/visualizer.png) |

| Car-Friendly Queue | Mobile Remote | QR + Face ID Pairing |
| :---: | :---: | :---: |
| ![Queue](docs/screenshots/queue.png) | <img src="docs/screenshots/remote.png" alt="Mobile Remote" width="240"> | <img src="docs/screenshots/pairing.png" alt="QR Pairing" width="240"> |

---

## Getting Started

### Docker Compose (Recommended)

```bash
git clone https://github.com/sajacy/plexcast.git
cd plexcast
cp config.example.env .env   # fill in values below
# With built-in Caddy HTTPS reverse proxy (recommended):
docker compose --profile caddy up -d
# Add `--profile duckdns` to keep a free DuckDNS domain updated automatically:
docker compose --profile caddy --profile duckdns up -d
# Or if you already run your own reverse proxy:
docker compose up -d
```

### Raw Python + systemd

```bash
sudo apt install ffmpeg python3-venv
git clone https://github.com/sajacy/plexcast.git /opt/plexcast
cd /opt/plexcast && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
sudo mkdir -p /etc/plexcast && sudo cp config.example.env /etc/plexcast/env && sudo chmod 600 /etc/plexcast/env
sudo cp plexcast.service /etc/systemd/system/plexcast.service
sudo systemctl enable --now plexcast
```

### Required `.env` Variables

| Variable | Meaning | How to set |
| --- | --- | --- |
| `PLEX_URL` | Plex server LAN URL | `http://192.168.1.100:32400` |
| `PLEX_TOKEN` | `X-Plex-Token` (server-side only) | Plex Web → track **… → Get Info → View XML** → URL param |
| `PLEX_MUSIC_SECTION` | Music library section ID | `$PLEX_URL/library/sections?X-Plex-Token=$PLEX_TOKEN` → `key` for `type="artist"` |
| `RP_ID` | WebAuthn Relying Party ID | Bare hostname, no scheme/path (`music.example.com`) |
| `RP_ORIGIN` | Full HTTPS origin for Passkeys & QR | `https://music.example.com` (no trailing slash) |

See [config.example.env](config.example.env) for optional settings (`LAN_PREFIXES`, `STREAM_BITRATE`, `HISTORY_FILE`, `INSIGHTS_PROVIDER`, and LLM keys).

### Important: Router, HTTPS & VPN Setup

PlexCast is designed so your car streams over public HTTPS (locked until approved), while your phone controls pairing and security privately over your home LAN or VPN:

- **1. Dynamic DNS + Router Port Forwarding (Required for cellular):** Create a free hostname on [DuckDNS](https://www.duckdns.org/) (see [DuckDNS install guides](https://www.duckdns.org/install.jsp), or enable the built-in updater via `docker compose --profile caddy --profile duckdns up -d`), then forward TCP ports `80` and `443` on your router ([port-forwarding guides](https://portforward.com/)) to [Caddy](https://caddyserver.com/docs/quick-starts/reverse-proxy) for an automatic **RSA 2048** HTTPS certificate.
- **2. Personal VPN (Required for away-from-home pairing & remote):** Keep admin/pairing trusted to `LAN_PREFIXES` and connect your phone over a personal VPN such as [WireGuard](https://www.wireguard.com/quickstart/), [wg-easy (Docker)](https://github.com/wg-easy/wg-easy), or [Tailscale](https://tailscale.com/kb/1017/install).

---

## Tested Environments (Testers Wanted!)

| Model / Platform | Server | Audio & Controls | Status |
| --- | --- | --- | --- |
| **2021 Tesla Model Y** — MCU2 (Intel Atom) | Dell OptiPlex 7090 (i7-11700T, Proxmox LXC) | Live WebM/Opus `112k`, steering-wheel controls, native media display | Daily driven |
| **Google Nest Hub Max** — HA Lovelace Cast | Dell OptiPlex 7090 (i7-11700T) | Touch UI + synced Opus audio | Tested |
| **LG webOS TV** — Built-in Browser | Dell OptiPlex 7090 (i7-11700T) | WebM/Opus + opt-in server-side FFT visualizers | Tested |
| **Tesla MCU3 (Ryzen) / Rivian / Android Automotive** | *Your server here* | WebM/Opus + MediaSession | **Testers wanted — open an Issue/PR!** |

---

## Prerequisites & Other Backends

- **Required:** Plex Media Server (Music library), `ffmpeg` (`libopus`), HTTPS domain (RSA 2048), LAN/VPN for pairing
- **Optional:** Insights provider (`GEMINI_API_KEY`, `OPEN_ROUTER_KEY`, `ANTHROPIC_API_KEY`, or local `Ollama`) for Insightful Nuggets
- **Want Jellyfin, Navidrome, or Subsonic?** Library calls live behind `MusicProvider` in [`plexcast/providers/base.py`](plexcast/providers/base.py) — PRs & requests welcome!

---

## Project Layout

```text
app.py                      # Uvicorn entry point (`uvicorn app:app`)
plexcast/
  config.py                 # Environment settings & constants
  auth.py                   # LAN/VPN checks, QR pairing & WebAuthn Passkeys
  assets.py                 # Static cache-busting, HTML rendering & visualizer bundle
  fft.py                    # Opt-in server-side FFT & stereo waveform analyzer
  streamer.py               # WebSocket hub, WebM/Opus stream pipeline & playback state
  routes/
    __init__.py             # FastAPI app factory & static page wiring
    auth.py                 # Session, QR pairing & passkey endpoints
    media.py                # Browse, search, insights, artwork & live WebM stream
    control.py              # State, queue mutations, transport controls & WebSocket hub
  insights/
    registry.py             # Provider auto-discovery, fallback chains & shared prompt
    {gemini,openrouter,claude,ollama}.py
  providers/
    base.py                 # MusicProvider protocol (provider-agnostic track_id)
    plex.py                 # Plex implementation
static/
  player.html, remote.html  # Zero-build HTML shells
  icons.svg                 # Shared SVG <symbol> sprite
  css/{player,remote}.css   # Day/night themes & layouts
  js/
    dom.js                  # Shared DOM, theme & artwork fallback helpers
    stream_sync.js          # WebM/Opus MSE controller & monotonic clock
    player.js, remote.js    # Player & remote controllers
    visualizers/            # Shared engine.js + 11 standalone visualizer plugins
tests/
  test_plexcast.py          # Auth, provider, HubState, MSE chaos, insights & viz tests
```

## Known Issues

- **HTTP/3 (QUIC) 5-minute stream drops behind Caddy:** Older Caddy releases (e.g. `2.6.2`) or short firewall UDP state timeouts can cancel long-lived `/car/stream/*` responses around ~5 minutes (`H3_REQUEST_CANCELLED`). Staying on HTTP/2 (`protocols h1 h2`) with `flush_interval -1` avoids this; if you need HTTP/3, use Caddy `2.11+` with `write_idle -1s` and `read_timeout 0` / `write_timeout 0` on `/car/stream/*`.

## License

MIT — see [LICENSE](LICENSE).

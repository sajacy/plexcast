/* PlexCast in-car player controller. Depends on dom.js ($, $$, el, mount). */

/* --- Globals & DOM Refs --- */
const tok = new URLSearchParams(location.search).get('token') || '';
const tokQ = tok ? ('?token=' + encodeURIComponent(tok)) : '';

const lockEl = $('lockScreen');
const qrImg = $('qrImg');
const qrStatus = $('qrStatus');
const audio = $('audio');
const wsBadge = $('wsBadge');
const tabBody = $('tabBody');
const queueCnt = $('queueCnt');
const npArt = $('npArt');
const npArtBtn = $('npArtBtn');
const npTitle = $('npTitle');
const npSub = $('npSub');
const playBtn = $('playBtn');
const vizDrawer = $('vizDrawer');
const specCanvas = $('specCanvas');

let ws = null;
let pairTimer = null;
let curState = {};
let activeTab = 'now';
let curStreamGen = -1;
let curTrackGen = -1;
let historyOldestFirst = false;
let showRemaining = false;
let stateBaseOffsetMs = 0;
let stateSyncedAtMs = Date.now();
let trackStartStreamMs = 0;
let streamHasStarted = false;
let remoteMode = false;
let nativeFsVerified = false;
let autoplayUnlocked = false;

/* --- Encapsulated Track Nuggets Feed --- */
function createNuggetsFeed({tokQ, isActiveTab, isPlaying, onUpdate, onArt}) {
  let key = '';
  let data = null;
  let shown = [];
  let pending = [];

  function schedule(items, durMs) {
    pending = [];
    if (!items.length) return;
    const first = 8000 + Math.floor(Math.random() * 14000); // First nugget within 8-22s
    const span = Math.max(45000, Math.min(durMs * 0.78, 220000));
    const step = (span - first) / Math.max(1, items.length - 1);
    let cursor = first;
    pending = items.map((text, i) => {
      const at = i === 0
        ? first
        : Math.max(cursor, first + i * step + (Math.random() - 0.5) * Math.min(6000, step * 0.45));
      cursor = at + 5000;
      return {text, side: i % 2 === 0 ? 'left' : 'right', at: Math.floor(at)};
    });
  }

  function popDue(posMs) {
    if (!pending.length || !isPlaying()) return;
    while (pending.length && pending[0].at <= posMs) {
      const next = pending.shift();
      shown.push(next);
      if (isActiveTab()) {
        const feed = $('bubbleFeed');
        if (feed) {
          const wait = feed.querySelector('.bubble-wait');
          if (wait) wait.remove();
          feed.appendChild(el('div', {cls: 'bubble ' + next.side, text: next.text}));
          if (feed.parentElement) feed.parentElement.scrollTo({top: feed.parentElement.scrollHeight, behavior: 'smooth'});
        }
      }
    }
  }

  async function load(track) {
    const tid = track?.track_id ? String(track.track_id) : '';
    if (tid === key) return;
    key = tid;
    data = null;
    shown = [];
    pending = [];
    if (isActiveTab()) onUpdate();
    if (!tid) return;
    try {
      const r = await fetch(`/car/api/track-insights/${encodeURIComponent(tid)}${tokQ}`);
      if (!r.ok || key !== tid) return;
      const d = await r.json();
      if (key !== tid) return;
      data = d;
      if (d.art_url && !track.thumb) onArt(d.art_url);
      schedule(d.bubbles || [], d.duration_ms || 210000);
      if (isActiveTab()) onUpdate();
    } catch {}
  }

  function pushShoutout(text, sender) {
    const clean = String(text || '').trim();
    if (!clean) return;
    const msg = `From ${sender}: ${clean}`;
    const item = {text: msg, side: 'right', shoutout: true};
    shown.push(item);
    const feed = isActiveTab() ? $('bubbleFeed') : null;
    if (!feed) return showToast(msg);
    const wait = feed.querySelector('.bubble-wait');
    if (wait) wait.remove();
    feed.appendChild(el('div', {cls: 'bubble right shoutout', text: msg}));
    if (feed.parentElement) feed.parentElement.scrollTo({top: feed.parentElement.scrollHeight, behavior: 'smooth'});
  }

  return {
    load,
    popDue,
    pushShoutout,
    get info() { return data; },
    get shown() { return shown; },
  };
}

const nuggets = createNuggetsFeed({
  tokQ,
  isActiveTab: () => activeTab === 'now',
  isPlaying: () => !!curState.playing && !audio.paused,
  onUpdate: () => renderTab(),
  onArt: (url) => { npArt.src = url; },
});

/* --- Helpers & Persistence --- */
const fmtTime = (ms) => {
  const s = Math.max(0, Math.floor((ms || 0) / 1000));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
};

const activeTrack = () => curState.override_track || curState.current_track || null;

const getCurrentDurationMs = () => {
  const active = activeTrack();
  return Number((active && active.duration_ms) || (nuggets.info && nuggets.info.duration_ms) || 0);
};

const liveStream = window.PlexCastStreamSync.createLiveStream(audio, {
  urlFor: (gen, sinceMs) => `/car/stream/live.mp4${tokQ}${tokQ ? '&' : '?'}g=${gen}${sinceMs >= 0 ? '&since_ms=' + sinceMs : ''}&t=${Date.now()}`,
  onReport: (event, message, code) => wsSend({type: 'player_error', event, code, message, gen: curStreamGen}),
  onNewGen: () => { if (curState.playing && activeTrack()) { curStreamGen = -1; syncAudioStream(activeTrack(), true); } },
  onAutoplayBlocked: () => showToast('Tap Play once to enable audio in this tab'),
  onUnsupported: () => showToast('Browser does not support fMP4/AAC MSE playback'),
  onPlayState: () => syncPlayButton(),
  getAudioCtxState: () => (typeof audioCtx !== 'undefined' && audioCtx ? audioCtx.state : 'none'),
});
window.plexcastDiag = () => liveStream.diag({
  streamHasStarted,
  streamGen: curStreamGen,
  trackStartStreamMs,
  estimatedPosMs: getEstimatedPosMs(),
  serverFft: typeof isServerFftActive === 'function' ? isServerFftActive() : false,
  viz: (window.PlexCastVizDiag && typeof window.PlexCastVizDiag.snapshot === 'function')
    ? window.PlexCastVizDiag.snapshot()
    : null,
});

function getEstimatedPosMs() {
  const dur = getCurrentDurationMs();
  let fallback = stateBaseOffsetMs;
  if (curState.playing && !audio.paused && streamHasStarted) fallback += (Date.now() - stateSyncedAtMs);
  return liveStream.trackPosMs(trackStartStreamMs, fallback, dur, streamHasStarted);
}

function wsSend(obj) {
  if (ws && ws.readyState === 1) ws.send(JSON.stringify(obj));
}

function showToast(msg) {
  const t = $('toast');
  if (!t) return;
  t.textContent = msg;
  t.classList.add('show');
  clearTimeout(showToast._tm);
  showToast._tm = setTimeout(() => t.classList.remove('show'), 3200);
}

const isNativeFullscreen = () => !!(document.fullscreenElement || document.webkitFullscreenElement);

function isScreenFilled() {
  const sw = window.screen ? window.screen.width : 0;
  const sh = window.screen ? window.screen.height : 0;
  return !!(sw && sh && window.innerWidth >= sw - 40 && window.innerHeight >= sh - 80);
}

/* --- DOM Builders & Rendering --- */
function updateTimelineUI() {
  const dur = getCurrentDurationMs();
  const pos = getEstimatedPosMs();
  const pct = dur > 0 ? Math.min(100, Math.max(0, (pos / dur) * 100)) : 0;
  const fill = $('seekFill'), thumb = $('seekThumb'), tbtn = $('timeBtn');
  if (fill) fill.style.width = pct.toFixed(2) + '%';
  if (thumb) thumb.style.left = pct.toFixed(2) + '%';
  if (tbtn) {
    tbtn.textContent = !dur
      ? fmtTime(pos)
      : showRemaining
        ? `-${fmtTime(Math.max(0, dur - pos))} / ${fmtTime(dur)}`
        : `${fmtTime(pos)} / ${fmtTime(dur)}`;
  }
  nuggets.popDue(pos);
}

const makeTrackRow = (trk, {indexLabel, onClick}) => el('div', {cls: 'track-row', onclick: onClick},
  indexLabel !== undefined && el('div', {cls: 'row-idx', text: indexLabel}),
  artImg(trk.thumb, {cls: 'row-art', loading: 'lazy', alt: ''}),
  el('div', {cls: 'row-meta'},
    el('div', {cls: 'row-title', text: trk.title || 'Unknown Track'}),
    el('div', {cls: 'row-sub', text: trk.subtitle || trk.artist || ''}),
  ),
);

function renderPlayingNow(active) {
  if (!active) {
    mount(tabBody, el('div', {cls: 'empty', text: 'Select music on your phone to start playing.'}));
    return;
  }
  const info = nuggets.info;
  const artSrc = (info && info.art_url) || active.thumb || FALLBACK_ART;
  const pill = (txt, acc) => txt && el('span', {cls: 'meta-pill' + (acc ? ' accent' : ''), text: txt});
  const MAX_META_PILLS = 3;
  const pills = info ? [
    pill(info.audio_format && ('Source: ' + info.audio_format)),
    pill(info.year && String(info.year), true),
    ...(info.genres || []).slice(0, 2).map(g => pill(g)),
    pill(info.studio),
    pill(info.track_num && ('Track #' + info.track_num)),
  ].filter(Boolean).slice(0, MAX_META_PILLS) : [];

  const left = el('div', {cls: 'now-left'},
    artImg(artSrc, {cls: 'now-art', alt: active.title || ''}),
    el('div', {cls: 'now-title', text: active.title || 'Unknown Track'}),
    el('div', {cls: 'now-artist', text: (info && info.artist) || active.artist || ''}),
    el('div', {cls: 'now-album', text: (info && info.album) || active.album || ''}),
    el('div', {cls: 'meta-pills'}, pills),
    info && info.flavor && el('div', {cls: 'now-flavor', text: info.flavor}),
  );

  const right = el('div', {cls: 'now-right'},
    el('div', {cls: 'vh1-hdr'}, el('span', {text: 'INSIGHTFUL NUGGETS'})),
    el('div', {id: 'bubbleFeed', cls: 'bubble-feed'},
      nuggets.shown.length
        ? nuggets.shown.map(b => el('div', {cls: 'bubble ' + b.side + (b.shoutout ? ' shoutout' : ''), text: b.text}))
        : el('div', {cls: 'bubble-wait', text: info ? 'Listening… first insight popping up shortly.' : 'Gathering track insights…'}),
    ),
  );

  mount(tabBody, el('div', {cls: 'now-grid'}, left, right));
}

function renderTab() {
  const q = curState.queue || [];
  queueCnt.textContent = String(q.length);
  $('listScroller').classList.toggle('now-mode', activeTab === 'now');

  if (activeTab === 'now') return renderPlayingNow(activeTrack());

  if (activeTab === 'queue') {
    if (!q.length) {
      return mount(tabBody, el('div', {cls: 'empty', text: 'Queue is empty — Auto Radio will start when the current song finishes, or pick music on your phone.'}));
    }
    mount(tabBody, el('div', {cls: 'track-list'},
      q.map((trk, idx) => makeTrackRow(trk, {indexLabel: String(idx + 1), onClick: () => selectQueueTrack(idx)})),
    ));
  } else {
    const hist = curState.history || [];
    if (!hist.length) {
      return mount(tabBody, el('div', {cls: 'empty', text: 'No history yet. Played songs will appear here (up to 100).'}));
    }
    const bar = el('div', {cls: 'history-bar'},
      el('button', {
        cls: 'hist-btn' + (historyOldestFirst ? ' active' : ''),
        title: historyOldestFirst ? 'Showing oldest first' : 'Showing newest first',
        'aria-label': 'Reverse history sort order',
        html: `${icon('sort')}<span>${historyOldestFirst ? 'Oldest' : 'Newest'}</span>`,
        onclick: () => { historyOldestFirst = !historyOldestFirst; renderTab(); },
      }),
      el('button', {
        cls: 'hist-btn danger',
        title: 'Clear history',
        'aria-label': 'Clear history',
        html: `${icon('trash')}<span>Clear</span>`,
        onclick: clearHistory,
      }),
    );
    const rows = [];
    if (historyOldestFirst) {
      for (let idx = 0; idx < hist.length; idx++) {
        rows.push(makeTrackRow(hist[idx], {onClick: () => selectHistoryTrack(idx)}));
      }
    } else {
      for (let idx = hist.length - 1; idx >= 0; idx--) {
        rows.push(makeTrackRow(hist[idx], {onClick: () => selectHistoryTrack(idx)}));
      }
    }
    mount(tabBody, bar, el('div', {cls: 'track-list'}, rows));
  }
}

function clearHistory() {
  wsSend({type: 'control', action: 'clear_history'});
  showToast('History cleared');
}

function render(st) {
  curState = st || {};
  // Use server delta so local Tesla clock skew never shifts the timeline
  const serverNow = Number(curState.server_now || 0);
  const startedAt = Number(curState.track_started_at || 0);
  let baseMs = Number(curState.track_offset_ms || 0);
  if (curState.playing && serverNow > 0 && startedAt > 0) {
    baseMs += Math.max(0, Math.round((serverNow - startedAt) * 1000));
  }
  stateBaseOffsetMs = baseMs;
  stateSyncedAtMs = Date.now();
  if (curState.track_start_stream_ms != null) {
    trackStartStreamMs = Number(curState.track_start_stream_ms) || 0;
  }

  const active = activeTrack();
  syncAudioStream(active, !!curState.playing);
  nuggets.load(active);
  renderTab();
  updateTimelineUI();
}

/* --- Audio, MediaSession & Theme --- */
function updateMediaSession(track, isPlaying) {
  if (!('mediaSession' in navigator)) return;
  if (track) {
    const artSrc = track.thumb || (nuggets.info && nuggets.info.art_url) || FALLBACK_ART;
    try {
      navigator.mediaSession.metadata = new MediaMetadata({
        title: track.title || 'PlexCast',
        artist: track.artist || track.subtitle || 'PlexCast',
        album: track.album || '',
        artwork: [{src: new URL(artSrc, location.origin).href, sizes: '512x512', type: 'image/png'}],
      });
    } catch {}
  } else {
    navigator.mediaSession.metadata = null;
  }
  try { navigator.mediaSession.playbackState = isPlaying ? 'playing' : 'paused'; } catch {}
}

function syncPlayButton() {
  const actuallyPlaying = !audio.paused && !audio.ended && !!audio.src;
  playBtn.innerHTML = icon(actuallyPlaying ? 'pause' : 'play');
  updateMediaSession(activeTrack(), actuallyPlaying);
}

function syncAudioStream(track, shouldPlay) {
  if (!track) {
    npTitle.textContent = 'Nothing playing';
    npSub.textContent = 'Ready';
    npArt.src = FALLBACK_ART;
    liveStream.stop();
    return syncPlayButton();
  }
  npTitle.textContent = track.title || 'Track';
  npSub.textContent = track.subtitle || '';
  npArt.src = track.thumb || FALLBACK_ART;

  const gen = Number(curState.stream_gen || 0);
  const tgen = Number(curState.track_gen || 0);
  const cutMs = curState.cut_stream_ms;
  if (!shouldPlay) {
    liveStream.stop();
    curStreamGen = -1;
    curTrackGen = -1;
    return syncPlayButton();
  }
  if (gen !== curStreamGen || !liveStream.isMseActive()) {
    curStreamGen = gen;
    curTrackGen = tgen;
    streamHasStarted = false;
    liveStream.start(gen);
  } else {
    if (tgen !== curTrackGen) {
      curTrackGen = tgen;
      if (cutMs != null && Number.isFinite(Number(cutMs))) {
        liveStream.seekToCut(Number(cutMs));
      }
    }
    if (audio.paused) liveStream.resume();
  }
  syncPlayButton();
}

function updateFsIcon() {
  const btn = $('fsBtn');
  if (!btn) return;
  if (!isNativeFullscreen()) nativeFsVerified = false;
  btn.innerHTML = icon((nativeFsVerified || isScreenFilled()) ? 'fs-exit' : 'fs-enter');
}

const theme = createTheme({
  onApply: ({pref, effective, announce}) => {
    const btn = $('themeBtn');
    if (btn) btn.innerHTML = icon(effective === 'light' ? 'sun' : 'moon');
    const frame = $('remoteFrame');
    if (frame && frame.contentWindow) {
      try { frame.contentWindow.postMessage({type: 'plexcast_theme', pref}, location.origin); } catch {}
    }
    if (announce) {
      const label = pref === 'auto' ? `Auto (${effective === 'light' ? 'Day' : 'Night'})` : (pref === 'light' ? 'Day' : 'Night');
      showToast('Theme: ' + label);
    }
  },
});
const cycleTheme = () => theme.cycle();

/* --- Event Handlers & Controls --- */
const toggleTimeMode = () => { showRemaining = !showRemaining; updateTimelineUI(); };
const selectQueueTrack = (idx) => wsSend({type: 'control', action: 'queue_pick', index: idx});
const handleNext = () => wsSend({type: 'control', action: 'next'});
const handlePrev = () => wsSend({type: 'control', action: 'prev'});

function selectHistoryTrack(idx) {
  const trk = (curState.history || [])[idx];
  if (trk) wsSend({type: 'now_playing', track: trk, playing: true});
}

function switchTab(tab) {
  activeTab = tab;
  $$('.car-tab').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
  $('listScroller').scrollTop = 0;
  renderTab();
}

function onSeekTap(e) {
  const dur = getCurrentDurationMs();
  if (!dur) return;
  const rect = $('seekBar').getBoundingClientRect();
  const targetMs = Math.round(Math.min(1, Math.max(0, (e.clientX - rect.left) / rect.width)) * dur);
  stateBaseOffsetMs = targetMs;
  stateSyncedAtMs = Date.now();
  updateTimelineUI();
  wsSend({type: 'control', action: 'seek', position_ms: targetMs});
}

function togglePlay() {
  const wantPlay = !(!audio.paused && !audio.ended && !!audio.src);
  if (wantPlay) {
    ensureAudioAnalyser();
    const trk = activeTrack();
    if (trk) {
      if (!liveStream.isMseActive()) curStreamGen = -1;
      syncAudioStream(trk, true);
    }
  } else {
    audio.pause();
  }
  wsSend({type: 'control', action: wantPlay ? 'play' : 'pause'});
  syncPlayButton();
}

function toggleRemoteMode() {
  remoteMode = !remoteMode;
  const frame = $('remoteFrame'), btn = $('modeBtn'), tabs = $('carTabs');
  if (remoteMode) {
    if (vizOpen) toggleVizDrawer();
    if (!frame.src) frame.src = `/car/remote${tokQ}${tokQ ? '&' : '?'}embed=1`;
    frame.classList.add('open');
    if (tabs) tabs.style.display = 'none';
    if (btn) { btn.classList.add('remote-active'); btn.innerHTML = icon('player') + '<span>Player</span>'; }
  } else {
    frame.classList.remove('open');
    if (tabs) tabs.style.display = 'flex';
    if (btn) { btn.classList.remove('remote-active'); btn.innerHTML = icon('remote') + '<span>Remote</span>'; }
  }
}

/* --- Async Pairing & WebSocket --- */
async function startPairing() {
  if (pairTimer) clearInterval(pairTimer);
  lockEl.classList.remove('hidden');
  qrStatus.textContent = 'Generating QR...';
  const d = await (await fetch('/car/api/pair/new', {method: 'POST'})).json();
  qrImg.src = `/car/api/pair/qr/${encodeURIComponent(d.pair_id)}?t=${Date.now()}`;
  qrStatus.textContent = 'Waiting for iPhone scan...';
  pairTimer = setInterval(async () => {
    const sd = await (await fetch(`/car/api/pair/status/${encodeURIComponent(d.pair_id)}`)).json();
    if (sd.approved) {
      clearInterval(pairTimer);
      lockEl.classList.add('hidden');
      connectWS();
    } else if (sd.expired) {
      startPairing();
    }
  }, 1500);
}

async function toggleFullscreen() {
  const docEl = document.documentElement;
  const prevW = window.innerWidth, prevH = window.innerHeight;

  if (isNativeFullscreen() && (nativeFsVerified || isScreenFilled())) {
    try { await (document.exitFullscreen || document.webkitExitFullscreen).call(document); } catch {}
    nativeFsVerified = false;
    return updateFsIcon();
  }
  if (isScreenFilled()) {
    showToast(`Already fullscreen (${prevW}×${prevH})`);
    return updateFsIcon();
  }

  let entered = false;
  try {
    const req = docEl.requestFullscreen || docEl.webkitRequestFullscreen;
    if (req) {
      const res = req.call(docEl);
      await (res && typeof res.then === 'function'
        ? Promise.race([res.catch(() => {}), new Promise(r => setTimeout(r, 400))])
        : new Promise(r => setTimeout(r, 350)));
      await new Promise(r => setTimeout(r, 150));
      entered = isNativeFullscreen() && (window.innerWidth > prevW + 20 || window.innerHeight > prevH + 20 || isScreenFilled());
    }
  } catch {
    entered = false;
  }

  if (entered) {
    nativeFsVerified = true;
    updateFsIcon();
    return showToast(`Fullscreen active (${window.innerWidth}×${window.innerHeight})`);
  }

  // Tesla Chromium sets fullscreenElement without resizing the pane; clear before YouTube fallback
  if (isNativeFullscreen()) {
    try { await (document.exitFullscreen || document.webkitExitFullscreen).call(document); } catch {}
  }
  nativeFsVerified = false;
  updateFsIcon();

  const dims = `${window.innerWidth}×${window.innerHeight}`;
  if (Date.now() - Number(sessionStorage.getItem('plexcast_fs_yt') || 0) < 15000) {
    return showToast(`Fullscreen unchanged (${dims}) — requires Park`);
  }
  try {
    // Preserve existing query params (e.g. diag=1, token) when redirecting into YouTube fullscreen
    const ytTarget = new URL(location.href);
    ytTarget.searchParams.set('fft', '1');
    sessionStorage.setItem('plexcast_fs_yt', String(Date.now()));
    showToast(`Opening YouTube fullscreen (${dims})...`);
    window.top.location.href = 'https://www.youtube.com/redirect?q=' + encodeURIComponent(ytTarget.toString());
  } catch {
    showToast(`Fullscreen unavailable (${dims})`);
  }
}

function connectWS() {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  ws = new WebSocket(`${proto}//${location.host}/car/ws${tokQ}${tokQ ? '&' : '?'}role=player`);
  ws.binaryType = 'arraybuffer';
  ws.onopen = () => {
    wsBadge.textContent = 'Live';
    if (typeof syncServerFftSub === 'function') syncServerFftSub();
  };
  ws.onmessage = (e) => {
    if (e.data instanceof ArrayBuffer) {
      if (typeof onServerFftFrame === 'function') onServerFftFrame(e.data);
      return;
    }
    const msg = JSON.parse(e.data);
    if (msg.type === 'state') {
      render(msg.state);
    } else if (msg.type === 'heartbeat') {
      if (msg.stream_gen != null && Number(msg.stream_gen) !== curStreamGen && curState.playing && activeTrack()) {
        curState.stream_gen = Number(msg.stream_gen);
        syncAudioStream(activeTrack(), true);
      }
      if (msg.track_start_stream_ms != null) {
        trackStartStreamMs = Number(msg.track_start_stream_ms) || 0;
      }
      stateBaseOffsetMs = Number(msg.position_ms || 0);
      stateSyncedAtMs = Date.now();
      updateTimelineUI();
      if ('mediaSession' in navigator && typeof navigator.mediaSession.setPositionState === 'function') {
        const durSec = Number(msg.duration_ms || 0) / 1000;
        const posSec = getEstimatedPosMs() / 1000;
        if (durSec > 0) {
          try {
            navigator.mediaSession.setPositionState({
              duration: durSec,
              playbackRate: msg.playing ? 1.0 : 0.0,
              position: Math.min(durSec, Math.max(0, posSec)),
            });
          } catch {}
        }
      }
    } else if (msg.type === 'shoutout') {
      nuggets.pushShoutout(msg.text || '', msg.sender || 'Remote');
    }
  };
  ws.onclose = () => { wsBadge.textContent = 'Reconnecting...'; setTimeout(connectWS, 2000); };
}

/* --- Global Listeners & Bootstrap --- */
if ('mediaSession' in navigator) {
  const bind = (action, fn) => { try { navigator.mediaSession.setActionHandler(action, fn); } catch {} };
  bind('play', () => { if (audio.paused) togglePlay(); });
  bind('pause', () => { if (!audio.paused) togglePlay(); });
  bind('nexttrack', handleNext);
  bind('previoustrack', handlePrev);
}

for (const ev of ['play', 'playing', 'pause', 'ended', 'emptied', 'error']) {
  audio.addEventListener(ev, syncPlayButton);
}
audio.addEventListener('playing', () => {
  if (!streamHasStarted) { streamHasStarted = true; stateSyncedAtMs = Date.now(); updateTimelineUI(); }
});
audio.addEventListener('pause', () => {
  if (streamHasStarted) { stateBaseOffsetMs = getEstimatedPosMs(); stateSyncedAtMs = Date.now(); }
});
npArt.onerror = () => { if (!npArt.src.endsWith(FALLBACK_ART)) npArt.src = FALLBACK_ART; };
liveStream.bindAudioEvents(() => !!curState.playing);

document.addEventListener('fullscreenchange', updateFsIcon);
document.addEventListener('webkitfullscreenchange', updateFsIcon);
window.addEventListener('resize', updateFsIcon);

// Unlock browser autoplay on first user gesture
document.addEventListener('pointerdown', () => {
  if (autoplayUnlocked) return;
  autoplayUnlocked = true;
  if (curState.playing && audio.paused && activeTrack()) {
    curStreamGen = -1;
    syncAudioStream(activeTrack(), true);
  }
}, {passive: true});

setInterval(() => { liveStream.tick(!!curState.playing); updateTimelineUI(); }, 500);

(async () => {
  syncPlayButton();
  renderTab();
  const d = await (await fetch('/car/api/session' + tokQ)).json();
  if (d.unlocked) { lockEl.classList.add('hidden'); connectWS(); }
  else startPairing();
})();

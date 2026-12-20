/* PlexCast mobile & embedded remote controller. Depends on dom.js ($, $$, el, mount). */

/* --- Constants --- */
const PLAYER_URL = location.origin + '/car/player';

const TILE_GRADIENTS = [
  'linear-gradient(135deg,#0284c7,#1d4ed8)',
  'linear-gradient(135deg,#059669,#065f46)',
  'linear-gradient(135deg,#ea580c,#991b1b)',
  'linear-gradient(135deg,#7c3aed,#4c1d95)',
  'linear-gradient(135deg,#db2777,#831843)',
  'linear-gradient(135deg,#0d9488,#115e59)',
  'linear-gradient(135deg,#ca8a04,#854d0e)',
  'linear-gradient(135deg,#4f46e5,#312e81)',
];

/* --- Globals & DOM Refs --- */
const urlParams = new URLSearchParams(location.search);
const isEmbed = urlParams.get('embed') === '1';
const tok = urlParams.get('token') || '';
const tokQ = tok ? ('?token=' + encodeURIComponent(tok)) : '';

const contentEl = $('content');
const drawerQueueCount = $('drawerQueueCount');
const drawerHistCount = $('drawerHistCount');
const searchInput = $('searchInput');
const searchClear = $('searchClear');

let curState = {};
let activeTab = 'home';
let inHistoryView = false;
let inQueueView = false;
let browseOffset = 0;
let browseTotal = 0;
let browseItems = [];
let searchTimer = null;
let searchSeq = 0;
let searchAbort = null;

/* --- Pure Helpers --- */
const fmtDur = (ms) => {
  if (!ms) return '';
  const s = Math.floor(ms / 1000);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
};

function showToast(text) {
  const t = $('toast');
  t.textContent = text;
  t.classList.add('show');
  clearTimeout(showToast._tm);
  showToast._tm = setTimeout(() => t.classList.remove('show'), 2200);
}

const apiUrl = (path, query = '') => `${path}${tokQ}${query ? (tokQ ? '&' : '?') + query : ''}`;

/* --- DOM Builders & Rendering --- */
const makeCard = (item) => el('div', {cls: 'card' + (item.kind === 'artist' ? ' artist' : ''), onclick: () => onSelectItem(item)},
  artImg(item.thumb, {cls: 'card-art', loading: 'lazy', alt: item.title || ''}),
  el('div', {cls: 'card-t', text: item.title || 'Untitled'}),
  el('div', {cls: 'card-s', text: item.subtitle || item.kind || ''}),
);

const makeSongRow = (trk, defaultMode = 'queue') => el('div', {
  cls: 'song-row',
  onclick: () => playPayload({tracks: [trk], mode: defaultMode, title: trk.title}),
},
  artImg(trk.thumb, {loading: 'lazy', alt: ''}),
  el('div', {cls: 'song-row-txt'},
    el('div', {cls: 'song-row-t', text: trk.title || 'Track'}),
    el('div', {cls: 'song-row-s', text: trk.subtitle || trk.artist || ''}),
  ),
  el('div', {cls: 'song-dur', text: fmtDur(trk.duration_ms)}),
  defaultMode !== 'play_now' && el('button', {
    cls: 'song-play-now',
    title: 'Play now',
    'aria-label': 'Play now',
    html: icon('play', 'ic sm'),
    onclick: (e) => {
      e.stopPropagation();
      playPayload({tracks: [trk], mode: 'play_now', title: trk.title});
    },
  }),
);

const makeShelf = (title, items) => (items && items.length ? el('section', {cls: 'shelf'},
  el('div', {cls: 'shelf-title', text: title}),
  el('div', {cls: 'carousel'}, items.map(makeCard)),
) : null);

const makeRadioSection = (title, items, subLabel, gradOffset) => (items && items.length ? [
  el('div', {cls: 'shelf-title', text: title}),
  el('div', {cls: 'radio-grid'}, items.map((item, idx) => el('div', {
    cls: 'radio-tile',
    style: {background: TILE_GRADIENTS[(idx + gradOffset) % TILE_GRADIENTS.length]},
    onclick: () => openDetailView(item),
  },
    el('div', {cls: 'rt-title', text: item.title}),
    el('div', {cls: 'rt-sub', html: `${icon('radio', 'ic sm')} ${subLabel}`}),
  ))),
] : null);

function renderDetailList(cfg) {
  const hero = el('div', {cls: 'detail-hero'},
    cfg.thumb || !cfg.fallbackIcon
      ? artImg(cfg.thumb, {cls: 'detail-art', alt: cfg.title || ''})
      : el('div', {cls: 'detail-art', html: cfg.fallbackIcon}),
    el('div', {cls: 'detail-meta'},
      el('div', {cls: 'detail-title', text: cfg.title}),
      el('div', {cls: 'detail-sub', text: cfg.subtitle}),
    ),
  );

  const body = cfg.tracks.length
    ? [
        el('div', {cls: 'detail-actions'},
          el('button', {
            cls: 'act-btn primary',
            html: `${icon('play', 'ic')} Queue All`,
            onclick: () => playPayload({tracks: cfg.tracks, mode: 'queue', shuffle: false, title: cfg.title}),
          }),
          el('button', {
            cls: 'act-btn secondary',
            html: `${icon('shuffle', 'ic sm')} Queue All Shuffled`,
            onclick: () => playPayload({tracks: cfg.tracks, mode: 'queue', shuffle: true, title: cfg.title + ' (Shuffled)'}),
          }),
        ),
        el('div', {cls: 'song-list'}, cfg.tracks.map(t => makeSongRow(t, cfg.defaultMode || 'queue'))),
      ]
    : el('div', {cls: 'empty', text: 'No tracks yet.'});

  mount(contentEl, el('div', {cls: 'detail-wrap'},
    el('button', {cls: 'detail-back', html: `${icon('back', 'ic sm')} Back`, onclick: cfg.onBack}),
    hero,
    body,
  ));
}

function renderState(st) {
  curState = st || {};
  const connected = !!curState.player_connected;
  pairing.onConnectionChange(connected);
  drawerQueueCount.textContent = String((curState.queue || []).length);
  drawerHistCount.textContent = String((curState.history || []).length);
  if (inHistoryView) renderHistoryTracks();
  if (inQueueView) renderQueueTracks();

  const cur = curState.override_track || curState.current_track || null;
  $('npTitle').textContent = cur ? cur.title : 'Nothing playing';
  $('npSub').textContent = cur ? (cur.subtitle || '') : (connected ? 'Tesla ready' : 'Open menu to pair Tesla');
  $('npArt').src = (cur && cur.thumb) || FALLBACK_ART;
  $('playBtn').innerHTML = icon(curState.playing ? 'pause' : 'play', 'ic');
}

function renderQueueTracks() {
  const q = curState.queue || [];
  const hero = el('div', {cls: 'detail-hero'},
    el('div', {cls: 'detail-art', html: icon('queue', 'ic lg')}),
    el('div', {cls: 'detail-meta'},
      el('div', {cls: 'detail-title', text: 'Queue'}),
      el('div', {cls: 'detail-sub', text: `${q.length} upcoming track${q.length === 1 ? '' : 's'}`}),
    ),
  );
  const body = q.length
    ? [
        el('div', {cls: 'detail-actions single'},
          el('button', {
            cls: 'act-btn danger',
            html: `${icon('trash', 'ic sm')} Clear Queue`,
            onclick: proposeQueueClear,
          }),
        ),
        el('div', {cls: 'song-list'}, q.map((trk, idx) => el('div', {
          cls: 'song-row',
          onclick: () => ctrl('queue_pick', idx),
        },
          artImg(trk.thumb, {cls: 'song-thumb', loading: 'lazy', alt: ''}),
          el('div', {cls: 'song-row-txt'},
            el('div', {cls: 'song-row-t', text: trk.title || 'Track'}),
            el('div', {cls: 'song-row-s', text: trk.subtitle || trk.artist || ''}),
          ),
          el('div', {cls: 'song-dur', text: fmtDur(trk.duration_ms)}),
          el('button', {
            cls: 'song-del',
            title: 'Remove from queue',
            'aria-label': 'Remove from queue',
            html: icon('trash', 'ic sm'),
            onclick: (e) => {
              e.stopPropagation();
              proposeQueueRemove(idx, trk);
            },
          }),
        ))),
      ]
    : el('div', {cls: 'empty', text: 'Queue is empty.'});

  mount(contentEl, el('div', {cls: 'detail-wrap'},
    el('button', {cls: 'detail-back', html: `${icon('back', 'ic sm')} Back`, onclick: () => { inQueueView = false; switchTab(activeTab); }}),
    hero,
    body,
  ));
}

function renderHistoryTracks() {
  const hist = (curState.history || []).slice().reverse();
  renderDetailList({
    title: 'History',
    subtitle: `${hist.length} recently played tracks on Tesla`,
    thumb: '',
    fallbackIcon: icon('history', 'ic lg'),
    tracks: hist,
    defaultMode: 'play_now',
    onBack: () => { inHistoryView = false; switchTab(activeTab); },
  });
}

const theme = createTheme({
  listenMessage: true,
  onApply: ({pref, effective, announce}) => {
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute('content', effective === 'light' ? '#f1f5f9' : '#0a0d13');
    const label = pref === 'auto' ? 'Auto' : (pref === 'light' ? 'Day' : 'Night');
    const pill = $('drawerThemeStatus');
    if (pill) pill.textContent = label;
    if (announce) showToast('Theme: ' + label);
  },
});
const cycleTheme = () => theme.cycle();

/* --- Event Handlers & Navigation --- */
const openDrawer = () => { $('drawer').classList.add('open'); $('drawerBackdrop').classList.add('open'); };
const closeDrawer = () => { $('drawer').classList.remove('open'); $('drawerBackdrop').classList.remove('open'); };
const openHistoryView = () => { inQueueView = false; inHistoryView = true; contentEl.scrollTop = 0; renderHistoryTracks(); };
const openQueueView = () => { inHistoryView = false; inQueueView = true; contentEl.scrollTop = 0; renderQueueTracks(); };
const togglePlay = () => ctrl(curState.playing ? 'pause' : 'play');

function onSelectItem(item) {
  if (item.kind === 'track') playPayload({track_id: item.track_id, kind: 'track', mode: 'queue', title: item.title});
  else openDetailView(item);
}

function switchTab(tab) {
  inHistoryView = false;
  inQueueView = false;
  activeTab = tab;
  searchInput.value = '';
  searchClear.style.display = 'none';
  $$('.tab-btn').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
  contentEl.scrollTop = 0;
  if (tab === 'home') loadHome();
  else loadBrowse(tab);
}

function onSearchInput(val) {
  searchClear.style.display = val ? 'flex' : 'none';
  clearTimeout(searchTimer);
  if (searchAbort) { searchAbort.abort(); searchAbort = null; }
  const q = val.trim();
  if (!q) { searchSeq++; switchTab(activeTab); return; }
  searchTimer = setTimeout(() => runSearch(q), 420);
}

function clearSearch() {
  clearTimeout(searchTimer);
  if (searchAbort) { searchAbort.abort(); searchAbort = null; }
  searchSeq++;
  searchInput.value = '';
  searchClear.style.display = 'none';
  switchTab(activeTab);
}

/* --- Async API: Playback, Browse & Search --- */
async function ctrl(action, index = 0) {
  const r = await fetch('/car/api/control' + tokQ, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action, index}),
  });
  if (r.ok) {
    const d = await r.json().catch(() => ({}));
    if (d.state) renderState(d.state);
  }
}

async function proposeQueueRemove(index, trk) {
  const expected_rev = Number(curState.queue_rev || 0);
  try {
    const r = await fetch('/car/api/queue/remove' + tokQ, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({expected_rev, index, track_id: (trk && trk.track_id) || ''}),
    });
    const d = await r.json().catch(() => ({}));
    if (d.state) renderState(d.state);
    if (r.status === 409) return showToast(d.detail || 'Queue changed — refreshed');
    if (!r.ok) return showToast(d.detail || 'Could not remove track');
    showToast('Removed ' + ((trk && trk.title) || 'track'));
  } catch (e) {
    showToast('Remove failed: ' + e.message);
  }
}

async function proposeQueueClear() {
  const expected_rev = Number(curState.queue_rev || 0);
  try {
    const r = await fetch('/car/api/queue/clear' + tokQ, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({expected_rev}),
    });
    const d = await r.json().catch(() => ({}));
    if (d.state) renderState(d.state);
    if (r.status === 409) return showToast(d.detail || 'Queue changed — refreshed');
    if (!r.ok) return showToast(d.detail || 'Could not clear queue');
    showToast('Queue cleared');
  } catch (e) {
    showToast('Clear failed: ' + e.message);
  }
}

const SHOUTOUT_VOICES = [
  {id: 'male_deep', label: 'Male — Deep voice'},
  {id: 'male_quippy', label: 'Male — Quippy'},
  {id: 'female_smoky', label: 'Female — Smoky'},
  {id: 'female_chipper', label: 'Female — Chipper'},
];
let shoutoutVoice = localStorage.getItem('plexcast_shoutout_voice') || 'male_deep';

function selectShoutoutVoice(id) {
  shoutoutVoice = id;
  try { localStorage.setItem('plexcast_shoutout_voice', id); } catch {}
  $$('.voice-pill').forEach(b => b.classList.toggle('active', b.dataset.voice === id));
}

async function sendShoutout() {
  const input = $('shoutoutInput');
  const fromInput = $('shoutoutFrom');
  const btn = $('shoutoutSendBtn');
  if (!input) return;
  const text = (input.value || '').trim();
  if (!text) return;
  const typedFrom = (fromInput && fromInput.value || '').trim();
  const sender = typedFrom || (localStorage.getItem('plexcast_shoutout_from') || 'Remote').trim() || 'Remote';
  localStorage.setItem('plexcast_shoutout_from', sender);
  const origLabel = btn ? btn.textContent : 'Send Shoutout';
  if (btn) {
    btn.disabled = true;
    btn.textContent = shoutoutVoice === 'off' ? 'Sending...' : 'Generating DJ voice...';
  }
  try {
    const r = await fetch('/car/api/shoutout' + tokQ, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({text, sender, voice_style: shoutoutVoice}),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) {
      return showToast(d.detail || 'Could not send shoutout');
    }
    input.value = '';
    if (d.voiced) {
      showToast('DJ shoutout on air!');
    } else if (shoutoutVoice === 'off') {
      showToast('Shoutout sent to player screens');
    } else {
      const reasons = {
        rate_limited: 'DJ rate limited',
        timeout: 'DJ timed out',
        no_listeners: 'no player listening',
        no_api_key: 'Gemini key not set',
      };
      showToast(`Shoutout sent (text only — ${reasons[d.voice_reason] || 'DJ unavailable'})`);
    }
  } catch (e) {
    showToast('Shoutout failed: ' + e.message);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = origLabel;
    }
  }
}

async function playPayload(payload) {
  const isNow = payload.mode === 'play_now';
  const wasEmpty = !(curState.override_track || curState.current_track);
  showToast((isNow || wasEmpty ? 'Starting ' : 'Queuing ') + (payload.title || 'tracks') + '...');
  try {
    const r = await fetch('/car/api/play' + tokQ, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload),
    });
    if (!r.ok) {
      const d = await r.json().catch(() => ({}));
      return showToast(d.detail || 'Could not queue item');
    }
    const data = await r.json();
    if (data.state) renderState(data.state);
    showToast((isNow || wasEmpty ? 'Playing ' : 'Queued ') + (payload.title || 'tracks'));
  } catch (e) {
    showToast('Action failed: ' + e.message);
  }
}

async function openDetailView(item) {
  inHistoryView = false;
  inQueueView = false;
  contentEl.scrollTop = 0;
  mount(contentEl, el('div', {cls: 'empty', text: 'Loading tracks...'}));
  const d = await (await fetch(apiUrl('/car/api/detail', `track_id=${encodeURIComponent(item.track_id)}&kind=${encodeURIComponent(item.kind)}`))).json();
  const tracks = d.tracks || [];
  renderDetailList({
    title: item.title || 'Tracks',
    subtitle: `${item.subtitle || item.kind} · ${tracks.length} tracks`,
    thumb: item.thumb || '',
    fallbackIcon: (item.kind === 'station' || item.kind === 'genre') ? icon('radio', 'ic sm') : '',
    tracks,
    onBack: () => { const q = searchInput.value.trim(); if (q) runSearch(q); else switchTab(activeTab); },
  });
}

async function loadHome() {
  inHistoryView = false;
  inQueueView = false;
  mount(contentEl, el('div', {cls: 'empty', text: 'Loading shelves...'}));
  const d = await (await fetch('/car/api/home' + tokQ)).json();
  const shelves = (d.shelves || []).map(sh => makeShelf(sh.title, sh.items)).filter(Boolean);
  mount(contentEl, shelves.length ? shelves : el('div', {cls: 'empty', text: 'No shelves found.'}));
}

const shoutoutInputStyle = 'width:100%;height:42px;margin-bottom:10px;background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:0 12px;color:var(--txt);font-family:var(--font);font-size:14px;outline:none;';

function openShoutoutView() {
  inHistoryView = false;
  inQueueView = false;
  contentEl.scrollTop = 0;
  const savedFrom = localStorage.getItem('plexcast_shoutout_from') || '';
  mount(contentEl, el('div', {cls: 'detail-wrap'},
    el('button', {cls: 'detail-back', html: `${icon('back', 'ic sm')} Back`, onclick: () => switchTab(activeTab)}),
    el('div', {cls: 'shelf-title', style: {padding: '0 0 6px'}, text: 'Shoutout to Player Screens'}),
    el('div', {cls: 'detail-sub', style: {marginBottom: '14px'}, text: 'Send a quick message to the Playing Now nuggets feed on connected car and home screens.'}),
    el('input', {
      id: 'shoutoutFrom',
      type: 'text',
      maxlength: '32',
      placeholder: 'From (e.g. Car 1)',
      style: shoutoutInputStyle,
      value: savedFrom,
    }),
    el('input', {
      id: 'shoutoutInput',
      type: 'text',
      maxlength: '180',
      placeholder: 'Message (e.g. Coffee stop at exit 42?)',
      style: shoutoutInputStyle,
    }),
    el('div', {cls: 'voice-label', text: 'DJ Voice Style'}),
    el('div', {cls: 'voice-grid'},
      SHOUTOUT_VOICES.map(v => el('button', {
        cls: 'voice-pill' + (shoutoutVoice === v.id ? ' active' : ''),
        'data-voice': v.id,
        type: 'button',
        onclick: () => selectShoutoutVoice(v.id),
        text: v.label,
      })),
    ),
    el('div', {cls: 'voice-off-row'},
      el('button', {
        cls: 'voice-pill voice-off' + (shoutoutVoice === 'off' ? ' active' : ''),
        'data-voice': 'off',
        type: 'button',
        onclick: () => selectShoutoutVoice('off'),
        text: 'Text only (no DJ voice)',
      }),
    ),
    el('button', {
      id: 'shoutoutSendBtn',
      cls: 'btn-primary',
      onclick: sendShoutout,
      text: 'Send Shoutout',
    }),
  ));
}

async function loadBrowse(tab, append = false) {
  inHistoryView = false;
  inQueueView = false;
  if (!append) {
    browseOffset = 0;
    browseItems = [];
    mount(contentEl, el('div', {cls: 'empty', text: `Loading ${tab}...`}));
  }
  const d = await (await fetch(apiUrl('/car/api/browse', `tab=${tab}&start=${browseOffset}&size=60`))).json();

  if (tab === 'radios') {
    return mount(contentEl,
      makeRadioSection('Plexamp Stations', d.stations || [], 'Station', 0),
      makeRadioSection('Genre Radios', d.genres || [], 'Genre Radio', 3),
    );
  }

  browseTotal = d.total || 0;
  browseItems = browseItems.concat(d.items || []);
  browseOffset = browseItems.length;
  if (!browseItems.length) return mount(contentEl, el('div', {cls: 'empty', text: `No ${tab} found in Plex.`}));

  mount(contentEl,
    el('div', {cls: 'shelf-title', text: `${tab.charAt(0).toUpperCase() + tab.slice(1)} (${browseTotal})`}),
    el('div', {cls: 'grid'}, browseItems.map(makeCard)),
    browseItems.length < browseTotal && el('button', {
      cls: 'load-more',
      text: `Load more (${browseItems.length} / ${browseTotal})`,
      onclick: () => loadBrowse(tab, true),
    }),
  );
}

async function runSearch(q) {
  inHistoryView = false;
  inQueueView = false;
  const seq = ++searchSeq;
  if (searchAbort) searchAbort.abort();
  searchAbort = new AbortController();
  mount(contentEl, el('div', {cls: 'empty', text: 'Searching...'}));
  try {
    const r = await fetch(apiUrl('/car/api/search', `q=${encodeURIComponent(q)}`), {signal: searchAbort.signal});
    const d = await r.json();
    if (seq !== searchSeq) return; // Drop stale out-of-order responses
    const artists = d.artists || [], albums = d.albums || [], playlists = d.playlists || [], tracks = d.tracks || [];
    if (!artists.length && !albums.length && !playlists.length && !tracks.length) {
      return mount(contentEl, el('div', {cls: 'empty', text: `No results for "${q}"`}));
    }
    mount(contentEl,
      makeShelf('Artists', artists),
      makeShelf('Albums', albums),
      makeShelf('Playlists', playlists),
      tracks.length ? el('section', {cls: 'shelf'},
        el('div', {cls: 'shelf-title', text: 'Songs'}),
        el('div', {cls: 'song-list', style: {padding: '0 16px'}}, tracks.map(t => makeSongRow(t, 'queue'))),
      ) : null,
    );
  } catch (e) {
    if (e.name !== 'AbortError' && seq === searchSeq) mount(contentEl, el('div', {cls: 'empty', text: 'Search failed.'}));
  }
}

/* --- Encapsulated Pairing, WebAuthn Passkeys & QR Scanner --- */
function createPairingController({playerUrl, tokQ, initialPair, onToast}) {
  const overlay = $('pairOverlay');
  const dot = $('pairDot');
  const overlayDot = $('overlayDot');
  const titleEl = $('overlayStatusTitle');
  const subEl = $('overlayStatusSub');
  const drawerStatus = $('drawerPairStatus');
  const drawerPk = $('drawerPkStatus');
  const msgEl = $('pairMsg');
  const pkBtn = $('pkBtn');

  let pending = initialPair || '';
  let prompted = false;
  let stream = null;
  let raf = null;

  const b64uToBuf = (s) => {
    const b = atob((s + '='.repeat((4 - s.length % 4) % 4)).replace(/-/g, '+').replace(/_/g, '/'));
    return Uint8Array.from(b, c => c.charCodeAt(0)).buffer;
  };
  const bufToB64u = (buf) => btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');

  const open = (manual = false) => { overlay.classList.add('open'); if (manual) msgEl.textContent = ''; };
  const stopScan = () => {
    if (raf) { cancelAnimationFrame(raf); raf = null; }
    if (stream) { stream.getTracks().forEach(t => t.stop()); stream = null; }
    const video = $('qrVideo'), box = $('qrScannerBox');
    if (video) video.srcObject = null;
    if (box) box.classList.remove('open');
  };
  const close = () => { stopScan(); overlay.classList.remove('open'); };

  function onConnectionChange(connected) {
    dot.classList.toggle('connected', connected);
    overlayDot.classList.toggle('connected', connected);
    drawerStatus.textContent = connected ? 'Connected' : 'Not Paired';
    drawerStatus.className = 'di-right ' + (connected ? 'ok' : 'warn');
    if (connected) {
      titleEl.textContent = 'Tesla Connected';
      subEl.textContent = 'Your car player is live. Browse and play anything from Plex.';
      if (!pending && overlay.classList.contains('open') && prompted) {
        close();
        onToast('Tesla connected');
      }
    } else {
      titleEl.textContent = 'Tesla Not Paired';
      subEl.textContent = 'Send the player URL to your Tesla, then scan its QR code.';
    }
    if (!prompted) {
      prompted = true;
      if (!connected || pending) open(false);
    }
  }

  async function copyUrl() {
    try { await navigator.clipboard.writeText(playerUrl); msgEl.textContent = 'Copied ' + playerUrl; }
    catch { msgEl.textContent = playerUrl; }
  }

  async function share() {
    if (navigator.share) {
      try {
        await navigator.share({title: 'PlexCast Player', text: 'Open PlexCast in Tesla', url: playerUrl});
        msgEl.textContent = 'Sent! Now open the QR Scanner below.';
        return;
      } catch (e) {
        if (e.name === 'AbortError') return;
      }
    }
    copyUrl();
  }

  async function refreshBadge() {
    try {
      const d = await (await fetch('/car/api/passkey/status' + tokQ)).json();
      pkBtn.textContent = d.registered ? 'Face ID Passkey Active' : 'Setup Face ID Passkey';
      drawerPk.textContent = d.registered ? 'Active' : 'Setup';
      drawerPk.className = 'di-right' + (d.registered ? ' ok' : '');
    } catch {}
  }

  async function registerPasskey() {
    try {
      const optR = await fetch('/car/api/passkey/register/options', {method: 'POST'});
      if (!optR.ok) return onToast('Connect over WireGuard or home Wi-Fi');
      const opts = await optR.json();
      const cid = opts.challenge_id || '';
      delete opts.challenge_id;
      opts.challenge = b64uToBuf(opts.challenge);
      opts.user.id = b64uToBuf(opts.user.id);
      if (opts.excludeCredentials) opts.excludeCredentials.forEach(c => c.id = b64uToBuf(c.id));
      const cred = await navigator.credentials.create({publicKey: opts});
      const ver = await (await fetch('/car/api/passkey/register/verify', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          challenge_id: cid,
          id: cred.id,
          rawId: bufToB64u(cred.rawId),
          type: cred.type,
          response: {
            attestationObject: bufToB64u(cred.response.attestationObject),
            clientDataJSON: bufToB64u(cred.response.clientDataJSON),
          },
        }),
      })).json();
      if (ver.registered) {
        msgEl.textContent = 'Face ID Passkey registered!';
        onToast('Face ID Passkey active');
        refreshBadge();
      }
    } catch (e) {
      msgEl.textContent = 'Passkey cancelled or failed: ' + e.message;
    }
  }

  async function getAssertion() {
    const optR = await fetch('/car/api/passkey/auth/options', {method: 'POST'});
    if (!optR.ok) throw new Error('Connect over WireGuard or home Wi-Fi to unlock.');
    const opts = await optR.json();
    if (!opts.required) return {assertion: '', cid: ''};
    const cid = opts.challenge_id || '';
    delete opts.challenge_id;
    opts.challenge = b64uToBuf(opts.challenge);
    opts.allowCredentials.forEach(c => c.id = b64uToBuf(c.id));
    const ass = await navigator.credentials.get({publicKey: opts});
    return {
      cid,
      assertion: JSON.stringify({
        id: ass.id,
        rawId: bufToB64u(ass.rawId),
        type: ass.type,
        response: {
          authenticatorData: bufToB64u(ass.response.authenticatorData),
          clientDataJSON: bufToB64u(ass.response.clientDataJSON),
          signature: bufToB64u(ass.response.signature),
          userHandle: ass.response.userHandle ? bufToB64u(ass.response.userHandle) : null,
        },
      }),
    };
  }

  async function approve() {
    if (!pending) return;
    msgEl.textContent = 'QR scanned — verifying Face ID...';
    try {
      const {assertion, cid} = await getAssertion();
      const r = await fetch('/car/api/pair/approve', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({pair: pending, assertion, challenge_id: cid}),
      });
      const d = await r.json();
      if (r.ok) {
        pending = '';
        $('pendingPairCard').style.display = 'none';
        msgEl.textContent = d.message || 'Tesla unlocked!';
        onToast('Tesla unlocked');
        setTimeout(close, 800);
      } else {
        $('pendingPairCard').style.display = 'block';
        msgEl.textContent = d.detail || 'Unlock failed.';
      }
    } catch {
      const card = $('pendingPairCard');
      card.style.display = 'block';
      card.scrollIntoView({behavior: 'smooth', block: 'center'});
      msgEl.textContent = 'Tap Unlock Tesla (Face ID) to confirm.';
    }
  }

  async function startScan() {
    stopScan();
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      msgEl.textContent = 'Camera API unavailable — use iPhone Camera on the Tesla QR.';
      return;
    }
    const box = $('qrScannerBox'), video = $('qrVideo'), canvas = $('qrCanvas');
    const ctx = canvas.getContext('2d', {willReadFrequently: true});
    msgEl.textContent = 'Point camera at the Tesla QR code...';
    try {
      stream = await navigator.mediaDevices.getUserMedia({video: {facingMode: {ideal: 'environment'}}, audio: false});
      video.srcObject = stream;
      await video.play();
      box.classList.add('open');
      let last = 0;
      const tick = (ts) => {
        if (!stream) return;
        if (ts - last > 130 && video.readyState === video.HAVE_ENOUGH_DATA) {
          last = ts;
          const scale = Math.min(1, 480 / (video.videoWidth || 480));
          const w = Math.floor((video.videoWidth || 480) * scale);
          const h = Math.floor((video.videoHeight || 480) * scale);
          if (w > 0 && h > 0) {
            canvas.width = w; canvas.height = h;
            ctx.drawImage(video, 0, 0, w, h);
            const img = ctx.getImageData(0, 0, w, h);
            const code = window.jsQR ? window.jsQR(img.data, w, h, {inversionAttempts: 'dontInvert'}) : null;
            if (code && code.data && code.data.includes('pair=')) {
              stopScan();
              pending = code.data;
              approve();
              return;
            }
          }
        }
        raf = requestAnimationFrame(tick);
      };
      raf = requestAnimationFrame(tick);
    } catch (e) {
      msgEl.textContent = 'Camera error: ' + e.message;
    }
  }

  return {
    open, close, onConnectionChange, share, copyUrl, refreshBadge, registerPasskey, approve, startScan, stopScan,
    get hasPending() { return !!pending; },
  };
}

const pairing = createPairingController({
  playerUrl: PLAYER_URL,
  tokQ,
  initialPair: urlParams.get('pair') || '',
  onToast: showToast,
});
const openPairing = (manual = false) => pairing.open(manual);
const closePairing = () => pairing.close();
const shareToTesla = () => pairing.share();
const copyPlayerUrl = () => pairing.copyUrl();
const registerPasskey = () => pairing.registerPasskey();
const approvePendingPair = () => pairing.approve();
const startQrScanner = () => pairing.startScan();
const stopQrScanner = () => pairing.stopScan();

function connectWS() {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const ws = new WebSocket(`${proto}//${location.host}/car/ws${tokQ}`);
  ws.onmessage = (e) => { const msg = JSON.parse(e.data); if (msg.type === 'state') renderState(msg.state); };
  ws.onclose = () => setTimeout(connectWS, 2000);
}

/* --- Global Listeners & Bootstrap --- */
$('npArt').onerror = function () { if (!this.src.endsWith(FALLBACK_ART)) this.src = FALLBACK_ART; };
if (isEmbed) document.body.classList.add('embed');

if (pairing.hasPending) {
  history.replaceState(null, '', '/car/remote' + tokQ);
  pairing.open(false);
  pairing.approve();
}
if (!isEmbed) { connectWS(); pairing.refreshBadge(); }
loadHome();

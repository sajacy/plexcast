/* Shared audio analyser (local Web Audio + opt-in belt-synced server FFT fallback),
 * 24 FPS canvas loop, A/V latency compensation, and visualizer plugin registry.
 */

const NUM_BARS = 48;
const VIZ_KEY = 'plexcast_viz_mode';
const VIZ_OFFSET_KEY = 'plexcast_viz_offset_ms';
const VIZ_FRAME_MS = 1000 / 24;        // 24 FPS (~41.67ms): steady 3:2 pulldown on 60 Hz
const MAX_CANVAS_W = 960;              // Cap backing width to cut fill cost on 1080p/4K/Retina
const IDLE_STOP_FRAMES = 24;           // ~1s of decay after pause before halting rAF
const SYNC_OFFSET_STEPS = [0, 50, 100, 150, 200, 250, 300, -100, -50];
const SERVER_FFT_WAVE_LEN = 256;
const SERVER_FFT_FRAME_BYTES = 4 + NUM_BARS + SERVER_FFT_WAVE_LEN * 2;
const SERVER_FFT_MAX_QUEUE = 140;      // ~7s of 20 FPS frames for 4s MSE buffer + outputLatency sync
const ZERO_ANALYSER_THRESHOLD = 120;   // ~5s @ 24 FPS of all-zero local FFT triggers server FFT fallback
const LOCAL_BAR_SLOTS = 60;            // ~2.5s @ 24 FPS pre-allocated ring for outputLatency spikes
const LOCAL_WAVE_SLOTS = 48;           // ~2.0s @ 24 FPS lazily allocated only when delayMs > 20ms

const vizRegistry = Object.create(null);
const resizedPlugins = new Set();
let vizMode = localStorage.getItem(VIZ_KEY) || 'winamp';
let audioCtx = null;
let mediaSrc = null;
let analyser = null;
let splitter = null;
let analyserL = null;
let analyserR = null;
let analyserConnected = false;
let stereoConnected = false;
let freqBuf = null;
let waveBuf = new Uint8Array(SERVER_FFT_WAVE_LEN).fill(128);
let waveBufL = new Uint8Array(SERVER_FFT_WAVE_LEN).fill(128);
let waveBufR = new Uint8Array(SERVER_FFT_WAVE_LEN).fill(128);
let specLUT = null;
const barValues = new Uint16Array(NUM_BARS);
const liveBars = new Uint16Array(NUM_BARS);
let vizOpen = false;
let vizRaf = null;
let prevRafTs = 0;
let frameAcc = VIZ_FRAME_MS;
let idleTicks = 0;
let vizObserver = null;

/* --- Per-Device A/V Sync Offset (Auto outputLatency + Manual Nudge) --- */
const readInitialOffsetMs = () => {
  try {
    if (typeof location !== 'undefined') {
      const q = new URLSearchParams(location.search).get('vizOffset');
      if (q !== null && q !== '') {
        const parsed = Math.max(-300, Math.min(300, Math.round(Number(q) || 0)));
        localStorage.setItem(VIZ_OFFSET_KEY, String(parsed));
        return parsed;
      }
    }
    return Math.max(-300, Math.min(300, Math.round(Number(localStorage.getItem(VIZ_OFFSET_KEY) || 0))));
  } catch {
    return 0;
  }
};
let userOffsetMs = readInitialOffsetMs();

const formatOffsetMs = (ms) => (ms > 0 ? `+${ms}ms` : `${ms}ms`);

function updateSyncBtnUI() {
  if (typeof document === 'undefined') return;
  const btn = document.getElementById('vizSyncBtn');
  if (!btn) return;
  btn.textContent = formatOffsetMs(userOffsetMs);
  btn.classList.toggle('adjusted', userOffsetMs !== 0);
}

function cycleVizSyncOffset() {
  const curIdx = SYNC_OFFSET_STEPS.indexOf(userOffsetMs);
  const nextIdx = curIdx >= 0 ? (curIdx + 1) % SYNC_OFFSET_STEPS.length : 0;
  userOffsetMs = SYNC_OFFSET_STEPS[nextIdx];
  try { localStorage.setItem(VIZ_OFFSET_KEY, String(userOffsetMs)); } catch {}
  updateSyncBtnUI();
  const label = formatOffsetMs(userOffsetMs);
  if (typeof showToast === 'function') showToast('Viz Sync: ' + label);
}

const getBaseLatMs = () => (audioCtx && Number.isFinite(audioCtx.baseLatency) ? Math.round(audioCtx.baseLatency * 1000) : 0);
const getOutLatMs = () => (audioCtx && Number.isFinite(audioCtx.outputLatency) ? Math.round(audioCtx.outputLatency * 1000) : 0);
const getAutoLatencyMs = () => getBaseLatMs() + getOutLatMs();
const getTotalDelayMs = () => Math.max(0, getAutoLatencyMs() + userOffsetMs);

/* --- Lightweight Local Delay Ring Buffer (zero GC for bars; lazy wave rings) --- */
const localDelay = (() => {
  const barRing = Array.from({length: LOCAL_BAR_SLOTS}, () => ({ts: -1, bars: new Uint16Array(NUM_BARS)}));
  let barHead = -1;
  let barCount = 0;

  let monoRing = null;
  let monoHead = -1;
  let monoCount = 0;

  let stereoRing = null;
  let stereoHead = -1;
  let stereoCount = 0;

  const ensureMonoRing = (len) => {
    if (!monoRing || monoRing[0].data.length !== len) {
      monoRing = Array.from({length: LOCAL_WAVE_SLOTS}, () => ({ts: -1, data: new Uint8Array(len).fill(128)}));
      monoHead = -1;
      monoCount = 0;
    }
  };

  const ensureStereoRing = (len) => {
    if (!stereoRing || stereoRing[0].l.length !== len) {
      stereoRing = Array.from({length: LOCAL_WAVE_SLOTS}, () => ({
        ts: -1,
        l: new Uint8Array(len).fill(128),
        r: new Uint8Array(len).fill(128),
      }));
      stereoHead = -1;
      stereoCount = 0;
    }
  };

  function clear() {
    barHead = -1; barCount = 0;
    monoHead = -1; monoCount = 0;
    stereoHead = -1; stereoCount = 0;
  }

  function pushAndReadBars(src, dst, now, delayMs) {
    barHead = (barHead + 1) % LOCAL_BAR_SLOTS;
    const slot = barRing[barHead];
    slot.ts = now;
    slot.bars.set(src);
    if (barCount < LOCAL_BAR_SLOTS) barCount++;
    if (delayMs <= 20 || barCount < 2) { dst.set(src); return; }

    const targetTs = now - delayMs;
    let older = null;
    let newer = null;
    for (let i = 0; i < barCount; i++) {
      const idx = (barHead - i + LOCAL_BAR_SLOTS) % LOCAL_BAR_SLOTS;
      const cur = barRing[idx];
      if (cur.ts <= targetTs) { older = cur; break; }
      newer = cur;
    }
    if (!older) { dst.set((newer || slot).bars); return; }
    if (!newer || newer.ts <= older.ts) { dst.set(older.bars); return; }
    const t = Math.max(0, Math.min(1, (targetTs - older.ts) / (newer.ts - older.ts)));
    for (let i = 0; i < NUM_BARS; i++) {
      const a = older.bars[i];
      dst[i] = (a + (newer.bars[i] - a) * t + 0.5) | 0;
    }
  }

  function pushAndReadWave(src, now, delayMs) {
    if (delayMs <= 20) return;
    ensureMonoRing(src.length);
    monoHead = (monoHead + 1) % LOCAL_WAVE_SLOTS;
    const slot = monoRing[monoHead];
    slot.ts = now;
    slot.data.set(src);
    if (monoCount < LOCAL_WAVE_SLOTS) monoCount++;

    const targetTs = now - delayMs;
    let best = slot;
    let bestErr = Math.abs(slot.ts - targetTs);
    for (let i = 1; i < monoCount; i++) {
      const cur = monoRing[(monoHead - i + LOCAL_WAVE_SLOTS) % LOCAL_WAVE_SLOTS];
      const err = Math.abs(cur.ts - targetTs);
      if (err < bestErr) { best = cur; bestErr = err; }
      else if (cur.ts < targetTs) break;
    }
    src.set(best.data);
  }

  function pushAndReadStereo(l, r, now, delayMs) {
    if (delayMs <= 20) return;
    ensureStereoRing(l.length);
    stereoHead = (stereoHead + 1) % LOCAL_WAVE_SLOTS;
    const slot = stereoRing[stereoHead];
    slot.ts = now;
    slot.l.set(l);
    slot.r.set(r);
    if (stereoCount < LOCAL_WAVE_SLOTS) stereoCount++;

    const targetTs = now - delayMs;
    let best = slot;
    let bestErr = Math.abs(slot.ts - targetTs);
    for (let i = 1; i < stereoCount; i++) {
      const cur = stereoRing[(stereoHead - i + LOCAL_WAVE_SLOTS) % LOCAL_WAVE_SLOTS];
      const err = Math.abs(cur.ts - targetTs);
      if (err < bestErr) { best = cur; bestErr = err; }
      else if (cur.ts < targetTs) break;
    }
    l.set(best.l);
    r.set(best.r);
  }

  function latest() {
    return {
      bars: barCount > 0 ? barRing[barHead].bars : liveBars,
      wave: monoCount > 0 ? monoRing[monoHead].data : waveBuf,
      waveL: stereoCount > 0 ? stereoRing[stereoHead].l : waveBufL,
      waveR: stereoCount > 0 ? stereoRing[stereoHead].r : waveBufR,
    };
  }

  return {clear, pushAndReadBars, pushAndReadWave, pushAndReadStereo, latest};
})();

/* --- Opt-in Server FFT Consumer (LG webOS / external_arc fallback) --- */
const serverFft = (() => {
  const force = typeof location !== 'undefined' && new URLSearchParams(location.search).get('fft') === '1';
  let active = force;
  let subscribed = false;
  let zeroFrames = 0;
  let frames = [];
  let lastSyncErrMs = 0;
  let lastBeltMs = 0;

  const sendSub = (want) => {
    if (typeof wsSend !== 'function') return;
    subscribed = want;
    wsSend({type: 'fft_sub', enabled: want});
  };

  function syncSub() {
    const hidden = typeof document !== 'undefined' && document.hidden;
    if (active && vizOpen && !hidden) sendSub(true);
    else if (subscribed) sendSub(false);
  }

  function pushFrame(buf) {
    if (!buf || buf.byteLength < SERVER_FFT_FRAME_BYTES) return;
    const beltMs = new DataView(buf).getUint32(0, true);
    // Reset buffer if stream belt jumped backward (track change / reconnect)
    if (frames.length && beltMs + 500 < frames[frames.length - 1].beltMs) frames = [];
    frames.push({
      beltMs,
      bars: new Uint8Array(buf, 4, NUM_BARS),
      waveL: new Uint8Array(buf, 4 + NUM_BARS, SERVER_FFT_WAVE_LEN),
      waveR: new Uint8Array(buf, 4 + NUM_BARS + SERVER_FFT_WAVE_LEN, SERVER_FFT_WAVE_LEN),
    });
    if (frames.length > SERVER_FFT_MAX_QUEUE) frames.splice(0, frames.length - SERVER_FFT_MAX_QUEUE);
  }

  function bracket() {
    if (!frames.length) return null;
    const speakerMs = typeof audio !== 'undefined' && Number.isFinite(audio.currentTime) ? audio.currentTime * 1000 : 0;
    const targetMs = speakerMs - getTotalDelayMs();
    if (speakerMs > 0) {
      // Keep at least one frame before targetMs so interpolation has a left bracket
      while (frames.length > 2 && frames[1].beltMs < targetMs - 150) frames.shift();
      // If frames align with the monotonic belt clock, bracket targetMs
      if (Math.abs(frames[0].beltMs - targetMs) < 10000) {
        let a = null;
        let b = null;
        for (let i = 0; i < frames.length; i++) {
          const f = frames[i];
          if (f.beltMs <= targetMs) a = f;
          else { b = f; break; }
        }
        if (a && b) {
          lastSyncErrMs = 0;
          lastBeltMs = a.beltMs;
          return {a, b, targetMs};
        }
        if (a) {
          lastSyncErrMs = Math.round(a.beltMs - targetMs);
          lastBeltMs = a.beltMs;
          return {a, b: a, targetMs};
        }
        lastSyncErrMs = Math.round(b.beltMs - targetMs);
        lastBeltMs = b.beltMs;
        return {a: b, b, targetMs};
      }
    }
    const last = frames[frames.length - 1];
    lastSyncErrMs = 0;
    lastBeltMs = last.beltMs;
    return {a: last, b: last, targetMs};
  }

  function sampleBarsInto(dst) {
    const pair = bracket();
    if (!pair) { dst.fill(0); return; }
    const {a, b, targetMs} = pair;
    if (a === b || b.beltMs <= a.beltMs) {
      for (let i = 0; i < NUM_BARS; i++) dst[i] = a.bars[i];
      return;
    }
    const t = Math.max(0, Math.min(1, (targetMs - a.beltMs) / (b.beltMs - a.beltMs)));
    for (let i = 0; i < NUM_BARS; i++) {
      const v0 = a.bars[i];
      dst[i] = (v0 + (b.bars[i] - v0) * t + 0.5) | 0;
    }
  }

  function pickNearestWaveFrame() {
    const pair = bracket();
    if (!pair) return null;
    const {a, b, targetMs} = pair;
    if (a === b) return a;
    // Never crossfade waveforms (avoids destructive phase cancellation)
    return Math.abs(a.beltMs - targetMs) <= Math.abs(b.beltMs - targetMs) ? a : b;
  }

  function noteLocalResult(hadSignal) {
    if (active) return;
    if (hadSignal) { zeroFrames = 0; return; }
    if (typeof audio !== 'undefined' && !audio.paused && audio.readyState >= 3) {
      zeroFrames++;
      if (zeroFrames >= ZERO_ANALYSER_THRESHOLD) {
        active = true;
        syncAudioTaps();
        syncSub();
      }
    }
  }

  return {
    get active() { return active; },
    get syncErrMs() { return lastSyncErrMs; },
    get lastBeltMs() { return lastBeltMs; },
    pushFrame,
    sampleBarsInto,
    pickNearestWaveFrame,
    noteLocalResult,
    syncSub,
    onDrawerToggle(open) {
      if (!open) { frames = []; zeroFrames = 0; }
      syncSub();
    },
  };
})();

function onServerFftFrame(buf) { serverFft.pushFrame(buf); }
function syncServerFftSub() { serverFft.syncSub(); }
function isServerFftActive() { return serverFft.active; }

// Single reused plugin context (mutated in-place, zero per-frame allocations)
const vizCtx = {
  w: 0,
  h: 0,
  ctx: null,
  ts: 0,
  numBars: NUM_BARS,
  bars: barValues,
  isPlaying: () => typeof audio !== 'undefined' && !audio.paused,
  sampleBars: sampleFreqBars,
  sampleWave,
  sampleStereo: sampleStereoWave,
  get freq() { return freqBuf; },
  get wave() { return waveBuf; },
  get waveL() { return waveBufL; },
  get waveR() { return waveBufR; },
  grid: {rows: 26, step: 8, barW: 8, slotW: 10, padX: 1, path: null},
  clear(color = '#05070b') {
    if (this.ctx && this.w && this.h) {
      this.ctx.fillStyle = color;
      this.ctx.fillRect(0, 0, this.w, this.h);
    }
  },
  toast(msg) {
    if (typeof showToast === 'function') showToast(msg);
  },
};

function registerVisualizer(id, plugin) {
  vizRegistry[id] = plugin;
}

function ensurePluginResized(id) {
  if (!vizCtx.ctx || !vizCtx.w || !vizCtx.h || resizedPlugins.has(id)) return;
  const p = vizRegistry[id];
  resizedPlugins.add(id);
  if (p && typeof p.resize === 'function') p.resize(vizCtx);
}

function onSpecCanvasTap() {
  const plugin = vizRegistry[vizMode];
  if (plugin && typeof plugin.tap === 'function' && vizCtx.ctx && vizCtx.w && vizCtx.h) {
    plugin.tap(vizCtx);
  }
}

function setVizMode(mode) {
  const prevId = vizMode;
  if (vizOpen && prevId !== mode && vizObserver) vizObserver.onFlush();
  const prev = vizRegistry[prevId];
  if (vizOpen && prev && prevId !== mode && typeof prev.exit === 'function') {
    prev.exit(vizCtx);
  }
  vizMode = mode;
  localStorage.setItem(VIZ_KEY, mode);
  if (typeof document !== 'undefined') {
    document.querySelectorAll('#vizPills .viz-pill').forEach(b => b.classList.toggle('active', b.dataset.viz === mode));
  }
  syncAudioTaps();
  if (vizCtx.ctx && vizCtx.w && vizCtx.h) {
    ensurePluginResized(mode);
    vizCtx.clear();
    const next = vizRegistry[vizMode];
    if (vizOpen && next && typeof next.enter === 'function') {
      next.enter(vizCtx);
    }
  }
  if (vizOpen) resumeVizLoop();
}

function syncAudioTaps() {
  if (!audioCtx || !mediaSrc) return;
  const hidden = typeof document !== 'undefined' && document.hidden;
  const wantMono = vizOpen && !hidden && !serverFft.active;
  const wantStereo = wantMono && vizMode === 'vu';

  if (wantMono && !analyserConnected && analyser) {
    try { mediaSrc.connect(analyser); analyserConnected = true; } catch {}
  } else if (!wantMono && analyserConnected && analyser) {
    try { mediaSrc.disconnect(analyser); } catch {}
    analyserConnected = false;
  }

  if (wantStereo) {
    if (!splitter) {
      try {
        splitter = audioCtx.createChannelSplitter(2);
        analyserL = audioCtx.createAnalyser();
        analyserR = audioCtx.createAnalyser();
        analyserL.fftSize = 1024;
        analyserR.fftSize = 1024;
        splitter.connect(analyserL, 0);
        splitter.connect(analyserR, 1);
        waveBufL = new Uint8Array(analyserL.fftSize);
        waveBufR = new Uint8Array(analyserR.fftSize);
      } catch {}
    }
    if (splitter && !stereoConnected) {
      try { mediaSrc.connect(splitter); stereoConnected = true; } catch {}
    }
  } else if (splitter && stereoConnected) {
    try { mediaSrc.disconnect(splitter); } catch {}
    stereoConnected = false;
  }
}

function createSpectrumLUT(an, numBars, sampleRate) {
  const binCount = an.frequencyBinCount; // 1024 with fftSize=2048
  const nyquist = (sampleRate || 48000) / 2;
  const minHz = 45;
  const maxHz = 16000;
  const ratio = maxHz / minHz;

  const startBins = new Uint16Array(numBars);
  const endBins = new Uint16Array(numBars);
  const gains = new Float32Array(numBars);

  for (let i = 0; i < numBars; i++) {
    const fLow = minHz * Math.pow(ratio, i / numBars);
    const fHigh = minHz * Math.pow(ratio, (i + 1) / numBars);
    const b0 = Math.max(1, Math.floor((fLow / nyquist) * binCount));
    const b1 = Math.min(binCount - 1, Math.max(b0, Math.floor((fHigh / nyquist) * binCount)));
    startBins[i] = b0;
    endBins[i] = b1;
    gains[i] = 0.85 + 0.50 * (i / (numBars - 1));
  }
  return {numBars, startBins, endBins, gains};
}

function ensureAudioAnalyser() {
  if (typeof window === 'undefined' || typeof audio === 'undefined') return;
  if (!audioCtx) {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return;
    try {
      audioCtx = new AC();
      mediaSrc = audioCtx.createMediaElementSource(audio);
      // Keep audio routed directly to destination so side-tap connect/disconnect never glitches playback
      mediaSrc.connect(audioCtx.destination);
      analyser = audioCtx.createAnalyser();
      analyser.fftSize = 2048;
      analyser.minDecibels = -75;
      analyser.maxDecibels = -20;
      analyser.smoothingTimeConstant = 0.72;
      freqBuf = new Uint8Array(analyser.frequencyBinCount);
      waveBuf = new Uint8Array(analyser.fftSize);
      specLUT = createSpectrumLUT(analyser, NUM_BARS, audioCtx.sampleRate || 48000);
    } catch {}
  }
  if (audioCtx && audioCtx.state === 'suspended') {
    audioCtx.resume().catch(() => {});
  }
  syncAudioTaps();
}

function copyWave(src, dst) {
  const n = dst.length;
  const m = src.length;
  if (n === m) { dst.set(src); return; }
  const scale = (m - 1) / Math.max(1, n - 1);
  for (let i = 0; i < n; i++) {
    const pos = i * scale;
    const j = pos | 0;
    const f = pos - j;
    const a = src[j];
    const b = j + 1 < m ? src[j + 1] : a;
    dst[i] = (a + (b - a) * f + 0.5) | 0;
  }
}

const nowMs = () => (typeof performance !== 'undefined' ? performance.now() : Date.now());

function sampleFreqBars() {
  if (typeof audio === 'undefined' || audio.paused) {
    barValues.fill(0);
    return;
  }
  if (serverFft.active) {
    serverFft.sampleBarsInto(barValues);
    return;
  }
  if (analyser && freqBuf && specLUT) {
    analyser.getByteFrequencyData(freqBuf);
    const {startBins, endBins, gains} = specLUT;
    let maxBar = 0;
    for (let i = 0; i < NUM_BARS; i++) {
      let peak = 0;
      const end = endBins[i];
      for (let b = startBins[i]; b <= end; b++) {
        if (freqBuf[b] > peak) peak = freqBuf[b];
      }
      const scaled = (peak * gains[i]) | 0;
      const clamped = scaled > 255 ? 255 : scaled;
      liveBars[i] = clamped;
      if (clamped > maxBar) maxBar = clamped;
    }
    localDelay.pushAndReadBars(liveBars, barValues, nowMs(), getTotalDelayMs());
    serverFft.noteLocalResult(maxBar > 0);
  } else {
    barValues.fill(0);
    serverFft.noteLocalResult(false);
  }
}

function sampleWave() {
  if (typeof audio === 'undefined' || audio.paused) {
    if (waveBuf) waveBuf.fill(128);
    return;
  }
  if (serverFft.active) {
    const f = serverFft.pickNearestWaveFrame();
    if (f && waveBuf) {
      const n = waveBuf.length;
      const m = f.waveL.length;
      const scale = (m - 1) / Math.max(1, n - 1);
      for (let i = 0; i < n; i++) {
        const pos = i * scale;
        const j = pos | 0;
        const t = pos - j;
        const a = (f.waveL[j] + f.waveR[j]) * 0.5;
        const b = j + 1 < m ? (f.waveL[j + 1] + f.waveR[j + 1]) * 0.5 : a;
        waveBuf[i] = (a + (b - a) * t + 0.5) | 0;
      }
    } else if (waveBuf) {
      waveBuf.fill(128);
    }
    return;
  }
  if (analyser && waveBuf) {
    analyser.getByteTimeDomainData(waveBuf);
    let active = false;
    for (let i = 0; i < waveBuf.length; i += 8) {
      if (waveBuf[i] !== 128) { active = true; break; }
    }
    localDelay.pushAndReadWave(waveBuf, nowMs(), getTotalDelayMs());
    serverFft.noteLocalResult(active);
  } else if (waveBuf) {
    waveBuf.fill(128);
    serverFft.noteLocalResult(false);
  }
}

function sampleStereoWave() {
  if (typeof audio === 'undefined' || audio.paused) {
    if (waveBufL) waveBufL.fill(128);
    if (waveBufR) waveBufR.fill(128);
    return;
  }
  if (serverFft.active) {
    const f = serverFft.pickNearestWaveFrame();
    if (f) {
      if (waveBufL) copyWave(f.waveL, waveBufL);
      if (waveBufR) copyWave(f.waveR, waveBufR);
    } else {
      if (waveBufL) waveBufL.fill(128);
      if (waveBufR) waveBufR.fill(128);
    }
    return;
  }
  if (analyserL && analyserR && waveBufL && waveBufR) {
    analyserL.getByteTimeDomainData(waveBufL);
    analyserR.getByteTimeDomainData(waveBufR);
    let active = false;
    for (let i = 0; i < waveBufL.length; i += 8) {
      if (waveBufL[i] !== 128 || waveBufR[i] !== 128) { active = true; break; }
    }
    localDelay.pushAndReadStereo(waveBufL, waveBufR, nowMs(), getTotalDelayMs());
    serverFft.noteLocalResult(active);
  } else {
    if (waveBufL) waveBufL.fill(128);
    if (waveBufR) waveBufR.fill(128);
    serverFft.noteLocalResult(false);
  }
}

function resizeSpecCanvas() {
  if (typeof specCanvas === 'undefined' || !specCanvas) return;
  const rect = specCanvas.getBoundingClientRect();
  if (!rect.width || !rect.height) return;
  const scale = rect.width > MAX_CANVAS_W ? MAX_CANVAS_W / rect.width : 1;
  const W = Math.floor(rect.width * scale);
  const H = Math.floor(rect.height * scale);
  specCanvas.width = W;
  specCanvas.height = H;
  vizCtx.w = W;
  vizCtx.h = H;
  vizCtx.ctx = specCanvas.getContext('2d', {alpha: false, desynchronized: true})
    || specCanvas.getContext('2d', {alpha: false});

  const gap = 2;
  const cellH = Math.max(4, Math.floor(H / 26));
  const step = cellH + gap;
  const rows = Math.max(8, Math.floor(H / step));
  const slotW = W / NUM_BARS;
  const gapX = Math.max(2, Math.floor(W / (NUM_BARS * 5)));
  const barW = Math.max(3, Math.floor((W - gapX * NUM_BARS) / NUM_BARS));
  const padX = Math.floor((slotW - barW) / 2);

  const path = new Path2D();
  for (let r = 1; r <= rows; r++) path.rect(0, H - r * step, W, gap);
  vizCtx.grid = {rows, step, barW, slotW, padX, path};

  resizedPlugins.clear();
  ensurePluginResized(vizMode);
}

function resumeVizLoop() {
  const hidden = typeof document !== 'undefined' && document.hidden;
  if (!vizOpen || hidden) return;
  idleTicks = 0;
  if (!vizRaf && typeof requestAnimationFrame === 'function') {
    prevRafTs = 0;
    frameAcc = VIZ_FRAME_MS;
    vizRaf = requestAnimationFrame(drawSpectrum);
  }
}

function stopVizLoop() {
  if (vizRaf && typeof cancelAnimationFrame === 'function') {
    cancelAnimationFrame(vizRaf);
  }
  vizRaf = null;
}

function drawSpectrum(ts) {
  const hidden = typeof document !== 'undefined' && document.hidden;
  if (!vizOpen || hidden) { vizRaf = null; return; }
  vizRaf = requestAnimationFrame(drawSpectrum);

  const playing = typeof audio !== 'undefined' && !audio.paused;
  if (vizObserver) vizObserver.onRaf(ts, playing);

  if (prevRafTs) {
    frameAcc += Math.min(100, ts - prevRafTs);
  }
  prevRafTs = ts;
  if (frameAcc < VIZ_FRAME_MS) return;
  frameAcc -= VIZ_FRAME_MS;
  if (frameAcc >= VIZ_FRAME_MS) frameAcc %= VIZ_FRAME_MS;

  if (!vizCtx.w || !vizCtx.h || !vizCtx.ctx) return;
  vizCtx.ts = ts;

  const plugin = vizRegistry[vizMode] || vizRegistry.winamp;
  if (plugin) {
    if (vizObserver) vizObserver.runDraw(plugin, vizCtx, playing);
    else plugin.draw(vizCtx);
    if (playing) {
      idleTicks = 0;
    } else if (++idleTicks >= IDLE_STOP_FRAMES) {
      vizCtx.clear();
      if (vizObserver) vizObserver.onFlush();
      stopVizLoop();
    }
  }
}

function toggleVizDrawer() {
  vizOpen = !vizOpen;
  vizDrawer.classList.toggle('open', vizOpen);
  vizDrawer.setAttribute('aria-hidden', vizOpen ? 'false' : 'true');
  npArtBtn.classList.toggle('drawer-open', vizOpen);
  serverFft.onDrawerToggle(vizOpen);
  if (vizOpen) {
    localDelay.clear();
    if (!serverFft.active) ensureAudioAnalyser();
    else syncAudioTaps();
    setTimeout(() => {
      resizeSpecCanvas();
      ensurePluginResized(vizMode);
      const active = vizRegistry[vizMode];
      if (active && typeof active.enter === 'function' && vizCtx.ctx && vizCtx.w && vizCtx.h) {
        active.enter(vizCtx);
      }
      resumeVizLoop();
    }, 60);
  } else {
    if (vizObserver) vizObserver.onFlush();
    localDelay.clear();
    syncAudioTaps();
    const active = vizRegistry[vizMode];
    if (active && typeof active.exit === 'function') active.exit(vizCtx);
    stopVizLoop();
  }
}

if (typeof window !== 'undefined' && window.addEventListener) {
  window.addEventListener('resize', () => { if (vizOpen) resizeSpecCanvas(); });
}
if (typeof document !== 'undefined' && document.addEventListener) {
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      if (vizObserver) vizObserver.onFlush();
      stopVizLoop();
      syncAudioTaps();
      serverFft.syncSub();
    } else if (vizOpen) {
      syncAudioTaps();
      serverFft.syncSub();
      resumeVizLoop();
    }
  });
}
if (typeof audio !== 'undefined' && audio && audio.addEventListener) {
  audio.addEventListener('play', resumeVizLoop);
  audio.addEventListener('playing', resumeVizLoop);
}

if (typeof window !== 'undefined') {
  window.PlexCastVizEngine = {
    vizCtx,
    setObserver(obs) { vizObserver = obs || null; },
    getState() {
      return {
        open: vizOpen,
        mode: vizMode,
        source: serverFft.active ? 'server_fft' : 'local',
        canvas: typeof specCanvas !== 'undefined' ? specCanvas : null,
        baseLatMs: getBaseLatMs(),
        outLatMs: getOutLatMs(),
        offsetMs: userOffsetMs,
        syncErrMs: serverFft.active ? serverFft.syncErrMs : 0,
      };
    },
    getRawAudio() {
      if (serverFft.active) {
        return {
          server: true,
          serverBeltMs: serverFft.lastBeltMs,
          bars: barValues,
          wave: waveBuf,
          waveL: waveBufL,
          waveR: waveBufR,
        };
      }
      const raw = localDelay.latest();
      return {
        server: false,
        serverBeltMs: 0,
        bars: raw.bars,
        wave: raw.wave,
        waveL: raw.waveL,
        waveR: raw.waveR,
      };
    },
  };
}

updateSyncBtnUI();
setVizMode(vizMode);

/* Shared audio analyser (local Web Audio + opt-in belt-synced server FFT fallback), 30 FPS canvas loop, and visualizer plugin registry. */

const NUM_BARS = 48;
const VIZ_KEY = 'plexcast_viz_mode';
const SERVER_FFT_WAVE_LEN = 256;
const SERVER_FFT_FRAME_BYTES = 4 + NUM_BARS + SERVER_FFT_WAVE_LEN * 2;
const SERVER_FFT_MAX_QUEUE = 80;       // ~4s of 20 FPS frames for MSE speaker-sync delay
const ZERO_ANALYSER_THRESHOLD = 20;    // ~0.7s of all-zero local FFT triggers server FFT fallback

const vizRegistry = Object.create(null);
let vizMode = localStorage.getItem(VIZ_KEY) || 'winamp';
let audioCtx = null;
let analyser = null;
let analyserL = null;
let analyserR = null;
let freqBuf = null;
let waveBuf = new Uint8Array(SERVER_FFT_WAVE_LEN).fill(128);
let waveBufL = new Uint8Array(SERVER_FFT_WAVE_LEN).fill(128);
let waveBufR = new Uint8Array(SERVER_FFT_WAVE_LEN).fill(128);
let specLUT = null;
const barValues = new Uint16Array(NUM_BARS);
let vizOpen = false;
let vizRaf = null;
let lastVizFrame = 0;

/* --- Opt-in Server FFT Consumer (LG webOS / external_arc fallback) --- */
const serverFft = (() => {
  const force = typeof location !== 'undefined' && new URLSearchParams(location.search).get('fft') === '1';
  let active = force;
  let subscribed = false;
  let zeroFrames = 0;
  let frames = [];

  const sendSub = (want) => {
    if (typeof wsSend !== 'function') return;
    subscribed = want;
    wsSend({type: 'fft_sub', enabled: want});
  };

  function syncSub() {
    if (active && vizOpen) sendSub(true);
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

  function pickFrame() {
    if (!frames.length) return null;
    const speakerMs = typeof audio !== 'undefined' && Number.isFinite(audio.currentTime) ? audio.currentTime * 1000 : 0;
    if (speakerMs > 0) {
      while (frames.length > 1 && frames[0].beltMs < speakerMs - 120) frames.shift();
      // If frames align with the monotonic belt clock, pick the frame closest to speakerMs
      if (Math.abs(frames[0].beltMs - speakerMs) < 10000) {
        let best = frames[0];
        let bestErr = Math.abs(best.beltMs - speakerMs);
        for (let i = 1; i < frames.length; i++) {
          const err = Math.abs(frames[i].beltMs - speakerMs);
          if (err < bestErr) { best = frames[i]; bestErr = err; }
          else break;
        }
        return best;
      }
    }
    return frames[frames.length - 1];
  }

  function noteLocalResult(hadSignal) {
    if (active) return;
    if (hadSignal) { zeroFrames = 0; return; }
    if (typeof audio !== 'undefined' && !audio.paused && audio.readyState >= 3) {
      zeroFrames++;
      if (zeroFrames >= ZERO_ANALYSER_THRESHOLD) {
        active = true;
        syncSub();
      }
    }
  }

  return {
    get active() { return active; },
    pushFrame,
    pickFrame,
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
  isPlaying: () => !audio.paused,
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

function onSpecCanvasTap() {
  const plugin = vizRegistry[vizMode];
  if (plugin && typeof plugin.tap === 'function' && vizCtx.ctx && vizCtx.w && vizCtx.h) {
    plugin.tap(vizCtx);
  }
}

function setVizMode(mode) {
  const prev = vizRegistry[vizMode];
  if (vizOpen && prev && vizMode !== mode && typeof prev.exit === 'function') {
    prev.exit(vizCtx);
  }
  vizMode = mode;
  localStorage.setItem(VIZ_KEY, mode);
  document.querySelectorAll('#vizPills .viz-pill').forEach(b => b.classList.toggle('active', b.dataset.viz === mode));
  if (vizCtx.ctx && vizCtx.w && vizCtx.h) {
    vizCtx.clear();
    const next = vizRegistry[vizMode];
    if (vizOpen && next && typeof next.enter === 'function') {
      next.enter(vizCtx);
    }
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
  if (!audioCtx) {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return;
    try {
      audioCtx = new AC();
      const src = audioCtx.createMediaElementSource(audio);
      analyser = audioCtx.createAnalyser();
      analyser.fftSize = 2048;
      analyser.minDecibels = -75;
      analyser.maxDecibels = -20;
      analyser.smoothingTimeConstant = 0.76;
      src.connect(analyser);
      analyser.connect(audioCtx.destination);
      freqBuf = new Uint8Array(analyser.frequencyBinCount);
      waveBuf = new Uint8Array(analyser.fftSize);
      specLUT = createSpectrumLUT(analyser, NUM_BARS, audioCtx.sampleRate || 48000);

      // Parallel true-stereo L/R tap via ChannelSplitterNode
      const splitter = audioCtx.createChannelSplitter(2);
      analyserL = audioCtx.createAnalyser();
      analyserR = audioCtx.createAnalyser();
      analyserL.fftSize = 1024;
      analyserR.fftSize = 1024;
      src.connect(splitter);
      splitter.connect(analyserL, 0);
      splitter.connect(analyserR, 1);
      waveBufL = new Uint8Array(analyserL.fftSize);
      waveBufR = new Uint8Array(analyserR.fftSize);
    } catch {}
  }
  if (audioCtx && audioCtx.state === 'suspended') {
    audioCtx.resume().catch(() => {});
  }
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

function sampleFreqBars() {
  if (audio.paused) { barValues.fill(0); return; }
  if (serverFft.active) {
    const f = serverFft.pickFrame();
    if (f) {
      for (let i = 0; i < NUM_BARS; i++) barValues[i] = f.bars[i];
    } else {
      barValues.fill(0);
    }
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
      barValues[i] = clamped;
      if (clamped > maxBar) maxBar = clamped;
    }
    serverFft.noteLocalResult(maxBar > 0);
  } else {
    barValues.fill(0);
    serverFft.noteLocalResult(false);
  }
}

function sampleWave() {
  if (audio.paused) { if (waveBuf) waveBuf.fill(128); return; }
  if (serverFft.active) {
    const f = serverFft.pickFrame();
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
    serverFft.noteLocalResult(active);
  } else if (waveBuf) {
    waveBuf.fill(128);
    serverFft.noteLocalResult(false);
  }
}

function sampleStereoWave() {
  if (audio.paused) {
    if (waveBufL) waveBufL.fill(128);
    if (waveBufR) waveBufR.fill(128);
    return;
  }
  if (serverFft.active) {
    const f = serverFft.pickFrame();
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
    serverFft.noteLocalResult(active);
  } else {
    if (waveBufL) waveBufL.fill(128);
    if (waveBufR) waveBufR.fill(128);
    serverFft.noteLocalResult(false);
  }
}

function resizeSpecCanvas() {
  const rect = specCanvas.getBoundingClientRect();
  if (!rect.width || !rect.height) return;
  const W = Math.floor(rect.width);
  const H = Math.floor(rect.height);
  specCanvas.width = W;
  specCanvas.height = H;
  vizCtx.w = W;
  vizCtx.h = H;
  vizCtx.ctx = specCanvas.getContext('2d', {alpha: false});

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

  for (const id of Object.keys(vizRegistry)) {
    const p = vizRegistry[id];
    if (p && typeof p.resize === 'function') p.resize(vizCtx);
  }
}
window.addEventListener('resize', () => { if (vizOpen) resizeSpecCanvas(); });

function drawSpectrum(ts) {
  if (!vizOpen) { vizRaf = null; return; }
  vizRaf = requestAnimationFrame(drawSpectrum);
  if (ts - lastVizFrame < 33) return; // Cap at ~30 fps for low CPU
  lastVizFrame = ts;

  if (!vizCtx.w || !vizCtx.h || !vizCtx.ctx) return;
  vizCtx.ts = ts;

  const plugin = vizRegistry[vizMode] || vizRegistry.winamp;
  if (plugin) plugin.draw(vizCtx);
}

function toggleVizDrawer() {
  vizOpen = !vizOpen;
  vizDrawer.classList.toggle('open', vizOpen);
  vizDrawer.setAttribute('aria-hidden', vizOpen ? 'false' : 'true');
  npArtBtn.classList.toggle('drawer-open', vizOpen);
  serverFft.onDrawerToggle(vizOpen);
  if (vizOpen) {
    if (!serverFft.active) ensureAudioAnalyser();
    setTimeout(() => {
      resizeSpecCanvas();
      const active = vizRegistry[vizMode];
      if (active && typeof active.enter === 'function' && vizCtx.ctx && vizCtx.w && vizCtx.h) {
        active.enter(vizCtx);
      }
      if (!vizRaf) vizRaf = requestAnimationFrame(drawSpectrum);
    }, 60);
  } else {
    const active = vizRegistry[vizMode];
    if (active && typeof active.exit === 'function') active.exit(vizCtx);
    if (vizRaf) {
      cancelAnimationFrame(vizRaf);
      vizRaf = null;
    }
  }
}

setVizMode(vizMode);

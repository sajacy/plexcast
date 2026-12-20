/* Opt-in visualizer telemetry & MCU2 diagnostic profiler.
 * Loaded and attached ONLY when ?diag=1 is present in the URL.
 * Exposes window.PlexCastVizDiag = { create, attach, snapshot }.
 */
(() => {
  const FLUSH_MS = 15000;
  const MIN_FRAMES = 10;
  const MAX_SAMPLES = 960;
  const JANK_MS = 75;

  const nowMs = () => (typeof performance !== 'undefined' ? performance.now() : Date.now());

  function hashSlice(arr, step = 1) {
    if (!arr || !arr.length) return 0;
    let h = 2166136261;
    for (let i = 0; i < arr.length; i += step) {
      h = Math.imul(h ^ arr[i], 16777619);
    }
    return h & 0x7fffffff;
  }

  function stats(arr) {
    if (!arr.length) return {avg: 0, p95: 0, max: 0};
    const sorted = arr.slice().sort((x, y) => x - y);
    let sum = 0;
    for (let i = 0; i < sorted.length; i++) sum += sorted[i];
    return {
      avg: sum / sorted.length,
      p95: sorted[Math.min(sorted.length - 1, Math.floor(sorted.length * 0.95))],
      max: sorted[sorted.length - 1],
    };
  }

  let cachedGpu = null;
  function detectGpuRenderer() {
    if (cachedGpu !== null) return cachedGpu;
    cachedGpu = 'unknown';
    try {
      if (typeof document === 'undefined' || typeof document.createElement !== 'function') return cachedGpu;
      const c = document.createElement('canvas');
      c.width = 1;
      c.height = 1;
      const gl = c.getContext('webgl') || c.getContext('experimental-webgl');
      if (!gl) { cachedGpu = 'none'; return cachedGpu; }
      const dbg = gl.getExtension('WEBGL_debug_renderer_info');
      const raw = dbg ? gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER);
      if (raw) cachedGpu = String(raw).trim().slice(0, 48);
      const lose = gl.getExtension('WEBGL_lose_context');
      if (lose) lose.loseContext();
    } catch {}
    return cachedGpu;
  }

  function defaultSend(msg) {
    if (typeof wsSend === 'function') wsSend(msg);
  }

  function defaultIsFullscreen() {
    return (typeof isNativeFullscreen === 'function' && isNativeFullscreen())
      || (typeof isScreenFilled === 'function' && isScreenFilled());
  }

  let active = null;

  function create(engine, deps = {}) {
    const send = typeof deps.send === 'function' ? deps.send : defaultSend;
    const isFullscreen = typeof deps.isFullscreen === 'function' ? deps.isFullscreen : defaultIsFullscreen;
    const vizCtx = engine.vizCtx;

    let winStartTs = 0;
    let frameCount = 0;
    let sampleSum = 0;
    let drawTimes = [];
    let rafCount = 0;
    let lastRafTs = 0;
    let rafDts = [];
    let rafLagSum = 0;
    let rafLagCount = 0;
    let rafLagMax = 0;
    let lastDrawTs = 0;
    let drawDts = [];
    let jankCount = 0;
    let dataChgCount = 0;
    let prevAudioSig = -1;
    let ltCount = 0;
    let ltMaxMs = 0;
    let frameSampleMs = 0;
    let frameAudioSig = -1;

    const mixAudioSig = (sig) => {
      frameAudioSig = frameAudioSig < 0 ? sig : ((Math.imul(frameAudioSig, 31) + sig) & 0x7fffffff);
    };

    let po = null;
    if (typeof PerformanceObserver === 'function') {
      try {
        po = new PerformanceObserver((list) => {
          const st = engine.getState();
          if (!st || !st.open || !winStartTs) return;
          const entries = list.getEntries();
          for (let i = 0; i < entries.length; i++) {
            const d = entries[i].duration || 0;
            ltCount++;
            if (d > ltMaxMs) ltMaxMs = d;
          }
        });
        po.observe({entryTypes: ['longtask']});
      } catch {
        po = null;
      }
    }

    const origSampleBars = vizCtx.sampleBars;
    const origSampleWave = vizCtx.sampleWave;
    const origSampleStereo = vizCtx.sampleStereo;

    vizCtx.sampleBars = function (...args) {
      const t0 = nowMs();
      const out = origSampleBars.apply(this, args);
      const raw = engine.getRawAudio();
      if (raw && raw.bars) mixAudioSig(hashSlice(raw.bars, 1));
      frameSampleMs += nowMs() - t0;
      return out;
    };

    vizCtx.sampleWave = function (...args) {
      const t0 = nowMs();
      const out = origSampleWave.apply(this, args);
      const raw = engine.getRawAudio();
      if (raw) {
        if (raw.server) mixAudioSig((raw.serverBeltMs | 0) & 0x7fffffff);
        else if (raw.wave) mixAudioSig(hashSlice(raw.wave, 8));
      }
      frameSampleMs += nowMs() - t0;
      return out;
    };

    vizCtx.sampleStereo = function (...args) {
      const t0 = nowMs();
      const out = origSampleStereo.apply(this, args);
      const raw = engine.getRawAudio();
      if (raw) {
        if (raw.server) mixAudioSig((raw.serverBeltMs | 0) & 0x7fffffff);
        else if (raw.waveL && raw.waveR) {
          mixAudioSig((Math.imul(hashSlice(raw.waveL, 16), 31) + hashSlice(raw.waveR, 16)) & 0x7fffffff);
        }
      }
      frameSampleMs += nowMs() - t0;
      return out;
    };

    function reset(now = 0) {
      winStartTs = now;
      frameCount = 0;
      sampleSum = 0;
      drawTimes = [];
      rafCount = 0;
      lastRafTs = 0;
      rafDts = [];
      rafLagSum = 0;
      rafLagCount = 0;
      rafLagMax = 0;
      lastDrawTs = 0;
      drawDts = [];
      jankCount = 0;
      dataChgCount = 0;
      prevAudioSig = -1;
      ltCount = 0;
      ltMaxMs = 0;
    }

    function onRaf(ts, playing) {
      if (!playing) {
        lastRafTs = 0;
        lastDrawTs = 0;
        return;
      }
      const now = nowMs();
      if (!winStartTs) winStartTs = now;
      rafCount++;
      if (lastRafTs > 0 && ts > lastRafTs) {
        const dt = ts - lastRafTs;
        if (rafDts.length < MAX_SAMPLES) rafDts.push(dt);
      }
      lastRafTs = ts;
      const lag = now - ts;
      if (lag >= -5 && lag < 5000) {
        const clamped = lag > 0 ? lag : 0;
        rafLagSum += clamped;
        rafLagCount++;
        if (clamped > rafLagMax) rafLagMax = clamped;
      }
    }

    function runDraw(plugin, ctx, playing) {
      frameSampleMs = 0;
      frameAudioSig = -1;
      const t0 = nowMs();
      plugin.draw(ctx);
      const totalMs = nowMs() - t0;
      if (!playing) return;
      const sampleMs = frameSampleMs;
      const drawMs = Math.max(0, totalMs - sampleMs);
      if (!winStartTs) winStartTs = t0;
      frameCount++;
      sampleSum += sampleMs;
      if (drawTimes.length < MAX_SAMPLES) drawTimes.push(drawMs);
      if (lastDrawTs > 0 && t0 > lastDrawTs) {
        const dt = t0 - lastDrawTs;
        if (drawDts.length < MAX_SAMPLES) drawDts.push(dt);
        if (dt > JANK_MS) jankCount++;
      }
      lastDrawTs = t0;
      if (frameAudioSig >= 0 && frameAudioSig !== prevAudioSig) {
        dataChgCount++;
        prevAudioSig = frameAudioSig;
      }
      if (t0 - winStartTs >= FLUSH_MS && frameCount >= MIN_FRAMES) {
        flush(t0);
      }
    }

    function snapshot(now = nowMs()) {
      const st = engine.getState();
      const elapsedS = winStartTs ? Math.max(0.001, (now - winStartTs) / 1000) : 0;
      const d = stats(drawTimes);
      const rDt = stats(rafDts);
      const dDt = stats(drawDts);
      const mem = typeof performance !== 'undefined' ? performance.memory : null;
      const heapMB = mem && mem.usedJSHeapSize ? Math.round(mem.usedJSHeapSize / 1048576) : 0;

      let cssW = 0;
      let cssH = 0;
      if (st.canvas && typeof st.canvas.getBoundingClientRect === 'function') {
        const rect = st.canvas.getBoundingClientRect();
        cssW = Math.round(rect.width || 0);
        cssH = Math.round(rect.height || 0);
      }
      const desync = !!(vizCtx.ctx && typeof vizCtx.ctx.getContextAttributes === 'function'
        && vizCtx.ctx.getContextAttributes().desynchronized);

      return {
        mode: st.mode,
        source: st.source,
        fps: elapsedS > 0 ? +(frameCount / elapsedS).toFixed(1) : 0,
        rafFps: elapsedS > 0 ? +(rafCount / elapsedS).toFixed(1) : 0,
        dataFps: elapsedS > 0 ? +(dataChgCount / elapsedS).toFixed(1) : 0,
        rafDtP95Ms: +rDt.p95.toFixed(1),
        rafDtMaxMs: +rDt.max.toFixed(1),
        drawDtP95Ms: +dDt.p95.toFixed(1),
        drawDtMaxMs: +dDt.max.toFixed(1),
        jankFrames: jankCount,
        rafLagAvgMs: rafLagCount ? +(rafLagSum / rafLagCount).toFixed(1) : 0,
        rafLagMaxMs: +rafLagMax.toFixed(1),
        sampleAvgMs: frameCount ? +(sampleSum / frameCount).toFixed(2) : 0,
        drawAvgMs: +d.avg.toFixed(2),
        drawP95Ms: +d.p95.toFixed(2),
        drawMaxMs: +d.max.toFixed(2),
        ltCount,
        ltMaxMs: +ltMaxMs.toFixed(0),
        heapMB,
        canvasW: vizCtx.w,
        canvasH: vizCtx.h,
        cssW,
        cssH,
        winW: typeof window !== 'undefined' ? (window.innerWidth || 0) : 0,
        winH: typeof window !== 'undefined' ? (window.innerHeight || 0) : 0,
        fs: isFullscreen() ? 1 : 0,
        desync: desync ? 1 : 0,
        dpr: typeof window !== 'undefined' ? +((window.devicePixelRatio || 1).toFixed(2)) : 1,
        cores: typeof navigator !== 'undefined' ? (navigator.hardwareConcurrency || 0) : 0,
        baseLatMs: st.baseLatMs,
        outLatMs: st.outLatMs,
        offsetMs: st.offsetMs,
        syncErrMs: st.syncErrMs,
        gpu: detectGpuRenderer(),
      };
    }

    function flush(now = nowMs()) {
      if (frameCount >= MIN_FRAMES) {
        send({type: 'viz_diag', ...snapshot(now)});
      }
      reset(0);
    }

    function detach() {
      vizCtx.sampleBars = origSampleBars;
      vizCtx.sampleWave = origSampleWave;
      vizCtx.sampleStereo = origSampleStereo;
      if (po) {
        try { po.disconnect(); } catch {}
        po = null;
      }
      engine.setObserver(null);
      if (active === api) active = null;
    }

    const api = {snapshot, flush, reset, detach};
    engine.setObserver({onRaf, runDraw, onFlush: () => flush()});
    return api;
  }

  function attach(engine, deps = {}) {
    if (active) active.detach();
    if (!engine) return null;
    active = create(engine, deps);
    return active;
  }

  function snapshot(now) {
    return active ? active.snapshot(now) : null;
  }

  const api = {create, attach, snapshot};
  if (typeof window !== 'undefined') {
    window.PlexCastVizDiag = api;
    try {
      const enabled = typeof location !== 'undefined'
        && new URLSearchParams(location.search).get('diag') === '1';
      if (enabled && window.PlexCastVizEngine) {
        attach(window.PlexCastVizEngine);
      }
    } catch {}
  }
})();

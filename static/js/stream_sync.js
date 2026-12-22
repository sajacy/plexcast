/*
 * Smooth, distortion-free MSE fMP4/AAC-LC transport & monotonic belt clock.
 *
 *   - Playback always runs at natural 1.0x (never alters playbackRate or chases latency).
 *   - Network drops reconnect in-place with ?since_ms= without pausing <audio> or closing MediaSource.
 *   - Track skips/seeks cut directly to cut_stream_ms inside the live SourceBuffer.
 *   - song_pos_ms = (audio.currentTime * 1000) - trackStartStreamMs
 */
(() => {
  const FMP4_AAC_MIME = 'audio/mp4; codecs="mp4a.40.2"';
  const KEEP_BEHIND_S = 12.0, EVICT_MARGIN_S = 4.0, EVICT_COOLDOWN_S = 8.0;
  const EMERGENCY_KEEP_BEHIND_S = 2.0, BEHIND_TOL_S = 0.05, GAP_LOOKAHEAD_S = 0.15;
  const STALL_EPS_S = 0.05, STALL_TIMEOUT_MS = 6000, CONNECT_TIMEOUT_MS = 12000;
  const RETRY_BASE_MS = 400, RETRY_MAX_MS = 3000, IMMEDIATE_RETRY_MIN_UPTIME_MS = 2000;
  const WAITING_DIAG_DELAY_MS = 2000, READY_HAVE_FUTURE_DATA = 3;
  const MAX_QUOTA_RETRIES = 2, PENDING_HIGH_WATER = 16, PENDING_LOW_WATER = 8;

  const readRanges = (buf, dp = 3) =>
    buf ? Array.from({length: buf.length}, (_, i) => [+buf.start(i).toFixed(dp), +buf.end(i).toFixed(dp)]) : [];

  const supportsFmp4Mse = () =>
    typeof MediaSource !== 'undefined' && !!MediaSource.isTypeSupported?.(FMP4_AAC_MIME);

  function planBufferAction({currentTime: t, ranges = [], joined = false, pendingCutS = null, lastEvictAtS = -Infinity}) {
    const out = {seekTo: null, evictTo: null, joined, cutApplied: false};
    if (!Array.isArray(ranges) || !ranges.length) return out;
    const start = ranges[0][0], end = ranges[ranges.length - 1][1];
    if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return out;

    // 1. Late joiner steps onto the belt once.
    if (!joined) { if (t < start) out.seekTo = start; out.joined = true; return out; }
    // 2. Explicit track cut (Next / Prev / Seek) once buffered.
    if (pendingCutS !== null && pendingCutS >= start && pendingCutS <= end - BEHIND_TOL_S) {
      return {...out, seekTo: pendingCutS, cutApplied: true};
    }
    // 3. Stranded behind the sliding window after eviction.
    if (t < start - BEHIND_TOL_S) return {...out, seekTo: start};
    // 4. Leap over real empty gaps between disjoint ranges.
    for (let i = 0; i < ranges.length - 1; i++) {
      if (t >= ranges[i][1] - GAP_LOOKAHEAD_S && t < ranges[i + 1][0]) return {...out, seekTo: ranges[i + 1][0]};
    }
    // 5. Trim played history behind currentTime to keep SourceBuffer memory bounded.
    if (t - lastEvictAtS >= EVICT_COOLDOWN_S && t - start > KEEP_BEHIND_S + EVICT_MARGIN_S) {
      out.evictTo = Math.max(start, t - KEEP_BEHIND_S);
    }
    return out;
  }

  function computeMonotonicTrackPosMs({mseJoined, streamHasStarted, audioCurrentTimeS: t, trackStartStreamMs: origin, fallbackPosMs: fb, durationMs: dur}) {
    let pos = (mseJoined && streamHasStarted && Number.isFinite(t)) ? t * 1000 - origin : fb;
    if (dur > 0) pos = Math.min(pos, dur);
    return Math.max(0, Math.round(pos));
  }

  const sleepAbortable = (ms, signal) => new Promise((resolve) => {
    if (signal.aborted) return resolve();
    const onAbort = () => { clearTimeout(tid); resolve(); };
    const tid = setTimeout(() => { signal.removeEventListener('abort', onAbort); resolve(); }, ms);
    signal.addEventListener('abort', onAbort, {once: true});
  });

  function createLiveStream(audio, {urlFor, onReport, onNewGen, onAutoplayBlocked, onUnsupported, onPlayState, getAudioCtxState}) {
    let session = null, waitingTimer = null;

    const diag = (extra = {}) => {
      const ranges = readRanges(session?.sb?.buffered ?? audio.buffered);
      const endS = ranges.length ? ranges[ranges.length - 1][1] : null;
      return {
        paused: audio.paused, ended: audio.ended, readyState: audio.readyState,
        currentTime: +(audio.currentTime || 0).toFixed(3),
        mseActive: !!session, mseJoined: !!session?.joined,
        pending: session ? session.pending.length : 0,
        audioCtx: getAudioCtxState?.() ?? 'none',
        buffered: ranges,
        bufferAheadS: endS !== null ? +(endS - audio.currentTime).toFixed(3) : null,
        error: audio.error ? {code: audio.error.code, msg: audio.error.message || ''} : null,
        ...extra,
      };
    };

    const report = (event, msg = '', code = null) => {
      const d = diag();
      const snap = `t=${d.currentTime} rs=${d.readyState} p=${d.paused ? 1 : 0} pend=${d.pending} ahead=${d.bufferAheadS} ctx=${d.audioCtx} buf=${JSON.stringify(d.buffered)}`;
      onReport?.(event, msg ? `${msg} | ${snap}` : snap, code ?? d.error?.code ?? d.readyState);
    };

    const playAudio = () => audio.play().catch((err) => {
      onPlayState?.();
      report('play_rejected', err ? `${err.name}: ${err.message}` : 'play rejected');
      if (err?.name === 'NotAllowedError') onAutoplayBlocked?.();
    });

    function stopMse() {
      if (!session) return;
      const s = session; session = null;
      try { s.fetchAc?.abort(); } catch {}
      try { s.ac.abort(); } catch {}
      try { if (s.ms.readyState === 'open') s.ms.endOfStream(); } catch {}
      try { URL.revokeObjectURL(s.url); } catch {}
    }

    function applyPlan(s) {
      if (!s.sb || s.sb.updating) return false;
      const ranges = readRanges(s.sb.buffered);
      if (!ranges.length) return false;
      const act = planBufferAction({
        currentTime: audio.currentTime, ranges, joined: s.joined,
        pendingCutS: s.pendingCutS, lastEvictAtS: s.lastEvict,
      });
      s.joined = act.joined;
      if (act.cutApplied) s.pendingCutS = null;
      if (act.seekTo !== null) {
        try { audio.currentTime = act.seekTo; } catch {}
        s.lastT = act.seekTo; s.stallAt = 0;
      }
      if (act.evictTo !== null && act.evictTo > ranges[0][0]) {
        s.lastEvict = audio.currentTime;
        // Evict from 0 so Chromium never leaves a stray 21ms orphan AAC frame behind.
        try { s.sb.remove(0, act.evictTo); return true; } catch {}
      }
      return false;
    }

    function drain(s) {
      if (session !== s || !s.sb || s.sb.updating || s.ms.readyState !== 'open') return;
      if (applyPlan(s)) return;
      if (s.resumeRead && s.pending.length < PENDING_LOW_WATER) { const fn = s.resumeRead; s.resumeRead = null; fn(); }
      if (!s.pending.length) return;
      const next = s.pending.shift();
      try {
        s.sb.appendBuffer(next);
        s.quotaRetries = 0;
      } catch (err) {
        const ranges = readRanges(s.sb.buffered);
        if (err?.name === 'QuotaExceededError' && ranges.length && s.quotaRetries < MAX_QUOTA_RETRIES) {
          s.quotaRetries++; s.pending.unshift(next);
          const evictTo = Math.max(ranges[0][0], audio.currentTime - EMERGENCY_KEEP_BEHIND_S);
          if (evictTo > ranges[0][0]) { try { s.sb.remove(0, evictTo); return; } catch {} }
        }
        report('mse_append_err', err?.message ?? String(err));
        onNewGen?.(s.gen);
      }
    }

    async function pumpStream(s) {
      let backoffMs = RETRY_BASE_MS;
      while (session === s && !s.ac.signal.aborted) {
        const ranges = readRanges(s.sb?.buffered);
        const sinceMs = ranges.length ? Math.round(ranges[ranges.length - 1][1] * 1000) : -1;
        const fetchAc = new AbortController();
        s.fetchAc = fetchAc;
        let openedAt = 0, receivedBytes = false;
        try {
          const resp = await fetch(urlFor(s.gen, sinceMs), {signal: fetchAc.signal});
          if (resp.status === 409) { report('mse_gen_mismatch', 'HTTP 409'); onNewGen?.(s.gen); return; }
          if (!resp.ok || !resp.body) throw new Error('HTTP ' + resp.status);
          openedAt = Date.now(); backoffMs = RETRY_BASE_MS;
          const reader = resp.body.getReader();
          while (session === s && !fetchAc.signal.aborted) {
            if (s.pending.length >= PENDING_HIGH_WATER) {
              await new Promise((r) => { s.resumeRead = r; });
              if (session !== s || fetchAc.signal.aborted) break;
            }
            const {done, value} = await reader.read();
            if (done) break;
            if (value?.byteLength) { receivedBytes = true; s.pending.push(value); drain(s); }
          }
          if (session === s && !s.ac.signal.aborted && !fetchAc.signal.aborted) report('mse_retry', 'stream EOF; resuming in-place');
        } catch (err) {
          if (session !== s || s.ac.signal.aborted) return;
          report('mse_retry', err?.message ?? String(err));
        } finally {
          if (s.fetchAc === fetchAc) s.fetchAc = null;
        }
        if (session !== s || s.ac.signal.aborted) return;
        if (receivedBytes && Date.now() - openedAt >= IMMEDIATE_RETRY_MIN_UPTIME_MS) { backoffMs = RETRY_BASE_MS; continue; }
        await sleepAbortable(backoffMs, s.ac.signal);
        backoffMs = Math.min(RETRY_MAX_MS, backoffMs * 2);
      }
    }

    function start(gen) {
      if (!supportsFmp4Mse()) { report('mse_unsupported', FMP4_AAC_MIME + ' not supported'); onUnsupported?.(); return; }
      stopMse(); audio.pause(); audio.removeAttribute('src');
      const ac = new AbortController(), ms = new MediaSource(), url = URL.createObjectURL(ms);
      const s = {
        gen, ac, fetchAc: null, ms, url, sb: null, pending: [], joined: false, pendingCutS: null,
        lastEvict: -Infinity, lastT: -1, stallAt: 0, startedAt: Date.now(), quotaRetries: 0, resumeRead: null,
      };
      session = s;
      ac.signal.addEventListener('abort', () => { const fn = s.resumeRead; s.resumeRead = null; fn?.(); });
      ms.addEventListener('sourceopen', () => {
        if (session !== s || ms.readyState !== 'open') return;
        try { s.sb = ms.addSourceBuffer(FMP4_AAC_MIME); s.sb.mode = 'segments'; }
        catch (e) { report('mse_init_err', e?.message ?? String(e)); onNewGen?.(gen); return; }
        s.sb.addEventListener('updateend', () => drain(s));
        pumpStream(s);
      }, {once: true});
      audio.src = url;
      playAudio();
    }

    function tick(shouldPlay) {
      if (!session || !shouldPlay || audio.paused) { if (session) session.stallAt = 0; return; }
      const s = session, now = Date.now();
      if (!s.joined) {
        if (now - s.startedAt >= CONNECT_TIMEOUT_MS) {
          s.startedAt = now;
          report('mse_connect_timeout', `no fragments after ${CONNECT_TIMEOUT_MS / 1000}s`);
          try { s.fetchAc?.abort(); } catch {}
        }
        return;
      }
      if (s.sb && !s.sb.updating) applyPlan(s);
      const t = audio.currentTime;
      if (Math.abs(t - s.lastT) > STALL_EPS_S) { s.lastT = t; s.stallAt = 0; return; }
      const ranges = readRanges(s.sb?.buffered);
      if (s.pending.length > 0 || (ranges.length ? ranges[ranges.length - 1][1] - t : 0) >= 0.5) { s.stallAt = 0; return; }
      s.stallAt ||= now;
      if (now - s.stallAt >= STALL_TIMEOUT_MS) {
        s.stallAt = now;
        report('mse_stall_retry', `stalled >=${STALL_TIMEOUT_MS / 1000}s; retrying fetch in-place`);
        try { s.fetchAc?.abort(); } catch {}
      }
    }

    function bindAudioEvents(isPlaying) {
      audio.addEventListener('error', () => { report('error', audio.error?.message ?? '', audio.error?.code ?? null); if (isPlaying()) onNewGen?.(); });
      audio.addEventListener('waiting', () => {
        clearTimeout(waitingTimer);
        waitingTimer = setTimeout(() => {
          if (isPlaying() && !audio.paused && audio.readyState < READY_HAVE_FUTURE_DATA) report('waiting_2s', 'buffering >2s');
        }, WAITING_DIAG_DELAY_MS);
      });
      audio.addEventListener('playing', () => clearTimeout(waitingTimer));
    }

    return {
      start, tick, diag, report, bindAudioEvents,
      seekToCut: (ms) => { if (session && Number.isFinite(ms)) { session.pendingCutS = ms / 1000; drain(session); } },
      resume: () => { if (session && audio.paused) playAudio(); },
      stop: () => { clearTimeout(waitingTimer); stopMse(); if (!audio.paused) audio.pause(); },
      isMseActive: () => !!session,
      trackPosMs: (origin, fb, dur, started) => computeMonotonicTrackPosMs({
        mseJoined: !!session?.joined, streamHasStarted: started, audioCurrentTimeS: audio.currentTime,
        trackStartStreamMs: origin, fallbackPosMs: fb, durationMs: dur,
      }),
    };
  }

  window.PlexCastStreamSync = {
    FMP4_AAC_MIME, KEEP_BEHIND_S, STALL_TIMEOUT_MS, readRanges,
    planBufferAction, computeMonotonicTrackPosMs, supportsFmp4Mse, createLiveStream,
  };
})();

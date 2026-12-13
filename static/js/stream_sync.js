/*
 * Bounded-latency MSE WebM/Opus controller & monotonic belt clock.
 *
 * Conveyor-belt model for perpetual live playback (belt timestamps never reset on track change):
 *
 *   Past (evicted)      Sliding window (SourceBuffer)          Server live head
 *   .............  [ windowStartS ===(speaker)=== windowEndS ] ~~~> stream_audio_ms
 *                                      ^
 *                               speakerTimeS (audio.currentTime)
 *
 *   song_pos_ms = (speakerTimeS * 1000) - trackStartStreamMs
 *                 ^-- monotonic belt time  ^-- current song's mile marker
 */
(() => {
  const WEBM_OPUS_MIME = 'audio/webm; codecs="opus"';

  // Belt latency window & catch-up hysteresis
  const NORMAL_RATE = 1.0;
  const CATCHUP_RATE = 1.03;              // Barely-audible pitch-corrected speedup to drain lag
  const TARGET_LATENCY_S = 2.0;           // Ideal buffer ahead of speakerTimeS
  const CATCHUP_START_S = 2.6;            // High mark: start gentle catch-up
  const CATCHUP_STOP_S = 2.1;             // Low mark: return to NORMAL_RATE without oscillating
  const MAX_LATENCY_S = 4.5;              // Hard ceiling: snap speaker forward after tunnel stalls

  // Sliding-window eviction & gap thresholds
  const KEEP_BEHIND_S = 12.0;             // Belt history kept behind speaker before trimming
  const EVICT_MARGIN_S = 4.0;             // Extra slack before calling SourceBuffer.remove()
  const EVICT_COOLDOWN_S = 8.0;           // Chromium snaps remove() to cluster boundaries; cooldown prevents spin-loops
  const EMERGENCY_KEEP_BEHIND_S = 2.0;    // Aggressive trim behind speaker on QuotaExceededError
  const BEHIND_WINDOW_TOLERANCE_S = 0.05; // Tolerance before snapping speaker onto windowStartS
  const GAP_LOOKAHEAD_S = 0.15;           // Leap across disjoint window gaps within 150ms of range end

  // Watchdog, reconnect, backpressure & diagnostic thresholds
  const STALL_PROGRESS_EPSILON_S = 0.05;  // Minimum speaker movement to count as actively playing
  const STALL_TIMEOUT_MS = 4500;          // Reconnect if speaker freezes mid-playback on a dead HTTP stream
  const CONNECT_TIMEOUT_MS = 12000;       // Generous initial fetch timeout on weak cellular before first cluster
  const MSE_RECONNECT_DELAY_MS = 400;     // Fast retry on live.webm EOF / fetch error
  const AUDIO_RECONNECT_DELAY_MS = 1500;  // Retry delay on <audio> error / unexpected ended
  const WAITING_DIAG_DELAY_MS = 2000;     // Debounce before logging sustained buffering stalls
  const READY_HAVE_FUTURE_DATA = 3;       // HTMLMediaElement.HAVE_FUTURE_DATA
  const MAX_QUOTA_RETRIES = 2;            // Cap QuotaExceededError retries before reconnecting cleanly
  const PENDING_HIGH_WATER = 16;          // Pause fetch reader for TCP backpressure (never drop mid-cluster bytes)
  const PENDING_LOW_WATER = 8;            // Resume fetch reader once queue drains below this mark
  const TIME_DECIMALS = 3;                // Millisecond precision for belt timestamps and diagnostics

  // Snapshot a DOM TimeRanges object into plain [[start, end], ...] belt intervals rounded to `dp` decimals.
  const readRanges = (buf, dp = TIME_DECIMALS) =>
    buf
      ? Array.from({length: buf.length}, (_, i) => [+buf.start(i).toFixed(dp), +buf.end(i).toFixed(dp)])
      : [];

  const supportsWebmMse = () =>
    typeof MediaSource !== 'undefined' &&
    typeof MediaSource.isTypeSupported === 'function' &&
    MediaSource.isTypeSupported(WEBM_OPUS_MIME);

  /**
   * Pure closed-loop controller for the sliding window on the conveyor belt.
   * Kept side-effect-free so Node VM unit tests can exercise every edge case deterministically.
   */
  function computeMseControl({
    currentTime: t,
    bufferedStart: start,
    bufferedEnd: end,
    playbackRate: rate,
    joined,
    lastEvictAtS: lastEvict = -Infinity,
    bufferedRanges: ranges = null,
  }) {
    // Allow callers to pass only `bufferedRanges` without repeating start/end.
    if (Array.isArray(ranges) && ranges.length) {
      start ??= ranges[0][0];
      end ??= ranges[ranges.length - 1][1];
    }
    const out = {seekTo: null, playbackRate: rate, evictEnd: null, joined};
    if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return out;
    // Late joiners receive clusters starting mid-belt (e.g. 120s); step onto the belt once.
    if (!joined) {
      if (t < start) out.seekTo = start;
      out.joined = true;
      return out;
    }
    // If eviction or reconnect stranded the speaker behind the window, snap back onto the belt.
    if (t < start - BEHIND_WINDOW_TOLERANCE_S) {
      out.seekTo = start;
      out.playbackRate = NORMAL_RATE;
      return out;
    }
    // Leap over tiny disjoint window gaps: Chromium stalls silently (readyState=2, no error) at range end.
    if (Array.isArray(ranges) && ranges.length > 1) {
      for (let i = 0; i < ranges.length - 1; i++) {
        const [, endS] = ranges[i];
        const [nextS] = ranges[i + 1];
        if (t >= endS - GAP_LOOKAHEAD_S && t < nextS) {
          out.seekTo = nextS;
          return out;
        }
      }
    }
    const lag = end - t;
    if (lag > MAX_LATENCY_S) {
      out.seekTo = Math.max(start, end - TARGET_LATENCY_S);
      out.playbackRate = NORMAL_RATE;
    } else if (lag > CATCHUP_START_S) {
      out.playbackRate = CATCHUP_RATE;
    } else if (lag < CATCHUP_STOP_S && rate !== NORMAL_RATE) {
      out.playbackRate = NORMAL_RATE;
    }
    if (t - lastEvict >= EVICT_COOLDOWN_S && t - start > KEEP_BEHIND_S + EVICT_MARGIN_S) {
      out.evictEnd = Math.max(start, t - KEEP_BEHIND_S);
    }
    return out;
  }

  /**
   * Compute rendered song position (ms) from monotonic speaker position minus the song's mile marker.
   * Clamps to [0, durationMs] so pre-roll never advances the bar before audio reaches the speakers.
   */
  function computeMonotonicTrackPosMs({
    mseJoined,
    streamHasStarted,
    audioCurrentTimeS: t,
    trackStartStreamMs: originMs,
    fallbackPosMs: fallback,
    durationMs: dur,
  }) {
    let pos = fallback;
    if (mseJoined && streamHasStarted && Number.isFinite(t)) pos = t * 1000 - originMs;
    if (dur > 0) pos = Math.min(pos, dur);
    return Math.max(0, Math.round(pos));
  }

  /**
   * Self-contained WebM/Opus MSE live audio transport for Chromium-based players
   * (Tesla MCU2+, Google Nest Hub Max, LG webOS, desktop/Android Chrome).
   * All per-connection state lives in a single `session` object so teardown is atomic.
   */
  function createLiveStream(audio, {urlFor, onReport, onReconnect, onAutoplayBlocked, onUnsupported, onPlayState, getAudioCtxState}) {
    let session = null;          // Active MSE belt session, or null when stopped
    let reconnectTimer = null;
    let waitingTimer = null;

    const cancelReconnect = () => { clearTimeout(reconnectTimer); reconnectTimer = null; };
    const scheduleReconnect = (delayMs, gen) => {
      cancelReconnect();
      reconnectTimer = setTimeout(() => { reconnectTimer = null; onReconnect?.(gen); }, delayMs);
    };

    const diag = (extra = {}) => {
      const ranges = readRanges(session?.sb?.buffered ?? audio.buffered);
      const windowEndS = ranges.length ? ranges[ranges.length - 1][1] : null;
      return {
        paused: audio.paused,
        ended: audio.ended,
        readyState: audio.readyState,
        currentTime: +(audio.currentTime || 0).toFixed(TIME_DECIMALS),
        playbackRate: audio.playbackRate,
        mseActive: !!session,
        mseJoined: !!session?.joined,
        pending: session ? session.pending.length : 0,
        audioCtx: getAudioCtxState?.() ?? 'none',
        buffered: ranges,
        lagS: windowEndS !== null ? +(windowEndS - audio.currentTime).toFixed(TIME_DECIMALS) : null,
        error: audio.error ? {code: audio.error.code, msg: audio.error.message || ''} : null,
        ...extra,
      };
    };

    const report = (event, msg = '', code = null) => {
      const d = diag();
      const snap = `t=${d.currentTime} rs=${d.readyState} p=${d.paused ? 1 : 0} pend=${d.pending} lag=${d.lagS} ctx=${d.audioCtx} buf=${JSON.stringify(d.buffered)}`;
      onReport?.(event, msg ? `${msg} | ${snap}` : snap, code ?? d.error?.code ?? d.readyState);
    };

    const playAudio = () => audio.play().catch((err) => {
      onPlayState?.();
      report('play_rejected', err ? `${err.name}: ${err.message}` : 'play rejected');
      if (err?.name === 'NotAllowedError') onAutoplayBlocked?.();
    });

    function stopMse() {
      if (!session) return;
      const s = session;
      session = null;
      try { s.ac.abort(); } catch {}
      try { if (s.ms.readyState === 'open') s.ms.endOfStream(); } catch {}
      try { URL.revokeObjectURL(s.url); } catch {}
      try { audio.playbackRate = NORMAL_RATE; } catch {}
    }

    function start(gen) {
      cancelReconnect();
      if (!supportsWebmMse()) {
        report('mse_unsupported', WEBM_OPUS_MIME + ' not supported');
        onUnsupported?.();
        return;
      }

      stopMse();
      audio.pause();
      audio.removeAttribute('src');

      const ac = new AbortController();
      const ms = new MediaSource();
      const url = URL.createObjectURL(ms);
      const s = {
        gen, ac, ms, url, sb: null, pending: [], joined: false,
        lastEvict: -Infinity, lastT: -1, stallAt: 0,
        startedAt: Date.now(), quotaRetries: 0, resumeRead: null,
      };
      session = s;

      // Unblock any paused fetch-reader loop immediately when the session is aborted.
      ac.signal.addEventListener('abort', () => { const fn = s.resumeRead; s.resumeRead = null; fn?.(); });

      const recover = (event, reason) => {
        if (session !== s) return;
        report(event, String(reason || ''));
        scheduleReconnect(MSE_RECONNECT_DELAY_MS, gen);
      };

      const drain = () => {
        if (session !== s || !s.sb || s.sb.updating || ms.readyState !== 'open') return;
        const ranges = readRanges(s.sb.buffered);
        if (ranges.length) {
          const start = ranges[0][0];
          const act = computeMseControl({
            currentTime: audio.currentTime,
            playbackRate: audio.playbackRate,
            joined: s.joined,
            lastEvictAtS: s.lastEvict,
            bufferedRanges: ranges,
          });
          s.joined = act.joined;
          if (act.seekTo !== null) { try { audio.currentTime = act.seekTo; } catch {} }
          if (audio.playbackRate !== act.playbackRate) { try { audio.playbackRate = act.playbackRate; } catch {} }
          if (act.evictEnd !== null && act.evictEnd > start) {
            s.lastEvict = audio.currentTime;
            try { s.sb.remove(start, act.evictEnd); return; } catch {}
          }
        }
        if (s.resumeRead && s.pending.length < PENDING_LOW_WATER) {
          const fn = s.resumeRead; s.resumeRead = null; fn();
        }
        if (!s.pending.length) return;
        const next = s.pending.shift();
        try {
          s.sb.appendBuffer(next);
          s.quotaRetries = 0;
        } catch (err) {
          if (err?.name === 'QuotaExceededError' && ranges.length && s.quotaRetries < MAX_QUOTA_RETRIES) {
            s.quotaRetries++;
            s.pending.unshift(next);
            const evictTo = Math.max(ranges[0][0], audio.currentTime - EMERGENCY_KEEP_BEHIND_S);
            if (evictTo > ranges[0][0]) { try { s.sb.remove(ranges[0][0], evictTo); return; } catch {} }
          }
          recover('mse_append_err', err?.message ?? err);
        }
      };

      ms.addEventListener('sourceopen', async () => {
        if (session !== s || ms.readyState !== 'open') return;
        try {
          s.sb = ms.addSourceBuffer(WEBM_OPUS_MIME);
          // 'segments' mode preserves the server's monotonic belt timestamps even for late joiners.
          s.sb.mode = 'segments';
        } catch (e) {
          return recover('mse_init_err', e?.message ?? e);
        }
        s.sb.addEventListener('updateend', drain);

        try {
          const resp = await fetch(urlFor(gen), {signal: ac.signal});
          if (!resp.ok || !resp.body) throw new Error('HTTP ' + resp.status);
          const reader = resp.body.getReader();
          while (session === s) {
            // Apply TCP backpressure instead of slicing pending chunks (which would corrupt EBML clusters).
            if (s.pending.length >= PENDING_HIGH_WATER) {
              await new Promise((resolve) => { s.resumeRead = resolve; });
              if (session !== s) break;
            }
            const {done, value} = await reader.read();
            if (done) break;
            if (value?.byteLength) { s.pending.push(value); drain(); }
          }
          if (session === s) recover('mse_eof', 'live.webm stream ended');
        } catch (err) {
          if (ac.signal.aborted || session !== s) return;
          recover('mse_fetch_err', err?.message ?? err);
        }
      }, {once: true});

      audio.src = url;
      playAudio();
    }

    function stop() {
      cancelReconnect();
      clearTimeout(waitingTimer);
      stopMse();
      if (!audio.paused) audio.pause();
    }

    /** 500ms watchdog tick: leaps over silent window gaps and recovers from dead HTTP streams. */
    function tick(shouldPlay) {
      if (!session || !shouldPlay || audio.paused) {
        if (session) session.stallAt = 0;
        return;
      }
      const now = Date.now();
      // Before first cluster arrives, allow a longer connect window (weak cellular) before retrying.
      if (!session.joined) {
        if (now - session.startedAt >= CONNECT_TIMEOUT_MS) {
          session.startedAt = now;
          report('mse_connect_timeout', `no clusters after ${CONNECT_TIMEOUT_MS / 1000}s`);
          onReconnect?.(session.gen);
        }
        return;
      }
      // Even when no new chunks arrive, leap over any disjoint gap or stranded speaker immediately.
      if (session.sb && !session.sb.updating) {
        const ranges = readRanges(session.sb.buffered);
        if (ranges.length) {
          const act = computeMseControl({
            currentTime: audio.currentTime,
            playbackRate: audio.playbackRate,
            joined: true,
            lastEvictAtS: session.lastEvict,
            bufferedRanges: ranges,
          });
          if (act.seekTo !== null) {
            try { audio.currentTime = act.seekTo; } catch {}
            session.lastT = act.seekTo;
            session.stallAt = 0;
            return;
          }
        }
      }
      const t = audio.currentTime;
      if (Math.abs(t - session.lastT) > STALL_PROGRESS_EPSILON_S) {
        session.lastT = t;
        session.stallAt = 0;
        return;
      }
      session.stallAt ||= now;
      if (now - session.stallAt >= STALL_TIMEOUT_MS) {
        session.stallAt = now;
        report('mse_stall_watchdog', `stalled >=${STALL_TIMEOUT_MS / 1000}s`);
        onReconnect?.(session.gen);
      }
    }

    function bindAudioEvents(isPlaying) {
      audio.addEventListener('error', () => {
        report('error', audio.error?.message ?? '', audio.error?.code ?? null);
        if (isPlaying()) scheduleReconnect(AUDIO_RECONNECT_DELAY_MS);
      });
      audio.addEventListener('ended', () => {
        if (!isPlaying()) return;
        report('ended', 'live stream ended unexpectedly');
        scheduleReconnect(AUDIO_RECONNECT_DELAY_MS);
      });
      audio.addEventListener('waiting', () => {
        clearTimeout(waitingTimer);
        waitingTimer = setTimeout(() => {
          if (isPlaying() && !audio.paused && audio.readyState < READY_HAVE_FUTURE_DATA) {
            report('waiting_2s', 'buffering >2s');
          }
        }, WAITING_DIAG_DELAY_MS);
      });
      audio.addEventListener('playing', () => { clearTimeout(waitingTimer); });
    }

    return {
      start,
      stop,
      tick,
      diag,
      report,
      bindAudioEvents,
      isMseActive: () => !!session,
      trackPosMs: (trackStartStreamMs, fallbackPosMs, durationMs, streamHasStarted) =>
        computeMonotonicTrackPosMs({
          mseJoined: !!session?.joined,
          streamHasStarted,
          audioCurrentTimeS: audio.currentTime,
          trackStartStreamMs,
          fallbackPosMs,
          durationMs,
        }),
    };
  }

  window.PlexCastStreamSync = {
    WEBM_OPUS_MIME,
    NORMAL_RATE,
    TARGET_LATENCY_S,
    CATCHUP_START_S,
    CATCHUP_STOP_S,
    CATCHUP_RATE,
    MAX_LATENCY_S,
    KEEP_BEHIND_S,
    STALL_TIMEOUT_MS,
    CONNECT_TIMEOUT_MS,
    readRanges,
    computeMseControl,
    computeMonotonicTrackPosMs,
    supportsWebmMse,
    createLiveStream,
  };
})();

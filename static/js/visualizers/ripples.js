/* Concentric beat-triggered water ripples (kick + snare + steady-pulse fallback). */
(() => {
  const MAX_RIPPLES = 14;
  const ALPHA_STEPS = 32;
  const cyanColors = new Array(ALPHA_STEPS);
  const greenColors = new Array(ALPHA_STEPS);
  for (let i = 0; i < ALPHA_STEPS; i++) {
    const a = (i / (ALPHA_STEPS - 1)).toFixed(2);
    cyanColors[i] = `rgba(0, 212, 255, ${a})`;
    greenColors[i] = `rgba(30, 215, 96, ${a})`;
  }
  const ripX = new Float32Array(MAX_RIPPLES);
  const ripY = new Float32Array(MAX_RIPPLES);
  const ripR = new Float32Array(MAX_RIPPLES);
  const ripMax = new Float32Array(MAX_RIPPLES);
  const ripLife = new Float32Array(MAX_RIPPLES);
  const ripHue = new Uint8Array(MAX_RIPPLES);
  let ripSlot = 0;
  let bassAvg = 40;
  let lastBeatAt = 0;

  function exit() {
    ripLife.fill(0);
  }

  function draw(v) {
    v.sampleBars();
    v.clear('rgba(5, 7, 11, 0.24)');
    const {w: W, h: H, ctx, ts, bars} = v;

    const bass = (bars[0] + bars[1] + bars[2] + bars[3]) >> 2;
    const snare = (bars[14] + bars[18] + bars[22] + bars[26]) >> 2;
    const energy = Math.max(bass, snare);
    bassAvg = bassAvg * 0.90 + energy * 0.10;

    const thresh = Math.min(205, Math.max(55, bassAvg * 1.10));
    const beatHit = energy > thresh && (ts - lastBeatAt) > 150;
    const steadyPulse = energy > 35 && (ts - lastBeatAt) > 650;

    if (v.isPlaying() && (beatHit || steadyPulse)) {
      lastBeatAt = ts;
      const s = ripSlot;
      ripSlot = (ripSlot + 1) % MAX_RIPPLES;
      ripX[s] = W * (0.16 + Math.random() * 0.68);
      ripY[s] = H * (0.16 + Math.random() * 0.68);
      ripR[s] = 6;
      ripMax[s] = Math.min(W, H) * (0.26 + (energy / 255) * 0.36);
      ripLife[s] = 1.0;
      ripHue[s] = snare > bass ? 1 : 0;
    }

    for (let i = 0; i < MAX_RIPPLES; i++) {
      if (ripLife[i] <= 0.01) continue;
      ripLife[i] -= 0.022;
      ripR[i] += (ripMax[i] - ripR[i]) * 0.085 + 2.2;
      const a = ripLife[i] > 0 ? (ripLife[i] < 1 ? ripLife[i] : 1) : 0;
      const ai = (a * (ALPHA_STEPS - 1)) | 0;
      ctx.strokeStyle = ripHue[i] ? greenColors[ai] : cyanColors[ai];
      ctx.lineWidth = 1 + a * 3.5;
      ctx.beginPath();
      ctx.arc(ripX[i], ripY[i], ripR[i], 0, Math.PI * 2);
      ctx.stroke();
    }
  }

  registerVisualizer('ripples', {exit, draw});
})();

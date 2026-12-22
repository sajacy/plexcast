/* Retro dual analog true-stereo VU needle meters with pre-rendered offscreen dials. */
(() => {
  let vuDialCanvas = null;
  let vuSmoothL = 0;
  let vuSmoothR = 0;

  function resize(v) {
    const {w: W, h: H} = v;
    const off = document.createElement('canvas');
    off.width = W;
    off.height = H;
    const c = off.getContext('2d');
    c.fillStyle = '#05070b';
    c.fillRect(0, 0, W, H);

    const halfW = W / 2;
    const pad = Math.min(22, W * 0.025);
    const labels = ['L', 'R'];
    const dbMarks = ['-20', '-10', '-7', '-5', '-3', '0', '+3'];

    for (let m = 0; m < 2; m++) {
      const gx = m * halfW + pad;
      const gw = halfW - pad * 1.5;
      const gy = pad;
      const gh = H - pad * 2;
      const cx = gx + gw / 2;
      const cy = gy + gh * 0.88;
      const r = Math.min(gw * 0.44, gh * 0.76);

      const bg = c.createRadialGradient(cx, cy - r * 0.4, r * 0.1, cx, cy, r * 1.25);
      bg.addColorStop(0, '#13263d');
      bg.addColorStop(1, '#09111d');
      c.fillStyle = bg;
      c.strokeStyle = 'rgba(0,212,255,0.28)';
      c.lineWidth = 2;
      c.beginPath();
      c.roundRect(gx, gy, gw, gh, 16);
      c.fill();
      c.stroke();

      const aStart = -Math.PI * 0.78;
      const aEnd = -Math.PI * 0.22;
      const aRed = aStart + (aEnd - aStart) * 0.76;

      c.lineWidth = 4;
      c.strokeStyle = '#00d4ff';
      c.beginPath();
      c.arc(cx, cy, r, aStart, aRed);
      c.stroke();

      c.strokeStyle = '#ef4444';
      c.beginPath();
      c.arc(cx, cy, r, aRed, aEnd);
      c.stroke();

      c.font = '700 12px Inter, system-ui, sans-serif';
      c.textAlign = 'center';
      c.textBaseline = 'middle';
      for (let k = 0; k < dbMarks.length; k++) {
        const frac = k / (dbMarks.length - 1);
        const ang = aStart + (aEnd - aStart) * frac;
        const isRed = frac >= 0.76;
        c.strokeStyle = isRed ? '#ef4444' : '#94a3b8';
        c.lineWidth = 2;
        c.beginPath();
        c.moveTo(cx + Math.cos(ang) * (r - 10), cy + Math.sin(ang) * (r - 10));
        c.lineTo(cx + Math.cos(ang) * (r + 4), cy + Math.sin(ang) * (r + 4));
        c.stroke();
        c.fillStyle = isRed ? '#f87171' : '#cbd5e1';
        c.fillText(dbMarks[k], cx + Math.cos(ang) * (r - 24), cy + Math.sin(ang) * (r - 24));
      }

      c.fillStyle = '#00d4ff';
      c.font = '800 15px Inter, system-ui, sans-serif';
      c.fillText('VU · ' + labels[m], cx, cy - r * 0.42);
    }
    vuDialCanvas = off;
  }

  function enter() { vuSmoothL = 0; vuSmoothR = 0; }
  function exit() { vuSmoothL = 0; vuSmoothR = 0; }

  function draw(v) {
    v.sampleStereo();
    const {w: W, h: H, ctx, waveL, waveR} = v;
    if (vuDialCanvas) ctx.drawImage(vuDialCanvas, 0, 0);
    else v.clear();

    let sumL = 0, sumR = 0;
    if (waveL && waveR) {
      const len = waveL.length;
      for (let i = 0; i < len; i += 2) {
        const a = (waveL[i] - 128) / 128;
        const b = (waveR[i] - 128) / 128;
        sumL += a * a;
        sumR += b * b;
      }
      const n = len >> 1;
      const rmsL = Math.min(1, Math.sqrt(sumL / n) * 2.4);
      const rmsR = Math.min(1, Math.sqrt(sumR / n) * 2.4);
      vuSmoothL = rmsL > vuSmoothL ? vuSmoothL * 0.45 + rmsL * 0.55 : vuSmoothL * 0.84 + rmsL * 0.16;
      vuSmoothR = rmsR > vuSmoothR ? vuSmoothR * 0.45 + rmsR * 0.55 : vuSmoothR * 0.84 + rmsR * 0.16;
    }

    const halfW = W / 2;
    const pad = Math.min(22, W * 0.025);
    const vals = [vuSmoothL, vuSmoothR];
    const aStart = -Math.PI * 0.78;
    const aEnd = -Math.PI * 0.22;

    for (let m = 0; m < 2; m++) {
      const gx = m * halfW + pad;
      const gw = halfW - pad * 1.5;
      const gy = pad;
      const gh = H - pad * 2;
      const cx = gx + gw / 2;
      const cy = gy + gh * 0.88;
      const r = Math.min(gw * 0.44, gh * 0.76);
      const ang = aStart + (aEnd - aStart) * vals[m];

      ctx.strokeStyle = vals[m] > 0.78 ? '#ef4444' : '#f8fafc';
      ctx.lineWidth = 3;
      ctx.beginPath();
      ctx.moveTo(cx, cy);
      ctx.lineTo(cx + Math.cos(ang) * (r + 2), cy + Math.sin(ang) * (r + 2));
      ctx.stroke();

      ctx.fillStyle = '#00d4ff';
      ctx.beginPath();
      ctx.arc(cx, cy, 7, 0, Math.PI * 2);
      ctx.fill();

      ctx.fillStyle = vals[m] > 0.80 ? '#ef4444' : 'rgba(239,68,68,0.18)';
      ctx.beginPath();
      ctx.arc(gx + gw - 20, gy + 20, 6, 0, Math.PI * 2);
      ctx.fill();
    }
  }

  registerVisualizer('vu', {resize, enter, exit, draw});
})();

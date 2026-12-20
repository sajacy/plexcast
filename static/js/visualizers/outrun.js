/* 80s Synthwave Outrun grid with pre-rendered striped retro sun and audio-reactive horizon mountains. */
(() => {
  const MT_PTS = 24;
  const mtMask = new Float32Array(MT_PTS);
  const mtBin = new Uint8Array(MT_PTS);
  for (let i = 0; i < MT_PTS; i++) {
    const dist = Math.abs((i / (MT_PTS - 1)) * 2 - 1);
    mtMask[i] = dist < 0.22 ? 0 : Math.pow((dist - 0.22) / 0.78, 1.15);
    mtBin[i] = Math.min(47, Math.floor(dist * 32));
  }

  let outrunBgCanvas = null;
  let outrunVGridPath = null;
  let outrunPhase = 0;

  function resize(v) {
    const {w: W, h: H} = v;
    const off = document.createElement('canvas');
    off.width = W;
    off.height = H;
    const c = off.getContext('2d');
    const horizonY = Math.floor(H * 0.50);

    const sky = c.createLinearGradient(0, 0, 0, horizonY);
    sky.addColorStop(0, '#090316');
    sky.addColorStop(0.55, '#2b0a4e');
    sky.addColorStop(1, '#9d174d');
    c.fillStyle = sky;
    c.fillRect(0, 0, W, horizonY);

    const floor = c.createLinearGradient(0, horizonY, 0, H);
    floor.addColorStop(0, '#1a062b');
    floor.addColorStop(1, '#05020a');
    c.fillStyle = floor;
    c.fillRect(0, horizonY, W, H - horizonY);

    const sunR = Math.min(W, H) * 0.23;
    const sunX = W * 0.5;
    const sunY = horizonY - sunR * 0.18;
    c.save();
    c.beginPath();
    c.rect(0, 0, W, horizonY);
    c.clip();
    const sunGrad = c.createLinearGradient(sunX, sunY - sunR, sunX, sunY + sunR);
    sunGrad.addColorStop(0, '#fde047');
    sunGrad.addColorStop(0.55, '#fb7185');
    sunGrad.addColorStop(1, '#c026d3');
    c.fillStyle = sunGrad;
    c.beginPath();
    c.arc(sunX, sunY, sunR, 0, Math.PI * 2);
    c.fill();
    c.fillStyle = '#4c0b3a';
    for (let s = 0; s < 6; s++) {
      const sy = sunY + sunR * (0.08 + s * 0.14);
      const sh = 2 + s * 1.4;
      c.fillRect(sunX - sunR - 2, sy, sunR * 2 + 4, sh);
    }
    c.restore();
    outrunBgCanvas = off;

    outrunVGridPath = new Path2D();
    const lines = 14;
    for (let i = 0; i <= lines; i++) {
      const bx = ((i / lines) * 2.4 - 0.7) * W;
      outrunVGridPath.moveTo(W * 0.5, horizonY);
      outrunVGridPath.lineTo(bx, H);
    }
  }

  function draw(v) {
    v.sampleBars();
    const {w: W, h: H, ctx, numBars, bars} = v;
    if (outrunBgCanvas) ctx.drawImage(outrunBgCanvas, 0, 0);
    else v.clear('#090316');

    const horizonY = Math.floor(H * 0.50);
    const gridH = H - horizonY;
    const bass = (bars[0] + bars[1] + bars[2] + bars[3]) >> 2;
    outrunPhase = (outrunPhase + 0.016 + (bass / 255) * 0.045) % 1;

    ctx.strokeStyle = 'rgba(236, 72, 153, 0.58)';
    ctx.lineWidth = 1.5;
    if (outrunVGridPath) ctx.stroke(outrunVGridPath);

    ctx.strokeStyle = 'rgba(0, 212, 255, 0.65)';
    ctx.beginPath();
    const hLines = 9;
    for (let i = 0; i < hLines; i++) {
      const t = (i + outrunPhase) / hLines;
      const y = horizonY + t * t * gridH;
      ctx.moveTo(0, y);
      ctx.lineTo(W, y);
    }
    ctx.stroke();

    const stepX = W / (MT_PTS - 1);
    const maxMt = (horizonY * 0.62) / 255;
    ctx.beginPath();
    ctx.moveTo(0, horizonY);
    for (let i = 0; i < MT_PTS; i++) {
      const binIdx = mtBin[i] < numBars ? mtBin[i] : numBars - 1;
      const h = bars[binIdx] * maxMt * mtMask[i];
      ctx.lineTo(i * stepX, horizonY - h);
    }
    ctx.lineTo(W, horizonY);
    ctx.closePath();
    ctx.fillStyle = 'rgba(15, 5, 30, 0.85)';
    ctx.fill();
    ctx.strokeStyle = '#00d4ff';
    ctx.lineWidth = 2;
    ctx.stroke();
  }

  registerVisualizer('outrun', {resize, draw});
})();

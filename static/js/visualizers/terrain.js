/* Joy Division / Unknown Pleasures 3D perspective FFT terrain with smooth cyan-to-gray depth ramp. */
(() => {
  const TERRAIN_ROWS = 18;
  const TERRAIN_COLS = 24;
  const terrainBuf = new Uint8Array(TERRAIN_ROWS * TERRAIN_COLS);
  const terrainColors = [];
  for (let r = 0; r < TERRAIN_ROWS; r++) {
    const distFromFront = (TERRAIN_ROWS - 1) - r;
    const t = Math.min(1, distFromFront / 9.0);
    const cr = Math.round(0 + t * 185);
    const cg = Math.round(212 + t * (192 - 212));
    const cb = Math.round(255 + t * (204 - 255));
    const alpha = (0.30 + ((r + 1) / TERRAIN_ROWS) * 0.68).toFixed(2);
    terrainColors.push(`rgba(${cr}, ${cg}, ${cb}, ${alpha})`);
  }
  const taperLUT = new Float32Array(TERRAIN_COLS);
  for (let c = 0; c < TERRAIN_COLS; c++) {
    const u = (c / (TERRAIN_COLS - 1)) * 2 - 1;
    taperLUT[c] = Math.max(0.08, 1 - u * u * 0.70);
  }
  const rowLeftX = new Float32Array(TERRAIN_ROWS);
  const rowWidth = new Float32Array(TERRAIN_ROWS);
  const rowStepX = new Float32Array(TERRAIN_ROWS);
  const rowYBase = new Float32Array(TERRAIN_ROWS);
  const rowAmp = new Float32Array(TERRAIN_ROWS);
  const rowY = new Float32Array(TERRAIN_COLS);
  let geomW = 0;
  let geomH = 0;
  let terrainHead = 0;
  let terrainTick = 0;

  function resize(v) {
    const {w: W, h: H} = v;
    geomW = W;
    geomH = H;
    const cx = W * 0.5;
    const topY = H * 0.14;
    const botY = H * 0.94;
    for (let r = 0; r < TERRAIN_ROWS; r++) {
      const depth = (r + 1) / TERRAIN_ROWS;
      const persp = 0.42 + depth * 0.58;
      const rowW = W * 0.92 * persp;
      rowWidth[r] = rowW;
      rowLeftX[r] = cx - rowW * 0.5;
      rowStepX[r] = rowW / (TERRAIN_COLS - 1);
      rowYBase[r] = topY + Math.pow(depth, 1.35) * (botY - topY);
      rowAmp[r] = (H * 0.40) * (0.45 + depth * 0.55) / 255;
    }
  }

  function draw(v) {
    v.sampleBars();
    v.clear();
    const {w: W, h: H, ctx, bars} = v;
    if (W !== geomW || H !== geomH) resize(v);

    if ((++terrainTick & 1) === 0) {
      terrainHead = (terrainHead + 1) % TERRAIN_ROWS;
      const base = terrainHead * TERRAIN_COLS;
      for (let c = 0; c < TERRAIN_COLS; c++) {
        const i0 = c * 2;
        terrainBuf[base + c] = Math.max(bars[i0], bars[i0 + 1]);
      }
    }

    ctx.lineWidth = 2;
    ctx.fillStyle = '#05070b';

    for (let r = 0; r < TERRAIN_ROWS; r++) {
      const rowIdx = (terrainHead + 1 + r) % TERRAIN_ROWS;
      const base = rowIdx * TERRAIN_COLS;
      const leftX = rowLeftX[r];
      const stepX = rowStepX[r];
      const yBase = rowYBase[r];
      const amp = rowAmp[r];
      const shoulderL = Math.max(0, leftX - stepX);
      const shoulderR = Math.min(W, leftX + rowWidth[r] + stepX);

      for (let c = 0; c < TERRAIN_COLS; c++) {
        rowY[c] = yBase - terrainBuf[base + c] * taperLUT[c] * amp;
      }

      // Occlude background rows cleanly down to the viewport bottom without stroking the bottom edge
      ctx.beginPath();
      ctx.moveTo(0, H);
      ctx.lineTo(0, yBase);
      if (shoulderL > 0) ctx.lineTo(shoulderL, yBase);
      for (let c = 0; c < TERRAIN_COLS; c++) {
        ctx.lineTo(leftX + c * stepX, rowY[c]);
      }
      if (shoulderR < W) ctx.lineTo(shoulderR, yBase);
      ctx.lineTo(W, yBase);
      ctx.lineTo(W, H);
      ctx.closePath();
      ctx.fill();

      // Stroke only the open edge-to-edge ridge line
      ctx.beginPath();
      ctx.moveTo(0, yBase);
      if (shoulderL > 0) ctx.lineTo(shoulderL, yBase);
      for (let c = 0; c < TERRAIN_COLS; c++) {
        ctx.lineTo(leftX + c * stepX, rowY[c]);
      }
      if (shoulderR < W) ctx.lineTo(shoulderR, yBase);
      ctx.lineTo(W, yBase);
      ctx.strokeStyle = terrainColors[r];
      ctx.stroke();
    }
  }

  registerVisualizer('terrain', {resize, draw});
})();

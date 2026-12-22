"""Server-side FFT & stereo waveform analyzer powered by NumPy (PocketFFT).

Computes compact 564-byte binary frames from the 48 kHz stereo s16le PCM stream
(little-endian: uint32 belt_ms, uint8 bars[48], uint8 waveL[256], uint8 waveR[256]).
"""

from __future__ import annotations

import struct

import numpy as np

SAMPLE_RATE = 48000
FFT_SIZE = 1024
NUM_BARS = 48
WAVE_LEN = 256
FRAME_BYTES = 4 + NUM_BARS + WAVE_LEN * 2  # 564 bytes
MIN_DB = -70.0
MAX_DB = -18.0
WAVE_GAIN = 0.65
SMOOTHING = 0.45
_SLICES_PER_CHUNK = 2  # 2 x 50ms slices per 100ms PCM chunk = 20 FPS


def _build_bar_lut(fft_size: int, num_bars: int, sample_rate: int) -> list[tuple[int, int, float]]:
    bins, nyquist, min_hz, ratio = fft_size // 2, sample_rate / 2.0, 60.0, 13500.0 / 60.0
    lut: list[tuple[int, int, float]] = []
    for i in range(num_bars):
        b0 = max(1, int((min_hz * (ratio ** (i / num_bars)) / nyquist) * bins))
        b1 = min(bins - 1, max(b0, int((min_hz * (ratio ** ((i + 1) / num_bars)) / nyquist) * bins)))
        lut.append((b0, b1, 0.85 + 0.45 * (i / (num_bars - 1))))
    return lut


class FftAnalyzer:
    """NumPy rfft-based FFT + stereo waveform extractor."""

    def __init__(self, fft_size: int = FFT_SIZE, num_bars: int = NUM_BARS, wave_len: int = WAVE_LEN) -> None:
        self.n, self.num_bars, self.wave_len = fft_size, num_bars, wave_len
        lut = _build_bar_lut(fft_size, num_bars, SAMPLE_RATE)
        self._window = np.hanning(fft_size).astype(np.float64)
        self._bar_slices = [(b0, b1 + 1) for b0, b1, _ in lut]
        self._bar_gains = np.array([g for _, _, g in lut], dtype=np.float64)
        self._prev_bars = np.zeros(num_bars, dtype=np.float64)
        self._inv_db_span = 255.0 / (MAX_DB - MIN_DB)
        self._norm = 1.0 / (fft_size * 32768.0)  # Match Web Audio AnalyserNode's 1/N scaling

    def reset(self) -> None:
        self._prev_bars.fill(0.0)

    def _analyze_slice(self, stereo: np.ndarray, belt_ms: int) -> bytes:
        n, frames = self.n, stereo.shape[0]
        if frames >= n:
            mono = stereo[:n].mean(axis=1) * self._window
        else:
            mono = np.zeros(n, dtype=np.float64)
            mono[:frames] = stereo.mean(axis=1) * self._window[:frames]

        mags = np.abs(np.fft.rfft(mono)) * self._norm
        peaks = np.fromiter((float(mags[b0:b1].max()) for b0, b1 in self._bar_slices), np.float64, self.num_bars)
        db = np.where(peaks > 1e-9, 20.0 * np.log10(np.maximum(peaks, 1e-9)), MIN_DB)
        raw = np.clip((db - MIN_DB) * self._inv_db_span * self._bar_gains, 0.0, 255.0)
        self._prev_bars = SMOOTHING * self._prev_bars + (1.0 - SMOOTHING) * raw

        count = min(self.wave_len, frames)
        wf = np.clip(128.0 + stereo[:count].astype(np.float64) * (WAVE_GAIN / 256.0), 0.0, 255.0).astype(np.uint8)
        pad = bytes([128]) * (self.wave_len - count)
        return (
            struct.pack("<I", max(0, int(belt_ms)) & 0xFFFFFFFF)
            + self._prev_bars.astype(np.uint8).tobytes()
            + wf[:, 0].tobytes() + pad
            + wf[:, 1].tobytes() + pad
        )

    def analyze_pcm(self, pcm: bytes, belt_ms: int) -> list[bytes]:
        usable = len(pcm) - (len(pcm) % 4)
        if usable < 4 * self.wave_len:
            return []
        stereo = np.frombuffer(pcm, dtype="<i2", count=usable // 2).reshape(-1, 2)
        total_frames = stereo.shape[0]
        chunk_ms = int((total_frames * 1000) / SAMPLE_RATE)
        slices = _SLICES_PER_CHUNK if total_frames >= self.n * _SLICES_PER_CHUNK else 1
        step_frames, step_ms = total_frames // slices, chunk_ms // slices
        base_ms = max(0, belt_ms - chunk_ms) + int((min(self.n, step_frames) * 500) / SAMPLE_RATE)
        return [
            self._analyze_slice(stereo[s * step_frames : (s + 1) * step_frames], base_ms + s * step_ms)
            for s in range(slices)
        ]

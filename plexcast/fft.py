"""Zero-dependency server-side FFT & stereo waveform analyzer for opt-in visualizers.

Computes compact 564-byte binary frames directly from the 48 kHz stereo s16le PCM
stream so locked-down TV/kiosk browsers (e.g. LG webOS external_arc) can drive all
11 visualizers in sync with the monotonic WebM/Opus belt clock.

Binary frame layout (564 bytes, little-endian):
  [0..4)     uint32  belt_ms    Monotonic belt timestamp (ms) for speaker-sync delay
  [4..52)    uint8   bars[48]   Log-spaced 60 Hz - 13.5 kHz spectrum (0..255)
  [52..308)  uint8   waveL[256] Contiguous 48 kHz left waveform (0..255, 128=zero)
  [308..564) uint8   waveR[256] Contiguous 48 kHz right waveform (0..255, 128=zero)
"""

from __future__ import annotations

from array import array
import math
import struct
import sys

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
    bin_count = fft_size // 2
    nyquist = sample_rate / 2.0
    # Focus on 60 Hz - 13.5 kHz (trims dead ultrasonic tail above MP3/Opus roll-off)
    min_hz, max_hz = 60.0, 13500.0
    ratio = max_hz / min_hz
    lut: list[tuple[int, int, float]] = []
    for i in range(num_bars):
        f_lo = min_hz * (ratio ** (i / num_bars))
        f_hi = min_hz * (ratio ** ((i + 1) / num_bars))
        b0 = max(1, int((f_lo / nyquist) * bin_count))
        b1 = min(bin_count - 1, max(b0, int((f_hi / nyquist) * bin_count)))
        gain = 0.85 + 0.45 * (i / (num_bars - 1))
        lut.append((b0, b1, gain))
    return lut


class FftAnalyzer:
    """Precomputed radix-2 Cooley-Tukey FFT + stereo waveform extractor."""

    def __init__(self, fft_size: int = FFT_SIZE, num_bars: int = NUM_BARS, wave_len: int = WAVE_LEN) -> None:
        self.n = fft_size
        self.num_bars = num_bars
        self.wave_len = wave_len
        self._bits = int(math.log2(fft_size))
        self._window = [0.5 * (1.0 - math.cos(2.0 * math.pi * i / (fft_size - 1))) for i in range(fft_size)]
        self._rev = [int(f"{i:0{self._bits}b}"[::-1], 2) for i in range(fft_size)]
        self._twiddles: list[tuple[list[float], list[float]]] = []
        size = 2
        while size <= fft_size:
            half = size // 2
            step = -2.0 * math.pi / size
            self._twiddles.append(([math.cos(step * k) for k in range(half)], [math.sin(step * k) for k in range(half)]))
            size <<= 1
        self._bar_lut = _build_bar_lut(fft_size, num_bars, SAMPLE_RATE)
        self._prev_bars = [0.0] * num_bars
        self._inv_db_span = 255.0 / (MAX_DB - MIN_DB)
        # Match Web Audio AnalyserNode's 1/N FFT magnitude normalization
        self._norm = 1.0 / (fft_size * 32768.0)

    def reset(self) -> None:
        self._prev_bars = [0.0] * self.num_bars

    def _fft_magnitudes(self, mono: list[float]) -> list[float]:
        n = self.n
        rev = self._rev
        re = [mono[rev[i]] for i in range(n)]
        im = [0.0] * n
        size = 2
        for cos_t, sin_t in self._twiddles:
            half = size >> 1
            for start in range(0, n, size):
                for k in range(half):
                    i0 = start + k
                    i1 = i0 + half
                    wr, wi = cos_t[k], sin_t[k]
                    r1, m1 = re[i1], im[i1]
                    tr = wr * r1 - wi * m1
                    ti = wr * m1 + wi * r1
                    re[i1] = re[i0] - tr
                    im[i1] = im[i0] - ti
                    re[i0] += tr
                    im[i0] += ti
            size <<= 1
        half_n = n >> 1
        norm = self._norm
        return [math.hypot(re[i], im[i]) * norm for i in range(half_n)]

    def _analyze_slice(self, samples: array, offset: int, stereo_frames: int, belt_ms: int) -> bytes:
        n = self.n
        win = self._window
        mono = [0.0] * n
        # Spread FFT window across the slice if shorter than n, else take the leading n frames
        if stereo_frames >= n:
            for i in range(n):
                idx = offset + (i << 1)
                mono[i] = 0.5 * (samples[idx] + samples[idx + 1]) * win[i]
        else:
            for i in range(stereo_frames):
                idx = offset + (i << 1)
                mono[i] = 0.5 * (samples[idx] + samples[idx + 1]) * win[i]

        mags = self._fft_magnitudes(mono)
        prev = self._prev_bars
        inv_span = self._inv_db_span
        bars = bytearray(self.num_bars)
        for i, (b0, b1, gain) in enumerate(self._bar_lut):
            peak = 0.0
            for b in range(b0, b1 + 1):
                if mags[b] > peak:
                    peak = mags[b]
            db = 20.0 * math.log10(peak) if peak > 1e-9 else MIN_DB
            raw = (db - MIN_DB) * inv_span * gain
            if raw < 0.0:
                raw = 0.0
            elif raw > 255.0:
                raw = 255.0
            val = SMOOTHING * prev[i] + (1.0 - SMOOTHING) * raw
            prev[i] = val
            bars[i] = int(val)

        # Contiguous 48 kHz stereo waveform slice (5.3ms at WAVE_LEN=256) with headroom for mastered tracks
        wlen = self.wave_len
        wave_l = bytearray(wlen)
        wave_r = bytearray(wlen)
        count = min(wlen, stereo_frames)
        wscale = WAVE_GAIN / 256.0
        for i in range(count):
            idx = offset + (i << 1)
            vl = int(128.0 + samples[idx] * wscale)
            vr = int(128.0 + samples[idx + 1] * wscale)
            wave_l[i] = 0 if vl < 0 else (255 if vl > 255 else vl)
            wave_r[i] = 0 if vr < 0 else (255 if vr > 255 else vr)
        for i in range(count, wlen):
            wave_l[i] = 128
            wave_r[i] = 128

        return struct.pack("<I", max(0, int(belt_ms)) & 0xFFFFFFFF) + bytes(bars) + bytes(wave_l) + bytes(wave_r)

    def analyze_pcm(self, pcm: bytes, belt_ms: int) -> list[bytes]:
        """Extract 2 compact binary FFT + stereo waveform frames (20 FPS) from a 100ms PCM chunk."""
        usable = len(pcm) - (len(pcm) % 4)
        if usable < 4 * self.wave_len:
            return []
        samples = array("h")
        samples.frombytes(pcm[:usable])
        if sys.byteorder != "little":
            samples.byteswap()
        total_frames = len(samples) // 2
        chunk_ms = int((total_frames * 1000) / SAMPLE_RATE)
        slices = _SLICES_PER_CHUNK if total_frames >= self.n * _SLICES_PER_CHUNK else 1
        step_frames = total_frames // slices
        step_ms = chunk_ms // slices
        base_ms = max(0, belt_ms - chunk_ms)
        # Stamp each slice at the exact midpoint of its leading FFT window (e.g. 10ms for N=1024 at 48kHz)
        win_half_ms = int((min(self.n, step_frames) * 500) / SAMPLE_RATE)
        out: list[bytes] = []
        for s in range(slices):
            off = (s * step_frames) << 1
            ts = base_ms + s * step_ms + win_half_ms
            out.append(self._analyze_slice(samples, off, step_frames, ts))
        return out

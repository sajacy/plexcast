"""Gemini TTS radio-DJ shoutout synthesizer and smooth real-time ducking mixer."""

from __future__ import annotations

import asyncio
import base64
from collections import deque
import json
import math
import os
import re
from typing import Any

import httpx
import numpy as np

from plexcast.config import Settings, logger

API_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_DIRECTOR_MODEL = "gemini-3.5-flash-lite"
DEFAULT_TTS_MODEL = "gemini-3.8-flash-lite-tts"
FALLBACK_TTS_MODELS = (
    "gemini-3.8-flash-tts",
    "gemini-3.1-flash-tts-preview",
    "gemini-2.5-flash-preview-tts",
)
DEFAULT_VOICE_STYLE = "male_deep"

SAMPLE_RATE = 48000
CHANNELS = 2
BYTES_PER_FRAME = CHANNELS * 2                        # s16le stereo = 4 bytes/frame
DUCK_GAIN = 0.20                                      # ~-14 dB (30% quieter than 0.28) so music stays audible
VOICE_GAIN = 1.25                                     # ~+30% over 0.95 (clamped to int16)
VOICE_FFMPEG_FILTER = (
    "highpass=f=85,"
    "acompressor=threshold=-20dB:ratio=4:attack=5:release=80:makeup=8dB,"
    "alimiter=limit=0.95:attack=2:release=40"
)
FADE_DOWN_FRAMES = 14400                              # 300ms smooth dip before first syllable
HOLD_TAIL_FRAMES = 4800                               # 100ms breath after last syllable
FADE_UP_FRAMES = 24000                                # 500ms smooth return to 100%
INTER_CLIP_GAP_FRAMES = 9600                          # 200ms gap between queued shoutouts
SILENCE_PAD_FRAMES = 1920                             # 40ms kept around trimmed voice clip
SILENCE_THRESHOLD = 160
MAX_CLIP_BYTES = 20 * SAMPLE_RATE * BYTES_PER_FRAME   # 20s safety cap

_RATE_RE = re.compile(r"rate=(\d+)", re.I)
_INLINE_TAG_RE = re.compile(r"<[^>]+>")

DJ_VOICE_STYLES: dict[str, dict[str, str]] = {
    "male_deep": {
        "label": "Male · Deep voice",
        "voice": "Charon",
        "persona": "a deep, resonant, velvety baritone late-night FM radio DJ",
        "default_style": "deep, smooth, resonant baritone",
    },
    "male_quippy": {
        "label": "Male · Quippy",
        "voice": "Puck",
        "persona": "a quick-witted, playful, upbeat drive-time male radio host",
        "default_style": "upbeat, playful, quick-witted",
    },
    "female_smoky": {
        "label": "Female · Smoky",
        "voice": "Aoede",
        "persona": "a warm, smoky, smooth late-night lounge female radio DJ",
        "default_style": "warm, smoky, smooth, relaxed",
    },
    "female_chipper": {
        "label": "Female · Chipper",
        "voice": "Zephyr",
        "persona": "a bright, cheerful, energetic morning-show female radio DJ",
        "default_style": "bright, cheerful, upbeat, energetic",
    },
}


def normalize_voice_style(raw: str | None) -> str:
    key = str(raw or "").strip().lower()
    if key == "off" or key in DJ_VOICE_STYLES:
        return key
    return DEFAULT_VOICE_STYLE


def fallback_spoken_line(text: str, sender: str) -> str:
    clean_text = text.strip()
    clean_sender = sender.strip()
    if clean_sender and clean_sender.lower() != "remote":
        return f"Shoutout from {clean_sender}! <short pause> {clean_text}"
    return clean_text


def build_director_prompt(text: str, sender: str, voice_style: str) -> str:
    key = normalize_voice_style(voice_style)
    if key == "off":
        key = DEFAULT_VOICE_STYLE
    persona = DJ_VOICE_STYLES[key]["persona"]
    clean_text = text.strip()
    clean_sender = sender.strip()
    sender_line = f"Sender: {clean_sender}\n" if clean_sender and clean_sender.lower() != "remote" else ""
    return (
        "You are a car-radio DJ voice director. Turn this listener shoutout into a brief, faithful "
        "on-air announcement.\n"
        f"Persona: {persona}\n"
        f"{sender_line}"
        f"Message: {clean_text}\n\n"
        "Rules: Keep the message faithful (do not invent contradicting facts). Adapt tone, mood, "
        "and pace to match the message. You may add a tiny natural DJ lead-in and at most one "
        "English inline reaction tag (<short pause>, <laugh>, <sigh>, <gasp>) if fitting. "
        "Never include stage directions in the spoken text.\n"
        'Return strict JSON: {"style": "<3-6 concise words for vocal tone, mood, and pace>", '
        '"text": "<brief 1-2 sentence verbatim spoken announcement only>"}'
    )


async def direct_dj_shoutout(
    http: httpx.AsyncClient,
    api_key: str,
    *,
    text: str,
    sender: str,
    voice_style: str,
    director_model: str | None = None,
) -> tuple[str, str]:
    """Use Gemini Flash-Lite to separate verbatim spoken text from speechMetadata.style."""
    key = normalize_voice_style(voice_style)
    if key == "off":
        key = DEFAULT_VOICE_STYLE
    default_style = DJ_VOICE_STYLES[key]["default_style"]
    fallback_text = fallback_spoken_line(text, sender)
    model = (director_model or DEFAULT_DIRECTOR_MODEL).strip() or DEFAULT_DIRECTOR_MODEL
    url = f"{API_BASE}/models/{model}:generateContent"
    payload = {
        "contents": [{"parts": [{"text": build_director_prompt(text, sender, key)}]}],
        "generationConfig": {
            "temperature": 0.65,
            "maxOutputTokens": 180,
            "responseMimeType": "application/json",
            "thinkingConfig": {"thinkingLevel": "minimal"},
        },
    }
    try:
        resp = await http.post(url, headers={"x-goog-api-key": api_key}, json=payload, timeout=8.0)
        if resp.status_code != 200:
            logger.debug("DJ director HTTP %s on %s; using fallback", resp.status_code, model)
            return default_style, fallback_text
        parts = (((resp.json().get("candidates") or [{}])[0].get("content") or {}).get("parts")) or []
        raw = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict)).strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.S).strip()
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return default_style, fallback_text
        style_dir = str(parsed.get("style") or "").strip()[:80] or default_style
        spoken_text = str(parsed.get("text") or "").strip()[:320] or fallback_text
        return style_dir, spoken_text
    except Exception as exc:
        logger.debug("DJ director error on %s (%s): %s; using fallback", model, type(exc).__name__, exc)
        return default_style, fallback_text


def build_tts_payload(model: str, voice_name: str, spoken_text: str, style_dir: str) -> dict[str, Any]:
    """Build model-appropriate Gemini TTS payload (structured speechMetadata on 3.8, plain prompt on earlier models)."""
    if "3.8" not in (model or ""):
        clean_text = re.sub(r"\s{2,}", " ", _INLINE_TAG_RE.sub(" ", spoken_text)).strip()
        return {
            "contents": [{"parts": [{"text": f"Say in a {style_dir} tone: {clean_text}"}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {"voiceName": voice_name},
                    }
                },
            },
        }
    return {
        "contents": [
            {
                "parts": [
                    {
                        "text": spoken_text,
                        "speechMetadata": {"style": style_dir},
                    }
                ]
            }
        ],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "voiceConfig": {"voice": voice_name},
            },
        },
    }


def _pcm_to_stereo(pcm: bytes) -> np.ndarray:
    aligned = len(pcm) - (len(pcm) % BYTES_PER_FRAME)
    return np.frombuffer(pcm, dtype="<i2", count=aligned // 2).reshape(-1, CHANNELS)


def trim_and_normalize_pcm(pcm: bytes) -> bytes:
    """Trim leading/trailing silence and peak-normalize 48 kHz stereo s16le voice PCM."""
    stereo = _pcm_to_stereo(pcm) if len(pcm) >= BYTES_PER_FRAME else None
    if stereo is None or stereo.shape[0] == 0:
        return b""
    amp = np.abs(stereo.astype(np.int32)).max(axis=1)
    active = np.flatnonzero(amp > SILENCE_THRESHOLD)
    if active.size == 0:
        return b""
    start_f = max(0, int(active[0]) - SILENCE_PAD_FRAMES)
    end_f = min(stereo.shape[0], int(active[-1]) + 1 + SILENCE_PAD_FRAMES, start_f + MAX_CLIP_BYTES // BYTES_PER_FRAME)
    trimmed, peak = stereo[start_f:end_f], int(amp.max())
    if peak <= 0:
        return trimmed.astype("<i2", copy=False).tobytes()
    gain = min(4.0, max(0.25, (0.96 * 32767.0) / float(peak)))
    return np.clip(trimmed.astype(np.float64) * gain, -32768.0, 32767.0).astype("<i2").tobytes()


async def decode_to_belt_pcm(raw: bytes, mime_type: str) -> bytes:
    """Convert raw Gemini TTS audio (L16 PCM or WAV) into 48 kHz stereo s16le PCM."""
    if not raw:
        return b""
    mime = (mime_type or "").lower()
    args = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    if mime.startswith(("audio/l16", "audio/pcm")):
        m = _RATE_RE.search(mime)
        rate = m.group(1) if m else "24000"
        args += ["-f", "s16le", "-ar", rate, "-ac", "1"]
    args += ["-i", "pipe:0", "-af", VOICE_FFMPEG_FILTER, "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "pipe:1"]

    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate(raw)
    if proc.returncode != 0 or not out:
        logger.warning("DJ TTS ffmpeg decode failed (rc=%s, mime=%s)", proc.returncode, mime_type)
        return b""
    return trim_and_normalize_pcm(out)


def _extract_inline_audio(data: dict[str, Any]) -> tuple[bytes, str] | None:
    parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts")) or []
    for p in parts:
        if not isinstance(p, dict):
            continue
        inl = p.get("inlineData") or p.get("inline_data")
        if isinstance(inl, dict) and inl.get("data"):
            mime = str(inl.get("mimeType") or inl.get("mime_type") or "audio/L16;rate=24000")
            return base64.b64decode(inl["data"]), mime
    return None


async def synthesize_dj_shoutout(
    http: httpx.AsyncClient | None,
    cfg: Settings,
    *,
    text: str,
    sender: str = "Remote",
    voice_style: str = DEFAULT_VOICE_STYLE,
) -> tuple[bytes | None, str]:
    """Generate a DJ shoutout voiceover clip via Gemini TTS; returns (48kHz stereo s16le PCM or None, reason)."""
    key = normalize_voice_style(voice_style)
    if key == "off":
        return None, "off"
    if http is None:
        return None, "unavailable"
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        logger.debug("Skipping DJ TTS: GEMINI_API_KEY not configured")
        return None, "no_api_key"

    style = DJ_VOICE_STYLES[key]
    primary = (cfg.gemini_tts_model or DEFAULT_TTS_MODEL).strip()
    models = [primary] + [m for m in FALLBACK_TTS_MODELS if m != primary]

    style_dir, spoken_text = await direct_dj_shoutout(
        http,
        api_key,
        text=text,
        sender=sender,
        voice_style=key,
        director_model=os.environ.get("GEMINI_MODEL") or DEFAULT_DIRECTOR_MODEL,
    )
    headers = {"x-goog-api-key": api_key}
    saw_rate_limit = False
    saw_timeout = False

    for model in models:
        url = f"{API_BASE}/models/{model}:generateContent"
        payload = build_tts_payload(model, style["voice"], spoken_text, style_dir)
        try:
            resp = await http.post(url, headers=headers, json=payload, timeout=10.0)
        except (TimeoutError, httpx.TimeoutException) as exc:
            saw_timeout = True
            logger.warning("DJ TTS timeout on %s (%s): %s", model, type(exc).__name__, exc)
            continue
        except Exception as exc:
            logger.warning("DJ TTS error on %s (%s): %s", model, type(exc).__name__, exc)
            continue
        if resp.status_code != 200:
            if resp.status_code == 429:
                saw_rate_limit = True
            logger.warning("DJ TTS failed on %s: HTTP %s %s", model, resp.status_code, (resp.text or "")[:160])
            continue
        try:
            data = resp.json()
        except Exception as exc:
            logger.warning("DJ TTS invalid JSON on %s (%s): %s", model, type(exc).__name__, exc)
            continue
        extracted = _extract_inline_audio(data)
        if not extracted:
            fr = ((data.get("candidates") or [{}])[0]).get("finishReason")
            logger.warning("DJ TTS response from %s contained no inline audio (finish=%s)", model, fr)
            continue
        raw_audio, mime_type = extracted
        pcm = await decode_to_belt_pcm(raw_audio, mime_type)
        if pcm:
            logger.info(
                "DJ shoutout synthesized: style=%s voice=%s model=%s tone=%r dur=%.2fs",
                key,
                style["voice"],
                model,
                style_dir,
                len(pcm) / (SAMPLE_RATE * BYTES_PER_FRAME),
            )
            return pcm, ""
    if saw_rate_limit:
        return None, "rate_limited"
    if saw_timeout:
        return None, "timeout"
    return None, "unavailable"


class VoiceoverMixer:
    """Real-time stereo PCM ducker/mixer that layers queued DJ voice clips over music."""

    def __init__(self) -> None:
        self._queue: deque[np.ndarray] = deque()
        self._clip: np.ndarray | None = None
        self._pos: int = 0
        self._gain: float = 1.0
        self._state: str = "idle"  # idle | ducking | speaking | holding | recovering
        self._hold_left: int = 0

    def enqueue(self, pcm: bytes) -> None:
        if len(pcm) < BYTES_PER_FRAME:
            return
        clip = _pcm_to_stereo(pcm).copy()
        if clip.shape[0] == 0:
            return
        self._queue.append(clip)
        if self._state in ("idle", "recovering"):
            self._state = "ducking"

    def clear(self) -> None:
        self._queue.clear()
        self._clip = None
        self._pos = 0
        self._hold_left = 0
        if self._gain < 0.999:
            self._state = "recovering"
        else:
            self._gain = 1.0
            self._state = "idle"

    def mix(self, pcm: bytes) -> bytes:
        if (self._state == "idle" and not self._queue and self._gain >= 0.999) or len(pcm) < BYTES_PER_FRAME:
            return pcm
        out = _pcm_to_stereo(pcm).copy()
        n_frames = out.shape[0]
        if n_frames == 0:
            return pcm
        step_down = (1.0 - DUCK_GAIN) / float(FADE_DOWN_FRAMES)
        step_up = (1.0 - DUCK_GAIN) / float(FADE_UP_FRAMES)
        state, gain, clip, pos, hold_left, idx = self._state, self._gain, self._clip, self._pos, self._hold_left, 0

        def apply_ramp(take: int, step: float, target: float, down: bool) -> float:
            ramp = np.arange(1, take + 1, dtype=np.float64) * step
            gains = np.maximum(target, gain - ramp) if down else np.minimum(target, gain + ramp)
            out[idx : idx + take] = (out[idx : idx + take].astype(np.float64) * gains[:, None]).astype("<i2")
            return float(gains[-1])

        while idx < n_frames:
            rem = n_frames - idx
            if state == "idle":
                if not self._queue:
                    break
                state = "ducking"
            elif state == "ducking":
                take = min(rem, max(1, math.ceil((gain - DUCK_GAIN) / step_down)))
                gain = apply_ramp(take, step_down, DUCK_GAIN, down=True)
                idx += take
                if gain <= DUCK_GAIN + 1e-12:
                    gain = DUCK_GAIN
                    if self._queue:
                        clip, pos, state = self._queue.popleft(), 0, "speaking"
                    else:
                        hold_left, state = HOLD_TAIL_FRAMES, "holding"
            elif state == "speaking":
                if clip is not None and pos < clip.shape[0]:
                    take = min(rem, clip.shape[0] - pos)
                    mixed = (
                        out[idx : idx + take].astype(np.float64) * DUCK_GAIN
                        + clip[pos : pos + take].astype(np.float64) * VOICE_GAIN
                    )
                    out[idx : idx + take] = np.clip(mixed, -32768.0, 32767.0).astype("<i2")
                    pos, idx = pos + take, idx + take
                if clip is None or pos >= clip.shape[0]:
                    clip, pos, state = None, 0, "holding"
                    hold_left = INTER_CLIP_GAP_FRAMES if self._queue else HOLD_TAIL_FRAMES
            elif state == "holding":
                if hold_left > 0:
                    take = min(rem, hold_left)
                    out[idx : idx + take] = (out[idx : idx + take].astype(np.float64) * DUCK_GAIN).astype("<i2")
                    hold_left, idx = hold_left - take, idx + take
                if hold_left <= 0:
                    if self._queue:
                        clip, pos, state = self._queue.popleft(), 0, "speaking"
                    else:
                        state = "recovering"
            elif state == "recovering":
                if gain >= 1.0 - 1e-12:
                    gain, state = 1.0, "idle"
                    break
                take = min(rem, max(1, math.ceil((1.0 - gain) / step_up)))
                gain = apply_ramp(take, step_up, 1.0, down=False)
                idx += take
                if gain >= 1.0 - 1e-12:
                    gain, state = 1.0, "idle"

        self._state, self._gain, self._clip, self._pos, self._hold_left = state, gain, clip, pos, hold_left
        return out.tobytes()

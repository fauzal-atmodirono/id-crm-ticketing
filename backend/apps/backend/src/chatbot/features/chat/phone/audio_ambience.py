"""Pure-Python big-room ambience and headset-warmth DSP for outbound voice audio.

Provides a stateful ``RoomAmbienceProcessor`` for streaming 16-bit PCM chunks
(e.g. 20 ms 8 kHz telephony frames) as well as ``process_wav_with_ambience`` for
one-shot 16-bit WAV synthesis output (e.g. 24 kHz Gemini TTS).
"""

from __future__ import annotations

import array
import io
import math
import sys
import wave

_PCM16_WIDTH = 2
_PCM16_MIN = -32768
_PCM16_MAX = 32767
_MONO_CHANNELS = 1
_STEREO_CHANNELS = 2
_MIN_LPF_SAMPLE_RATE = 8000

_HEADSET_HPF_HZ = 130.0
_HEADSET_LPF1_HZ = 6500.0
_HEADSET_LPF2_HZ = 6000.0
_ER_LPF_HZ = 3200.0
_TAIL_LPF_HZ = 2600.0

_COMB_DAMP = 0.58
_ALLPASS_FEEDBACK = 0.48
_MAX_TAIL_DECAY = 0.88

# Seven mutually spaced early-reflection taps (delay_ms, normalized_gain).
_ER_TAPS: tuple[tuple[float, float], ...] = (
    (11.3, 0.23),
    (17.9, 0.20),
    (26.1, 0.17),
    (35.7, 0.14),
    (47.3, 0.11),
    (59.9, 0.09),
    (73.5, 0.06),
)

# Six damped comb delays (ms) and three series all-pass diffuser delays (ms).
_COMB_DELAYS_MS: tuple[float, ...] = (31.7, 37.3, 43.1, 49.9, 55.7, 61.7)
_ALLPASS_DELAYS_MS: tuple[float, ...] = (5.3, 8.9, 13.1)


def _ms_to_samples(delay_ms: float, sample_rate: int) -> int:
    return max(1, round(delay_ms * sample_rate / 1000.0))


def _clamp_pcm16(value: float) -> int:
    rounded = round(value)
    if rounded < _PCM16_MIN:
        return _PCM16_MIN
    if rounded > _PCM16_MAX:
        return _PCM16_MAX
    return rounded


class _OnePoleHP:
    """First-order high-pass filter with unity gain at Nyquist."""

    def __init__(self, cutoff_hz: float, sample_rate: int) -> None:
        clamped_hz = min(cutoff_hz, sample_rate * 0.45)
        self._pole = math.exp(-2.0 * math.pi * clamped_hz / sample_rate)
        self._gain = 0.5 * (1.0 + self._pole)
        self._prev_x = 0.0
        self._prev_y = 0.0

    def process(self, sample: float) -> float:
        y = self._pole * self._prev_y + self._gain * (sample - self._prev_x)
        self._prev_x = sample
        self._prev_y = y
        return y

    def reset(self) -> None:
        self._prev_x = 0.0
        self._prev_y = 0.0


class _OnePoleLP:
    """First-order exponential low-pass filter."""

    def __init__(self, cutoff_hz: float, sample_rate: int) -> None:
        clamped_hz = min(cutoff_hz, sample_rate * 0.45)
        self._alpha = 1.0 - math.exp(-2.0 * math.pi * clamped_hz / sample_rate)
        self._state = 0.0

    def process(self, sample: float) -> float:
        self._state += self._alpha * (sample - self._state)
        return self._state

    def reset(self) -> None:
        self._state = 0.0


class _DampedComb:
    """Feedback comb filter with one-pole low-pass damping in the feedback loop."""

    def __init__(self, delay_samples: int, feedback: float, damp: float = _COMB_DAMP) -> None:
        self._size = max(1, delay_samples)
        self._feedback = feedback
        self._damp = damp
        self._damp_inv = 1.0 - damp
        self._buf: list[float] = [0.0] * self._size
        self._idx = 0
        self._filter_store = 0.0

    def process(self, sample: float) -> float:
        output = self._buf[self._idx]
        self._filter_store = output * self._damp_inv + self._filter_store * self._damp
        self._buf[self._idx] = sample + self._filter_store * self._feedback
        self._idx = (self._idx + 1) % self._size
        return output

    def reset(self) -> None:
        self._buf = [0.0] * self._size
        self._idx = 0
        self._filter_store = 0.0


class _AllPass:
    """Schroeder all-pass diffuser with unity magnitude response across frequency."""

    def __init__(self, delay_samples: int, feedback: float = _ALLPASS_FEEDBACK) -> None:
        self._size = max(1, delay_samples)
        self._feedback = feedback
        self._buf: list[float] = [0.0] * self._size
        self._idx = 0

    def process(self, sample: float) -> float:
        delayed = self._buf[self._idx]
        internal = sample + delayed * self._feedback
        self._buf[self._idx] = internal
        self._idx = (self._idx + 1) % self._size
        return delayed - internal * self._feedback

    def reset(self) -> None:
        self._buf = [0.0] * self._size
        self._idx = 0


class RoomAmbienceProcessor:
    """Stateful big-room ambience and headset-warmth processor for PCM16 audio."""

    def __init__(
        self,
        sample_rate: int,
        *,
        er_level: float = 0.40,
        tail_level: float = 0.32,
        tail_decay: float = 0.75,
        headset_warmth: bool = True,
    ) -> None:
        if sample_rate <= 0:
            raise ValueError(f"sample_rate must be positive, got {sample_rate}")

        self._sample_rate = sample_rate
        self._er_level = max(0.0, float(er_level))
        self._tail_level = max(0.0, float(tail_level))
        self._tail_decay = min(_MAX_TAIL_DECAY, max(0.0, float(tail_decay)))
        self._headset_warmth = headset_warmth

        # Headset mic warmth: 130 Hz HPF + cascaded 6.5/6.0 kHz LPF (>8 kHz only).
        self._warmth_hpf = _OnePoleHP(_HEADSET_HPF_HZ, sample_rate)
        self._use_warmth_lpf = sample_rate > _MIN_LPF_SAMPLE_RATE
        self._warmth_lpf1 = _OnePoleLP(_HEADSET_LPF1_HZ, sample_rate)
        self._warmth_lpf2 = _OnePoleLP(_HEADSET_LPF2_HZ, sample_rate)

        # Early reflections delay line and 3.2 kHz LPF.
        self._er_taps: list[tuple[int, float]] = [
            (_ms_to_samples(delay_ms, sample_rate), gain)
            for delay_ms, gain in _ER_TAPS
        ]
        max_er_delay = max(delay for delay, _ in self._er_taps)
        self._er_buf_size = max_er_delay + 1
        self._er_buf: list[float] = [0.0] * self._er_buf_size
        self._er_idx = 0
        self._er_lpf = _OnePoleLP(_ER_LPF_HZ, sample_rate)

        # Late reverb tail: 6 parallel damped combs -> 3 series all-pass -> 2.6 kHz LPF.
        self._combs: list[_DampedComb] = [
            _DampedComb(_ms_to_samples(delay_ms, sample_rate), self._tail_decay, _COMB_DAMP)
            for delay_ms in _COMB_DELAYS_MS
        ]
        self._comb_scale = 1.0 / len(self._combs)
        self._allpasses: list[_AllPass] = [
            _AllPass(_ms_to_samples(delay_ms, sample_rate), _ALLPASS_FEEDBACK)
            for delay_ms in _ALLPASS_DELAYS_MS
        ]
        self._tail_lpf = _OnePoleLP(_TAIL_LPF_HZ, sample_rate)

    def reset(self) -> None:
        """Zero all internal filter states and delay buffers."""
        self._warmth_hpf.reset()
        self._warmth_lpf1.reset()
        self._warmth_lpf2.reset()

        self._er_buf = [0.0] * self._er_buf_size
        self._er_idx = 0
        self._er_lpf.reset()

        for comb in self._combs:
            comb.reset()
        for allpass in self._allpasses:
            allpass.reset()
        self._tail_lpf.reset()

    def process_pcm16(self, pcm: bytes) -> bytes:
        """Process little-endian mono PCM16 bytes and return processed PCM16 bytes."""
        usable_len = len(pcm) - (len(pcm) % _PCM16_WIDTH)
        if usable_len == 0:
            return b""

        samples = array.array("h")
        samples.frombytes(pcm[:usable_len])
        if sys.byteorder != "little":
            samples.byteswap()

        er_buf = self._er_buf
        er_size = self._er_buf_size
        er_idx = self._er_idx
        er_taps = self._er_taps
        er_level = self._er_level
        tail_level = self._tail_level
        comb_scale = self._comb_scale
        use_warmth = self._headset_warmth
        use_warmth_lpf = self._use_warmth_lpf

        for i, raw in enumerate(samples):
            x = float(raw)
            if use_warmth:
                x = self._warmth_hpf.process(x)
                if use_warmth_lpf:
                    x = self._warmth_lpf2.process(self._warmth_lpf1.process(x))

            # Write dry sample to ER delay ring and accumulate taps.
            er_buf[er_idx] = x
            er_sum = 0.0
            for delay, gain in er_taps:
                er_sum += gain * er_buf[(er_idx - delay) % er_size]
            er_idx = (er_idx + 1) % er_size
            er_out = self._er_lpf.process(er_sum)

            # Parallel damped combs -> series all-pass diffusion -> tail LPF.
            comb_sum = 0.0
            for comb in self._combs:
                comb_sum += comb.process(x)
            diffused = comb_sum * comb_scale
            for allpass in self._allpasses:
                diffused = allpass.process(diffused)
            tail_out = self._tail_lpf.process(diffused)

            mixed = x + er_level * er_out + tail_level * tail_out
            samples[i] = _clamp_pcm16(mixed)

        self._er_idx = er_idx

        if sys.byteorder != "little":
            samples.byteswap()
        return samples.tobytes()


def _downmix_stereo_pcm16(pcm: bytes) -> bytes:
    usable_len = len(pcm) - (len(pcm) % (_PCM16_WIDTH * _STEREO_CHANNELS))
    if usable_len == 0:
        return b""
    samples = array.array("h")
    samples.frombytes(pcm[:usable_len])
    if sys.byteorder != "little":
        samples.byteswap()
    mono = array.array("h", ((samples[i] + samples[i + 1]) // 2 for i in range(0, len(samples), 2)))
    if sys.byteorder != "little":
        mono.byteswap()
    return mono.tobytes()


def process_wav_with_ambience(
    wav_bytes: bytes,
    *,
    er_level: float = 0.40,
    tail_level: float = 0.32,
    tail_decay: float = 0.75,
    headset_warmth: bool = True,
    tail_seconds: float = 0.7,
) -> bytes:
    """Apply big-room ambience and optional headset warmth to a 16-bit PCM WAV."""
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as w:
            width = w.getsampwidth()
            channels = w.getnchannels()
            sample_rate = w.getframerate()
            frames = w.readframes(w.getnframes())
    except (wave.Error, EOFError) as exc:
        raise ValueError(f"not a valid WAV file: {exc}") from exc

    if width != _PCM16_WIDTH:
        raise ValueError(f"expected 16-bit PCM WAV, got {width * 8}-bit")
    if channels == _STEREO_CHANNELS:
        frames = _downmix_stereo_pcm16(frames)
    elif channels != _MONO_CHANNELS:
        raise ValueError(f"unsupported channel count: {channels}")

    tail_frames = round(sample_rate * max(0.0, tail_seconds))
    padded_pcm = frames + (b"\x00\x00" * tail_frames)

    processor = RoomAmbienceProcessor(
        sample_rate,
        er_level=er_level,
        tail_level=tail_level,
        tail_decay=tail_decay,
        headset_warmth=headset_warmth,
    )
    processed_pcm = processor.process_pcm16(padded_pcm)

    out_buf = io.BytesIO()
    with wave.open(out_buf, "wb") as w:
        w.setnchannels(_MONO_CHANNELS)
        w.setsampwidth(_PCM16_WIDTH)
        w.setframerate(sample_rate)
        w.writeframes(processed_pcm)
    return out_buf.getvalue()

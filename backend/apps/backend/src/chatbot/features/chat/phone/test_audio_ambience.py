"""Unit tests for pure-Python big-room ambience and headset-warmth DSP."""

from __future__ import annotations

import array
import io
import math
import wave

import pytest

from chatbot.features.chat.phone.audio_ambience import (
    RoomAmbienceProcessor,
    process_wav_with_ambience,
)


def _pcm16_from_samples(samples: list[int]) -> bytes:
    arr = array.array("h", samples)
    return arr.tobytes()


def _samples_from_pcm16(pcm: bytes) -> list[int]:
    arr = array.array("h")
    arr.frombytes(pcm)
    return list(arr)


def test_empty_and_odd_length_pcm_handled_safely() -> None:
    proc = RoomAmbienceProcessor(8000)
    assert proc.process_pcm16(b"") == b""
    assert proc.process_pcm16(b"\x01") == b""

    out = proc.process_pcm16(b"\x10\x20\xff")
    assert len(out) == 2


def test_full_scale_pcm_does_not_clip_or_overflow() -> None:
    proc = RoomAmbienceProcessor(24000, er_level=0.9, tail_level=0.9, tail_decay=1.5)
    alternating = [32767 if i % 2 == 0 else -32768 for i in range(1000)]
    pcm = _pcm16_from_samples(alternating)

    out = proc.process_pcm16(pcm)
    assert len(out) == len(pcm)

    out_samples = _samples_from_pcm16(out)
    assert len(out_samples) == 1000
    assert all(-32768 <= s <= 32767 for s in out_samples)

    # Sustained full-scale positive DC should also remain clamped cleanly.
    proc.reset()
    dc = _pcm16_from_samples([32767] * 1000)
    dc_out = proc.process_pcm16(dc)
    assert len(dc_out) == len(dc)
    assert all(-32768 <= s <= 32767 for s in _samples_from_pcm16(dc_out))


def test_reverb_adds_non_zero_tail_after_impulse() -> None:
    proc = RoomAmbienceProcessor(24000, headset_warmth=False)
    # Impulse followed by 0.5 s of silence (12000 samples).
    samples = [20000] + [0] * 12000
    out = _samples_from_pcm16(proc.process_pcm16(_pcm16_from_samples(samples)))

    # Early reflections start around 11.3 ms (~271 samples); tail continues well past 100 ms.
    early_slice = out[200:2400]
    late_slice = out[2400:12000]
    assert any(s != 0 for s in early_slice)
    assert any(s != 0 for s in late_slice)

    # Energy in later part of the tail should decay compared to earlier part.
    early_energy = sum(s * s for s in out[1000:4000])
    late_energy = sum(s * s for s in out[8000:11000])
    assert late_energy < early_energy

    # reset() must clear all filter and delay buffers.
    proc.reset()
    silence_after_reset = _samples_from_pcm16(
        proc.process_pcm16(_pcm16_from_samples([0] * 2400))
    )
    assert all(s == 0 for s in silence_after_reset)


def test_streaming_chunk_continuity() -> None:
    sample_rate = 8000
    samples = [
        int(12000 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate))
        for i in range(1600)
    ]
    pcm = _pcm16_from_samples(samples)

    one_shot = RoomAmbienceProcessor(sample_rate).process_pcm16(pcm)

    streamed_proc = RoomAmbienceProcessor(sample_rate)
    chunk_bytes = 160 * 2
    chunks = [
        streamed_proc.process_pcm16(pcm[offset : offset + chunk_bytes])
        for offset in range(0, len(pcm), chunk_bytes)
    ]
    assert b"".join(chunks) == one_shot


def test_process_wav_with_ambience_returns_valid_wav_with_tail() -> None:
    sample_rate = 24000
    duration_samples = 2400  # 0.1 s
    tail_seconds = 0.7
    tone = [
        int(8000 * math.sin(2.0 * math.pi * 300.0 * i / sample_rate))
        for i in range(duration_samples)
    ]

    in_buf = io.BytesIO()
    with wave.open(in_buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(_pcm16_from_samples(tone))

    out_wav = process_wav_with_ambience(
        in_buf.getvalue(),
        tail_seconds=tail_seconds,
    )
    assert out_wav[:4] == b"RIFF"

    with wave.open(io.BytesIO(out_wav), "rb") as w:
        assert w.getnchannels() == 1
        assert w.getsampwidth() == 2
        assert w.getframerate() == sample_rate
        expected_frames = duration_samples + round(sample_rate * tail_seconds)
        assert w.getnframes() == expected_frames
        out_frames = w.readframes(w.getnframes())

    # Tail region should have non-zero reverb decay.
    tail_samples = _samples_from_pcm16(out_frames[duration_samples * 2 :])
    assert any(s != 0 for s in tail_samples)


def test_8khz_telephony_skips_lpf_and_validates_sample_rate() -> None:
    proc_8k = RoomAmbienceProcessor(8000, headset_warmth=True)
    pcm = _pcm16_from_samples([5000 if i % 2 == 0 else -5000 for i in range(160)])
    out_8k = proc_8k.process_pcm16(pcm)
    assert len(out_8k) == len(pcm)

    with pytest.raises(ValueError, match="sample_rate"):
        RoomAmbienceProcessor(0)


def test_process_wav_rejects_invalid_or_non_16bit_wav() -> None:
    with pytest.raises(ValueError):
        process_wav_with_ambience(b"not a wav")

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(1)
        w.setframerate(8000)
        w.writeframes(b"\x80" * 100)
    with pytest.raises(ValueError, match="16-bit"):
        process_wav_with_ambience(buf.getvalue())

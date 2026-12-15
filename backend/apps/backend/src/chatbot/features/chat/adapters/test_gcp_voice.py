from __future__ import annotations

import array
import io
import math
import wave
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi import UploadFile
from google.cloud import texttospeech

from chatbot.features.chat.adapters.gcp_voice import GeminiTextToSpeechAdapter
from chatbot.features.chat.adapters.mock import (
    InMemoryChatAdapter,
    InMemoryKnowledgeAdapter,
    InMemoryTicketingAdapter,
    MockVoiceAdapter,
)
from chatbot.features.chat.models import TurnResult
from chatbot.features.chat.ports import TextToSpeechPort
from chatbot.features.chat.router import ChatRouter
from chatbot.features.chat.schemas import TtsRequest
from chatbot.features.chat.service import OrchestratorService
from chatbot.features.chat.voice_locale import resolve_voice_locale
from chatbot.platform.config import Settings


def _make_sine_wav(sample_rate: int = 24000, duration_s: float = 0.2) -> bytes:
    """Create a valid 16-bit mono PCM WAV with a 440 Hz tone."""
    num_samples = round(sample_rate * duration_s)
    samples = array.array(
        "h",
        (int(12000 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate)) for i in range(num_samples)),
    )
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(samples.tobytes())
    return buf.getvalue()


@pytest.mark.asyncio
async def test_synthesize_default_off_uses_mp3_and_no_prompt() -> None:
    """Default settings (locale off, ambience off) keep MP3 and omit prompt."""
    settings = Settings(_env_file=None)
    fake_mp3 = b"ID3\x04\x00\x00\x00\x00\x00\x00fake-mp3-bytes"

    mock_client = MagicMock()
    mock_client.synthesize_speech.return_value = MagicMock(audio_content=fake_mp3)

    with patch(
        "chatbot.features.chat.adapters.gcp_voice.texttospeech.TextToSpeechClient",
        return_value=mock_client,
    ):
        adapter = GeminiTextToSpeechAdapter(settings)
        result = await adapter.synthesize("Hello there", language_code="en-US")

    assert result == fake_mp3
    mock_client.synthesize_speech.assert_called_once()
    call_kwargs = mock_client.synthesize_speech.call_args.kwargs
    synth_input: texttospeech.SynthesisInput = call_kwargs["input"]
    audio_config: texttospeech.AudioConfig = call_kwargs["audio_config"]

    assert synth_input.text == "Hello there"
    assert synth_input.prompt == ""
    assert audio_config.audio_encoding == texttospeech.AudioEncoding.MP3


@pytest.mark.asyncio
async def test_synthesize_with_locale_and_ambience_sends_prompt_and_returns_wav() -> None:
    """With locale + ambience enabled, sends style prompt, requests 24kHz LINEAR16, returns WAV."""
    settings = Settings(
        _env_file=None,
        voice_locale_profile="my_friendly",
        voice_ambience_enabled=True,
        voice_ambience_er_level=0.40,
        voice_ambience_tail_level=0.32,
        voice_ambience_tail_decay=0.75,
        voice_ambience_headset_warmth=True,
    )
    dry_wav = _make_sine_wav(sample_rate=24000, duration_s=0.1)
    expected_locale = resolve_voice_locale("my_friendly")
    assert expected_locale is not None

    mock_client = MagicMock()
    mock_client.synthesize_speech.return_value = MagicMock(audio_content=dry_wav)

    with patch(
        "chatbot.features.chat.adapters.gcp_voice.texttospeech.TextToSpeechClient",
        return_value=mock_client,
    ):
        adapter = GeminiTextToSpeechAdapter(settings)
        result = await adapter.synthesize("Selamat pagi Encik", language_code="ms-MY")

    mock_client.synthesize_speech.assert_called_once()
    call_kwargs = mock_client.synthesize_speech.call_args.kwargs
    synth_input: texttospeech.SynthesisInput = call_kwargs["input"]
    audio_config: texttospeech.AudioConfig = call_kwargs["audio_config"]

    assert synth_input.text == "Selamat pagi Encik"
    assert synth_input.prompt == expected_locale.tts_style_prompt
    assert audio_config.audio_encoding == texttospeech.AudioEncoding.LINEAR16
    assert audio_config.sample_rate_hertz == 24000

    assert result[:4] == b"RIFF"
    assert result != dry_wav
    with wave.open(io.BytesIO(result), "rb") as w:
        assert w.getframerate() == 24000
        assert w.getnchannels() == 1
        assert w.getsampwidth() == 2
        # 0.1s dry + 0.7s reverb tail = 0.8s at 24 kHz = 19200 frames
        assert w.getnframes() == round(24000 * 0.8)


@pytest.mark.asyncio
async def test_synthesize_mulaw8k_forwards_prompt_and_applies_ambience() -> None:
    """synthesize_mulaw8k forwards style prompt and applies 0.4s ambience tail when enabled."""
    settings = Settings(
        _env_file=None,
        voice_locale_profile="my_friendly",
        voice_ambience_enabled=True,
    )
    dry_wav_8k = _make_sine_wav(sample_rate=8000, duration_s=0.1)
    expected_locale = resolve_voice_locale("my_friendly")
    assert expected_locale is not None

    mock_client = MagicMock()
    mock_client.synthesize_speech.return_value = MagicMock(audio_content=dry_wav_8k)

    with patch(
        "chatbot.features.chat.adapters.gcp_voice.texttospeech.TextToSpeechClient",
        return_value=mock_client,
    ):
        adapter = GeminiTextToSpeechAdapter(settings)
        mulaw_out = await adapter.synthesize_mulaw8k("Panggilan ini dirakam.", language_code="ms-MY")

    mock_client.synthesize_speech.assert_called_once()
    call_kwargs = mock_client.synthesize_speech.call_args.kwargs
    synth_input: texttospeech.SynthesisInput = call_kwargs["input"]
    audio_config: texttospeech.AudioConfig = call_kwargs["audio_config"]

    assert synth_input.text == "Panggilan ini dirakam."
    assert synth_input.prompt == expected_locale.tts_style_prompt
    assert audio_config.audio_encoding == texttospeech.AudioEncoding.LINEAR16
    assert audio_config.sample_rate_hertz == 8000

    # 0.1s dry (800 bytes) + 0.4s ambience tail (3200 bytes) = 4000 mu-law bytes at 8 kHz
    assert len(mulaw_out) == round(8000 * 0.5)


class _FixedBytesTts(TextToSpeechPort):
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    async def synthesize(self, text: str, language_code: str = "en-US") -> bytes:
        return self._payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("audio_payload", "expected_media_type"),
    [
        (b"RIFF\x24\x00\x00\x00WAVEfmt ", "audio/wav"),
        (b"ID3\x04\x00\x00\x00\x00\x00\x00mp3", "audio/mpeg"),
        (b"", "audio/mpeg"),
    ],
)
async def test_router_voice_endpoints_detect_wav_vs_mp3_media_type(
    audio_payload: bytes,
    expected_media_type: str,
) -> None:
    """voice_tts and voice_turn set media_type to audio/wav on RIFF header, else audio/mpeg."""
    orchestrator = MagicMock()
    orchestrator._settings = Settings(_env_file=None)
    orchestrator._tts_port = _FixedBytesTts(audio_payload)

    async def _fake_handle_voice_turn(**_: Any) -> tuple[bytes, TurnResult]:
        return audio_payload, TurnResult(reply="Hello")

    orchestrator.handle_voice_turn = _fake_handle_voice_turn
    chat_router = ChatRouter(orchestrator=orchestrator)

    tts_resp = await chat_router.voice_tts(TtsRequest(text="Hello", language="en-US"))
    assert tts_resp.media_type == expected_media_type
    assert tts_resp.body == audio_payload

    upload = UploadFile(filename="clip.ogg", file=io.BytesIO(b"fake-audio"))
    turn_resp = await chat_router.voice_turn(
        session_id="sess-media-type",
        audio=upload,
        persona_phone=None,
        x_api_key=None,
    )
    assert turn_resp.media_type == expected_media_type
    assert turn_resp.body == audio_payload


class _RaisingRunner:
    def run_async(self, **_: Any) -> AsyncIterator[Any]:
        raise RuntimeError("boom")


@pytest.mark.asyncio
async def test_voice_error_fallback_uses_locale_profile_when_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Service voice error fallback uses locale.voice_error_fallback when a profile is active."""
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    settings = Settings(
        _env_file=None,
        session_store="memory",
        voice_locale_profile="my_friendly",
    )
    svc = OrchestratorService(
        settings=settings,
        chat_port=InMemoryChatAdapter(),
        ticketing_port=InMemoryTicketingAdapter(),
        knowledge_port=InMemoryKnowledgeAdapter(),
        tts_port=MockVoiceAdapter(),
        runner_factory=lambda _agent: _RaisingRunner(),
    )

    async def _stub_transcribe(**_: Any) -> str:
        return "Saya mahu servis kereta."

    svc._transcribe_audio = _stub_transcribe  # type: ignore[method-assign,assignment]

    _, result = await svc.handle_voice_turn(
        session_id="locale-err-fallback",
        audio_bytes=b"fake wav",
        audio_mime_type="audio/wav",
    )
    assert result.reply == "Maaf, berlaku gangguan teknikal. Sila cuba sebentar lagi."


@pytest.mark.asyncio
async def test_voice_error_fallback_keeps_default_when_locale_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Service voice error fallback keeps existing Indonesian copy when locale profile is off."""
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    settings = Settings(_env_file=None, session_store="memory")
    svc = OrchestratorService(
        settings=settings,
        chat_port=InMemoryChatAdapter(),
        ticketing_port=InMemoryTicketingAdapter(),
        knowledge_port=InMemoryKnowledgeAdapter(),
        tts_port=MockVoiceAdapter(),
        runner_factory=lambda _agent: _RaisingRunner(),
    )

    async def _stub_transcribe(**_: Any) -> str:
        return "Halo"

    svc._transcribe_audio = _stub_transcribe  # type: ignore[method-assign,assignment]

    _, result = await svc.handle_voice_turn(
        session_id="default-err-fallback",
        audio_bytes=b"fake wav",
        audio_mime_type="audio/wav",
    )
    assert result.reply == "Maaf, terjadi kendala teknis. Mohon coba beberapa saat lagi."

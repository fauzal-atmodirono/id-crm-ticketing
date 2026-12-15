from __future__ import annotations

from typing import TYPE_CHECKING

import structlog
from google.cloud import texttospeech
from starlette.concurrency import run_in_threadpool

from chatbot.features.chat.phone.audio_ambience import process_wav_with_ambience
from chatbot.features.chat.ports import TextToSpeechPort
from chatbot.features.chat.voice_locale import resolve_voice_locale

if TYPE_CHECKING:
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

_AMBIENCE_TTS_SAMPLE_RATE = 24000
_MULAW_AMBIENCE_TAIL_SECONDS = 0.4


class GeminiTextToSpeechAdapter(TextToSpeechPort):
    """Text-to-Speech adapter using Gemini TTS via the Cloud Text-to-Speech API.

    Uses the new `model_name` field on VoiceSelectionParams (e.g. ``gemini-2.5-flash-tts``)
    introduced for Gemini-backed synthesis. ADC handles authentication.
    """

    def __init__(self, settings: Settings) -> None:
        self._client = texttospeech.TextToSpeechClient()
        self._model = settings.gemini_tts_model
        self._voice_name = settings.gemini_tts_voice
        locale = resolve_voice_locale(
            settings.voice_locale_profile,
            tts_style_override=settings.gemini_tts_style_prompt,
            phone_accent_override=settings.phone_accent_instruction,
        )
        self._style_prompt: str = locale.tts_style_prompt if locale is not None else ""
        self._ambience_enabled: bool = settings.voice_ambience_enabled
        self._ambience_er_level: float = settings.voice_ambience_er_level
        self._ambience_tail_level: float = settings.voice_ambience_tail_level
        self._ambience_tail_decay: float = settings.voice_ambience_tail_decay
        self._ambience_headset_warmth: bool = settings.voice_ambience_headset_warmth

    def _build_synthesis_input(self, text: str) -> texttospeech.SynthesisInput:
        if self._style_prompt:
            return texttospeech.SynthesisInput(text=text, prompt=self._style_prompt)
        return texttospeech.SynthesisInput(text=text)

    async def synthesize(self, text: str, language_code: str = "en-US") -> bytes:
        _log.info(
            "synthesizing_text_via_gemini_tts",
            text_preview=text[:100],
            lang=language_code,
            model=self._model,
            voice=self._voice_name,
        )

        synthesis_input = self._build_synthesis_input(text)
        voice = texttospeech.VoiceSelectionParams(
            language_code=language_code,
            name=self._voice_name,
            model_name=self._model,
        )
        if self._ambience_enabled:
            audio_config = texttospeech.AudioConfig(
                audio_encoding=texttospeech.AudioEncoding.LINEAR16,
                sample_rate_hertz=_AMBIENCE_TTS_SAMPLE_RATE,
            )
        else:
            audio_config = texttospeech.AudioConfig(
                audio_encoding=texttospeech.AudioEncoding.MP3,
            )

        try:
            response = await run_in_threadpool(
                self._client.synthesize_speech,
                input=synthesis_input,
                voice=voice,
                audio_config=audio_config,
            )
            audio_bytes: bytes = response.audio_content
            if self._ambience_enabled:
                audio_bytes = await run_in_threadpool(
                    process_wav_with_ambience,
                    audio_bytes,
                    er_level=self._ambience_er_level,
                    tail_level=self._ambience_tail_level,
                    tail_decay=self._ambience_tail_decay,
                    headset_warmth=self._ambience_headset_warmth,
                )
            _log.info("gemini_tts_synthesis_completed", size_bytes=len(audio_bytes))
            return audio_bytes
        except Exception as e:
            _log.error("gemini_tts_failed", error=str(e))
            raise

    async def synthesize_mulaw8k(self, text: str, language_code: str = "en-US") -> bytes:
        """Synthesise telephony audio: mu-law 8 kHz mono, as Twilio Media
        Streams plays it. Used once per process for the phone recording
        notice (phone_fast_start_enabled); asks for LINEAR16 (a WAV) and
        converts locally, so it does not depend on which encodings a given
        TTS model offers."""
        from chatbot.features.chat.phone.audio_codec import wav_to_mulaw8k  # noqa: PLC0415

        voice = texttospeech.VoiceSelectionParams(
            language_code=language_code, name=self._voice_name, model_name=self._model
        )
        audio_config = texttospeech.AudioConfig(
            audio_encoding=texttospeech.AudioEncoding.LINEAR16, sample_rate_hertz=8000
        )
        response = await run_in_threadpool(
            self._client.synthesize_speech,
            input=self._build_synthesis_input(text),
            voice=voice,
            audio_config=audio_config,
        )
        wav_bytes: bytes = response.audio_content
        if self._ambience_enabled:
            wav_bytes = await run_in_threadpool(
                process_wav_with_ambience,
                wav_bytes,
                er_level=self._ambience_er_level,
                tail_level=self._ambience_tail_level,
                tail_decay=self._ambience_tail_decay,
                headset_warmth=self._ambience_headset_warmth,
                tail_seconds=_MULAW_AMBIENCE_TAIL_SECONDS,
            )
        return wav_to_mulaw8k(wav_bytes)

from __future__ import annotations

import structlog.testing

from chatbot.features.chat.voice_locale import VoiceLocaleProfile, resolve_voice_locale
from chatbot.platform.config import Settings


def test_empty_profile_returns_none() -> None:
    assert resolve_voice_locale("") is None
    assert resolve_voice_locale("   ") is None


def test_unknown_profile_returns_none_without_raising() -> None:
    with structlog.testing.capture_logs() as cap_logs:
        result = resolve_voice_locale("nonexistent_locale_xyz")

    assert result is None
    assert any(
        entry.get("log_level") == "warning"
        and entry.get("event") == "unknown_voice_locale_profile"
        and entry.get("profile") == "nonexistent_locale_xyz"
        for entry in cap_logs
    )


def test_my_friendly_profile_contains_malaysian_guidance_and_bm_fallback() -> None:
    profile = resolve_voice_locale("my_friendly")

    assert isinstance(profile, VoiceLocaleProfile)
    assert "Malaysian" in profile.tts_style_prompt
    assert "Encik" in profile.phone_accent_instruction
    assert "Bahasa Melayu" in profile.phone_accent_instruction
    assert profile.voice_error_fallback == (
        "Maaf, berlaku gangguan teknikal. Sila cuba sebentar lagi."
    )

    # Case-insensitive and whitespace-tolerant lookup
    assert resolve_voice_locale("  MY_FRIENDLY ") == profile


def test_explicit_overrides_take_precedence() -> None:
    profile = resolve_voice_locale(
        "my_friendly",
        tts_style_override="Custom TTS style",
        phone_accent_override="Custom phone accent",
    )

    assert profile is not None
    assert profile.tts_style_prompt == "Custom TTS style"
    assert profile.phone_accent_instruction == "Custom phone accent"
    assert profile.voice_error_fallback == (
        "Maaf, berlaku gangguan teknikal. Sila cuba sebentar lagi."
    )

    # Partial override keeps the other base field intact
    partial = resolve_voice_locale("my_friendly", tts_style_override="Only TTS overridden")
    assert partial is not None
    assert partial.tts_style_prompt == "Only TTS overridden"
    assert "Encik" in partial.phone_accent_instruction

    # Override without a named profile still produces a VoiceLocaleProfile
    raw_only = resolve_voice_locale("", tts_style_override="Raw style only")
    assert raw_only == VoiceLocaleProfile(
        tts_style_prompt="Raw style only",
        phone_accent_instruction="",
        voice_error_fallback="",
    )


def test_settings_defaults_are_disabled() -> None:
    settings = Settings(_env_file=None)

    assert settings.voice_locale_profile == ""
    assert settings.gemini_tts_style_prompt == ""
    assert settings.phone_accent_instruction == ""
    assert settings.voice_ambience_enabled is False
    assert settings.voice_ambience_er_level == 0.40
    assert settings.voice_ambience_tail_level == 0.32
    assert settings.voice_ambience_tail_decay == 0.75
    assert settings.voice_ambience_headset_warmth is True

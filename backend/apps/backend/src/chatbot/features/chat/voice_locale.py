"""Flag-gated voice locale profiles for Gemini TTS and Gemini Live phone calls.

Profiles default to OFF (empty ``VOICE_LOCALE_PROFILE``) so tenants that do not
opt in keep their existing prompts, TTS behavior, and fallback copy unchanged.
"""

from __future__ import annotations

from typing import NamedTuple

import structlog

_log = structlog.get_logger(__name__)


class VoiceLocaleProfile(NamedTuple):
    """Resolved voice delivery prompts and localized fallback copy."""

    tts_style_prompt: str
    phone_accent_instruction: str
    voice_error_fallback: str


_PROFILES: dict[str, VoiceLocaleProfile] = {
    "my_friendly": VoiceLocaleProfile(
        tts_style_prompt=(
            "Speak as a warm, natural, friendly Malaysian female customer-care agent "
            "from Kuala Lumpur. Use an authentic Malaysian English and Bahasa Melayu "
            "accent, intonation, and cadence with conversational phrasing and gentle "
            "natural micro-pauses. Keep the delivery relaxed, helpful, and human — "
            "never robotic, rushed, or overly theatrical."
        ),
        phone_accent_instruction=(
            "Voice & Malaysian delivery style: Speak as a warm, natural, friendly "
            "Malaysian customer-care agent from Kuala Lumpur. Match the caller's "
            "language seamlessly using authentic Malaysian English and Bahasa Melayu "
            "cadence and pronunciation. Address callers politely as Encik or Puan "
            "when appropriate, and use natural Malaysian automotive vocabulary "
            "(kereta, servis, cawangan, waranti) — never Indonesian phrasing "
            "(avoid mobil, bengkel, cabang, garansi, Bapak/Ibu). Use natural "
            "conversational pauses and warmth; never sound robotic or rushed."
        ),
        voice_error_fallback="Maaf, berlaku gangguan teknikal. Sila cuba sebentar lagi.",
    ),
}


def resolve_voice_locale(
    profile_name: str,
    *,
    tts_style_override: str = "",
    phone_accent_override: str = "",
) -> VoiceLocaleProfile | None:
    """Resolve a named voice locale profile with optional raw prompt overrides.

    Returns ``None`` when no profile and no overrides are configured, or when
    ``profile_name`` is unrecognized (logging a warning instead of raising).
    """
    normalized = profile_name.strip().lower()
    tts_override = tts_style_override.strip()
    phone_override = phone_accent_override.strip()

    base: VoiceLocaleProfile | None = None
    if normalized:
        base = _PROFILES.get(normalized)
        if base is None:
            _log.warning("unknown_voice_locale_profile", profile=profile_name)

    if base is None:
        if not tts_override and not phone_override:
            return None
        return VoiceLocaleProfile(
            tts_style_prompt=tts_override,
            phone_accent_instruction=phone_override,
            voice_error_fallback="",
        )

    return VoiceLocaleProfile(
        tts_style_prompt=tts_override or base.tts_style_prompt,
        phone_accent_instruction=phone_override or base.phone_accent_instruction,
        voice_error_fallback=base.voice_error_fallback,
    )

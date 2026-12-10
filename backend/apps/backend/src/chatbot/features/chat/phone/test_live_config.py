from __future__ import annotations

from chatbot.features.chat.phone.gemini_live import _build_live_config
from chatbot.platform.config import get_settings


def test_language_code_set_when_configured() -> None:
    s = get_settings()
    s.gemini_live_voice = "Kore"
    s.gemini_live_language = "ms-MY"
    cfg = _build_live_config(s, "sys instruction", [])
    sc = cfg.speech_config
    assert sc is not None
    assert sc.language_code == "ms-MY"
    vc = sc.voice_config
    assert vc is not None and vc.prebuilt_voice_config is not None
    assert vc.prebuilt_voice_config.voice_name == "Kore"


def test_language_code_omitted_by_default() -> None:
    s = get_settings()
    s.gemini_live_language = ""
    cfg = _build_live_config(s, "sys instruction", [])
    # Unset language must not be forced — native-audio auto-detects.
    assert cfg.speech_config is not None
    assert not cfg.speech_config.language_code


def _s(**over):
    from chatbot.platform.config import get_settings

    return get_settings().model_copy(update=over)


def test_vad_defaults_to_low_sensitivity_for_telephony():
    """Reported from proton: 'a little sound will be breaking the AI agent'.
    Gemini's DEFAULT VAD assumes a clean mic; on mu-law 8 kHz phone audio line
    noise crossed the threshold and barged in, cutting the assistant off."""
    from google.genai import types

    from chatbot.features.chat.phone.gemini_live import _build_live_config

    cfg = _build_live_config(_s(), "sys", [])
    vad = cfg.realtime_input_config.automatic_activity_detection
    assert vad.start_of_speech_sensitivity == types.StartSensitivity.START_SENSITIVITY_LOW
    assert vad.end_of_speech_sensitivity == types.EndSensitivity.END_SENSITIVITY_LOW
    assert vad.silence_duration_ms == 900
    # 2026-11-09: prefix padding is the speech needed BEFORE a start of
    # speech is committed; 300 ms let a cough or background voice barge in
    # (27 Oct call: noise transcribed as Hindi interrupted the answer).
    assert vad.prefix_padding_ms == 600
    # barge-in stays on by default
    assert cfg.realtime_input_config.activity_handling is None


def test_barge_in_can_be_switched_off_for_noisy_lines():
    from google.genai import types

    from chatbot.features.chat.phone.gemini_live import _build_live_config

    cfg = _build_live_config(_s(gemini_live_barge_in_enabled=False), "sys", [])
    assert cfg.realtime_input_config.activity_handling == types.ActivityHandling.NO_INTERRUPTION


def test_vad_can_be_disabled_back_to_sdk_defaults():
    from chatbot.features.chat.phone.gemini_live import _build_live_config

    cfg = _build_live_config(_s(gemini_live_vad_enabled=False), "sys", [])
    assert cfg.realtime_input_config is None


def test_vad_sensitivity_is_overridable():
    from google.genai import types

    from chatbot.features.chat.phone.gemini_live import _build_live_config

    cfg = _build_live_config(_s(gemini_live_vad_start_sensitivity="HIGH"), "sys", [])
    vad = cfg.realtime_input_config.automatic_activity_detection
    assert vad.start_of_speech_sensitivity == types.StartSensitivity.START_SENSITIVITY_HIGH


def test_unknown_sensitivity_falls_back_to_low_rather_than_raising():
    """This runs while a caller is connecting: a typo in a tenant env must not
    fail the call, and LOW is the safer wrong answer -- it under-triggers
    rather than interrupting the caller."""
    from google.genai import types

    from chatbot.features.chat.phone.gemini_live import _build_live_config

    cfg = _build_live_config(_s(gemini_live_vad_start_sensitivity="banana"), "sys", [])
    vad = cfg.realtime_input_config.automatic_activity_detection
    assert vad.start_of_speech_sensitivity == types.StartSensitivity.START_SENSITIVITY_LOW


async def test_connect_live_uses_the_live_location_when_set(monkeypatch) -> None:
    """The phone's Live client is the only one built for GEMINI_LIVE_LOCATION:
    Live models 1008 on Vertex's `global` endpoint (2026-12-10 probe), which
    is where gemini-4-hydrogen and the other text calls must go."""
    import pytest

    from chatbot.features.chat.phone import gemini_live

    seen: list[object] = []

    def _capture(_settings, **kw):
        seen.append(kw.get("location"))
        return None  # connect_live raises on a missing client: stop there

    monkeypatch.setattr(gemini_live, "build_metered_genai_client", _capture)
    for location in ("us-central1", ""):
        with pytest.raises(RuntimeError):
            async with gemini_live.connect_live(
                _s(gemini_live_location=location), "sys instruction", []
            ):
                pass
    # "" is passed as None so the builder falls back to VERTEX_LOCATION.
    assert seen == ["us-central1", None]

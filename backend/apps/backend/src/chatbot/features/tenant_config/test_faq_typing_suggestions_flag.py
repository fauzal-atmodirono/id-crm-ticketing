"""I1 (backend half): `faq_typing_suggestions` is a switchboard feature behind
its own env flag, FAQ_TYPING_SUGGESTIONS_ENABLED (default off)."""

from __future__ import annotations

from chatbot.features.tenant_config.custom_features import CUSTOM_FEATURE_REGISTRY
from chatbot.features.tenant_config.test_custom_features_router import (
    _SESSION,
    _FakeDocStore,
    _FakeValidator,
)
from chatbot.features.tenant_config.custom_features_router import build_custom_features_router
from chatbot.platform.config import Settings
from fastapi import FastAPI
from fastapi.testclient import TestClient


def _features(settings: Settings, stored: dict, identity=(9, False)) -> dict:
    app = FastAPI()
    app.include_router(
        build_custom_features_router(
            _FakeDocStore({"features": stored}), _FakeValidator(identity), settings
        )
    )
    return TestClient(app).get("/admin/custom-features", headers=_SESSION).json()


def test_flag_defaults_off() -> None:
    assert Settings().faq_typing_suggestions_enabled is False


def test_feature_is_registered() -> None:
    assert "faq_typing_suggestions" in CUSTOM_FEATURE_REGISTRY


def test_feature_hidden_while_the_flag_is_off_even_if_toggled_on() -> None:
    body = _features(Settings(), {"faq_typing_suggestions": True})
    assert "faq_typing_suggestions" not in body["features"]


def test_feature_listed_only_when_flag_on_and_toggled_on() -> None:
    on = Settings(faq_typing_suggestions_enabled=True)
    assert "faq_typing_suggestions" in _features(on, {"faq_typing_suggestions": True})["features"]
    assert "faq_typing_suggestions" not in _features(on, {})["features"]


def test_other_features_are_unaffected_by_the_flag() -> None:
    body = _features(Settings(), {"knowledge": True, "faq_suggestion_popup": True})
    assert body["features"] == ["faq_suggestion_popup", "knowledge"]


def test_superadmin_registry_shows_the_gate_state() -> None:
    off = _features(Settings(), {"faq_typing_suggestions": True}, identity=(7, True))
    entry = next(f for f in off["registry"] if f["key"] == "faq_typing_suggestions")
    assert entry["enabled"] is False  # toggled on but env flag off -> not live

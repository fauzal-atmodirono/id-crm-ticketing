"""Task 34 -- the attendance history and session endpoints, through the real app.

A router that is unit-tested but never mounted passes its own tests and does
nothing in production. These boot `bootstrap_application()` and check that
WORKFORCE_HISTORY_ENABLED mounts both endpoints, that off neither exists, and
that the flag is documented for operators.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import chatbot.main as main_module
from chatbot.platform.config import Settings, get_settings

_PATHS = {"/routing/presence/session", "/admin/workforce/history"}
_EXAMPLE_ENV = Path(__file__).resolve().parents[5] / "deploy" / "tenants" / "example.env"


@pytest.fixture(autouse=True)
def _clean_settings() -> Any:
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _boot(monkeypatch: pytest.MonkeyPatch, **env: str) -> Any:
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "us-central1")
    monkeypatch.setenv("PROTON_BACKEND_KEY", "test_key")
    monkeypatch.setenv("CHATWOOT_WEBHOOK_SECRET", "test_secret")
    monkeypatch.delenv("WORKFORCE_HISTORY_ENABLED", raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    return main_module.bootstrap_application()


def _effective_paths(routes: Any) -> set[str]:
    """Same walk as test_task33_wiring: `include_router` builds lazy wrappers
    whose concrete routes come back through `effective_candidates()`."""
    paths: set[str] = set()
    for r in routes:
        if hasattr(r, "effective_candidates"):
            paths |= _effective_paths(r.effective_candidates())
        else:
            paths.add(getattr(r, "path", ""))
    return paths


def test_both_endpoints_are_mounted_when_on(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _boot(monkeypatch, WORKFORCE_HISTORY_ENABLED="true")
    assert _effective_paths(app.routes) >= _PATHS


def test_neither_endpoint_exists_when_off(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _boot(monkeypatch)
    assert not (_PATHS & _effective_paths(app.routes))


def test_the_flag_defaults_off_and_is_in_example_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WORKFORCE_HISTORY_ENABLED", raising=False)
    assert Settings(_env_file=None).workforce_history_enabled is False
    lines = [line.strip() for line in _EXAMPLE_ENV.read_text(encoding="utf-8").splitlines()]
    assert "WORKFORCE_HISTORY_ENABLED=false" in lines
    # The new collection's composite index is spelled out for whoever
    # turns the flag on.
    assert any("agent_sessions" in line and line.startswith("#") for line in lines)

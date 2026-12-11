"""Task 33 -- the KB search log and the AI report endpoints, through the real app.

A router that is unit-tested but never mounted, or a port that is built but
never handed to the router, passes its own tests and does nothing in
production. These boot `bootstrap_application()` and check that
KB_SEARCH_LOG_ENABLED reaches `/kb/suggest` (and that, off, the router is built
exactly as before), and that the three report routes exist.
"""

from __future__ import annotations

from typing import Any

import pytest
from google.cloud import bigquery

import chatbot.main as main_module
from chatbot.features.metrics import kb_search_log


@pytest.fixture(autouse=True)
def _clean_settings() -> Any:
    from chatbot.platform.config import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _boot(monkeypatch: pytest.MonkeyPatch, **env: str) -> tuple[Any, list[dict[str, Any]]]:
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "us-central1")
    monkeypatch.setenv("PROTON_BACKEND_KEY", "test_key")
    monkeypatch.setenv("CHATWOOT_WEBHOOK_SECRET", "test_secret")
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    calls: list[dict[str, Any]] = []
    real = main_module.build_kb_suggest_router

    def _spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(main_module, "build_kb_suggest_router", _spy)
    from chatbot.platform.config import get_settings

    get_settings.cache_clear()
    return main_module.bootstrap_application(), calls


class _Writer:
    async def record(self, rec: Any) -> None:  # pragma: no cover - never called here
        return None


class _OfflineBigQuery:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"BigQuery.{name} called at boot")


def test_the_search_log_reaches_kb_suggest_when_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """A real writer (a fake one here: no BigQuery in tests) is wired with the
    app's session validator and the configured floor."""
    writer = _Writer()
    monkeypatch.setattr(kb_search_log, "build_kb_search_log_port", lambda _s: writer)
    # The warehouse adapters build their clients at boot: a stub that can do
    # nothing, so nothing here can reach BigQuery.
    monkeypatch.setattr(bigquery, "Client", _OfflineBigQuery)
    _app, calls = _boot(
        monkeypatch,
        KB_SEARCH_LOG_ENABLED="true",
        METRICS_PROVIDER="bigquery",
        BIGQUERY_PROJECT_ID="test-project",
    )
    (kwargs,) = calls
    assert kwargs["search_log"] is writer
    assert kwargs["validator"] is not None
    assert kwargs["score_floor"] == 0.55


def test_without_a_warehouse_the_search_log_is_not_wired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix 1 (7): METRICS_PROVIDER is not bigquery, so the writer would be the
    no-op. Wiring it would spend a Chatwoot /profile lookup per search on a
    log that discards everything -- so /kb/suggest is built as before."""
    _app, calls = _boot(monkeypatch, KB_SEARCH_LOG_ENABLED="true", METRICS_PROVIDER="noop")
    assert calls == [{}]


def test_flag_off_builds_kb_suggest_exactly_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    _app, calls = _boot(monkeypatch)
    assert calls == [{}]


def _effective_paths(routes: Any) -> set[str]:
    """`include_router` builds lazy `_IncludedRouter` wrappers (FastAPI 0.137);
    `effective_candidates()` is the way back to concrete routes (same walk as
    test_p11_wiring's `_effective_routes`)."""
    paths: set[str] = set()
    for r in routes:
        if hasattr(r, "effective_candidates"):
            paths |= _effective_paths(r.effective_candidates())
        else:
            paths.add(getattr(r, "path", ""))
    return paths


def test_the_three_report_routes_are_mounted(monkeypatch: pytest.MonkeyPatch) -> None:
    app, _calls = _boot(monkeypatch)
    paths = _effective_paths(app.routes)
    assert {
        "/metrics/ai-escalation-reasons",
        "/metrics/ai-draft-accuracy",
        "/metrics/ai-kb-gaps",
    } <= paths

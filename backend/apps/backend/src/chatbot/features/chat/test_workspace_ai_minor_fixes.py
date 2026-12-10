"""Review minors for Phase 4 (workspace-ai): m1, m3, m9-adjacent, m13."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

import chatbot.features.chat.customer360_router as c360
from chatbot.features.chat.adapters.live_faq import FirestoreLiveFaqStore
from chatbot.features.chat.faq_admin_router import build_faq_admin_router
from chatbot.features.chat.kb_suggest_router import build_kb_suggest_router
from chatbot.features.chat.test_faq_admin_router import _KEY, FakeLiveFaqStore
from chatbot.platform.config import Settings


def _faq_client(store: FakeLiveFaqStore) -> TestClient:
    app = FastAPI()
    app.include_router(build_faq_admin_router(store, Settings(faq_admin_api_key=_KEY)))
    return TestClient(app)


# --- m1 ----------------------------------------------------------------------


def test_update_does_not_write_explicit_null_question() -> None:
    store = FakeLiveFaqStore()
    r = _faq_client(store).put(
        "/kb/faq/faq-1",
        json={"question": None, "answer": "new"},
        headers={"x-api-key": _KEY},
    )
    assert r.status_code == 200
    assert store.updates == [("faq-1", {"answer": "new"})]


def test_update_explicit_null_valid_until_clears_expiry() -> None:
    store = FakeLiveFaqStore()
    r = _faq_client(store).put(
        "/kb/faq/faq-1",
        json={"valid_until": None},
        headers={"x-api-key": _KEY},
    )
    assert r.status_code == 200
    assert store.updates == [("faq-1", {"valid_until": None})]


def test_update_omitted_valid_until_is_left_alone() -> None:
    store = FakeLiveFaqStore()
    _faq_client(store).put("/kb/faq/faq-1", json={"active": False}, headers={"x-api-key": _KEY})
    assert store.updates == [("faq-1", {"active": False})]


# --- m3 ----------------------------------------------------------------------


def test_malformed_valid_until_is_treated_as_none_not_fatal() -> None:
    bad = FirestoreLiveFaqStore._to_entry(
        "d1", {"question": "Q", "answer": "A", "valid_until": "not-a-date"}
    )
    good = FirestoreLiveFaqStore._to_entry(
        "d2", {"question": "Q2", "answer": "A2", "valid_until": "2030-01-01T00:00:00+00:00"}
    )
    assert bad.valid_until is None
    assert good.valid_until == datetime(2030, 1, 1, tzinfo=UTC)


# --- m13 ---------------------------------------------------------------------


def test_kb_suggest_query_is_redacted_from_access_log() -> None:
    redact = c360.redact_customer360_query
    out = redact('GET /kb/suggest?q=hello+my+ic+is+900101&limit=3 HTTP/1.1')
    assert "hello" not in out and "900101" not in out
    assert "q=REDACTED" in out and "limit=3" in out
    # Customer 360 behaviour unchanged, other paths untouched.
    assert redact("/kb/search?q=hello") == "/kb/search?q=hello"
    assert "VAB" not in redact("/admin/customer360/search?q=VAB1234")


def test_kb_suggest_router_installs_the_redactor() -> None:
    logger = logging.getLogger("uvicorn.access")
    for f in list(logger.filters):
        if isinstance(f, c360.Customer360QueryRedactor):
            logger.removeFilter(f)
    build_kb_suggest_router(MagicMock())
    assert any(isinstance(f, c360.Customer360QueryRedactor) for f in logger.filters)


async def test_live_faq_suggest_failure_logs_length_not_query() -> None:
    from structlog.testing import capture_logs

    class _Boom:
        async def embed(self, text: str):
            raise RuntimeError("down")

    class _Knowledge:
        async def search_kb(self, query, limit):
            return []

    router = build_kb_suggest_router(_Knowledge(), live_faq_store=MagicMock(), embedder=_Boom())
    app = FastAPI()
    app.include_router(router)
    with capture_logs() as logs:
        TestClient(app).get("/kb/suggest", params={"q": "my secret draft text"})
    failed = [e for e in logs if e["event"] == "live_faq_suggest_failed"]
    assert failed
    assert "query" not in failed[0]
    assert failed[0]["query_length"] == len("my secret draft text")
    assert "secret" not in str(failed[0])

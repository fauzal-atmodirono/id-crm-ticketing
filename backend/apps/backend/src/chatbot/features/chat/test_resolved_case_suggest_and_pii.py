"""Verify PII redaction in resolved_case_index and past-case lessons-learnt
surfacing in GET /kb/suggest."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.chat.kb_suggest_router import build_kb_suggest_router
from chatbot.features.chat.ports import LiveFaqEntry
from chatbot.features.chat.resolved_case_index import (
    RESOLVED_CASE_SOURCE_LABEL,
    InMemoryResolvedCaseRepository,
    ResolvedCaseIndexer,
    ResolvedCaseRecord,
    redact_resolved_summary,
)
from chatbot.platform.config import Settings


class _FakeEmbedder:
    async def embed(self, text: str) -> list[float]:
        return [1.0, 0.0, 0.0]


class _FakeKnowledgePort:
    def __init__(self, articles: list | None = None):
        self._articles = articles or []

    async def search_kb(self, query: str, limit: int = 3) -> list:
        return self._articles[:limit]


class _FakeLiveFaqStore:
    def __init__(self, hits: list[tuple[LiveFaqEntry, float]] | None = None):
        self._hits = hits or []

    async def search(self, embedding: list[float], limit: int, *, query_text: str = ""):
        return self._hits[:limit]


class _FakeTicketing:
    async def add_private_note(self, conversation_id: str, note: str) -> None:
        return None


class _FakeTranscript:
    async def fetch_transcript(self, conversation_id: str) -> str:
        return "Customer called +60123456789"


class _FakeSummarizer:
    def __init__(self, text: str):
        self._text = text

    async def summarize(self, conversation_id: str, transcript: str) -> str:
        return self._text


@pytest.mark.asyncio
async def test_resolved_case_indexer_redacts_pii_before_indexing():
    repo = InMemoryResolvedCaseRepository()
    settings = Settings(
        resolved_case_index_enabled=True,
        auto_summary_on_resolve_enabled=False,
    )
    raw_summary = (
        "Customer alice@example.com (+60123456789, IC 900101-14-5678) "
        "fixed e.MAS app QR scan by updating app to v2.4."
    )
    indexer = ResolvedCaseIndexer(
        settings=settings,
        ticketing_port=_FakeTicketing(),
        summarizer=_FakeSummarizer(raw_summary),
        transcript_port=_FakeTranscript(),
        repository=repo,
        embedder=_FakeEmbedder(),
    )
    await indexer.handle_resolved(conversation_id="543", category="Apps")

    hits = await repo.search([1.0, 0.0, 0.0], limit=5)
    assert len(hits) == 1
    stored = hits[0].record.summary
    assert "alice@example.com" not in stored
    assert "60123456789" not in stored
    assert "900101-14-5678" not in stored
    assert "QR scan" in stored
    assert redact_resolved_summary(raw_summary) == stored


@pytest.mark.asyncio
async def test_kb_suggest_merges_resolved_cases_after_curated_without_answer_field():
    repo = InMemoryResolvedCaseRepository()
    await repo.add(
        ResolvedCaseRecord(
            conversation_id="543",
            summary="Agent guided customer to update Proton e.MAS app to restore QR scan login.",
            category="Apps",
        ),
        [1.0, 0.0, 0.0],
    )

    faq = LiveFaqEntry(
        id="faq-1",
        question="How to pair e.MAS app?",
        answer="Open the e.MAS app and scan the head-unit QR code.",
    )
    app = FastAPI()
    app.include_router(
        build_kb_suggest_router(
            _FakeKnowledgePort([]),
            _FakeLiveFaqStore([(faq, 0.92)]),
            _FakeEmbedder(),
            resolved_case_repo=repo,
            resolved_case_score_floor=0.55,
        )
    )

    client = TestClient(app)
    resp = client.get("/kb/suggest", params={"q": "app missing qr scan logo", "limit": 5})
    assert resp.status_code == 200
    items = resp.json()["suggestions"]
    assert len(items) == 2
    # Official FAQ ranks first
    assert items[0]["source_type"] == "live_faq"
    assert items[0]["answer"] == faq.answer
    # Past case reference ranks after official sources, clearly badged, and omits `answer`
    assert items[1]["source_type"] == RESOLVED_CASE_SOURCE_LABEL
    assert "Past Case Reference (Not Official Policy)" in items[1]["title"]
    assert "Case #543" in items[1]["title"]
    assert "answer" not in items[1]

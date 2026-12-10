"""Tests for M3 knowledge status, expiry, and SOP type (MOM 10 Dec #37)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.chat.adapters.live_faq import InMemoryLiveFaqStore
from chatbot.features.chat.faq_admin_router import build_faq_admin_router
from chatbot.features.chat.kb_knowledge_router import build_kb_knowledge_router
from chatbot.features.chat.kb_repository import InMemoryKbRepository
from chatbot.features.chat.ports import LiveFaqEntry
from chatbot.platform.config import Settings


class _ConstEmbedder:
    async def embed(self, text: str) -> list[float]:
        return [1.0, 0.0, 0.0]


def _settings() -> Settings:
    return Settings(_env_file=None, faq_admin_api_key="test-key")


@pytest.mark.asyncio
async def test_expired_faq_not_returned() -> None:
    store = InMemoryLiveFaqStore(_ConstEmbedder())
    past = datetime.now(UTC) - timedelta(days=1)
    future = datetime.now(UTC) + timedelta(days=30)
    await store.create(
        LiveFaqEntry(id="", question="Old promo", answer="Expired", valid_until=past)
    )
    valid_id = await store.create(
        LiveFaqEntry(id="", question="Current promo", answer="Active", valid_until=future)
    )
    hits = await store.search([1.0, 0.0, 0.0], limit=5)
    assert [entry.id for entry, _ in hits] == [valid_id]


def test_csv_reads_valid_until() -> None:
    store = InMemoryLiveFaqStore(_ConstEmbedder())
    app = FastAPI()
    app.include_router(build_faq_admin_router(store, _settings()))
    client = TestClient(app)

    csv_body = (
        "question,answer,keywords,tags,active,valid_until\n"
        "Active FAQ,Answer 1,kw1,tag1,true,2027-06-30\n"
        "Inactive FAQ,Answer 2,kw2,tag2,false,\n"
    )
    res = client.post(
        "/kb/faq/bulk",
        headers={"x-api-key": "test-key"},
        files={"file": ("faqs.csv", csv_body.encode("utf-8"), "text/csv")},
    )
    assert res.status_code == 200
    assert res.json()["created"] == 2

    listing = client.get("/kb/faq", headers={"x-api-key": "test-key"}).json()["entries"]
    by_q = {e["question"]: e for e in listing}
    assert by_q["Active FAQ"]["active"] is True
    assert by_q["Active FAQ"]["valid_until"].startswith("2027-06-30")
    assert by_q["Inactive FAQ"]["active"] is False
    assert by_q["Inactive FAQ"]["valid_until"] is None


@pytest.mark.asyncio
async def test_kb_inactive_document_not_searched() -> None:
    repo = InMemoryKbRepository()
    active_id = await repo.create_document(
        title="Active SOP", source_type="text", original_filename=None,
        mime_type=None, char_count=10, active=True, doc_type="sop",
    )
    inactive_id = await repo.create_document(
        title="Retired SOP", source_type="text", original_filename=None,
        mime_type=None, char_count=10, active=False, doc_type="sop",
    )
    expired_id = await repo.create_document(
        title="Expired Promo", source_type="text", original_filename=None,
        mime_type=None, char_count=10, active=True,
        valid_until=datetime.now(UTC) - timedelta(hours=1),
    )
    for doc_id, text in (
        (active_id, "Active chunk"),
        (inactive_id, "Inactive chunk"),
        (expired_id, "Expired chunk"),
    ):
        await repo.add_chunks(doc_id, [(0, text, [1.0, 0.0, 0.0], len(text))])
        await repo.set_status(doc_id, "indexed")

    hits = await repo.search_chunks([1.0, 0.0, 0.0], limit=5)
    assert [h.doc_title for h in hits] == ["Active SOP"]


def test_kb_router_patch_and_sop_filter() -> None:
    repo = InMemoryKbRepository()
    app = FastAPI()
    app.include_router(build_kb_knowledge_router(repo, _ConstEmbedder(), _settings()))
    client = TestClient(app)
    headers = {"x-api-key": "test-key"}

    r1 = client.post(
        "/kb/knowledge/text",
        headers=headers,
        json={"title": "Service SOP", "body": "Steps...", "doc_type": "sop"},
    )
    r2 = client.post(
        "/kb/knowledge/text",
        headers=headers,
        json={"title": "Brochure", "body": "Specs...", "doc_type": "document"},
    )
    assert r1.status_code == 200 and r2.status_code == 200
    sop_id = r1.json()["id"]

    sops = client.get("/kb/knowledge?doc_type=sop", headers=headers).json()["documents"]
    assert [d["title"] for d in sops] == ["Service SOP"]

    patched = client.patch(
        f"/kb/knowledge/{sop_id}",
        headers=headers,
        json={"active": False, "valid_until": "2027-01-01T00:00:00Z"},
    )
    assert patched.status_code == 200
    body = patched.json()
    assert body["active"] is False
    assert body["valid_until"].startswith("2027-01-01")

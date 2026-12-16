"""Tests for GET /assist/contact-summary (roadmap M2, MOM 10 Dec #7, #8, #28)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.assist.contact_summary_router import build_contact_summary_router
from chatbot.features.authz.data_scope import Scope
from chatbot.features.authz.db import build_engine as build_authz_engine
from chatbot.features.authz.db import build_session_maker as build_authz_session_maker
from chatbot.features.authz.db import init_authz_db
from chatbot.features.authz.identity import TokenValidator
from chatbot.features.authz.repository import AuthzRepository
from chatbot.features.authz.seed import seed_defaults
from chatbot.features.chat.resolved_case_index import (
    InMemoryResolvedCaseRepository,
    ResolvedCaseRecord,
)
from chatbot.platform.config import get_settings

HEADERS = {
    "x-chatwoot-access-token": "tok",
    "x-chatwoot-client": "cli",
    "x-chatwoot-uid": "uid",
}


class _FakeGenAI:
    def __init__(self, text: str = "AI recap of recent cases.") -> None:
        self.calls = 0
        self._text = text
        self.aio = SimpleNamespace(models=SimpleNamespace(generate_content=self._gen))

    async def _gen(self, **kwargs):
        self.calls += 1
        return SimpleNamespace(text=self._text)


async def _auth(tmp_path, name: str, uid: int, *, scope: Scope | None = None):
    engine = build_authz_engine(f"sqlite+aiosqlite:///{tmp_path}/{name}.db")
    await init_authz_db(engine)
    repo = AuthzRepository(build_authz_session_maker(engine))
    await seed_defaults(repo)
    if scope is None:
        await repo.assign_role(chatwoot_user_id=uid, role_id="administrator")
    else:
        await repo.create_role("scoped", "Scoped", "Scoped")
        await repo.grant_permission("scoped", "cases.view")
        await repo.set_role_scope("scoped", scope)
        await repo.assign_role(chatwoot_user_id=uid, role_id="scoped")
    settings = get_settings().model_copy(
        update={
            "rbac_enabled": True,
            "data_scoped_rbac_enabled": scope is not None,
            "contact_summary_enabled": True,
            "crm_public_url": "https://crm.proton.example",
        }
    )
    return settings, repo, TokenValidator(settings)


def _client(router) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


@pytest.mark.asyncio
async def test_no_model_call_for_new_customer(tmp_path, respx_mock):
    settings, repo, validator = await _auth(tmp_path, "new_cust", 1)
    respx_mock.get(f"{settings.chatwoot_api_url}/api/v1/profile").mock(
        return_value=httpx.Response(200, json={"id": 1})
    )
    chatwoot = AsyncMock()
    chatwoot.get_conversation.return_value = {"id": 10, "meta": {"sender": {"id": 50}}}
    chatwoot.list_contact_conversations.return_value = [{"id": 10, "status": "open", "inbox_id": 1}]
    genai = _FakeGenAI()

    client = _client(
        build_contact_summary_router(
            chatwoot=chatwoot,
            settings=settings,
            genai_client=genai,
            authz_repo=repo,
            validator=validator,
        )
    )
    res = client.get("/assist/contact-summary?conversation_id=10", headers=HEADERS)
    assert res.status_code == 200
    body = res.json()
    assert body["summary"] == "No earlier cases"
    assert body["latest_cases"] == []
    assert genai.calls == 0


@pytest.mark.asyncio
async def test_summary_cached_until_new_message(tmp_path, respx_mock):
    settings, repo, validator = await _auth(tmp_path, "cached", 2)
    respx_mock.get(f"{settings.chatwoot_api_url}/api/v1/profile").mock(
        return_value=httpx.Response(200, json={"id": 2})
    )
    chatwoot = AsyncMock()
    chatwoot.get_conversation.return_value = {"id": 20, "meta": {"sender": {"id": 60}}}
    earlier = {
        "id": 19,
        "status": "open",
        "inbox_id": 1,
        "created_at": 1733800000,
        "last_activity_at": 1733800100,
        "last_non_activity_message": {"id": 500},
        "custom_attributes": {"case_category": "aftersales"},
    }
    chatwoot.list_contact_conversations.return_value = [{"id": 20, "inbox_id": 1}, earlier]
    transcript = AsyncMock()
    transcript.fetch_transcript.return_value = ["Customer: engine light on"]
    genai = _FakeGenAI("Customer reported an engine warning light.")

    client = _client(
        build_contact_summary_router(
            chatwoot=chatwoot,
            settings=settings,
            genai_client=genai,
            transcript_port=transcript,
            authz_repo=repo,
            validator=validator,
        )
    )
    first = client.get("/assist/contact-summary?conversation_id=20", headers=HEADERS).json()
    second = client.get("/assist/contact-summary?conversation_id=20", headers=HEADERS).json()
    assert first["cached"] is False
    assert second["cached"] is True
    assert genai.calls == 1
    assert second["latest_cases"][0]["id"] == 19
    assert second["latest_cases"][0]["link"] == "https://crm.proton.example/app/accounts/1/conversations/19"

    # New message arrives -> cache invalidates and model runs once more.
    earlier["last_non_activity_message"] = {"id": 501}
    third = client.get("/assist/contact-summary?conversation_id=20", headers=HEADERS).json()
    assert third["cached"] is False
    assert genai.calls == 2


@pytest.mark.asyncio
async def test_uses_stored_resolve_summaries(tmp_path, respx_mock):
    settings, repo, validator = await _auth(tmp_path, "stored", 3)
    respx_mock.get(f"{settings.chatwoot_api_url}/api/v1/profile").mock(
        return_value=httpx.Response(200, json={"id": 3})
    )
    resolved_repo = InMemoryResolvedCaseRepository()
    await resolved_repo.add(
        ResolvedCaseRecord(conversation_id="31", summary="Booked 10k km service at PJ."),
        [0.1] * 4,
    )
    chatwoot = AsyncMock()
    chatwoot.get_conversation.return_value = {"id": 32, "meta": {"sender": {"id": 70}}}
    chatwoot.list_contact_conversations.return_value = [
        {"id": 32, "inbox_id": 1},
        {"id": 31, "status": "resolved", "inbox_id": 1, "last_activity_at": 1733800100},
    ]
    genai = _FakeGenAI()

    client = _client(
        build_contact_summary_router(
            chatwoot=chatwoot,
            settings=settings,
            genai_client=genai,
            resolved_case_repo=resolved_repo,
            authz_repo=repo,
            validator=validator,
        )
    )
    body = client.get("/assist/contact-summary?conversation_id=32", headers=HEADERS).json()
    assert "Booked 10k km service at PJ." in body["summary"]
    assert genai.calls == 0


@pytest.mark.asyncio
async def test_scope_applied(tmp_path, respx_mock):
    settings, repo, validator = await _auth(
        tmp_path, "scoped", 4, scope=Scope(inbox_ids=frozenset({1}))
    )
    respx_mock.get(f"{settings.chatwoot_api_url}/api/v1/profile").mock(
        return_value=httpx.Response(200, json={"id": 4})
    )
    chatwoot = AsyncMock()
    chatwoot.get_conversation.return_value = {"id": 40, "inbox_id": 1, "meta": {"sender": {"id": 80}}}
    chatwoot.list_contact_conversations.return_value = [
        {"id": 40, "inbox_id": 1},
        {"id": 41, "status": "open", "inbox_id": 1, "last_activity_at": 100},
        {"id": 42, "status": "open", "inbox_id": 99, "last_activity_at": 200},
    ]
    genai = _FakeGenAI("Inbox 1 only.")

    client = _client(
        build_contact_summary_router(
            chatwoot=chatwoot,
            settings=settings,
            genai_client=genai,
            authz_repo=repo,
            validator=validator,
        )
    )
    body = client.get("/assist/contact-summary?conversation_id=40", headers=HEADERS).json()
    assert [c["id"] for c in body["latest_cases"]] == [41]


@pytest.mark.asyncio
async def test_404_when_flag_off(tmp_path, respx_mock):
    settings, repo, validator = await _auth(tmp_path, "off", 5)
    settings = settings.model_copy(update={"contact_summary_enabled": False})
    client = _client(
        build_contact_summary_router(
            chatwoot=AsyncMock(),
            settings=settings,
            authz_repo=repo,
            validator=validator,
        )
    )
    res = client.get("/assist/contact-summary?conversation_id=10", headers=HEADERS)
    assert res.status_code == 404


def test_summary_prompt_requests_bullet_points_and_cleans_stored_markdown():
    from chatbot.features.assist.contact_summary_router import (
        _SUMMARY_PROMPT,
        _clean_stored_summary,
    )

    assert "bullet points" in _SUMMARY_PROMPT.lower()
    assert "- Case #<id> (<status>):" in _SUMMARY_PROMPT
    cleaned = _clean_stored_summary(
        "* **Customer's issue:** Unable to sync app.\n* **Resolution:** Guided to re-pair."
    )
    assert "**" not in cleaned
    assert "Customer's issue: Unable to sync app." in cleaned
    assert "Resolution: Guided to re-pair." in cleaned

"""Review fixes for GET /assist/contact-summary (workspace-ai I6, I7, m8, m14)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from chatbot.features.assist.contact_summary_router import build_contact_summary_router
from chatbot.features.assist.test_contact_summary_router import (
    HEADERS,
    _auth,
    _client,
    _FakeGenAI,
)
from chatbot.features.authz.data_scope import Scope


def _earlier(cid: int = 19, msg_id: int = 500, inbox_id: int = 1) -> dict:
    return {
        "id": cid,
        "status": "open",
        "inbox_id": inbox_id,
        "created_at": 1733800000,
        "last_activity_at": 1733800100,
        "last_non_activity_message": {"id": msg_id},
    }


def _summary_client(settings, repo, validator, chatwoot, genai, transcript=None):
    return _client(
        build_contact_summary_router(
            chatwoot=chatwoot,
            settings=settings,
            genai_client=genai,
            transcript_port=transcript,
            authz_repo=repo,
            validator=validator,
        )
    )


def _profile(respx_mock, settings, uid):
    respx_mock.get(f"{settings.chatwoot_api_url}/api/v1/profile").mock(
        return_value=httpx.Response(200, json={"id": uid})
    )


class _FailingGenAI(_FakeGenAI):
    def __init__(self) -> None:
        super().__init__()
        self.fail = True

    async def _gen(self, **kwargs):
        self.calls += 1
        if self.fail:
            raise RuntimeError("model down")
        return SimpleNamespace(text="Recovered summary.")


@pytest.mark.asyncio
async def test_conversation_id_must_be_digits(tmp_path, respx_mock):
    settings, repo, validator = await _auth(tmp_path, "pattern", 6)
    _profile(respx_mock, settings, 6)
    chatwoot = AsyncMock()
    client = _summary_client(settings, repo, validator, chatwoot, _FakeGenAI())
    res = client.get("/assist/contact-summary?conversation_id=1x", headers=HEADERS)
    assert res.status_code == 422
    chatwoot.get_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_out_of_scope_current_conversation_reads_as_no_earlier_cases(tmp_path, respx_mock):
    settings, repo, validator = await _auth(
        tmp_path, "cur_scope", 7, scope=Scope(inbox_ids=frozenset({1}))
    )
    _profile(respx_mock, settings, 7)
    chatwoot = AsyncMock()
    chatwoot.get_conversation.return_value = {
        "id": 70,
        "inbox_id": 99,
        "meta": {"sender": {"id": 9}},
    }
    chatwoot.list_contact_conversations.return_value = [_earlier(71)]
    transcript = AsyncMock()
    genai = _FakeGenAI()
    client = _summary_client(settings, repo, validator, chatwoot, genai, transcript)

    body = client.get("/assist/contact-summary?conversation_id=70", headers=HEADERS).json()
    assert body["summary"] == "No earlier cases"
    assert body["latest_cases"] == []
    assert genai.calls == 0
    transcript.fetch_transcript.assert_not_awaited()
    chatwoot.list_contact_conversations.assert_not_awaited()


@pytest.mark.asyncio
async def test_out_of_scope_earlier_transcript_never_fetched_or_sent(tmp_path, respx_mock):
    settings, repo, validator = await _auth(
        tmp_path, "m14", 8, scope=Scope(inbox_ids=frozenset({1}))
    )
    _profile(respx_mock, settings, 8)
    chatwoot = AsyncMock()
    chatwoot.get_conversation.return_value = {
        "id": 80,
        "inbox_id": 1,
        "meta": {"sender": {"id": 9}},
    }
    chatwoot.list_contact_conversations.return_value = [
        {"id": 80, "inbox_id": 1},
        _earlier(81, inbox_id=1),
        _earlier(82, inbox_id=99),
    ]
    fetched: list[str] = []
    prompts: list[str] = []

    async def _fetch(cid):
        fetched.append(cid)
        return [f"Customer: secret of case {cid}"]

    transcript = AsyncMock()
    transcript.fetch_transcript.side_effect = _fetch
    genai = _FakeGenAI()
    orig = genai._gen

    async def _spy(**kwargs):
        prompts.append(kwargs["contents"])
        return await orig(**kwargs)

    genai.aio = SimpleNamespace(models=SimpleNamespace(generate_content=_spy))
    client = _summary_client(settings, repo, validator, chatwoot, genai, transcript)

    res = client.get("/assist/contact-summary?conversation_id=80", headers=HEADERS)
    assert res.status_code == 200
    assert fetched == ["81"]
    assert prompts and "secret of case 82" not in prompts[0]


@pytest.mark.asyncio
async def test_model_failure_is_not_cached_and_never_dumps_transcript(tmp_path, respx_mock):
    settings, repo, validator = await _auth(tmp_path, "fail", 9)
    _profile(respx_mock, settings, 9)
    chatwoot = AsyncMock()
    chatwoot.get_conversation.return_value = {"id": 90, "meta": {"sender": {"id": 9}}}
    chatwoot.list_contact_conversations.return_value = [{"id": 90, "inbox_id": 1}, _earlier(91)]
    transcript = AsyncMock()
    transcript.fetch_transcript.return_value = ["Customer: my private raw words"]
    genai = _FailingGenAI()
    client = _summary_client(settings, repo, validator, chatwoot, genai, transcript)

    first = client.get("/assist/contact-summary?conversation_id=90", headers=HEADERS).json()
    assert first["summary"] == "Summary unavailable"
    assert "private raw words" not in first["summary"]
    assert first["latest_cases"][0]["id"] == 91
    assert first["ai_generated"] is False

    genai.fail = False
    second = client.get("/assist/contact-summary?conversation_id=90", headers=HEADERS).json()
    assert genai.calls == 2  # retried, not pinned
    assert second["summary"] == "Recovered summary."
    assert second["ai_generated"] is True
    assert second["cached"] is False


@pytest.mark.asyncio
async def test_empty_model_text_reads_unavailable(tmp_path, respx_mock):
    settings, repo, validator = await _auth(tmp_path, "empty", 10)
    _profile(respx_mock, settings, 10)
    chatwoot = AsyncMock()
    chatwoot.get_conversation.return_value = {"id": 100, "meta": {"sender": {"id": 9}}}
    chatwoot.list_contact_conversations.return_value = [{"id": 100, "inbox_id": 1}, _earlier(101)]
    client = _summary_client(settings, repo, validator, chatwoot, _FakeGenAI(text="  "))
    body = client.get("/assist/contact-summary?conversation_id=100", headers=HEADERS).json()
    assert body["summary"] == "Summary unavailable"


@pytest.mark.asyncio
async def test_slow_model_times_out_as_failure(tmp_path, respx_mock, monkeypatch):
    import chatbot.features.assist.contact_summary_router as mod

    monkeypatch.setattr(mod, "_MODEL_BUDGET_SECONDS", 0.05)
    settings, repo, validator = await _auth(tmp_path, "slow", 11)
    _profile(respx_mock, settings, 11)
    chatwoot = AsyncMock()
    chatwoot.get_conversation.return_value = {"id": 110, "meta": {"sender": {"id": 9}}}
    chatwoot.list_contact_conversations.return_value = [{"id": 110, "inbox_id": 1}, _earlier(111)]

    class _Slow(_FakeGenAI):
        async def _gen(self, **kwargs):
            await asyncio.sleep(5)
            return SimpleNamespace(text="late")

    client = _summary_client(settings, repo, validator, chatwoot, _Slow())
    body = client.get("/assist/contact-summary?conversation_id=110", headers=HEADERS).json()
    assert body["summary"] == "Summary unavailable"
    assert body["cached"] is False


@pytest.mark.asyncio
async def test_successful_summary_is_labelled_ai_generated(tmp_path, respx_mock):
    settings, repo, validator = await _auth(tmp_path, "label", 12)
    _profile(respx_mock, settings, 12)
    chatwoot = AsyncMock()
    chatwoot.get_conversation.return_value = {"id": 120, "meta": {"sender": {"id": 9}}}
    chatwoot.list_contact_conversations.return_value = [{"id": 120, "inbox_id": 1}, _earlier(121)]
    client = _summary_client(settings, repo, validator, chatwoot, _FakeGenAI("A recap."))
    first = client.get("/assist/contact-summary?conversation_id=120", headers=HEADERS).json()
    second = client.get("/assist/contact-summary?conversation_id=120", headers=HEADERS).json()
    assert first["ai_generated"] is True and second["ai_generated"] is True
    assert second["cached"] is True

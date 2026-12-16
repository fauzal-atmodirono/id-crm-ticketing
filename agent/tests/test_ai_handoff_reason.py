"""Task 33 (RFP 4.56-4): the AI's own handoff reason, stamped on the case.

The model's reason used to live only in the agent's `ai_actions` table, so the
"AI escalation reasons" report grouped by the case subcategory instead. The
orchestrator now stamps a short, normalised `ai_handoff_reason` (and
`ai_handoff_at`) onto the conversation when -- and only when -- the AI itself
hands off; the backend metrics sync already carries conversation custom
attributes into BigQuery.

First write wins, an operator value is never overwritten, a human escalation
stamps nothing, and with AI_HANDOFF_REASON_STAMP_ENABLED off nothing is written.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time

import httpx
import pytest
import respx
from httpx import ASGITransport, AsyncClient

from app.ai import gemini
from app.clients.proton import ProtonConfigClient
from app.config import get_settings
from app.services import ai_handoff_reason, orchestrator, sync

CHATWOOT = "http://chatwoot-rails:3000"
PROTON = "http://proton-backend:8080"


class _Chatwoot:
    def __init__(self, existing: dict | None = None, fail: bool = False) -> None:
        self._existing = existing or {}
        self._fail = fail
        self.writes: list[dict] = []
        self.toggled: list[tuple] = []

    async def get_conversation(self, conversation_id):  # noqa: ARG002
        if self._fail:
            raise RuntimeError("chatwoot down")
        return {"id": conversation_id, "custom_attributes": dict(self._existing)}

    async def set_custom_attributes(self, conversation_id, attrs):  # noqa: ARG002
        if self._fail:
            raise RuntimeError("chatwoot down")
        self.writes.append(dict(attrs))

    async def create_message(self, *args, **kwargs):  # noqa: ARG002
        return {"id": 1}

    async def toggle_status(self, conversation_id, status):
        self.toggled.append((conversation_id, status))


@pytest.fixture
def stamp_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "ai_handoff_reason_stamp_enabled", True)
    monkeypatch.setattr(orchestrator, "get_proton_config_client", lambda: None)


@pytest.fixture
def stamp_off(monkeypatch):
    monkeypatch.setattr(get_settings(), "ai_handoff_reason_stamp_enabled", False)
    monkeypatch.setattr(orchestrator, "get_proton_config_client", lambda: None)


# --- normalisation -----------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("help_request", "help_request"),
        ("Negative_Sentiment ", "negative_sentiment"),
        ("keyword", "keyword"),
        ("unknown_retry_limit", "unknown_retry_limit"),
        ("sales_lead", "sales_lead"),
        ("the customer sounds upset", "other"),
        ("", "other"),
        (None, "other"),
    ],
)
def test_a_chat_turn_reason_keeps_the_backend_vocabulary(raw, code):
    assert ai_handoff_reason.reason_for_chat_turn(raw) == code


@pytest.mark.parametrize(
    ("action", "reason", "code"),
    [
        ("escalate_to_ticket", "refund needs a human", "needs_specialist"),
        ("handoff_to_human", "intent unclear", "uncertain"),
        ("handoff_to_human", gemini._HANDOFF_NO_ACTION_REASON, "model_no_action"),
        ("something_else", "", "unrecognised_action"),
    ],
)
def test_a_decision_reason_is_bucketed_by_what_the_model_did(action, reason, code):
    assert ai_handoff_reason.reason_for_decision(action, reason) == code


# --- the stamp ---------------------------------------------------------------


async def test_an_ai_handoff_stamps_the_reason_and_when(stamp_on):
    chatwoot = _Chatwoot()
    await orchestrator._handoff_to_human_via_chatwoot(
        70, chatwoot, "", reason_code="help_request"
    )
    assert chatwoot.toggled == [(70, "open")]
    (write,) = chatwoot.writes
    assert write["ai_handoff_reason"] == "help_request"
    assert write["ai_handoff_at"].endswith("+00:00")


async def test_first_write_wins(stamp_on):
    chatwoot = _Chatwoot(existing={"ai_handoff_reason": "negative_sentiment"})
    await orchestrator._handoff_to_human_via_chatwoot(70, chatwoot, "", reason_code="help_request")
    assert chatwoot.writes == []


async def test_an_operator_value_is_never_overwritten(stamp_on):
    chatwoot = _Chatwoot(existing={"ai_handoff_reason": "Operator: VIP customer"})
    await ai_handoff_reason.stamp_handoff_reason(70, "uncertain", chatwoot)
    assert chatwoot.writes == []


async def test_flag_off_writes_nothing(stamp_off):
    chatwoot = _Chatwoot()
    await orchestrator._handoff_to_human_via_chatwoot(70, chatwoot, "", reason_code="help_request")
    assert chatwoot.toggled == [(70, "open")]  # the handoff itself is unchanged
    assert chatwoot.writes == []


async def test_a_handoff_without_a_reason_code_writes_nothing(stamp_on):
    chatwoot = _Chatwoot()
    await orchestrator._handoff_to_human_via_chatwoot(70, chatwoot, "")
    assert chatwoot.writes == []


async def test_a_failed_stamp_never_raises_and_never_blocks_the_handoff(stamp_on):
    chatwoot = _Chatwoot(fail=True)
    await orchestrator._handoff_to_human_via_chatwoot(70, chatwoot, "", reason_code="keyword")
    assert chatwoot.toggled == [(70, "open")]


# --- a Gemini outage is not "the model chose no action" -----------------------


class _FakeModels:
    def __init__(self, responses):
        self._responses = list(responses)

    def generate_content(self, **kwargs):  # noqa: ARG002
        nxt = self._responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


class _FakeGenai:
    def __init__(self, responses):
        self.models = _FakeModels(responses)


async def test_a_gemini_outage_is_stamped_ai_unavailable():
    decision = await gemini.decide(
        "sys", "ctx", client=_FakeGenai([RuntimeError("503"), RuntimeError("503")])
    )
    assert decision.action == "handoff_to_human"
    assert (
        ai_handoff_reason.reason_for_decision(decision.action, decision.args.get("reason"))
        == "ai_unavailable"
    )


async def test_a_model_that_answers_without_a_tool_is_still_model_no_action():
    from types import SimpleNamespace

    text_only = SimpleNamespace(candidates=[], text="I am not sure", usage_metadata=None)
    decision = await gemini.decide("sys", "ctx", client=_FakeGenai([text_only]))
    assert (
        ai_handoff_reason.reason_for_decision(decision.action, decision.args.get("reason"))
        == "model_no_action"
    )


def test_the_outage_reason_matches_the_gemini_module():
    assert ai_handoff_reason._UNAVAILABLE_REASON == gemini._HANDOFF_UNAVAILABLE_REASON
    assert ai_handoff_reason._NO_ACTION_REASON == gemini._HANDOFF_NO_ACTION_REASON


# --- the acknowledgement is tagged so draft acceptance can skip it --------------


class _RecordingChatwoot(_Chatwoot):
    def __init__(self) -> None:
        super().__init__()
        self.posts: list[tuple[tuple, dict]] = []

    async def create_message(self, *args, **kwargs):
        self.posts.append((args, kwargs))
        return {"id": 1}


async def test_the_handoff_acknowledgement_is_tagged_while_draft_outcome_is_on(monkeypatch):
    monkeypatch.setattr(orchestrator, "get_proton_config_client", lambda: None)
    monkeypatch.setattr(get_settings(), "ai_draft_outcome_enabled", True)
    chatwoot = _RecordingChatwoot()
    await orchestrator._handoff_to_human_via_chatwoot(70, chatwoot, "Connecting you now.")
    ((args, kwargs),) = chatwoot.posts
    assert args == (70, "Connecting you now.")
    assert kwargs == {"private": False, "content_attributes": {"proton_ai_handoff": True}}


async def test_the_handoff_acknowledgement_is_unchanged_while_draft_outcome_is_off(monkeypatch):
    monkeypatch.setattr(orchestrator, "get_proton_config_client", lambda: None)
    monkeypatch.setattr(get_settings(), "ai_draft_outcome_enabled", False)
    chatwoot = _RecordingChatwoot()
    await orchestrator._handoff_to_human_via_chatwoot(70, chatwoot, "Connecting you now.")
    ((args, kwargs),) = chatwoot.posts
    assert args == (70, "Connecting you now.")
    assert kwargs == {"private": False}


# --- end to end through the chat-agent path ----------------------------------

CONVERSATION = {"id": 42, "inbox_id": 7, "status": "pending", "custom_attributes": {}}
MESSAGES = {
    "payload": [
        {
            "id": 1,
            "content": "I want to talk to a person",
            "message_type": 0,
            "private": False,
            "sender": {"id": 55, "name": "Alice"},
        }
    ]
}


def _bot_payload() -> dict:
    return {
        "event": "message_created",
        "id": 501,
        "content": "I want to talk to a person",
        "message_type": "incoming",
        "private": False,
        "conversation": {"id": 42, "status": "pending"},
        "sender": {"id": 55, "name": "Alice", "type": "contact"},
    }


def _routes(turn_json: dict | None, status: int = 200):
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/42").mock(
        return_value=httpx.Response(200, json=CONVERSATION)
    )
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/42/messages").mock(
        return_value=httpx.Response(200, json=MESSAGES)
    )
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/inboxes/7").mock(
        return_value=httpx.Response(200, json={"id": 7, "channel_type": "Channel::Api"})
    )
    respx.get(f"{PROTON}/kb/inboxes").mock(
        return_value=httpx.Response(
            200, json={"inboxes": [{"inbox_id": 7, "name": "i", "mode": "suggest"}]}
        )
    )
    respx.get(f"{PROTON}/kb/settings").mock(
        return_value=httpx.Response(
            200, json={"settings": {"debounce_seconds": {"value": 0.0, "source": "t"}}}
        )
    )
    respx.post(f"{PROTON}/chat/turn").mock(
        return_value=httpx.Response(status, json=turn_json or {})
    )
    respx.post(f"{PROTON}/routing/assign").mock(return_value=httpx.Response(200, json={}))
    respx.post(f"{CHATWOOT}/api/v1/accounts/1/conversations/42/messages").mock(
        return_value=httpx.Response(200, json={"id": 999})
    )
    respx.post(f"{CHATWOOT}/api/v1/accounts/1/conversations/42/toggle_status").mock(
        return_value=httpx.Response(200, json={"success": True})
    )
    return respx.post(f"{CHATWOOT}/api/v1/accounts/1/conversations/42/custom_attributes").mock(
        return_value=httpx.Response(200, json={})
    )


async def _run_bot(monkeypatch, flag: bool):
    monkeypatch.setattr(orchestrator, "DEBOUNCE_SECONDS", 0)
    orchestrator._pending_tasks.clear()
    settings = get_settings()
    monkeypatch.setattr(settings, "chat_agent_enabled", True)
    monkeypatch.setattr(settings, "ai_handoff_reason_stamp_enabled", flag)
    inner = httpx.AsyncClient(base_url=PROTON, headers={"x-api-key": "k"})
    proton = ProtonConfigClient(base_url=PROTON, api_key="k", client=inner, ttl=0.0)
    monkeypatch.setattr(orchestrator, "get_proton_config_client", lambda: proton)
    task = await orchestrator.handle_bot_event(_bot_payload())
    assert task is not None
    await task
    await inner.aclose()
    orchestrator._pending_tasks.clear()


@respx.mock
async def test_the_chat_agent_handoff_reason_is_stamped(monkeypatch):
    stamp = _routes(
        {
            "reply": None,
            "handoff": {"reason": "help_request", "language": "en"},
            "products": [],
            "forwarded_to_agent": False,
        }
    )
    await _run_bot(monkeypatch, flag=True)
    assert stamp.call_count == 1
    body = json.loads(stamp.calls.last.request.content)["custom_attributes"]
    assert body["ai_handoff_reason"] == "help_request"


@respx.mock
async def test_a_backend_failure_is_stamped_as_ai_unavailable(monkeypatch):
    stamp = _routes({"error": "boom"}, status=500)
    await _run_bot(monkeypatch, flag=True)
    body = json.loads(stamp.calls.last.request.content)["custom_attributes"]
    assert body["ai_handoff_reason"] == "ai_unavailable"


@respx.mock
async def test_a_case_already_with_a_human_stamps_nothing(monkeypatch):
    stamp = _routes(
        {"reply": None, "handoff": None, "products": [], "forwarded_to_agent": True}
    )
    await _run_bot(monkeypatch, flag=True)
    assert stamp.call_count == 0


@respx.mock
async def test_flag_off_the_chat_agent_handoff_writes_nothing(monkeypatch):
    stamp = _routes(
        {
            "reply": None,
            "handoff": {"reason": "help_request", "language": "en"},
            "products": [],
            "forwarded_to_agent": False,
        }
    )
    await _run_bot(monkeypatch, flag=False)
    assert stamp.call_count == 0


# --- a human escalation ------------------------------------------------------

SECRET = "test-chatwoot-webhook-secret"


def _sign(body: bytes) -> dict:
    ts = str(int(time.time()))
    mac = hmac.new(SECRET.encode(), f"{ts}.".encode() + body, hashlib.sha256)
    return {
        "X-Chatwoot-Signature": f"sha256={mac.hexdigest()}",
        "X-Chatwoot-Timestamp": ts,
        "Content-Type": "application/json",
    }


async def test_a_human_escalation_stamps_no_ai_reason(monkeypatch, stamp_on):
    """An agent adding `escalate` / `dealer_<slug>` is a human escalation: the
    conversation_updated handlers run, and none of them writes an AI reason."""
    from app.main import create_app

    chatwoot = _Chatwoot()
    monkeypatch.setattr(sync, "get_chatwoot_client", lambda: chatwoot)
    monkeypatch.setattr(sync, "get_proton_config_client", lambda: None)
    payload = {
        "event": "conversation_updated",
        "id": 77,
        "status": "open",
        "labels": ["escalate", "dealer_kl"],
        "custom_attributes": {},
        "meta": {"assignee": {"id": 9, "name": "Ani"}},
    }
    body = json.dumps(payload).encode()
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://t") as c:
        r = await c.post("/webhooks/chatwoot", content=body, headers=_sign(body))
    assert r.status_code == 200
    assert chatwoot.writes, "the dealer stamp should still have been written"
    assert not any("ai_handoff_reason" in w or "ai_handoff_at" in w for w in chatwoot.writes)

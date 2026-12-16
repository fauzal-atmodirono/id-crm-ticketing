"""Task 29 -- the TEMP_CLOSED case state and its free-text reason.

The fork's "Temp close" action PATCHes `/cases/{id}/fields` with
`case_state=TEMP_CLOSED` and `temp_close_reason=<text>`; both are Chatwoot
conversation custom attributes. Two things must hold: the write is accepted
only with a reason, and Chatwoot's own status webhook (which fires on every
snooze/resolve and writes a status-derived `case_state`) must not silently
overwrite a temp close the agent just recorded.
"""

from __future__ import annotations

import pytest

from chatbot.features.chat.adapters.audit_log import InMemoryAuditLog
from chatbot.features.chat.router import ChatRouter
from chatbot.features.chat.schemas import ChatwootWebhookPayload
from chatbot.features.chat.test_case_fields_router import HEADERS, _Chatwoot, _client
from chatbot.features.chat.test_case_state_temp_closed import _FakeTicketing
from chatbot.platform.config import Settings


@pytest.mark.asyncio
async def test_temp_close_writes_TEMP_CLOSED(tmp_path, respx_mock):
    client, cw = await _client(tmp_path, respx_mock, "tc_write")
    res = client.patch(
        "/cases/42/fields",
        json={"fields": {"case_state": "temp closed", "temp_close_reason": "  Awaiting  parts "}},
        headers=HEADERS,
    )
    assert res.status_code == 200, res.text
    assert cw.writes == [
        ("42", {"case_state": "TEMP_CLOSED", "temp_close_reason": "Awaiting parts"})
    ]


@pytest.mark.asyncio
async def test_temp_close_without_a_reason_in_the_same_write_is_400(tmp_path, respx_mock):
    client, cw = await _client(tmp_path, respx_mock, "tc_noreason")
    res = client.patch(
        "/cases/42/fields", json={"fields": {"case_state": "TEMP_CLOSED"}}, headers=HEADERS
    )
    assert res.status_code == 400
    assert "reason" in res.json()["detail"].lower()
    assert cw.writes == []


@pytest.mark.asyncio
async def test_a_stale_reason_on_the_case_does_not_satisfy_a_new_temp_close(tmp_path, respx_mock):
    cw = _Chatwoot({"temp_close_reason": "Awaiting parts"})
    client, _ = await _client(tmp_path, respx_mock, "tc_stale", chatwoot=cw)
    res = client.patch(
        "/cases/42/fields", json={"fields": {"case_state": "TEMP_CLOSED"}}, headers=HEADERS
    )
    assert res.status_code == 400
    assert cw.writes == []


@pytest.mark.asyncio
async def test_clearing_the_reason_in_a_temp_close_write_is_400(tmp_path, respx_mock):
    client, cw = await _client(tmp_path, respx_mock, "tc_clear")
    res = client.patch(
        "/cases/42/fields",
        json={"fields": {"case_state": "TEMP_CLOSED", "temp_close_reason": "  "}},
        headers=HEADERS,
    )
    assert res.status_code == 400
    assert cw.writes == []


@pytest.mark.asyncio
async def test_temp_close_is_audited(tmp_path, respx_mock):
    audit = InMemoryAuditLog()
    client, _ = await _client(tmp_path, respx_mock, "tc_audit", audit=audit)
    res = client.patch(
        "/cases/42/fields",
        json={"fields": {"case_state": "TEMP_CLOSED", "temp_close_reason": "Secret detail 0123456789"}},
        headers=HEADERS,
    )
    assert res.status_code == 200, res.text
    entries = await audit.list_for_ticket("42")
    assert [(e.event_type, e.to_state) for e in entries] == [("status_change", "TEMP_CLOSED")]
    assert entries[0].actor_user_id == 10
    assert "Secret detail" not in (entries[0].remark or "")


@pytest.mark.asyncio
async def test_a_refused_temp_close_is_not_audited(tmp_path, respx_mock):
    audit = InMemoryAuditLog()
    client, _ = await _client(tmp_path, respx_mock, "tc_audit_refused", audit=audit)
    client.patch("/cases/42/fields", json={"fields": {"case_state": "TEMP_CLOSED"}}, headers=HEADERS)
    assert await audit.list_for_ticket("42") == []


def _router(ticketing: _FakeTicketing) -> ChatRouter:
    class _Orchestrator:
        _settings = Settings(_env_file=None, chatwoot_webhook_secret="")
        _ticketing_port = ticketing

    router = ChatRouter.__new__(ChatRouter)
    router.orchestrator = _Orchestrator()  # type: ignore[assignment]
    router._audit_log = InMemoryAuditLog()
    router._handoff_bridge = None
    router._human_agent_bridge = None
    router._twilio_adapter = None
    return router


def _status(conv_id: int, status: str) -> ChatwootWebhookPayload:
    return ChatwootWebhookPayload.model_validate(
        {
            "event": "conversation_status_changed",
            "message_type": "outgoing",
            "private": False,
            "content": None,
            "conversation": {"id": conv_id, "status": status, "inbox_id": 0},
            "sender": {"name": "Agen1", "email": None},
        }
    )


async def test_a_snooze_does_not_overwrite_a_recorded_temp_close() -> None:
    ticketing = _FakeTicketing()
    ticketing._custom_attrs["77"] = {"case_state": "TEMP_CLOSED", "temp_close_reason": "parts"}
    await _router(ticketing)._log_status_transition("77", _status(77, "snoozed"))
    assert ticketing._custom_attrs["77"]["case_state"] == "TEMP_CLOSED"


async def test_resolving_a_temp_closed_case_still_makes_it_solved() -> None:
    ticketing = _FakeTicketing()
    ticketing._custom_attrs["77"] = {"case_state": "TEMP_CLOSED", "temp_close_reason": "parts"}
    await _router(ticketing)._log_status_transition("77", _status(77, "resolved"))
    assert ticketing._custom_attrs["77"]["case_state"] == "SOLVED"


async def test_a_guarded_snooze_writes_no_WIP_audit_entry() -> None:
    ticketing = _FakeTicketing()
    ticketing._custom_attrs["77"] = {"case_state": "TEMP_CLOSED", "temp_close_reason": "parts"}
    router = _router(ticketing)
    await router._log_status_transition("77", _status(77, "snoozed"))
    assert await router._audit_log.list_for_ticket("77") == []

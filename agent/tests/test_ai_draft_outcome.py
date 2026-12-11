"""Task 33 (RFP 4.56-5): suggest-mode draft acceptance.

In suggest mode the AI posts its reply as a private "Suggested reply" note and
a human sends the real one. On the human's FIRST public reply after a draft the
two are compared: `as_is` (equal once whitespace, case and Markdown emphasis are
normalised), `edited` (word similarity >= AI_DRAFT_EDITED_MIN_SIMILARITY) or
`discarded`. A case resolved with no human reply after the draft is
`discarded`. The outcome, a rounded similarity and the judged draft's message
id are stamped on the conversation; a draft is judged once.

Read-only towards the customer: nothing is ever posted.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.services import ai_draft_outcome, orchestrator

DRAFT_TEXT = "Your **service** is due at 10,000 km. Please book at any Proton centre."


def _incoming(mid: int, text: str = "When is my service due?") -> dict:
    return {"id": mid, "content": text, "message_type": 0, "private": False,
            "sender_type": "Contact"}


def _draft(mid: int, text: str = DRAFT_TEXT) -> dict:
    return {"id": mid, "content": f"{ai_draft_outcome.SUGGESTED_REPLY_PREFIX}{text}",
            "message_type": 1, "private": True, "sender_type": "User"}


def _reply(mid: int, text: str, **extra) -> dict:
    return {"id": mid, "content": text, "message_type": 1, "private": False,
            "sender_type": "User", **extra}


def _event(mid: int, text: str, **extra) -> dict:
    return {
        "event": "message_created",
        "id": mid,
        "content": text,
        "message_type": "outgoing",
        "private": False,
        "conversation": {"id": 42, "status": "open"},
        "sender": {"id": 9, "name": "Ani", "type": "user"},
        **extra,
    }


def _resolved() -> dict:
    return {"event": "conversation_status_changed", "id": 42, "status": "resolved"}


class _Chatwoot:
    def __init__(self, messages: list[dict], existing: dict | None = None, fail=False):
        self._messages = messages
        self._existing = existing or {}
        self._fail = fail
        self.writes: list[dict] = []
        self.read_messages = 0

    async def get_messages(self, conversation_id, before=None):  # noqa: ARG002
        self.read_messages += 1
        if self._fail:
            raise RuntimeError("chatwoot down")
        return {"payload": list(self._messages)}

    async def get_conversation(self, conversation_id):
        return {"id": conversation_id, "custom_attributes": dict(self._existing)}

    async def set_custom_attributes(self, conversation_id, attrs):  # noqa: ARG002
        self.writes.append(dict(attrs))

    async def create_message(self, *args, **kwargs):
        raise AssertionError("draft acceptance must never post a message")

    async def toggle_status(self, *args, **kwargs):
        raise AssertionError("draft acceptance must never change a status")


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(get_settings(), "ai_draft_outcome_enabled", True)
    monkeypatch.setattr(get_settings(), "ai_draft_edited_min_similarity", 0.6)


def _wire(monkeypatch, chatwoot):
    monkeypatch.setattr(ai_draft_outcome, "get_chatwoot_client", lambda: chatwoot)


# --- comparison ---------------------------------------------------------------


def test_normalising_ignores_whitespace_case_and_markdown_emphasis():
    a = ai_draft_outcome.normalise("Your  **Service** is\n due  _now_.")
    b = ai_draft_outcome.normalise("your service is due now.")
    assert a == b


def test_similarity_is_word_level():
    assert ai_draft_outcome.similarity("a b c d", "a b c d") == 1.0
    # Half the draft kept: still recognisably the draft.
    assert ai_draft_outcome.similarity("one two three four", "one two") == pytest.approx(2 / 3)
    assert ai_draft_outcome.similarity("one two three four", "five six seven") == 0.0


def test_the_orchestrator_note_carries_the_marker_this_module_looks_for():
    assert ai_draft_outcome.SUGGESTED_REPLY_PREFIX == "🤖 Suggested reply:\n\n"
    assert orchestrator.SUGGESTED_REPLY_PREFIX is ai_draft_outcome.SUGGESTED_REPLY_PREFIX


# --- the human's first reply ----------------------------------------------------


async def test_draft_sent_as_is(monkeypatch, on):
    sent = "Your service is due at 10,000 km.  Please book at any Proton centre."
    chatwoot = _Chatwoot([_incoming(1), _draft(2), _reply(3, sent)])
    _wire(monkeypatch, chatwoot)
    await ai_draft_outcome.maybe_record_draft_outcome(_event(3, sent))
    assert chatwoot.writes == [
        {"ai_draft_outcome": "as_is", "ai_draft_similarity": 1.0, "ai_draft_message_id": 2}
    ]


async def test_draft_edited(monkeypatch, on):
    sent = (
        "Hi Alice! Your service is due at 10,000 km. Please book at any Proton "
        "centre near you. Thank you."
    )
    chatwoot = _Chatwoot([_incoming(1), _draft(2), _reply(3, sent)])
    _wire(monkeypatch, chatwoot)
    await ai_draft_outcome.maybe_record_draft_outcome(_event(3, sent))
    (write,) = chatwoot.writes
    assert write["ai_draft_outcome"] == "edited"
    assert 0.6 <= write["ai_draft_similarity"] < 1.0
    assert write["ai_draft_similarity"] == round(write["ai_draft_similarity"], 2)


async def test_draft_discarded_by_a_different_reply(monkeypatch, on):
    sent = "Let me check with the workshop and come back to you tomorrow."
    chatwoot = _Chatwoot([_incoming(1), _draft(2), _reply(3, sent)])
    _wire(monkeypatch, chatwoot)
    await ai_draft_outcome.maybe_record_draft_outcome(_event(3, sent))
    (write,) = chatwoot.writes
    assert write["ai_draft_outcome"] == "discarded"
    assert write["ai_draft_similarity"] < 0.6


async def test_the_threshold_comes_from_settings(monkeypatch, on):
    monkeypatch.setattr(get_settings(), "ai_draft_edited_min_similarity", 0.95)
    sent = "Hi Alice! Your service is due at 10,000 km. Please book at any Proton centre."
    chatwoot = _Chatwoot([_draft(2), _reply(3, sent)])
    _wire(monkeypatch, chatwoot)
    await ai_draft_outcome.maybe_record_draft_outcome(_event(3, sent))
    assert chatwoot.writes[0]["ai_draft_outcome"] == "discarded"


async def test_only_the_first_reply_after_a_draft_is_judged(monkeypatch, on):
    chatwoot = _Chatwoot([_draft(2), _reply(3, "Checking now."), _reply(4, DRAFT_TEXT)])
    _wire(monkeypatch, chatwoot)
    await ai_draft_outcome.maybe_record_draft_outcome(_event(4, DRAFT_TEXT))
    assert chatwoot.writes == []


async def test_draft_outcome_is_written_once(monkeypatch, on):
    chatwoot = _Chatwoot(
        [_draft(2), _reply(3, DRAFT_TEXT)],
        existing={"ai_draft_outcome": "as_is", "ai_draft_message_id": 2},
    )
    _wire(monkeypatch, chatwoot)
    await ai_draft_outcome.maybe_record_draft_outcome(_event(3, DRAFT_TEXT))  # redelivery
    await ai_draft_outcome.maybe_record_discarded_draft(_resolved())
    assert chatwoot.writes == []


async def test_a_newer_draft_is_judged_on_its_own(monkeypatch, on):
    chatwoot = _Chatwoot(
        [_draft(2), _reply(3, DRAFT_TEXT), _incoming(4), _draft(5, "Totally new answer."),
         _reply(6, "Something else entirely, sorry.")],
        existing={"ai_draft_outcome": "as_is", "ai_draft_message_id": 2},
    )
    _wire(monkeypatch, chatwoot)
    await ai_draft_outcome.maybe_record_draft_outcome(
        _event(6, "Something else entirely, sorry.")
    )
    (write,) = chatwoot.writes
    assert write["ai_draft_message_id"] == 5
    assert write["ai_draft_outcome"] == "discarded"


async def test_a_reply_with_no_draft_before_it_writes_nothing(monkeypatch, on):
    chatwoot = _Chatwoot([_incoming(1), _reply(3, "Hello!"), _draft(4)])
    _wire(monkeypatch, chatwoot)
    await ai_draft_outcome.maybe_record_draft_outcome(_event(3, "Hello!"))
    assert chatwoot.writes == []


@pytest.mark.parametrize(
    "event",
    [
        _event(3, DRAFT_TEXT, private=True),  # a private note
        _event(3, DRAFT_TEXT, message_type="incoming"),  # the customer
        _event(3, DRAFT_TEXT, sender={"id": 1, "type": "agent_bot"}),  # the bot
        _event(3, DRAFT_TEXT, content_attributes={"proton_lifecycle": True}),  # our notice
    ],
)
async def test_only_a_human_public_reply_is_judged(monkeypatch, on, event):
    chatwoot = _Chatwoot([_draft(2), _reply(3, DRAFT_TEXT)])
    _wire(monkeypatch, chatwoot)
    await ai_draft_outcome.maybe_record_draft_outcome(event)
    assert chatwoot.writes == []
    assert chatwoot.read_messages == 0


async def test_bot_and_lifecycle_messages_in_between_do_not_count_as_the_reply(monkeypatch, on):
    chatwoot = _Chatwoot(
        [
            _draft(2),
            _reply(3, "Are you still there?", content_attributes={"proton_lifecycle": True}),
            {**_reply(4, "auto"), "sender_type": "AgentBot"},
            _reply(5, DRAFT_TEXT),
        ]
    )
    _wire(monkeypatch, chatwoot)
    await ai_draft_outcome.maybe_record_draft_outcome(_event(5, DRAFT_TEXT))
    assert chatwoot.writes[0]["ai_draft_outcome"] == "as_is"


async def test_a_stale_reply_for_an_older_draft_does_not_overwrite_a_newer_stamp(
    monkeypatch, on
):
    """A late webhook for the reply to draft 2 arrives after draft 5 was already
    judged: message ids are monotonic, so the older draft is never re-judged."""
    chatwoot = _Chatwoot(
        [_draft(2), _reply(3, "Checking now."), _incoming(4), _draft(5), _reply(6, DRAFT_TEXT)],
        existing={"ai_draft_outcome": "as_is", "ai_draft_message_id": 5},
    )
    _wire(monkeypatch, chatwoot)
    await ai_draft_outcome.maybe_record_draft_outcome(_event(3, "Checking now."))
    assert chatwoot.writes == []


async def test_the_ai_handoff_acknowledgement_is_not_the_human_reply(monkeypatch, on):
    ack = {"content_attributes": {ai_draft_outcome.AI_HANDOFF_ACK_MARKER: True}}
    chatwoot = _Chatwoot(
        [_draft(2), _reply(3, "Connecting you to an agent.", **ack), _reply(4, DRAFT_TEXT)]
    )
    _wire(monkeypatch, chatwoot)
    # The acknowledgement itself is not judged ...
    await ai_draft_outcome.maybe_record_draft_outcome(
        _event(3, "Connecting you to an agent.", **ack)
    )
    assert chatwoot.writes == []
    # ... and does not stand between the draft and the human's real reply.
    await ai_draft_outcome.maybe_record_draft_outcome(_event(4, DRAFT_TEXT))
    assert chatwoot.writes[0]["ai_draft_outcome"] == "as_is"


async def test_a_resolve_after_only_the_handoff_acknowledgement_is_a_discard(monkeypatch, on):
    ack = {"content_attributes": {ai_draft_outcome.AI_HANDOFF_ACK_MARKER: True}}
    chatwoot = _Chatwoot([_draft(2), _reply(3, "Connecting you to an agent.", **ack)])
    _wire(monkeypatch, chatwoot)
    await ai_draft_outcome.maybe_record_discarded_draft(_resolved())
    assert chatwoot.writes[0]["ai_draft_outcome"] == "discarded"


# --- resolve ------------------------------------------------------------------------


async def test_draft_discarded_at_resolve(monkeypatch, on):
    chatwoot = _Chatwoot([_incoming(1), _draft(2)])
    _wire(monkeypatch, chatwoot)
    await ai_draft_outcome.maybe_record_discarded_draft(_resolved())
    assert chatwoot.writes == [
        {"ai_draft_outcome": "discarded", "ai_draft_similarity": None, "ai_draft_message_id": 2}
    ]


async def test_resolve_after_a_human_reply_writes_nothing(monkeypatch, on):
    chatwoot = _Chatwoot([_draft(2), _reply(3, "Done, thanks.")])
    _wire(monkeypatch, chatwoot)
    await ai_draft_outcome.maybe_record_discarded_draft(_resolved())
    assert chatwoot.writes == []


async def test_a_status_other_than_resolved_writes_nothing(monkeypatch, on):
    chatwoot = _Chatwoot([_draft(2)])
    _wire(monkeypatch, chatwoot)
    await ai_draft_outcome.maybe_record_discarded_draft({**_resolved(), "status": "open"})
    assert chatwoot.writes == []
    assert chatwoot.read_messages == 0


# --- flag, failure ---------------------------------------------------------------


async def test_flag_off_writes_nothing(monkeypatch):
    monkeypatch.setattr(get_settings(), "ai_draft_outcome_enabled", False)
    chatwoot = _Chatwoot([_draft(2), _reply(3, DRAFT_TEXT)])
    _wire(monkeypatch, chatwoot)
    await ai_draft_outcome.maybe_record_draft_outcome(_event(3, DRAFT_TEXT))
    await ai_draft_outcome.maybe_record_discarded_draft(_resolved())
    assert chatwoot.writes == []
    assert chatwoot.read_messages == 0


async def test_a_chatwoot_failure_never_raises(monkeypatch, on):
    chatwoot = _Chatwoot([], fail=True)
    _wire(monkeypatch, chatwoot)
    await ai_draft_outcome.maybe_record_draft_outcome(_event(3, DRAFT_TEXT))
    await ai_draft_outcome.maybe_record_discarded_draft(_resolved())
    assert chatwoot.writes == []


# --- webhook wiring -----------------------------------------------------------------

SECRET = "test-chatwoot-webhook-secret"


def _sign(body: bytes) -> dict:
    ts = str(int(time.time()))
    mac = hmac.new(SECRET.encode(), f"{ts}.".encode() + body, hashlib.sha256)
    return {
        "X-Chatwoot-Signature": f"sha256={mac.hexdigest()}",
        "X-Chatwoot-Timestamp": ts,
        "Content-Type": "application/json",
    }


async def _post(payload: dict) -> int:
    from app.main import create_app

    body = json.dumps(payload).encode()
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://t") as c:
        r = await c.post("/webhooks/chatwoot", content=body, headers=_sign(body))
    return r.status_code


@pytest.mark.parametrize("flag", [True, False])
async def test_the_webhook_dispatches_both_handlers_only_when_on(monkeypatch, flag):
    monkeypatch.setattr(get_settings(), "ai_draft_outcome_enabled", flag)
    seen: list[str] = []

    async def _reply_handler(payload):
        seen.append("reply")

    async def _resolve_handler(payload):
        seen.append("resolve")

    monkeypatch.setattr(ai_draft_outcome, "maybe_record_draft_outcome", _reply_handler)
    monkeypatch.setattr(ai_draft_outcome, "maybe_record_discarded_draft", _resolve_handler)
    assert await _post(_event(3, DRAFT_TEXT)) == 200
    assert await _post(_resolved()) == 200
    assert seen == (["reply", "resolve"] if flag else [])

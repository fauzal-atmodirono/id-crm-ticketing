"""The agent asks the backend to forward a reply that left people out.

The backend decides who was left out (it knows who the email went to); the
agent only reports the reply once, within a cap, and never for a forward that
came back.
"""

import json

import httpx
import pytest
import respx

from app.clients.deps import get_proton_config_client
from app.config import get_settings
from app.services import escalation_replies
from tests.test_escalation_reply_linking import (
    CHATWOOT,
    PROTON,
    _enable,
    _payload,
    _stub_chatwoot,
)

_FORWARD = "Forwarded by Proton CRM because the reply did not include you. Please reply all."


def _on(monkeypatch, *, forward=True, team=True):
    _enable(monkeypatch)
    monkeypatch.setattr(get_settings(), "team_reply_enabled", team)
    monkeypatch.setattr(get_settings(), "team_reply_forward_enabled", forward)


def _stub_forward():
    return respx.post(f"{PROTON}/escalation/forward-reply/42").mock(
        return_value=httpx.Response(200, json={"forwarded": [], "reason": "x"})
    )


def _with_id(mid, **kw):
    payload = _payload(**kw)
    payload["id"] = mid
    return payload


@respx.mock
async def test_forward_requested_with_reply_addresses(monkeypatch):
    _on(monkeypatch)
    _stub_chatwoot()
    forward = _stub_forward()

    await escalation_replies.maybe_link_escalation_reply(_payload())

    assert json.loads(forward.calls.last.request.read()) == {
        "message_id": 900,
        "sender": "a@test",
        "to": ["support+case42@test"],
        "cc": [],
        "subject": "Re: [CASE-42] x",
        "text": "We fixed it.",
    }
    get_proton_config_client.cache_clear()


@respx.mock
async def test_forward_sent_once_per_reply(monkeypatch):
    _on(monkeypatch)
    _stub_chatwoot()
    forward = _stub_forward()

    await escalation_replies.maybe_link_escalation_reply(_payload())
    await escalation_replies.maybe_link_escalation_reply(_payload())

    assert forward.call_count == 1
    get_proton_config_client.cache_clear()


@respx.mock
async def test_forward_capped_per_case(monkeypatch):
    _on(monkeypatch)
    _stub_chatwoot()
    forward = _stub_forward()

    for mid in range(901, 907):
        await escalation_replies.maybe_link_escalation_reply(_with_id(mid))

    assert forward.call_count == 5
    get_proton_config_client.cache_clear()


@respx.mock
async def test_customer_reply_never_forwarded(monkeypatch):
    _on(monkeypatch)
    _stub_chatwoot()
    forward = _stub_forward()

    await escalation_replies.maybe_link_escalation_reply(_payload(sender="customer@test"))

    assert not forward.called
    get_proton_config_client.cache_clear()


@respx.mock
async def test_auto_reply_not_forwarded(monkeypatch):
    _on(monkeypatch)
    _stub_chatwoot()
    forward = _stub_forward()
    payload = _payload()
    payload["content_attributes"]["email"]["subject"] = "Automatic reply: [CASE-42] x"

    await escalation_replies.maybe_link_escalation_reply(payload)

    assert not forward.called
    get_proton_config_client.cache_clear()


@respx.mock
async def test_auto_reply_on_stamped_case_posts_nothing(monkeypatch):
    """Repeated out-of-office replies must not pile notes onto a case that
    already has a real reply (TEAM_REPLY_ENABLED links every reply)."""
    _on(monkeypatch)
    messages = _stub_chatwoot(conv_attrs={"escalation_replied_at": "2026-08-06T00:00:00+00:00"})
    forward = _stub_forward()
    payload = _payload()
    payload["content_attributes"]["email"]["subject"] = "Automatic reply: [CASE-42] x"

    await escalation_replies.maybe_link_escalation_reply(payload)

    assert not messages.called
    assert not forward.called
    get_proton_config_client.cache_clear()


@respx.mock
async def test_auto_reply_on_unstamped_case_still_noted(monkeypatch):
    _on(monkeypatch)
    messages = _stub_chatwoot()
    payload = _payload()
    payload["content_attributes"]["email"]["subject"] = "Automatic reply: [CASE-42] x"

    await escalation_replies.maybe_link_escalation_reply(payload)

    assert messages.called
    assert json.loads(messages.calls.last.request.read())["content"].startswith("Automatic reply")
    get_proton_config_client.cache_clear()


@respx.mock
async def test_unknown_sender_not_forwarded(monkeypatch):
    _on(monkeypatch)
    _stub_chatwoot()
    forward = _stub_forward()

    await escalation_replies.maybe_link_escalation_reply(_payload(sender="stranger@else.test"))

    assert not forward.called
    get_proton_config_client.cache_clear()


@respx.mock(assert_all_called=False)
async def test_outgoing_note_echo_does_nothing(monkeypatch):
    _on(monkeypatch)
    payload = _payload(message_type="outgoing")
    payload["private"] = True
    payload["content"] = "[To dealer & team]\nFrom: Yuda\nRecipients: a@test\n\nhi"

    await escalation_replies.maybe_link_escalation_reply(payload)

    assert respx.calls.call_count == 0
    get_proton_config_client.cache_clear()


@respx.mock
async def test_forward_copy_coming_back_is_not_forwarded_again(monkeypatch):
    _on(monkeypatch)
    messages = _stub_chatwoot()
    forward = _stub_forward()
    payload = _payload()
    payload["content"] = f"{_FORWARD}\n\nFrom: pj@d.test\nTo: x\n\nWe fixed it."

    await escalation_replies.maybe_link_escalation_reply(payload)

    assert messages.called
    assert not forward.called
    get_proton_config_client.cache_clear()


@pytest.mark.parametrize("flag", ["team_reply_enabled", "team_reply_forward_enabled"])
@respx.mock
async def test_forward_off_when_either_flag_off(monkeypatch, flag):
    _on(monkeypatch)
    monkeypatch.setattr(get_settings(), flag, False)
    _stub_chatwoot()
    forward = _stub_forward()

    await escalation_replies.maybe_link_escalation_reply(_payload())

    assert not forward.called
    get_proton_config_client.cache_clear()


def test_banner_matches_backend():
    assert escalation_replies.FORWARD_BANNER == _FORWARD


def test_forward_setting_default_off(monkeypatch):
    from app.config import Settings

    monkeypatch.delenv("TEAM_REPLY_FORWARD_ENABLED", raising=False)
    assert Settings().team_reply_forward_enabled is False


@respx.mock
async def test_forward_failure_never_breaks_linking(monkeypatch):
    _on(monkeypatch)
    _stub_chatwoot()
    respx.post(f"{PROTON}/escalation/forward-reply/42").mock(return_value=httpx.Response(500))

    await escalation_replies.maybe_link_escalation_reply(_payload())

    posted = [
        c for c in respx.calls if c.request.url.path.endswith("/conversations/42/custom_attributes")
    ]
    assert posted
    get_proton_config_client.cache_clear()


def _notes():
    return [
        c
        for c in respx.calls
        if c.request.url.path.endswith("/conversations/42/messages")
        and b"forward it by hand" in c.request.read()
    ]


@respx.mock
async def test_backend_down_releases_claim_and_notes(monkeypatch):
    from app.services.dedupe import claim_delivery

    _on(monkeypatch)
    _stub_chatwoot()
    respx.post(f"{PROTON}/escalation/forward-reply/42").mock(return_value=httpx.Response(502))

    await escalation_replies.maybe_link_escalation_reply(_payload())

    notes = _notes()
    assert len(notes) == 1
    assert b"a@test" in notes[0].request.read()
    # claim was released, so this claim succeeds (a redelivery would retry)
    assert await claim_delivery("reply-forward:900", "t") is True
    get_proton_config_client.cache_clear()


@respx.mock
async def test_cap_hit_posts_note(monkeypatch):
    _on(monkeypatch)
    _stub_chatwoot()
    _stub_forward()

    for mid in range(901, 907):
        await escalation_replies.maybe_link_escalation_reply(_with_id(mid))

    assert len(_notes()) == 1
    get_proton_config_client.cache_clear()


@respx.mock
async def test_oversize_inputs_clamped(monkeypatch):
    _on(monkeypatch)
    _stub_chatwoot()
    forward = _stub_forward()
    payload = _payload()
    payload["content"] = "x" * 30000
    email = payload["content_attributes"]["email"]
    email["subject"] = "Re: [CASE-42] " + "s" * 600
    email["to"] = ["support+case42@test"] + [f"u{i}@test" for i in range(80)]
    email["cc"] = [f"c{i}@test" for i in range(80)]

    await escalation_replies.maybe_link_escalation_reply(payload)

    body = json.loads(forward.calls.last.request.read())
    assert len(body["subject"]) == 500
    assert len(body["text"]) <= 20000
    assert len(body["to"]) == 50 and len(body["cc"]) == 50
    get_proton_config_client.cache_clear()


_ = CHATWOOT

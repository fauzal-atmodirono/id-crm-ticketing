"""Phase 2 team reply: dealer replies are marked, and every reply is linked.

With TEAM_REPLY_ENABLED the dealer's reply is a marked private note (the
grammar in ``contracts/case_note_markers.json``) and a second reply is linked
too; the stamp, label, acknowledgement and AI draft stay first-reply only.
"""

import json
from pathlib import Path

import httpx
import pytest
import respx

from app.clients.deps import get_proton_config_client
from app.config import Settings, get_settings
from app.services import escalation_replies
from app.services.case_notes import build_note
from tests.test_escalation_reply_linking import (
    CHATWOOT,
    PROTON,
    _enable,
    _payload,
    _stub_chatwoot,
)

GOLDEN = json.loads(
    (Path(__file__).resolve().parents[2] / "contracts" / "case_note_markers.json").read_text(
        encoding="utf-8"
    )
)
_ATTR = "escalation_replied_at"


def _team(monkeypatch, *, marker="first_line"):
    _enable(monkeypatch)
    monkeypatch.setattr(get_settings(), "team_reply_enabled", True)
    monkeypatch.setattr(get_settings(), "case_note_marker", marker)


def _posts(suffix):
    return [
        json.loads(c.request.read())
        for c in respx.calls
        if c.request.method == "POST" and c.request.url.path.endswith(suffix)
    ]


@pytest.mark.parametrize("case", GOLDEN["build"], ids=lambda c: c["name"])
def test_agent_marker_matches_backend_golden(case):
    content, attrs = build_note(
        case["kind"],
        case["body"],
        sender=case["sender"],
        groups=case["groups"],
        mode=case["mode"],
    )
    assert content == case["payload"]["content"]
    assert attrs == case["payload"].get("content_attributes")


@respx.mock
async def test_dealer_reply_note_is_marked(monkeypatch):
    _team(monkeypatch)
    messages = _stub_chatwoot()

    await escalation_replies.maybe_link_escalation_reply(_payload())

    body = json.loads(messages.calls.last.request.read())
    assert body["content"] == "[Dealer reply]\nFrom: Komang <a@test>\n\nWe fixed it."
    assert body["private"] is True
    assert "content_attributes" not in body
    get_proton_config_client.cache_clear()


@respx.mock
async def test_dealer_reply_note_content_attributes_mode(monkeypatch):
    _team(monkeypatch, marker="content_attributes")
    messages = _stub_chatwoot()

    await escalation_replies.maybe_link_escalation_reply(_payload())

    body = json.loads(messages.calls.last.request.read())
    assert body["content"] == "From: Komang <a@test>\n\nWe fixed it."
    assert body["content_attributes"] == {"proton_kind": "dealer_reply"}
    get_proton_config_client.cache_clear()


@respx.mock
async def test_second_reply_is_linked_when_team_reply_enabled(monkeypatch):
    _team(monkeypatch)
    monkeypatch.setattr(get_settings(), "escalation_reply_draft_enabled", True)
    monkeypatch.setattr(get_settings(), "escalation_reply_acknowledgement_enabled", True)
    messages = _stub_chatwoot(conv_attrs={_ATTR: "2026-08-06T00:00:00+00:00"})
    ack = respx.post(f"{PROTON}/escalation/acknowledge").mock(
        return_value=httpx.Response(200, json={})
    )
    suggest = respx.post(f"{PROTON}/assist/suggest").mock(
        return_value=httpx.Response(200, json={})
    )

    await escalation_replies.maybe_link_escalation_reply(_payload())

    assert messages.called
    assert json.loads(messages.calls.last.request.read())["content"].startswith("[Dealer reply]")
    assert _posts("/conversations/42/custom_attributes") == []
    assert _posts("/conversations/42/labels") == []
    assert not ack.called
    assert not suggest.called
    get_proton_config_client.cache_clear()


@respx.mock
async def test_second_reply_still_skipped_with_team_reply_off(monkeypatch):
    _enable(monkeypatch)
    messages = _stub_chatwoot(conv_attrs={_ATTR: "2026-08-06T00:00:00+00:00"})

    await escalation_replies.maybe_link_escalation_reply(_payload())

    assert not messages.called
    get_proton_config_client.cache_clear()


@respx.mock
async def test_dealer_reply_note_unchanged_with_team_reply_off(monkeypatch):
    _enable(monkeypatch)
    messages = _stub_chatwoot()

    await escalation_replies.maybe_link_escalation_reply(_payload())

    body = json.loads(messages.calls.last.request.read())
    assert body["content"] == "Reply from Komang <a@test>:\n\nWe fixed it."
    assert "content_attributes" not in body
    get_proton_config_client.cache_clear()


def test_team_reply_settings_default_off(monkeypatch):
    monkeypatch.delenv("TEAM_REPLY_ENABLED", raising=False)
    monkeypatch.delenv("CASE_NOTE_MARKER", raising=False)
    s = Settings()
    assert s.team_reply_enabled is False
    assert s.case_note_marker == "first_line"

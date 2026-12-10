from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from chatbot.features.chat.escalation_content import build_content

SETTINGS = SimpleNamespace(reporting_timezone="UTC")
# 2026-12-10 09:02:00 UTC
T0 = 1765357320


def _msg(i: int, mtype: int, text: str | None, **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": i,
        "message_type": mtype,
        "content": text,
        "private": False,
        "created_at": T0 + i * 60,
        "sender": {"type": "contact", "name": "Ahmad"}
        if mtype == 0
        else {"type": "user", "name": "Yuda"},
    }
    base.update(kw)
    return base


def _conv(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": 335,
        "priority": "medium",
        "channel": "Channel::Whatsapp",
        "custom_attributes": {},
        "meta": {
            "sender": {
                "id": 7,
                "name": "[DEMO] Ahmad",
                "phone_number": "+60000000101",
                "email": "a@example.com",
            }
        },
    }
    base.update(kw)
    return base


def _fake(
    conv: dict | None, messages: list | None, contact: dict | None = None, calls: list | None = None
):
    async def request(method: str, path: str, _body: Any = None) -> Any:
        if calls is not None:
            calls.append((method, path))
        if path.startswith("/conversations/") and path.endswith("/messages"):
            if messages is None:
                return None
            return {"payload": messages}
        if path.startswith("/conversations/"):
            return conv
        if path.startswith("/contacts/"):
            return {"payload": contact} if contact is not None else None
        raise AssertionError(path)

    return request


async def _build(conv=None, messages=None, contact=None, calls=None, **kw):
    conv = conv if conv is not None else _conv()
    return await build_content(
        _fake(conv, messages if messages is not None else [], contact, calls),
        "335",
        settings=SETTINGS,
        agent_name="Yuda",
        agent_message="please call",
        **kw,
    )


async def test_transcript_skips_private_and_activity():
    msgs = [
        _msg(1, 0, "Engine light"),
        _msg(2, 1, "secret note", private=True),
        _msg(3, 2, "Yuda added escalate"),
        _msg(4, 1, "On it"),
    ]
    c = await _build(messages=msgs)
    assert [(line.sender, line.text) for line in c.transcript] == [
        ("Ahmad", "Engine light"),
        ("Yuda", "On it"),
    ]
    assert c.transcript[0].at == "10 Dec, 09:03"


async def test_bot_sender_is_proton_and_attachments():
    msgs = [
        _msg(1, 0, None, attachments=[{"file_type": "image", "content_type": "image/jpeg"}]),
        _msg(2, 0, "", attachments=[{"file_type": "file", "content_type": "application/pdf"}]),
        _msg(3, 1, "Hello", sender={"type": "agent_bot", "name": "Bot"}),
    ]
    c = await _build(messages=msgs)
    assert [(line.sender, line.text) for line in c.transcript] == [
        ("Ahmad", "sent a photo"),
        ("Ahmad", "sent a file"),
        ("Proton", "Hello"),
    ]


async def test_transcript_keeps_last_ten_oldest_first():
    msgs = [_msg(i, 0, f"m{i}") for i in range(1, 16)][::-1]  # delivered unsorted
    c = await _build(messages=msgs)
    assert [line.text for line in c.transcript] == [f"m{i}" for i in range(6, 16)]


async def test_title_is_first_incoming_single_line():
    long = "word " * 40
    msgs = [
        _msg(1, 1, "hi"),
        _msg(2, 0, "Engine\n  light\r\non", source_id="<a@b>"),
        _msg(3, 0, "second"),
    ]
    c = await _build(messages=msgs)
    assert c.title == "Engine light on"
    assert c.customer_in_reply_to == "<a@b>"
    c2 = await _build(messages=[_msg(1, 0, long)])
    assert len(c2.title) <= 100
    assert c2.title == c2.title.strip() and c2.title.endswith("word")


async def test_vehicle_prefers_conversation_attributes():
    conv = _conv(custom_attributes={"vehicle_model": "Proton X50", "vehicle_plate": "DMO1101"})
    calls: list = []
    c = await _build(
        conv=conv,
        contact={"custom_attributes": {"vehicle_model": "Saga", "vehicle_no": "ABC1"}},
        calls=calls,
    )
    assert c.vehicle == "Proton X50 · DMO 1101"
    assert c.vehicle_model == "Proton X50"
    assert not any(p.startswith("/contacts/") for _, p in calls)

    c2 = await _build(
        contact={"custom_attributes": {"vehicle_model": "Proton Saga", "vehicle_no": "wxy 77"}}
    )
    assert c2.vehicle == "Proton Saga · WXY 77"
    assert c2.vehicle_model == "Proton Saga"


async def test_demo_prefix_stripped_from_name():
    c = await _build()
    assert c.customer_name == "Ahmad"
    assert c.customer_phone == "+60000000101"
    assert c.customer_email == "a@example.com"
    assert c.priority == "Medium"
    assert c.agent_name == "Yuda" and c.agent_message == "please call"
    assert c.escalated_at is None


@pytest.mark.parametrize(
    ("conv", "expected"),
    [
        ({"channel": "Channel::Whatsapp"}, "WhatsApp"),
        (
            {"channel": "Channel::TwilioSms", "additional_attributes": {"medium": "whatsapp"}},
            "WhatsApp",
        ),
        ({"channel": "Channel::Email"}, "Email"),
        ({"channel": "Channel::FacebookPage"}, "Facebook"),
        ({"channel": "Channel::Instagram"}, "Instagram"),
        ({"channel": "Channel::Api", "custom_attributes": {"external_id": "phone-CA1"}}, "Phone"),
        ({"channel": "Channel::Api"}, None),
    ],
)
async def test_channel_names(conv, expected):
    c = await _build(conv=_conv(**conv))
    assert c.channel == expected


async def test_passed_conversation_is_not_refetched():
    calls: list = []
    await _build(conversation=_conv(custom_attributes={"vehicle_model": "X50"}), calls=calls)
    assert calls == [("GET", "/conversations/335/messages")]


async def test_chatwoot_failure_degrades():
    async def boom(*_a: Any, **_k: Any):
        raise RuntimeError("down")

    c = await build_content(boom, "335", settings=SETTINGS, agent_name="Yuda", agent_message="m")
    assert c.title == "Escalated conversation #335"
    assert c.transcript == ()
    assert c.agent_message == "m"

    async def none(*_a: Any, **_k: Any):
        return None

    c = await build_content(none, "335", settings=SETTINGS, agent_name=None, agent_message=None)
    assert c.title == "Escalated conversation #335" and c.transcript == ()


def _twilio_request(inbox: Any, calls: list):
    conv = _conv(
        channel="Channel::TwilioSms",
        meta={"channel": "Channel::TwilioSms", "sender": {}},
        inbox_id=4,
    )

    async def request(_method: str, path: str, _body: Any = None) -> Any:
        calls.append(path)
        if path.endswith("/messages"):
            return {"payload": []}
        if path.startswith("/inboxes/"):
            if isinstance(inbox, Exception):
                raise inbox
            return inbox
        return conv

    return request


@pytest.mark.parametrize(
    ("inbox", "expected"),
    [
        ({"medium": "whatsapp"}, "WhatsApp"),
        ({"medium": "sms"}, "SMS"),
        (RuntimeError("down"), "WhatsApp / SMS"),
        (None, "WhatsApp / SMS"),
        ({}, "WhatsApp / SMS"),
    ],
)
async def test_twilio_channel_reads_inbox_medium(inbox, expected):
    calls: list = []
    c = await build_content(
        _twilio_request(inbox, calls), "335", settings=SETTINGS, agent_name=None, agent_message=None
    )
    assert c.channel == expected
    assert calls.count("/inboxes/4") == 1


async def test_non_twilio_makes_no_inbox_call():
    calls: list = []
    await _build(conv=_conv(inbox_id=4), calls=calls)
    assert not any(p.startswith("/inboxes/") for _, p in calls)

"""Delivery problems: the send-failure stamp and the in-flight row field."""

from __future__ import annotations

from typing import Any

import pytest

from chatbot.features.chat.escalation_ladder import describe_in_flight
from chatbot.features.chat.escalation_notifier import EscalationNotifier
from chatbot.features.chat.pic_registry import PicRegistry
from chatbot.platform.config import Settings

ATTR = "escalation_send_failed_at"


def _settings(**kw: Any) -> Settings:
    return Settings(_env_file=None, escalation_email_enabled=True, **kw)


class _Cw:
    """Fake Chatwoot: a conversation's custom attributes, merge-written."""

    def __init__(self, attrs: dict[str, Any] | None = None, *, fail_write: bool = False,
                 fail_read: bool = False) -> None:
        self.attrs = dict(attrs or {})
        self.writes: list[dict[str, Any]] = []
        self.fail_write = fail_write
        self.fail_read = fail_read

    async def merge(self, conv_id: str, attributes: dict[str, Any]) -> None:
        if self.fail_write:
            raise RuntimeError("chatwoot down")
        self.writes.append(attributes)
        self.attrs.update(attributes)

    async def get(self, conv_id: str) -> dict[str, Any] | None:
        if self.fail_read:
            raise RuntimeError("chatwoot down")
        return {"custom_attributes": dict(self.attrs)}


def _notifier(cw: _Cw) -> EscalationNotifier:
    return EscalationNotifier(
        settings=_settings(),
        pic_registry=PicRegistry({}),
        email_sender=None,  # type: ignore[arg-type]
        twilio_adapter=None,
        chatwoot_request=cw.merge,
        chatwoot_get_conversation=cw.get,
    )


async def _fail(n: EscalationNotifier, *, ok: bool = False) -> None:
    await n._record_delivery(
        "42", leg="pic", recipients=["a@example.com"], transport="email", ok=ok, error="smtp 550"
    )


@pytest.mark.asyncio
async def test_send_failure_stamps_attribute_once() -> None:
    cw = _Cw()
    n = _notifier(cw)
    await _fail(n)
    stamped = cw.attrs[ATTR]
    assert stamped.endswith("+00:00") or stamped.endswith("Z")
    await _fail(n)
    assert cw.attrs[ATTR] == stamped
    assert len(cw.writes) == 1


@pytest.mark.asyncio
async def test_successful_send_does_not_stamp() -> None:
    cw = _Cw()
    await _fail(_notifier(cw), ok=True)
    assert cw.writes == []


@pytest.mark.asyncio
async def test_existing_stamp_is_not_overwritten() -> None:
    cw = _Cw({ATTR: "2026-01-01T00:00:00+00:00"})
    await _fail(_notifier(cw))
    assert cw.writes == []
    assert cw.attrs[ATTR] == "2026-01-01T00:00:00+00:00"


@pytest.mark.asyncio
async def test_chatwoot_failures_never_raise() -> None:
    await _fail(_notifier(_Cw(fail_write=True)))
    cw = _Cw(fail_read=True)
    await _fail(_notifier(cw))
    assert cw.writes == []


def _conv(attrs: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": 7,
        "labels": ["escalate", "dealer_acme"],
        "custom_attributes": {"escalation_notified_at": "2026-11-01T00:00:00+00:00", **attrs},
    }


@pytest.mark.asyncio
async def test_in_flight_reports_bounced_and_send_failed() -> None:
    convs = [
        _conv({"escalation_bounced_at": "2026-11-01T01:00:00+00:00"}),
        {**_conv({ATTR: "2026-11-01T01:00:00+00:00"}), "id": 8},
        {**_conv({}), "id": 9},
        {
            **_conv(
                {
                    "escalation_bounced_at": "2026-11-01T01:00:00+00:00",
                    ATTR: "2026-11-01T01:00:00+00:00",
                }
            ),
            "id": 10,
        },
    ]
    rows = await describe_in_flight(convs, settings=_settings())
    by_id = {r["conv_id"]: r["delivery_problem"] for r in rows}
    assert by_id == {"7": "bounced", "8": "send_failed", "9": None, "10": "bounced"}

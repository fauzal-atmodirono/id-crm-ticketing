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


# --- ladder reminders ---------------------------------------------------------

from datetime import UTC, datetime, timedelta  # noqa: E402

from chatbot.features.chat.escalation_ladder import sweep_ladder  # noqa: E402
from chatbot.features.chat.pic_store import DealerRecord  # noqa: E402

_NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


class _Mailer:
    def __init__(self, *, fail: bool) -> None:
        self.fail = fail
        self.sent = 0

    def send(self, **_kw: Any) -> None:
        self.sent += 1
        if self.fail:
            raise RuntimeError("smtp 550")


class _Store:
    async def get(self, _key: str) -> Any:
        return DealerRecord(
            dealer="kl", emails=["kl@dealer.my"],
            contacts={"principal": "dp@kl.my", "owner": "o@kl.my"}, region="",
        )


def _ladder_notifier(cw: _Cw, mailer: _Mailer) -> EscalationNotifier:
    return EscalationNotifier(
        settings=_settings(),
        pic_registry=PicRegistry({}),
        email_sender=mailer,  # type: ignore[arg-type]
        twilio_adapter=None,
        chatwoot_request=cw.merge,
        chatwoot_get_conversation=cw.get,
    )


async def _sweep(n: EscalationNotifier) -> list[dict[str, Any]]:
    conv = {
        "id": 42,
        "status": "open",
        "inbox_id": 4,
        "labels": ["escalate", "dealer_kl"],
        "custom_attributes": {
            "escalation_notified_at": (_NOW - timedelta(hours=5)).isoformat(),
            "escalation_step": 2,
        },
    }

    async def _noop(_c: str, _a: dict) -> None:
        return None

    return await sweep_ladder(
        [conv],
        settings=Settings(
            _env_file=None, escalation_policy_enabled=True, escalation_policy_dry_run=False,
            sla_working_hours_enabled=False,
        ),
        notifier=n,
        dealer_store=_Store(),  # type: ignore[arg-type]
        set_attributes=_noop,
        now=_NOW,
    )


@pytest.mark.asyncio
async def test_ladder_step_email_failure_stamps_send_failed() -> None:
    cw, mailer = _Cw(), _Mailer(fail=True)
    acted = await _sweep(_ladder_notifier(cw, mailer))
    assert mailer.sent == 1  # the (sync) send really ran, not a dropped coroutine
    assert acted[0]["action"] == "failed"
    assert ATTR in cw.attrs


@pytest.mark.asyncio
async def test_ladder_step_success_does_not_stamp() -> None:
    cw, mailer = _Cw(), _Mailer(fail=False)
    acted = await _sweep(_ladder_notifier(cw, mailer))
    assert acted[0]["action"] == "sent"
    assert cw.writes == []


@pytest.mark.asyncio
async def test_ladder_stamp_never_overwrites() -> None:
    cw = _Cw({ATTR: "2026-01-01T00:00:00+00:00"})
    await _sweep(_ladder_notifier(cw, _Mailer(fail=True)))
    assert cw.writes == []
    assert cw.attrs[ATTR] == "2026-01-01T00:00:00+00:00"

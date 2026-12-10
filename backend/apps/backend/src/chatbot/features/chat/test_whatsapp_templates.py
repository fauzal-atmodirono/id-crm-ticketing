"""Approved WhatsApp templates for system alerts (RFP 3.2.2, 4.33).

Pins: key resolution and bad config, variable sanitising, the privacy rule for
PIC/dealer variables, template-only sending when a key resolves (no free-text
retry), and byte-identical behaviour when unconfigured.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from chatbot.features.chat import whatsapp_templates as wt
from chatbot.features.chat.escalation_notifier import EscalationNotifier
from chatbot.features.chat.pic_registry import PicEntry, PicRegistry
from chatbot.features.chat.sla import _build_pic_alert
from chatbot.platform.config import Settings

_SIDS = json.dumps({k: f"HX{i:032d}" for i, k in enumerate(sorted(wt.TEMPLATE_KEYS))})
_PHONE = "+60198887766"
_NAME = "Siti Aminah binti Yusof"


def _settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {
        "escalation_email_enabled": False,
        "twilio_account_sid": "AC1",
        "twilio_auth_token": "tok",
        "twilio_whatsapp_number": "whatsapp:+60100000000",
        "sla_pic_whatsapp": "+60111222333",
    }
    base.update(kw)
    return Settings(_env_file=None, **base)


class _FakeTwilio:
    def __init__(self) -> None:
        self.texts: list[tuple[str, str]] = []
        self.templates: list[tuple[str, wt.TemplateMessage]] = []

    async def send_message(self, conversation_id: str, text: str, media_url: str | None = None):
        self.texts.append((conversation_id, text))

    async def send_template(self, to: str, template: wt.TemplateMessage) -> None:
        self.templates.append((to, template))


def _notifier(settings: Settings, twilio: _FakeTwilio) -> EscalationNotifier:
    pic = PicEntry(pic_name="Alice", pic_email="a@proton.my", pic_whatsapp="+60123456789")
    return EscalationNotifier(
        settings=settings,
        pic_registry=PicRegistry({"apps": pic}),
        email_sender=object(),  # type: ignore[arg-type]
        twilio_adapter=twilio,  # type: ignore[arg-type]
        chatwoot_request=AsyncMock(return_value={}),
    )


def test_keys_are_the_alert_keys() -> None:
    assert {
        "pic_alert",
        "dealer_alert",
        "sla_alert",
        "agent_unavailable_alert",
        "ladder_reminder",
    } == wt.TEMPLATE_KEYS


def test_variables_strip_newlines_and_cap_length() -> None:
    out = wt.clean_variable("line one\r\nline two\n\n  x\ty")
    assert "\n" not in out and "\r" not in out and "\t" not in out
    assert out == "line one line two x y"
    assert len(wt.clean_variable("a" * 5000)) == 1024
    assert wt.clean_variable(None) == "-"


def test_empty_config_resolves_nothing() -> None:
    s = _settings()
    assert s.whatsapp_template_sids_json == ""
    assert all(wt.resolve(s, k) is None for k in wt.TEMPLATE_KEYS)


@pytest.mark.parametrize("raw", ["not json", '["a"]', '{"pic_alert": 5}', '{"pic_alert": null}'])
def test_malformed_config_resolves_nothing_logs_once_never_raises(raw: str) -> None:
    wt._reported_bad_config.discard(raw)
    s = _settings(whatsapp_template_sids_json=raw)
    with capture_logs() as logs:
        assert wt.resolve(s, "pic_alert") is None
        assert wt.resolve(s, "sla_alert") is None
        assert wt.build(s, "pic_alert", ["1"]) is None
    assert [e["event"] for e in logs].count("whatsapp_template_sids_invalid") == 1


async def test_pic_alert_uses_template_when_configured() -> None:
    twilio = _FakeTwilio()
    n = _notifier(_settings(whatsapp_template_sids_json=_SIDS), twilio)
    await n.notify(conv_id="42", title="Battery fault", body="b", department="apps")
    assert twilio.texts == []
    ((to, tmpl),) = twilio.templates
    assert to == "whatsapp:+60123456789"
    assert tmpl.content_sid == json.loads(_SIDS)["pic_alert"]
    assert tmpl.variables["1"] == "42"
    assert tmpl.variables["2"] == "apps"


async def test_missing_template_falls_back_to_text_and_logs() -> None:
    twilio = _FakeTwilio()
    n = _notifier(_settings(whatsapp_template_sids_json='{"sla_alert": "HX1"}'), twilio)
    with capture_logs() as logs:
        await n.notify(conv_id="42", title="Battery fault", body="b", department="apps")
    assert twilio.templates == []
    assert twilio.texts == [
        (
            "whatsapp:+60123456789",
            "🔔 New escalation (case 42): Battery fault. Please review and action.",
        )
    ]
    assert any(e["event"] == "whatsapp_template_missing" and e["key"] == "pic_alert" for e in logs)


async def test_empty_config_is_byte_identical() -> None:
    twilio = _FakeTwilio()
    await _notifier(_settings(), twilio).notify(conv_id="7", title="T", body="b", department="apps")
    assert twilio.templates == []
    assert twilio.texts == [
        ("whatsapp:+60123456789", "🔔 New escalation (case 7): T. Please review and action.")
    ]


@pytest.mark.parametrize("builder", [wt.pic_alert, wt.dealer_alert])
def test_pic_and_dealer_template_variables_exclude_customer_data(builder: Any) -> None:
    s = _settings(whatsapp_template_sids_json=_SIDS, crm_public_url="https://crm.example.com")
    tmpl = builder(s, conv_id="42", category="apps", dealer="kl_pj")
    assert tmpl is not None
    assert list(tmpl.variables) == ["1", "2", "3", "4"]
    blob = json.dumps(tmpl.variables)
    assert _PHONE not in blob and _NAME not in blob
    assert tmpl.variables["1"] == "42"
    assert tmpl.variables["3"] == "kl_pj"
    assert tmpl.variables["4"].endswith("/conversations/42")


async def test_notify_template_carries_no_customer_phone_or_name() -> None:
    twilio = _FakeTwilio()
    n = _notifier(_settings(whatsapp_template_sids_json=_SIDS), twilio)
    await n.notify(conv_id="42", title="t", body=f"{_NAME} called from {_PHONE}", department="apps")
    blob = json.dumps(twilio.templates[0][1].variables)
    assert _PHONE not in blob and _NAME not in blob


async def test_sla_alert_uses_template_and_does_not_retry_as_text_on_failure() -> None:
    twilio = _FakeTwilio()
    twilio.send_template = AsyncMock(side_effect=RuntimeError("63016"))  # type: ignore[method-assign]
    s = _settings(
        whatsapp_template_sids_json=_SIDS,
        sla_alert_email_enabled=False,
        sla_alert_note_enabled=False,
    )
    alert = _build_pic_alert(s, twilio)  # type: ignore[arg-type]
    assert alert is not None
    await alert("42", "SLA_BREACH", "no reply", [])  # never raises
    twilio.send_template.assert_awaited_once()
    assert twilio.texts == []


async def test_sla_alert_unconfigured_still_sends_text() -> None:
    twilio = _FakeTwilio()
    s = _settings(sla_alert_email_enabled=False, sla_alert_note_enabled=False)
    alert = _build_pic_alert(s, twilio)  # type: ignore[arg-type]
    assert alert is not None
    await alert("42", "SLA_BREACH", "no reply", [])
    assert twilio.templates == []
    assert twilio.texts == [
        ("whatsapp:+60111222333", "⚠️ SLA breach (SLA_BREACH) on case 42. no reply")
    ]


def test_template_logs_never_include_variable_values() -> None:
    s = _settings(whatsapp_template_sids_json=_SIDS)
    with capture_logs() as logs:
        wt.pic_alert(s, conv_id="SECRET-CASE", category="cat", dealer="dlr")
        wt.resolve(_settings(whatsapp_template_sids_json="{bad"), "pic_alert")
    assert "SECRET-CASE" not in json.dumps(logs, default=str)


def test_alert_link_uses_public_crm_url() -> None:
    s = _settings(
        whatsapp_template_sids_json=_SIDS,
        crm_public_url="https://crm.proton.example/",
        chatwoot_api_url="http://tenant-chatwoot-rails:3000",
    )
    link = wt.pic_alert(s, conv_id="42", category="apps", dealer="d").variables["4"]  # type: ignore[union-attr]
    assert link.startswith("https://crm.proton.example/app/accounts/")
    assert link.endswith("/conversations/42")
    assert "chatwoot-rails" not in link


def test_alert_link_dash_when_public_url_unset() -> None:
    s = _settings(whatsapp_template_sids_json=_SIDS, chatwoot_api_url="http://localhost:3000")
    for builder in (wt.pic_alert, wt.dealer_alert):
        assert builder(s, conv_id="42", category="a", dealer="d").variables["4"] == "-"  # type: ignore[union-attr]


def test_empty_variables_become_dash() -> None:
    s = _settings(whatsapp_template_sids_json=_SIDS)
    tmpl = wt.sla_alert(s, conv_id="42", state="SLA_BREACH", remark="  \n ")
    assert tmpl is not None and tmpl.variables["3"] == "-"
    assert wt.clean_variable("") == "-"


def test_ladder_reminder_variables() -> None:
    s = _settings(
        whatsapp_template_sids_json=json.dumps({"ladder_reminder": "HX1"}),
        crm_public_url="https://crm.proton.example/",
        chatwoot_api_url="http://tenant-chatwoot-rails:3000",
    )
    t = wt.ladder_reminder(
        s, conv_id="42", label="1ST REMINDER", dealer="kl", elapsed_working_hours=4.5
    )
    assert t is not None and t.content_sid == "HX1"
    assert t.variables["1"] == "1ST REMINDER"
    assert (t.variables["2"], t.variables["3"], t.variables["4"]) == ("42", "kl", "4.5")
    assert t.variables["5"].endswith("/conversations/42")
    empty = wt.ladder_reminder(s, conv_id="42", label="", dealer=None, elapsed_working_hours=1)
    assert empty is not None and empty.variables["1"] == "ESCALATION"
    assert empty.variables["3"] == "-" and empty.variables["4"] == "1.0"


def test_ladder_reminder_without_sid_is_none() -> None:
    s = _settings(whatsapp_template_sids_json=json.dumps({"pic_alert": "HX1"}))
    assert (
        wt.ladder_reminder(s, conv_id="42", label="x", dealer=None, elapsed_working_hours=1) is None
    )

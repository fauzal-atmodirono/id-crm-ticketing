"""WhatsApp staff alerts in mock mode (MOM 11 Dec #12, #13).

Until Proton's own Meta Business account is connected, every STAFF WhatsApp alert
becomes one private note on the case and nothing reaches Twilio. Customer-facing
WhatsApp never goes through the mock.
"""

from __future__ import annotations

import inspect
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from structlog.testing import capture_logs

from chatbot.features.chat import whatsapp_templates as wt
from chatbot.features.chat.adapters.twilio_channel import TwilioChannelAdapter
from chatbot.features.chat.escalation_notifier import EscalationNotifier
from chatbot.features.chat.pic_registry import PicEntry, PicRegistry
from chatbot.features.chat.sla import _build_pic_alert
from chatbot.features.chat.whatsapp_mock import (
    MOCK_HEADER,
    WhatsAppAlertMock,
    build_staff_whatsapp_sender,
)
from chatbot.platform.config import Settings

_PIC_NUMBER = "+60123456789"


def _settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {
        "escalation_email_enabled": False,
        "twilio_account_sid": "AC1",
        "twilio_auth_token": "tok",
        "twilio_whatsapp_number": "whatsapp:+60100000000",
        "sla_pic_whatsapp": "+60111222333",
        "crm_public_url": "https://crm.example.com",
        "whatsapp_alerts_mock_enabled": True,
    }
    base.update(kw)
    return Settings(_env_file=None, **base)


class _FakeTwilio:
    """Stands in for the REAL Twilio adapter: any call at all is a failure."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    async def send_message(self, conversation_id: str, text: str, media_url: str | None = None):
        self.calls.append(("send_message", (conversation_id, text)))

    async def send_template(self, to: str, template: Any) -> None:
        self.calls.append(("send_template", (to, template)))

    async def send_template_checked(self, to: str, template: Any) -> bool:
        self.calls.append(("send_template_checked", (to, template)))
        return True


def _notifier(settings: Settings, sender: Any) -> EscalationNotifier:
    pic = PicEntry(pic_name="Alice", pic_email="a@proton.my", pic_whatsapp=_PIC_NUMBER)
    return EscalationNotifier(
        settings=settings,
        pic_registry=PicRegistry({"apps": pic}),
        email_sender=object(),  # type: ignore[arg-type]
        twilio_adapter=sender,
        chatwoot_request=AsyncMock(return_value={}),
    )


def _wired(settings: Settings) -> tuple[Any, _FakeTwilio, AsyncMock]:
    real = _FakeTwilio()
    poster = AsyncMock()
    sender = build_staff_whatsapp_sender(settings, real, note_poster=poster)
    return sender, real, poster


async def test_mock_sends_nothing_to_twilio() -> None:
    s = _settings()
    sender, real, poster = _wired(s)
    await _notifier(s, sender).notify(conv_id="42", title="T", body="b", department="apps")
    assert real.calls == []
    assert poster.await_count == 1


async def test_mock_posts_one_private_note_with_the_rendered_pic_alert_text() -> None:
    s = _settings()
    sender, _real, poster = _wired(s)
    await _notifier(s, sender).notify(conv_id="42", title="T", body="b", department="apps")
    ((conv_id, note),) = [c.args for c in poster.await_args_list]
    assert conv_id == "42"
    lines = note.split("\n")
    assert lines[0] == MOCK_HEADER
    assert lines[0].startswith("📱 WhatsApp alert — MOCK, not sent")
    assert lines[1].startswith("To: PIC ")
    assert lines[2] == "Template: pic_alert"
    assert lines[3].startswith("Proton CRM: case #42 (apps) has been escalated to you. Dealer: -.")
    assert "Open the case here: " in lines[3]
    assert lines[3].endswith("and reply to the escalation email when done.")
    assert "{{" not in note


async def test_number_is_masked_to_the_last_3_digits() -> None:
    s = _settings()
    sender, _real, poster = _wired(s)
    await _notifier(s, sender).notify(conv_id="42", title="T", body="b", department="apps")
    note = poster.await_args_list[0].args[1]
    to_line = note.split("\n")[1]
    assert to_line.endswith("789")
    assert "••" in to_line
    assert "23456" not in note
    assert "60123" not in note


async def test_mock_off_leaves_todays_behaviour_byte_identical() -> None:
    s = _settings(whatsapp_alerts_mock_enabled=False)
    real = _FakeTwilio()
    sender = build_staff_whatsapp_sender(s, real, note_poster=AsyncMock())
    assert sender is real
    await _notifier(s, sender).notify(conv_id="7", title="T", body="b", department="apps")
    assert real.calls == [
        (
            "send_message",
            ("whatsapp:+60123456789", "🔔 New escalation (case 7): T. Please review and action."),
        )
    ]
    assert wt.resolve(s, "pic_alert") is None


@respx.mock
async def test_customer_replies_on_whatsapp_are_not_mocked() -> None:
    s = _settings()
    route = respx.post(url__regex=r"https://api\.twilio\.com/.*Messages\.json").mock(
        return_value=httpx.Response(201, json={})
    )
    real = TwilioChannelAdapter(s)
    poster = AsyncMock()
    sender = build_staff_whatsapp_sender(s, real, note_poster=poster)
    assert isinstance(sender, WhatsAppAlertMock) and sender is not real
    # The customer path keeps the REAL adapter (main.py passes `twilio_adapter`, not
    # the staff sender, to the chat router): a reply must reach Twilio, no note.
    await real.send_message("whatsapp:+60177700011", "Hello, your case is open")
    assert route.call_count == 1
    poster.assert_not_awaited()


def test_main_hands_the_chat_router_the_real_adapter_not_the_staff_sender() -> None:
    from chatbot import main

    src = inspect.getsource(main)
    assert "staff_whatsapp_sender = build_staff_whatsapp_sender(" in src
    chat_router_call = src.split("build_chat_router(")[1].split("\n        )\n")[0]
    assert "twilio_adapter=twilio_adapter" in chat_router_call
    assert "staff_whatsapp_sender" not in chat_router_call


async def test_ladder_reminder_in_mock_renders_all_five_variables() -> None:
    s = _settings()
    sender, real, poster = _wired(s)
    tmpl = wt.ladder_reminder(
        s, conv_id="42", label="Stage 2", dealer="kl_pj", elapsed_working_hours=6.0
    )
    assert tmpl is not None
    assert set(tmpl.variables) == {"1", "2", "3", "4", "5"}
    assert await sender.send_template_checked("whatsapp:+60123456789", tmpl) is True
    assert real.calls == []
    note = poster.await_args_list[0].args[1]
    assert "Template: ladder_reminder" in note
    assert (
        "Proton CRM reminder, stage Stage 2: case #42 (dealer kl_pj) has been waiting 6.0 "
        "working hours for a reply. Open it here: "
    ) in note
    assert "{{" not in note
    assert note.rstrip().endswith("and reply to the escalation email.")


async def test_ai_escalation_path_pic_alert_is_mocked() -> None:
    # The old trap: a pic_alert SID configured sends from the AI path whatever
    # ESCALATION_WHATSAPP_ENABLED says. With the mock on, that path is mocked too,
    # with a SID configured and with the escalation flag off.
    s = _settings(
        escalation_whatsapp_enabled=False,
        whatsapp_template_sids_json='{"pic_alert": "HX0000000000000000000000000000001"}',
    )
    sender, real, poster = _wired(s)
    await _notifier(s, sender).notify(conv_id="42", title="T", body="b", department="apps")
    assert real.calls == []
    assert poster.await_count == 1
    assert "Template: pic_alert" in poster.await_args_list[0].args[1]


async def test_sla_alert_in_mock_notes_the_case() -> None:
    s = _settings()
    sender, real, poster = _wired(s)
    alert = _build_pic_alert(s, sender, pic_registry=None, email_sender=None, note_poster=None)
    assert alert is not None
    await alert("55", "breached", "first response", [])
    assert real.calls == []
    conv_id, note = poster.await_args_list[0].args
    assert conv_id == "55"
    assert "Template: sla_alert" in note
    assert "To: SLA watcher " in note
    assert "111222333" not in note


async def test_alert_without_a_case_logs_one_line_and_posts_no_note() -> None:
    s = _settings()
    sender, real, poster = _wired(s)
    tmpl = wt.agent_unavailable_alert(s, text="2 agents unavailable")
    assert tmpl is not None
    with capture_logs() as logs:
        await sender.send_template("whatsapp:+60123456789", tmpl)
    assert real.calls == []
    poster.assert_not_awaited()
    (entry,) = [e for e in logs if e["event"] == "whatsapp_alert_mock_no_case"]
    assert entry["template"] == "agent_unavailable_alert"
    assert "123456789" not in str(logs)


async def test_note_failure_never_raises() -> None:
    s = _settings()
    poster = AsyncMock(side_effect=RuntimeError("chatwoot down"))
    sender = build_staff_whatsapp_sender(s, _FakeTwilio(), note_poster=poster)
    tmpl = wt.pic_alert(s, conv_id="1", category="apps", dealer=None)
    assert tmpl is not None
    await sender.send_template("whatsapp:+60123456789", tmpl)


@pytest.mark.parametrize("key", sorted(wt.TEMPLATE_KEYS))
def test_every_key_has_a_draft_body(key: str) -> None:
    assert wt.render(key, {"1": "a", "2": "b", "3": "c", "4": "d", "5": "e"})

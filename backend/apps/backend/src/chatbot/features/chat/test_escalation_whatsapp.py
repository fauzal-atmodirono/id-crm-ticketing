"""Guarded escalation WhatsApp sender (E1, Task 4)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from structlog.testing import capture_logs

from chatbot.features.chat.escalation_whatsapp import send_escalation_whatsapp
from chatbot.features.chat.whatsapp_templates import TemplateMessage
from chatbot.platform.config import Settings

_TPL = TemplateMessage("HX1", {"1": "x"})
_ROOT = Path(__file__).resolve().parents[7]
EXAMPLE_ENV = _ROOT / "deploy" / "tenants" / "example.env"


class _Twilio:
    def __init__(self, fail_first: bool = False) -> None:
        self.templates: list[tuple[str, TemplateMessage]] = []
        self.messages: list[Any] = []
        self.fail_first = fail_first

    async def send_template_checked(self, to: str, template: TemplateMessage) -> bool:
        if self.fail_first and not self.templates and not getattr(self, "_raised", False):
            self._raised = True
            raise RuntimeError("boom")
        self.templates.append((to, template))
        return True

    async def send_message(self, *a: Any, **k: Any) -> None:
        self.messages.append((a, k))


def _settings(enabled: bool = True) -> Settings:
    return Settings(_env_file=None, escalation_whatsapp_enabled=enabled)


async def _send(twilio: Any, numbers: list[str], **kw: Any):
    args: dict[str, Any] = {
        "conv_id": "42",
        "leg": "ladder",
        "numbers": numbers,
        "template": _TPL,
        "customer_phone": None,
        "dry_run": False,
    }
    enabled = kw.pop("enabled", True)
    args.update(kw)
    return await send_escalation_whatsapp(_settings(enabled), twilio, **args)


async def test_flag_off_sends_nothing() -> None:
    tw = _Twilio()
    with capture_logs() as logs:
        res = await _send(tw, ["+60123456789"], enabled=False)
    assert res.status == "disabled"
    assert tw.templates == [] and tw.messages == [] and logs == []


async def test_sends_template_to_each_valid_number() -> None:
    tw = _Twilio()
    res = await _send(tw, ["+60123456789", "+60198765432"])
    assert res.status == "sent"
    assert [t[0] for t in tw.templates] == ["whatsapp:+60123456789", "whatsapp:+60198765432"]
    assert tw.messages == []


async def test_duplicate_numbers_sent_once() -> None:
    tw = _Twilio()
    await _send(tw, ["+60123456789", "whatsapp:+60 12-345 6789"])
    assert len(tw.templates) == 1


async def test_customer_number_never_messaged() -> None:
    tw = _Twilio()
    res = await _send(
        tw, ["+60123456789", "+60198765432"], customer_phone="+60 12-345 6789"
    )
    assert [t[0] for t in tw.templates] == ["whatsapp:+60198765432"]
    assert res.dropped == 1
    tw2 = _Twilio()
    res2 = await _send(tw2, ["+60123456789"], customer_phone="+60123456789")
    assert res2.status == "no_recipients" and tw2.templates == []


async def test_invalid_numbers_skipped() -> None:
    tw = _Twilio()
    res = await _send(tw, ["012-345 6789"])
    assert res.status == "no_recipients" and res.dropped == 1 and tw.templates == []


async def test_no_template_never_sends_free_text() -> None:
    tw = _Twilio()
    res = await _send(tw, ["+60123456789"], template=None)
    assert res.status == "no_template"
    assert tw.templates == [] and tw.messages == []


async def test_no_twilio() -> None:
    res = await _send(None, ["+60123456789"])
    assert res.status == "no_twilio"


async def test_dry_run_sends_nothing_and_logs_masked() -> None:
    tw = _Twilio()
    with capture_logs() as logs:
        res = await _send(tw, ["+60123456789"], dry_run=True)
    assert res.status == "dry_run" and res.numbers == ["+60123456789"]
    assert tw.templates == []
    ev = [e for e in logs if e["event"] == "escalation_whatsapp_dry_run"]
    assert ev and ev[0]["has_template"] is True
    assert "60123456789" not in str(ev)


async def test_one_failing_number_does_not_stop_the_rest() -> None:
    tw = _Twilio(fail_first=True)
    res = await _send(tw, ["+60123456789", "+60198765432"])
    assert res.status == "sent"
    assert [t[0] for t in tw.templates] == ["whatsapp:+60198765432"]
    assert res.numbers == ["+60198765432"]


async def test_real_adapter_logs_masked_number_and_reports_outcome() -> None:
    """I5: the adapter logs staff numbers masked; I1: True only on a 2xx."""
    import httpx
    import respx

    from chatbot.features.chat.adapters.twilio_channel import TwilioChannelAdapter

    settings = Settings(
        _env_file=None,
        twilio_account_sid="AC123",
        twilio_auth_token="tok",
        twilio_whatsapp_number="whatsapp:+60111111111",
    )
    twilio = TwilioChannelAdapter(settings)
    url = "https://api.twilio.com/2010-04-01/Accounts/AC123/Messages.json"
    with respx.mock, capture_logs() as logs:
        respx.post(url).mock(return_value=httpx.Response(201, json={}))
        assert await twilio.send_template_checked("whatsapp:+60123456789", _TPL) is True
        respx.post(url).mock(return_value=httpx.Response(400, json={"code": 63016}))
        assert await twilio.send_template_checked("whatsapp:+60123456789", _TPL) is False
        respx.post(url).mock(side_effect=httpx.ConnectError("down"))
        assert await twilio.send_template_checked("whatsapp:+60123456789", _TPL) is False
    events = {e["event"] for e in logs}
    assert {"sending_twilio_whatsapp_template", "twilio_whatsapp_template_failed"} <= events
    assert "60123456789" not in str(logs)


def test_example_env_documents_the_flag() -> None:
    assert "ESCALATION_WHATSAPP_ENABLED=false" in EXAMPLE_ENV.read_text(encoding="utf-8")

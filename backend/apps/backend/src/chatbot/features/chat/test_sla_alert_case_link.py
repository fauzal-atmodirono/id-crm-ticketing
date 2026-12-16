"""SLA and tier-2 alert emails carry `[CASE-n]` and the CRM link (roadmap Q5).

MOM 10 Dec #16 asked for the case number and a link in every email about a
case. Behind ``sla_alert_case_link_enabled`` (default off): off keeps today's
subject and body byte-for-byte. `[CASE-n]` is the token the agent's
escalation-reply linker matches in a reply's subject, so a PIC who answers
the alert lands on the case.
"""

from __future__ import annotations

from typing import Any

from chatbot.features.chat.pic_registry import PicEntry
from chatbot.features.chat.sla import _build_level2_alert, _build_pic_alert
from chatbot.platform.config import Settings

_URL = "https://crm.proton.example"
_LINK = f"{_URL}/app/accounts/1/conversations/42"


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "sla_pic_whatsapp": "",
        "sla_alert_email_enabled": True,
        "sla_alert_note_enabled": False,
        "escalation_level2_whatsapp": "",
        "chatwoot_account_id": 1,
        "crm_public_url": _URL + "/",
        "sla_alert_case_link_enabled": True,
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)


class _Registry:
    async def lookup(self, dept):
        if dept != "sales":
            return None
        return PicEntry(
            pic_name="Aduy",
            pic_email="pic@test",
            pic_whatsapp="",
            escalation_manager_email="manager@test",
        )


class _Sender:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def send(self, to, cc, subject, body, attachments, *, reply_to=None):
        self.calls.append({"to": to, "subject": subject, "body": body})


async def _pic_mail(settings: Settings) -> dict:
    sender = _Sender()
    alert = _build_pic_alert(settings, None, pic_registry=_Registry(), email_sender=sender)
    assert alert is not None
    await alert("42", "SLA_BREACH_NO_RESPONSE", "no first reply after 8h", ["dept_sales"])
    return sender.calls[0]


async def _tier2_mail(settings: Settings) -> dict:
    sender = _Sender()
    alert = _build_level2_alert(settings, None, pic_registry=_Registry(), email_sender=sender)
    assert alert is not None
    await alert("42", "TIER2_ESCALATION", "still unanswered after 24h", ["dept_sales"])
    return sender.calls[0]


async def test_sla_alert_has_case_tag_and_link():
    mail = await _pic_mail(_settings())
    assert mail["subject"] == "[CASE-42] [SLA] SLA_BREACH_NO_RESPONSE on case 42"
    assert f"Open case #42 in the CRM: {_LINK}" in mail["body"]
    assert mail["body"].startswith("no first reply after 8h")


async def test_tier2_alert_has_case_tag_and_link():
    mail = await _tier2_mail(_settings())
    assert mail["to"] == ["manager@test"]
    assert mail["subject"] == "[CASE-42] [TIER-2] Unanswered escalation on case 42"
    assert f"Open case #42 in the CRM: {_LINK}" in mail["body"]


async def test_tag_without_link_when_public_url_unset():
    pic = await _pic_mail(_settings(crm_public_url=""))
    tier2 = await _tier2_mail(_settings(crm_public_url=""))
    for mail in (pic, tier2):
        assert mail["subject"].startswith("[CASE-42] ")
        assert "Open case" not in mail["body"]
        assert "http" not in mail["body"]


async def test_flag_off_is_unchanged():
    off = _settings(sla_alert_case_link_enabled=False)
    pic = await _pic_mail(off)
    tier2 = await _tier2_mail(off)
    assert pic["subject"] == "[SLA] SLA_BREACH_NO_RESPONSE on case 42"
    assert pic["body"] == "no first reply after 8h\n\nReference: Chatwoot conversation #42"
    assert tier2["subject"] == "[TIER-2] Unanswered escalation on case 42"
    assert tier2["body"] == "still unanswered after 24h\n\nReference: Chatwoot conversation #42"

"""The one CRM case link builder shared by WhatsApp templates and escalation email."""

from __future__ import annotations

from chatbot.features.chat import whatsapp_templates as wt
from chatbot.features.chat.crm_links import crm_case_link
from chatbot.platform.config import Settings


def _settings(**kw: object) -> Settings:
    return Settings(_env_file=None, **kw)


def test_link_uses_public_url_and_account() -> None:
    s = _settings(crm_public_url="https://crm.proton.example/", chatwoot_account_id=1)
    assert (
        crm_case_link(s, "335") == "https://crm.proton.example/app/accounts/1/conversations/335"
    )


def test_blank_public_url_gives_none() -> None:
    assert crm_case_link(_settings(crm_public_url=""), "335") is None
    assert crm_case_link(_settings(crm_public_url="   "), "335") is None


def test_whatsapp_template_still_renders_dash_without_url() -> None:
    assert wt.crm_case_link(_settings(crm_public_url=""), "335") == "-"


def test_case_reply_to_formats() -> None:
    from chatbot.features.chat.crm_links import case_reply_to

    s = _settings(escalation_reply_to_template="crm+case{conv_id}@proton.example")
    assert case_reply_to(s, "335") == "crm+case335@proton.example"


def test_case_reply_to_blank_or_invalid_is_none() -> None:
    from chatbot.features.chat.crm_links import case_reply_to

    assert case_reply_to(_settings(escalation_reply_to_template=""), "335") is None
    assert case_reply_to(_settings(escalation_reply_to_template="  "), "335") is None
    assert case_reply_to(_settings(escalation_reply_to_template="a+{nope}@x"), "335") is None

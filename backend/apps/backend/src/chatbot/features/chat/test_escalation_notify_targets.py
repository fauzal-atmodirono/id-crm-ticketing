"""notify_targets: one escalation round to a list of departments and dealers.

The dialog (and later the label path) asks for several people at once and
needs to know, per person, whether the mail really went -- a leg reported ok
that SMTP refused would be recorded as notified and never retried. So these
tests drive a sender that returns send()'s real verdict, and assert both the
result map and the audit row of every leg.
"""

from __future__ import annotations

import re
import threading
from typing import Any

from chatbot.features.chat.adapters.audit_log import InMemoryAuditLog
from chatbot.features.chat.escalation_email import EscalationContent, TranscriptLine
from chatbot.features.chat.escalation_notifier import (
    ESCALATION_DELIVERED,
    ESCALATION_FAILED,
    EscalationNotifier,
)
from chatbot.features.chat.pic_registry import PicEntry, PicRegistry
from chatbot.features.chat.pic_store import DealerRecord
from chatbot.platform.config import Settings

CUSTOMER = "ahmad@customer.example"

_AFTERSALES = PicEntry(
    pic_name="Alice Tan",
    pic_email="alice@proton.my",
    pic_whatsapp="",
    cc_emails=["aftersales-mgr@proton.my"],
)
_CS = PicEntry(pic_name="Chong", pic_email="cs@proton.my", pic_whatsapp="")


class _Sender:
    """Records every send and answers like SmtpEmailSender.send: True only
    when the mail went. ``refuse`` returns False, ``explode`` raises."""

    def __init__(self, refuse: set[str] | None = None, explode: set[str] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._refuse = refuse or set()
        self._explode = explode or set()

    def send(
        self, to, cc, subject, body, attachments, *, reply_to=None, in_reply_to=None, html=None
    ):
        self.calls.append(
            {
                "to": list(to),
                "cc": list(cc),
                "subject": subject,
                "body": body,
                "attachments": list(attachments),
                "reply_to": reply_to,
                "in_reply_to": in_reply_to,
                "html": html,
            }
        )
        if to and to[0] in self._explode:
            raise RuntimeError("smtp: connection reset")
        return not (to and to[0] in self._refuse)

    def to(self, address: str) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["to"] and c["to"][0] == address]


class _DealerStore:
    def __init__(self) -> None:
        self._records = {
            "petaling_jaya": DealerRecord(
                dealer="petaling_jaya",
                emails=["pj@dealer.example"],
                cc_emails=["pj-mgr@dealer.example", CUSTOMER],
            ),
            "kl_pj": DealerRecord(dealer="kl_pj", emails=["klpj@dealer.example"]),
        }

    async def get(self, dealer: str) -> DealerRecord | None:
        return self._records.get(dealer)


class _Fetcher:
    """One customer photo in the conversation; counts the list calls."""

    def __init__(self) -> None:
        self.list_calls = 0

    async def list_messages(self, conv_id: str) -> list[dict[str, Any]]:
        self.list_calls += 1
        return [
            {
                "created_at": 1,
                "attachments": [
                    {
                        "file_type": "image",
                        "content_type": "image/jpeg",
                        "data_url": "https://crm.example/blobs/abc/dashboard.jpg",
                        "file_size": 4,
                    }
                ],
            }
        ]

    async def download(self, url: str) -> bytes:
        return b"jpeg"


class _Poster:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, conv_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append({"conv_id": conv_id, **payload})
        return {"id": 1}


async def _noop_merge(_conv_id: str, _attrs: dict[str, Any]) -> None:
    return None


def _settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {
        "escalation_email_enabled": True,
        "escalation_cc_pic": True,
        "escalation_cc_dealer": True,
        "email_escalation_ack_enabled": True,
        "smtp_host": "smtp.example.com",
        "smtp_from": "noreply@proton.my",
    }
    base.update(kw)
    return Settings(_env_file=None, **base)


def _content(**kw: Any) -> EscalationContent:
    base: dict[str, Any] = {
        "conv_id": "335",
        "title": "Dashboard warning light keeps coming on",
        "transcript": (
            TranscriptLine("10 Dec, 09:02", "Ahmad", "My dashboard light is on"),
            TranscriptLine("10 Dec, 09:05", "Proton", "Sorry to hear that"),
        ),
        "customer_name": "Ahmad",
        "customer_email": CUSTOMER,
        "vehicle": "Proton X50 · DMO 1101",
        "vehicle_model": "Proton X50",
        "channel": "WhatsApp",
        "agent_name": "Yuda",
        "agent_message": "Customer is waiting at the PJ branch.",
        "escalated_at": "10 Dec 2026, 09:12",
        "customer_in_reply_to": "CAB5fbLT@mail.gmail.com",
    }
    base.update(kw)
    return EscalationContent(**base)


def _notifier(
    sender: _Sender,
    *,
    settings: Settings | None = None,
    audit: Any = None,
    fetcher: Any = None,
    poster: Any = None,
) -> EscalationNotifier:
    return EscalationNotifier(
        settings or _settings(),
        PicRegistry({"aftersales": _AFTERSALES, "cs": _CS}),
        sender,  # type: ignore[arg-type]
        None,
        _noop_merge,
        dealer_store=_DealerStore(),  # type: ignore[arg-type]
        chatwoot_post_message=poster,
        attachment_fetcher=fetcher,
        audit=audit,
    )


async def _notify(notifier: EscalationNotifier, **kw: Any) -> dict[str, bool]:
    args: dict[str, Any] = {
        "content": _content(),
        "departments": ["aftersales"],
        "dealers": ["petaling_jaya"],
        "ack_transport": None,
        "customer_subject": "Update on your case (#335)",
        "audit_ctx": {},
    }
    args.update(kw)
    return await notifier.notify_targets(**args)


# --- one mail per target ---------------------------------------------------


async def test_one_email_per_department_and_dealer() -> None:
    sender = _Sender()
    results = await _notify(
        _notifier(sender),
        departments=["aftersales", "dept_cs"],
        dealers=["petaling_jaya", "dealer_kl_pj"],
    )

    assert results == {
        "dept:aftersales": True,
        "dept:cs": True,
        "dealer:petaling_jaya": True,
        "dealer:kl_pj": True,
    }
    assert [c["to"] for c in sender.calls] == [
        ["alice@proton.my"],
        ["cs@proton.my"],
        ["pj@dealer.example"],
        ["klpj@dealer.example"],
    ]


async def test_recipients_and_cc_follow_todays_leg_rules() -> None:
    """PIC leg CCs the department's personnel; dealer leg CCs its own, minus
    the customer's address (this mail carries the transcript)."""
    sender = _Sender()
    await _notify(_notifier(sender))

    (pic,) = sender.to("alice@proton.my")
    assert pic["cc"] == ["aftersales-mgr@proton.my"]
    (dealer,) = sender.to("pj@dealer.example")
    assert dealer["cc"] == ["pj-mgr@dealer.example"]
    assert all(c["in_reply_to"] is None for c in sender.calls)


async def test_sends_run_off_the_event_loop_thread() -> None:
    """SMTP blocks, and notify_targets runs inside a request handler on the
    backend's single event loop, which the phone bridge's live audio shares.
    Every send of the round (each leg and the mail ack) runs in a worker
    thread, so the loop keeps serving while the mail goes out."""
    loop_thread = threading.current_thread()
    seen: list[threading.Thread] = []

    class _ThreadSender(_Sender):
        def send(self, *args: Any, **kwargs: Any) -> bool:
            seen.append(threading.current_thread())
            return bool(super().send(*args, **kwargs))

    results = await _notify(_notifier(_ThreadSender()), ack_transport="email")

    assert results == {"dept:aftersales": True, "dealer:petaling_jaya": True}
    assert len(seen) == 3  # the PIC leg, the dealer leg, the customer ack
    assert all(thread is not loop_thread for thread in seen)


async def test_duplicate_requests_send_one_mail_per_target() -> None:
    sender = _Sender()
    results = await _notify(_notifier(sender), departments=["aftersales", "Aftersales"], dealers=[])
    assert results == {"dept:aftersales": True}
    assert len(sender.calls) == 1


# --- the customer acknowledgement -------------------------------------------


async def test_ack_sent_once_only_when_transport_given() -> None:
    sender = _Sender()
    await _notify(
        _notifier(sender),
        departments=["aftersales", "cs"],
        dealers=["petaling_jaya"],
        ack_transport="email",
    )
    (ack,) = sender.to(CUSTOMER)
    assert ack["subject"] == "Update on your case (#335)"
    assert ack["cc"] == []
    assert ack["attachments"] == []
    assert ack["in_reply_to"] == "CAB5fbLT@mail.gmail.com"
    assert "specialist team" in ack["body"]

    quiet = _Sender()
    await _notify(_notifier(quiet), ack_transport=None)
    assert quiet.to(CUSTOMER) == []


async def test_conversation_ack_posts_once_and_sends_no_mail() -> None:
    sender = _Sender()
    poster = _Poster()
    await _notify(
        _notifier(sender, poster=poster, settings=_settings(escalation_ack_chat_template="On it!")),
        departments=["aftersales", "cs"],
        ack_transport="conversation",
    )
    public = [c for c in poster.calls if c.get("private") is False]
    assert [c["content"] for c in public] == ["On it!"]
    assert sender.to(CUSTOMER) == []


async def test_ack_respects_the_ack_flag_like_notify_escalation() -> None:
    sender = _Sender()
    await _notify(
        _notifier(sender, settings=_settings(email_escalation_ack_enabled=False)),
        ack_transport="email",
    )
    assert sender.to(CUSTOMER) == []


async def test_failed_ack_is_audited_failed() -> None:
    audit = InMemoryAuditLog()
    await _notify(_notifier(_Sender(refuse={CUSTOMER}), audit=audit), ack_transport="email")
    (row,) = [e for e in await audit.list_for_ticket("335") if e.recipients == [CUSTOMER]]
    assert row.delivery_status == ESCALATION_FAILED


# --- attachments ---------------------------------------------------------------


async def test_attachments_collected_once() -> None:
    sender = _Sender()
    fetcher = _Fetcher()
    await _notify(
        _notifier(
            sender,
            fetcher=fetcher,
            settings=_settings(escalation_attachment_budget_bytes=10_000),
        ),
        departments=["aftersales", "cs"],
        dealers=["petaling_jaya"],
        ack_transport="email",
    )
    assert fetcher.list_calls == 1
    internal = [c for c in sender.calls if c["to"] != [CUSTOMER]]
    assert len(internal) == 3
    for call in internal:
        assert call["attachments"] == [("dashboard.jpg", b"jpeg", "image/jpeg")]
    assert sender.to(CUSTOMER)[0]["attachments"] == []


async def test_attach_files_false_skips_collection() -> None:
    sender = _Sender()
    fetcher = _Fetcher()
    await _notify(
        _notifier(
            sender,
            fetcher=fetcher,
            settings=_settings(escalation_attachment_budget_bytes=10_000),
        ),
        attach_files=False,
    )
    assert fetcher.list_calls == 0
    assert all(c["attachments"] == [] for c in sender.calls)


# --- HTML vs plain text ----------------------------------------------------------


async def test_html_used_when_flag_on() -> None:
    sender = _Sender()
    await _notify(
        _notifier(
            sender,
            settings=_settings(
                escalation_html_email_enabled=True,
                escalation_reply_to_template="support+case{conv_id}@proton.my",
                crm_public_url="https://crm.example",
            ),
        )
    )

    (pic,) = sender.to("alice@proton.my")
    assert pic["subject"] == "[CASE-335] Escalation: Aftersales · Ahmad · Proton X50"
    assert pic["html"] is not None and "<html" in pic["html"]
    assert pic["reply_to"] == "support+case335@proton.my"
    assert "Yuda escalated this case to Aftersales PIC and Petaling Jaya dealer" in pic["body"]
    assert "https://crm.example/app/accounts/" in pic["body"]
    assert "Customer is waiting at the PJ branch." in pic["body"]

    (dealer,) = sender.to("pj@dealer.example")
    assert dealer["subject"] == "[CASE-335] Escalation: Petaling Jaya · Ahmad · Proton X50"
    assert "Sent to: Petaling Jaya" in dealer["body"]


async def test_html_subject_keeps_the_case_tag_without_a_reply_to_template() -> None:
    sender = _Sender()
    await _notify(
        _notifier(sender, settings=_settings(escalation_html_email_enabled=True)),
        dealers=[],
    )
    (pic,) = sender.to("alice@proton.my")
    assert pic["subject"].startswith("[CASE-335] Escalation: Aftersales")
    assert pic["reply_to"] is None


async def test_html_lists_attachments_in_the_mail() -> None:
    sender = _Sender()
    await _notify(
        _notifier(
            sender,
            fetcher=_Fetcher(),
            settings=_settings(
                escalation_html_email_enabled=True, escalation_attachment_budget_bytes=10_000
            ),
        ),
        dealers=[],
    )
    (pic,) = sender.to("alice@proton.my")
    assert "- dashboard.jpg" in pic["body"]


async def test_plain_text_when_flag_off() -> None:
    sender = _Sender()
    await _notify(_notifier(sender))

    (pic,) = sender.to("alice@proton.my")
    assert pic["html"] is None
    assert pic["subject"] == "[Escalation] Dashboard warning light keeps coming on"
    assert "A case has been escalated to your team." in pic["body"]
    assert "Reference: Chatwoot conversation #335" in pic["body"]
    assert "Ahmad: My dashboard light is on" in pic["body"]
    assert "Message from Yuda: Customer is waiting at the PJ branch." in pic["body"]

    (dealer,) = sender.to("pj@dealer.example")
    assert dealer["html"] is None
    assert (
        dealer["subject"] == "[Escalation - Dealer Forward] Dashboard warning light keeps coming on"
    )
    assert "forwarded to your dealership" in dealer["body"]


async def test_plain_text_bodies_match_notify_escalation() -> None:
    """With the HTML flag off, the new path is today's mail: same subject and
    body as notify_escalation given the same title and transcript."""
    content = _content(agent_message=None)
    summary = "Ahmad: My dashboard light is on\nProton: Sorry to hear that"
    settings = _settings(escalation_reply_to_template="support+case{conv_id}@proton.my")

    legacy = _Sender()
    await _notifier(legacy, settings=settings).notify_escalation(
        conv_id="335",
        title=content.title,
        body=summary,
        department="aftersales",
        dealer="petaling_jaya",
        customer_email=CUSTOMER,
        ack_transport="none",
    )
    new = _Sender()
    await _notify(_notifier(new, settings=settings), content=content)

    shape = [(c["to"], c["cc"], c["subject"], c["body"], c["reply_to"]) for c in legacy.calls]
    assert [(c["to"], c["cc"], c["subject"], c["body"], c["reply_to"]) for c in new.calls] == shape


# --- honest per-leg results --------------------------------------------------------


async def test_failed_leg_reported_false_and_audited_failed() -> None:
    audit = InMemoryAuditLog()
    sender = _Sender(refuse={"pj@dealer.example"}, explode={"cs@proton.my"})
    results = await _notify(
        _notifier(sender, audit=audit),
        departments=["aftersales", "cs"],
        dealers=["petaling_jaya"],
        audit_ctx={"actor_name": "Yuda", "actor_user_id": 9, "actor_source": "escalate-dialog"},
    )

    assert results == {
        "dept:aftersales": True,
        "dept:cs": False,
        "dealer:petaling_jaya": False,
    }
    rows = {tuple(e.recipients or []): e for e in await audit.list_for_ticket("335")}
    assert rows[("alice@proton.my",)].delivery_status == ESCALATION_DELIVERED
    assert rows[("cs@proton.my",)].delivery_status == ESCALATION_FAILED
    assert rows[("pj@dealer.example",)].delivery_status == ESCALATION_FAILED
    assert rows[("pj@dealer.example",)].to_state == "ESCALATION_DEALER"
    assert rows[("alice@proton.my",)].to_state == "ESCALATION_PIC"
    assert rows[("alice@proton.my",)].actor_name == "Yuda"
    assert rows[("alice@proton.my",)].actor_user_id == 9
    assert rows[("alice@proton.my",)].actor_source == "escalate-dialog"


async def test_unresolvable_targets_reported_false_with_a_reason() -> None:
    audit = InMemoryAuditLog()
    sender = _Sender()
    results = await _notify(
        _notifier(sender, audit=audit),
        departments=["charging"],
        dealers=["nowhere"],
    )

    assert results == {"dept:charging": False, "dealer:nowhere": False}
    assert sender.calls == []
    entries = await audit.list_for_ticket("335")
    assert len(entries) == 2
    assert all(e.delivery_status == ESCALATION_FAILED for e in entries)
    assert all(e.remark for e in entries)


async def test_pic_legs_off_when_escalation_email_disabled() -> None:
    """Same gate notify_escalation applies to its PIC leg; dealers are ungated
    there too."""
    sender = _Sender()
    results = await _notify(_notifier(sender, settings=_settings(escalation_email_enabled=False)))
    assert results == {"dept:aftersales": False, "dealer:petaling_jaya": True}
    assert sender.to("alice@proton.my") == []


async def test_a_lookup_that_raises_costs_only_its_own_leg() -> None:
    class _BrokenStore:
        async def get(self, dealer: str) -> DealerRecord | None:
            raise RuntimeError("firestore down")

    sender = _Sender()
    notifier = _notifier(sender)
    notifier._dealer_store = _BrokenStore()  # type: ignore[assignment]
    results = await _notify(notifier)
    assert results == {"dept:aftersales": True, "dealer:petaling_jaya": False}


# --- when it happened (R12) ------------------------------------------------------------


async def test_escalated_at_filled_in_when_missing() -> None:
    sender = _Sender()
    await _notify(
        _notifier(
            sender,
            settings=_settings(
                escalation_html_email_enabled=True, reporting_timezone="Asia/Kuala_Lumpur"
            ),
        ),
        content=_content(escalated_at=None),
        dealers=[],
    )
    (pic,) = sender.to("alice@proton.my")
    assert re.search(
        r"escalated this case to Aftersales PIC on \d{1,2} [A-Z][a-z]{2} \d{4}, \d{2}:\d{2}\.",
        pic["body"],
    )


async def test_escalated_at_kept_when_given() -> None:
    sender = _Sender()
    await _notify(
        _notifier(sender, settings=_settings(escalation_html_email_enabled=True)),
        dealers=[],
    )
    (pic,) = sender.to("alice@proton.my")
    assert "on 10 Dec 2026, 09:12." in pic["body"]


# --- sent_to: who each ok leg really mailed ----------------------------------


async def test_notify_targets_reports_sent_to_for_ok_legs_only() -> None:
    sender = _Sender(refuse={"pj@dealer.example"})
    notifier = EscalationNotifier(
        _settings(email_blocked_recipients="Blocked@p.example"),
        PicRegistry(
            {
                "aftersales": PicEntry(
                    pic_name="Pic",
                    pic_email="Pic@p.example",
                    pic_whatsapp="",
                    cc_emails=["picc@p.example", "blocked@p.example"],
                )
            }
        ),
        sender,  # type: ignore[arg-type]
        None,
        _noop_merge,
        dealer_store=_DealerStore(),  # type: ignore[arg-type]
    )
    sent_to: dict[str, list[str]] = {}
    results = await _notify(notifier, sent_to=sent_to)

    assert results == {"dept:aftersales": True, "dealer:petaling_jaya": False}
    assert sent_to == {"dept:aftersales": ["pic@p.example", "picc@p.example"]}


# --- the PIC's WhatsApp (E1) -------------------------------------------------

_AFTERSALES_WA = PicEntry(
    pic_name="Alice Tan",
    pic_email="alice@proton.my",
    pic_whatsapp=["+60111111111", "+60122222222"],
    cc_emails=["aftersales-mgr@proton.my"],
)


class _Twilio:
    def __init__(self, explode: bool = False) -> None:
        self.templates: list[tuple[str, Any]] = []
        self.messages: list[Any] = []
        self._explode = explode

    async def send_template_checked(self, to: str, template: Any) -> bool:
        if self._explode:
            raise RuntimeError("twilio down")
        self.templates.append((to, template))
        return True

    async def send_message(self, *a: Any, **k: Any) -> None:
        self.messages.append((a, k))


def _wa_settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {
        "escalation_whatsapp_enabled": True,
        "escalation_policy_dry_run": False,
        "whatsapp_template_sids_json": '{"pic_alert": "HX9"}',
    }
    base.update(kw)
    return _settings(**base)


def _wa_notifier(
    sender: _Sender, twilio: Any, *, settings: Settings | None = None, audit: Any = None
) -> EscalationNotifier:
    return EscalationNotifier(
        settings or _wa_settings(),
        PicRegistry({"aftersales": _AFTERSALES_WA, "cs": _CS}),
        sender,  # type: ignore[arg-type]
        twilio,
        _noop_merge,
        dealer_store=_DealerStore(),  # type: ignore[arg-type]
        audit=audit,
    )


async def test_pic_with_numbers_gets_pic_alert_template() -> None:
    twilio, audit = _Twilio(), InMemoryAuditLog()

    await _notify(
        _wa_notifier(_Sender(), twilio, audit=audit),
        content=_content(customer_phone=None),
        dealers=["petaling_jaya"],
    )

    assert [t[0] for t in twilio.templates] == ["whatsapp:+60111111111", "whatsapp:+60122222222"]
    tpl = twilio.templates[0][1]
    assert tpl.content_sid == "HX9"
    assert tpl.variables["1"] == "335"
    assert tpl.variables["2"] == "aftersales"
    assert tpl.variables["3"] == "petaling_jaya"
    rows = [e for e in await audit.list_for_ticket("335") if e.to_state == "ESCALATION_PIC_WHATSAPP"]
    assert len(rows) == 1
    assert rows[0].transport == "whatsapp"
    assert twilio.messages == []


async def test_flag_off_makes_no_twilio_call() -> None:
    off_twilio = _Twilio()
    audit_off, audit_none = InMemoryAuditLog(), InMemoryAuditLog()

    off = await _notify(
        _wa_notifier(
            _Sender(), off_twilio, settings=_wa_settings(escalation_whatsapp_enabled=False),
            audit=audit_off,
        )
    )
    base = await _notify(
        _wa_notifier(
            _Sender(), None, settings=_wa_settings(escalation_whatsapp_enabled=False),
            audit=audit_none,
        )
    )

    assert off == base
    assert off_twilio.templates == [] and off_twilio.messages == []
    assert len(await audit_off.list_for_ticket("335")) == len(await audit_none.list_for_ticket("335"))


async def test_failed_email_leg_gets_no_whatsapp() -> None:
    twilio = _Twilio()

    results = await _notify(
        _wa_notifier(_Sender(refuse={"alice@proton.my"}), twilio), dealers=[]
    )

    assert results == {"dept:aftersales": False}
    assert twilio.templates == []


async def test_dealer_leg_gets_no_whatsapp() -> None:
    twilio = _Twilio()

    await _notify(_wa_notifier(_Sender(), twilio), departments=[], dealers=["petaling_jaya"])

    assert twilio.templates == []


async def test_no_pic_alert_sid_never_sends_free_text() -> None:
    twilio = _Twilio()

    await _notify(
        _wa_notifier(_Sender(), twilio, settings=_wa_settings(whatsapp_template_sids_json="")),
    )

    assert twilio.templates == [] and twilio.messages == []


async def test_dry_run_env_sends_nothing() -> None:
    twilio = _Twilio()

    await _notify(
        _wa_notifier(_Sender(), twilio, settings=_wa_settings(escalation_policy_dry_run=True)),
    )

    assert twilio.templates == [] and twilio.messages == []


async def test_result_map_unchanged_by_whatsapp() -> None:
    expected = {"dept:aftersales": True, "dealer:petaling_jaya": True}

    off = await _notify(
        _wa_notifier(_Sender(), None, settings=_wa_settings(escalation_whatsapp_enabled=False))
    )
    on = await _notify(_wa_notifier(_Sender(), _Twilio()))
    boom = await _notify(_wa_notifier(_Sender(), _Twilio(explode=True)))

    assert off == on == boom == expected


async def test_pic_number_equal_to_customer_is_not_messaged() -> None:
    twilio = _Twilio()

    await _notify(
        _wa_notifier(_Sender(), twilio),
        content=_content(customer_phone="+60 11-111 1111"),
    )

    assert [t[0] for t in twilio.templates] == ["whatsapp:+60122222222"]


async def test_template_variables_carry_no_customer_data() -> None:
    twilio = _Twilio()
    content = _content(customer_phone="+60199999999")

    await _notify(_wa_notifier(_Sender(), twilio), content=content)

    values = " ".join(v for _, t in twilio.templates for v in t.variables.values())
    assert twilio.templates
    for secret in ("Ahmad", "+60199999999", CUSTOMER, "dashboard light is on", "Sorry to hear"):
        assert secret not in values

"""EscalationNotifier — side-effects on case escalation (Phase 2, items 13+14).

Orchestrates:
1. Email the PIC (To) + the department's CC "relevant personnel" (gated by
   escalation_cc_pic); body references the Chatwoot conversation.
2. WhatsApp alert to the PIC's registered number via Twilio.
3. Write `case_state=WIP` to the Chatwoot conversation custom attributes.

All three are best-effort: a failure in any step logs a warning and does NOT
propagate — the escalation itself (Chatwoot labels) has already succeeded
before this is called.

`notify_escalation` is the EM-7 one-PIC/one-dealer fan-out from the label
path. `notify_targets` is its list-based sibling for the Escalate dialog: same
recipients, CCs, acknowledgement and audit rows, but for any number of
departments and dealers, and it returns whether each one was really sent so
the caller can record who has been told.
"""

from __future__ import annotations

import asyncio
import json
import textwrap
from collections.abc import Callable, Coroutine
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import structlog

from chatbot.features.chat import whatsapp_templates
from chatbot.features.chat.audit_events import (
    EVENT_ESCALATION_NOTIFY,
    mask_recipient,
    record_event,
)
from chatbot.features.chat.case_state import CHATWOOT_CASE_STATE_ATTR, CaseState
from chatbot.features.chat.crm_links import case_reply_to, crm_case_link
from chatbot.features.chat.escalation_attachments import AttachmentFetcher
from chatbot.features.chat.escalation_attachments import collect as collect_attachments
from chatbot.features.chat.escalation_email import EscalationContent, render_internal
from chatbot.features.chat.escalation_targets import (
    display_name,
    join_names,
    keys_for,
    target_name,
)
from chatbot.features.chat.escalation_whatsapp import WhatsAppResult, send_escalation_whatsapp
from chatbot.features.chat.settings_facade import get_effective_value
from chatbot.features.metrics.email_sender import blocked_recipients

# Delivery outcomes recorded on each escalation leg. `delivered` means the SMTP
# handoff succeeded -- NOT that the mail was accepted by the recipient's server.
# A bounce that comes back later is caught by the agent service's bounce handler
# (agent/app/services/bounce_handler.py, behind BOUNCE_HANDLING_ENABLED), which
# stamps `escalation_bounced_at`; this module only knows about the send itself.
ESCALATION_DELIVERED = "delivered"
ESCALATION_FAILED = "failed"
# A WhatsApp alert the mock sender (WHATSAPP_ALERTS_MOCK_ENABLED) noted on the case
# instead of sending. Never "delivered".
ESCALATION_MOCKED = "mocked"

# Conversation custom attribute stamped (ISO UTC, once) when an escalation leg
# could not be sent at all. Its sibling `escalation_bounced_at` is stamped by
# the agent service when a bounce comes back; the CRM flags either one.
SEND_FAILED_ATTR = "escalation_send_failed_at"

# The _record_delivery actor kwargs a notify_targets caller may pass in audit_ctx.
_AUDIT_CTX_KEYS = ("actor_name", "actor_user_id", "sla_status", "actor_source")

# The error a leg records when send() answered False. send() never raises
# since the escalation rework: a header with CR/LF or a bad attachment, which
# used to raise out of it, is now caught inside and answered False. So every
# caller reads the answer, and the legacy legs (_send_email, the dealer
# forward, the customer acknowledgement, a ladder rung) treat False exactly as
# they treated a raised send before (final review M2): a failed audit row, the
# send-failed stamp, the failure note.
_NOT_ACCEPTED = "the mail server did not accept the message"

# What the SOP asks the recipient of each rung to do. Kept beside the send so
# a reminder says what a reminder has to say -- "please action this promptly"
# is the right line for a first contact and far too soft for a 2nd reminder
# addressed to a Dealer Owner.
_STEP_EXPECTATION = {
    3: "Please confirm the action taken and provide a status update.",
    4: "Immediate action and a resolution status are required.",
    5: (
        "Respond within 1 hour. Failure to respond is a non-compliance under "
        "the Daily Complaint Clause."
    ),
}

if TYPE_CHECKING:
    from chatbot.features.chat.adapters.tenant_settings_store import TenantSettingsStorePort
    from chatbot.features.chat.adapters.twilio_channel import TwilioChannelAdapter
    from chatbot.features.chat.escalation_policy import EscalationStep
    from chatbot.features.chat.pic_registry import PicEntry, PicRegistry
    from chatbot.features.chat.pic_store import DealerStore
    from chatbot.features.metrics.email_sender import SmtpEmailSender
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

# Type alias: ChatwootAdapter._merge_custom_attributes's signature (ticket_id,
# attributes) -> None. Package C Task 5 review fix (Critical 1, round 2):
# _write_case_state below used to call a raw ChatwootAdapter._request-shaped
# callable directly, with a bare `{"custom_attributes": {...}}` POST body --
# but Chatwoot's custom-attributes endpoint REPLACES the whole object, so
# that call was clobbering case_category/recording_url/external_id/etc.
# every time an escalation fired (notify() calls _write_case_state
# unconditionally, before create_ticket/open_handoff's own now-merge-safe
# custom_attrs write -- so a reused conversation's prior attributes were
# being wiped one frame before this class's own caller had a chance to
# preserve them). This is now injected as ChatwootAdapter._merge_custom_
# attributes itself (GET, union, POST -- see that method's docstring), not
# a hand-rolled reimplementation. The type alias below is deliberately
# narrow (not the old raw-request shape) so a future accidental revert to
# injecting `_request` again is a mypy error, not a silent regression.
_CWGetConversation = Callable[[str], Coroutine[Any, Any, dict[str, Any] | None]]
_CWPostMessage = Callable[[str, dict[str, Any]], Coroutine[Any, Any, Any]]
_CWMergeCustomAttributes = Callable[[str, dict[str, Any]], Coroutine[Any, Any, None]]


def build_dealer_email_map(settings: Settings) -> dict[str, list[str]]:
    """Parse dealer_email_map_json into a lower-cased slug -> [email] dict.

    A value may be a single string (the original shape) or a list of
    addresses (dealers as groups) -- mirrors build_pic_registry's fail-safe
    parsing so a misconfigured map never crashes the app, it just means fewer
    dealers resolve. Returns {} on absent/blank/malformed JSON, and silently
    drops entries that are neither a non-empty string nor a list containing
    at least one address.
    """
    raw = (settings.dealer_email_map_json or "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    result: dict[str, list[str]] = {}
    for key, val in data.items():
        if not isinstance(key, str):
            continue
        if isinstance(val, str) and val:
            result[key.lower()] = [val]
        elif isinstance(val, list):
            members = [str(v) for v in val if isinstance(v, str) and v]
            if members:
                result[key.lower()] = members
    return result


class EscalationNotifier:
    """Fire the three escalation side-effects for a newly escalated case."""

    def __init__(
        self,
        settings: Settings,
        pic_registry: PicRegistry,
        email_sender: SmtpEmailSender,
        twilio_adapter: TwilioChannelAdapter | None,
        chatwoot_request: _CWMergeCustomAttributes,
        dealer_email_map: dict[str, list[str]] | None = None,
        dealer_store: DealerStore | None = None,
        tenant_settings_store: TenantSettingsStorePort | None = None,
        chatwoot_post_message: _CWPostMessage | None = None,
        attachment_fetcher: AttachmentFetcher | None = None,
        audit: Any | None = None,
        presence: Any | None = None,
        chatwoot_get_conversation: _CWGetConversation | None = None,
    ) -> None:
        self._settings = settings
        self._pic_registry = pic_registry
        self._email_sender = email_sender
        self._twilio = twilio_adapter
        self._cw = chatwoot_request
        self._dealer_email_map = dealer_email_map or {}
        self._dealer_store = dealer_store
        # Task 18: lets the customer ack body be operator-edited from the CRM
        # (Knowledge Settings) rather than fixed at deploy time. None (the
        # default) means "no store configured" -- _resolve_ack_template then
        # falls back to self._settings.email_escalation_ack_template exactly
        # as before, so this is byte-identical to pre-Task-18 behavior when
        # unset.
        self._tenant_settings_store = tenant_settings_store
        # P2: posts the customer acknowledgement into the conversation thread
        # on every non-Email channel. None means "not wired" -- a composition
        # root that predates P2 simply sends no chat ack, rather than raising.
        self._post_message = chatwoot_post_message
        # P2: pulls the customer's photos/PDFs into the internal legs. None
        # means "not wired" -- no attachment work is attempted at all.
        self._attachment_fetcher = attachment_fetcher
        # P2: records what each leg actually delivered. None = not wired, and
        # the sends proceed regardless -- recording the escalation matters
        # less than making it.
        self._audit = audit
        # P2 task 6: reads who is actually on duty, to WIDEN the PIC leg's
        # recipients. None = not wired; gated additionally by
        # escalation_presence_check_enabled so the API call is opt-in.
        self._presence = presence
        # Reads a conversation so the send-failure stamp never overwrites an
        # earlier one. None = not wired, and the stamp is then skipped.
        self._cw_get = chatwoot_get_conversation

    async def notify(
        self,
        *,
        conv_id: str,
        title: str,
        body: str,
        department: str | None,
    ) -> PicEntry | None:
        """Run all three side-effects; return the resolved PicEntry or None.

        The email references the Chatwoot conversation -- this is the
        Chatwoot-only deployment path.
        """
        pic = await self._resolve_pic(department)

        await self._write_case_state(conv_id)

        if pic is None:
            _log.info("escalation_notifier_no_pic_for_dept", department=department)
            return None

        if self._settings.escalation_email_enabled:
            self._send_email(
                pic,
                conv_id=conv_id,
                title=title,
                body=body,
            )
        await self._send_wa(pic, conv_id=conv_id, title=title, category=department)
        return pic

    def _reply_to_for(self, conv_id: str) -> str | None:
        """Correlation Reply-To for this conversation, or None when the
        template is unset (the default -- mail then goes out untagged, byte-
        identical to pre-reply-loop behavior). An invalid template also gives
        None: this runs inline while the send()'s subject= is built, before the
        broad except around the send() call, so it must never raise."""
        return case_reply_to(self._settings, conv_id)

    def _case_tag(self, conv_id: str) -> str:
        """`[CASE-n] ` subject prefix, or "" when the reply loop is off.

        Internal mail (PIC/dealer) only -- the customer ack never carries a
        visible tag, so that thread stays clean for the customer.
        """
        return f"[CASE-{conv_id}] " if self._reply_to_for(conv_id) else ""

    async def _resolve_pic(self, department: str | None) -> PicEntry | None:
        if not department:
            return None
        # dept label is "dept_apps" — strip prefix if present
        key = department.removeprefix("dept_")
        return await self._pic_registry.lookup(key)

    async def _pic_recipients(self, pic: PicEntry, department: str | None) -> list[str]:
        """Who the PIC leg actually mails.

        Without the on-duty check this is just the PIC, exactly as before. With
        it, an offline PIC's online colleagues are added so somebody at their
        desk sees the escalation -- the PIC is never dropped, so this can only
        ever widen the list.
        """
        base = [pic.pic_email] if pic.pic_email else []
        if not getattr(self._settings, "escalation_presence_check_enabled", False):
            return base
        if self._presence is None or not department:
            return base
        try:
            resolution = await self._pic_registry.resolve(
                department.removeprefix("dept_"), presence=self._presence
            )
        except Exception as exc:
            _log.warning("escalation_presence_resolve_failed", error=str(exc))
            return base
        return resolution.recipients or base

    async def _record_delivery(
        self,
        conv_id: str,
        *,
        leg: str,
        recipients: list[str],
        transport: str,
        ok: bool,
        error: str = "",
        mocked: bool = False,
        actor_name: str | None = None,
        actor_user_id: int | None = None,
        sla_status: str | None = None,
        actor_source: str | None = None,
    ) -> None:
        """Write one audit row per escalation leg, and warn the operator when
        a leg failed.

        Both halves are best-effort and independent. A dead audit store or an
        unpostable note must never stop the remaining legs -- an escalation
        that reached the dealer but was not logged is a reporting gap; one that
        never left is the failure this package exists to prevent.
        """
        if mocked:
            status = ESCALATION_MOCKED  # not a delivery and not a failure
        else:
            status = ESCALATION_DELIVERED if ok else ESCALATION_FAILED
        # record_event never raises: a dead audit store must not stop a leg.
        await record_event(
            self._audit,
            event_type=EVENT_ESCALATION_NOTIFY,
            target=f"case:{conv_id}",
            ticket_id=conv_id,
            actor_user_id=actor_user_id,
            actor_name=actor_name or "escalation-notifier",
            from_state="OPEN",
            to_state=f"ESCALATION_{leg.upper()}",
            remarks=error,
            sla_status=sla_status,
            actor_source=actor_source or "agent-service",
            # Final review M2: same trail rule as the ladder -- e-mail in
            # full, a phone-shaped recipient masked (privacy.pii). The
            # operator note below still names it in full.
            recipients=[mask_recipient(r) for r in recipients],
            transport=transport,
            delivery_status=status,
        )

        if not ok and not mocked:
            await self._stamp_send_failed(conv_id)

        if ok or mocked or not getattr(self._settings, "escalation_failure_note_enabled", False):
            return
        if self._post_message is None:
            return
        # Private: this is an internal delivery problem. The customer must
        # never be told their escalation email bounced off our own SMTP.
        try:
            await self._post_message(
                conv_id,
                {
                    "content": (
                        f"⚠️ The {leg} escalation could not be delivered to "
                        f"{', '.join(recipients)}. Please contact them directly. "
                        f"({error})"
                    ),
                    "private": True,
                },
            )
        except Exception as exc:
            _log.warning(
                "escalation_failure_note_failed", conv_id=conv_id, error=str(exc)
            )

    async def mark_send_failed(self, conv_id: str) -> None:
        """Public entry for callers that sent mail themselves (the ladder's
        reminders) and saw it fail. First failure wins; never raises."""
        await self._stamp_send_failed(conv_id)

    async def _stamp_send_failed(self, conv_id: str) -> None:
        """Mark the case so the CRM can flag undelivered escalation mail.

        First failure wins: an existing stamp is never overwritten, and an
        unreadable conversation is never stamped blind (the merge writer would
        replace a stamp we could not see). Fail-open -- a dead Chatwoot must
        not stop the remaining legs.
        """
        if self._cw_get is None:
            return
        try:
            conv = await self._cw_get(conv_id)
            attrs = (conv or {}).get("custom_attributes")
            if conv is None or (isinstance(attrs, dict) and attrs.get(SEND_FAILED_ATTR)):
                return
            await self._cw(conv_id, {SEND_FAILED_ATTR: datetime.now(UTC).isoformat()})
        except Exception as exc:
            _log.warning("escalation_send_failed_stamp_failed", conv_id=conv_id, error=str(exc))

    async def _collect_attachments(self, conv_id: str) -> tuple[list, list[str]]:
        """The customer's evidence, for the internal legs only.

        Returns empty lists when the feature is off or no fetcher is wired --
        and in the off case `collect` short-circuits before any HTTP call, so
        a tenant that has not opted in pays nothing.
        """
        if self._attachment_fetcher is None:
            return [], []
        return await collect_attachments(
            self._attachment_fetcher,
            conv_id,
            budget_bytes=int(
                getattr(self._settings, "escalation_attachment_budget_bytes", 0) or 0
            ),
        )

    # The two plain-text bodies below are shared by notify_escalation and the
    # plain-text mode of notify_targets, so the two paths cannot drift. The
    # template indentation is load-bearing: dedent() runs after interpolation,
    # so a multi-line summary leaves every template line indented as written.
    def _pic_body(self, *, conv_id: str, title: str, body: str, skipped: list[str]) -> str:
        reference = f"Chatwoot conversation #{conv_id}"
        email_body = textwrap.dedent(f"""\
            A case has been escalated to your team.

            Subject  : {title}
            Reference: {reference}

            --- Summary ---
            {body}

            Please action this case promptly.
        """)
        return self._with_skip_notes(email_body, skipped)

    def _dealer_body(self, *, conv_id: str, title: str, body: str, skipped: list[str]) -> str:
        email_body = textwrap.dedent(f"""\
            A case has been escalated and forwarded to your dealership.

            Subject  : {title}
            Reference: Chatwoot conversation #{conv_id}

            --- Summary ---
            {body}

            Please action this case promptly.
        """)
        return self._with_skip_notes(email_body, skipped)

    @staticmethod
    def _with_skip_notes(body: str, skipped: list[str]) -> str:
        """Tell the reader what they did NOT receive.

        A PIC who can see that a photo exists but did not arrive can go and
        look at it. One who is told nothing does not know to."""
        if not skipped:
            return body
        lines = "\n".join(f"  - {note}" for note in skipped)
        return f"{body}\n\n--- Attachments not included ---\n{lines}\n"

    def _send_email(
        self,
        pic: PicEntry,
        *,
        conv_id: str,
        title: str,
        body: str,
        attachments: list | None = None,
        skipped: list[str] | None = None,
        recipients: list[str] | None = None,
    ) -> tuple[bool, str]:
        # CC the department's configured "relevant personnel" (managers / DLs),
        # gated by escalation_cc_pic. Empty list = To-the-PIC only.
        cc = list(pic.cc_emails) if self._settings.escalation_cc_pic else []
        email_body = self._pic_body(conv_id=conv_id, title=title, body=body, skipped=skipped or [])
        try:
            accepted = self._email_sender.send(
                to=list(recipients or [pic.pic_email]),
                cc=cc,
                subject=f"[Escalation] {self._case_tag(conv_id)}{title}",
                body=email_body,
                attachments=list(attachments or []),
                reply_to=self._reply_to_for(conv_id),
            )
        except Exception as exc:
            _log.warning("escalation_email_failed", pic_email=pic.pic_email, error=str(exc))
            return False, str(exc)
        if accepted is False:  # as a raised send was treated (_NOT_ACCEPTED)
            _log.warning("escalation_email_failed", pic_email=pic.pic_email, error=_NOT_ACCEPTED)
            return False, _NOT_ACCEPTED
        return True, ""

    def send_ladder_step(
        self,
        *,
        conv_id: str,
        step: EscalationStep,
        to: list[str],
        cc: list[str],
        title: str,
        body: str,
        elapsed_working_hours: float,
    ) -> tuple[bool, str]:
        """Send one rung of the dealer ladder.

        Deliberately not routed through `_send_email`: that builds the
        first-contact "a case has been escalated to your team" body, and a
        reminder addressed to a Dealer Owner has to say something different --
        which rung this is, how long the case has been unanswered, and what
        response the SOP requires. Same `[CASE-n]` tag and Reply-To, so a
        reminder reply links back onto the case exactly like the first mail.

        Empty ``to`` is the caller's mistake to avoid; refused here as well
        because an email with only CC recipients would reach the wider group
        while the person actually being chased receives nothing.
        """
        if not to:
            return False, "no recipients"

        required = _STEP_EXPECTATION.get(step.step_no, "Please action this case promptly.")
        prefix = f"[{step.label}] " if step.label else "[Escalation] "
        email_body = textwrap.dedent(f"""\
            {step.label or "Escalation"} -- case unanswered for {elapsed_working_hours:.1f} working hours.

            Subject  : {title}
            Reference: Chatwoot conversation #{conv_id}

            --- Summary ---
            {body}

            {required}
        """)
        try:
            accepted = self._email_sender.send(
                to=list(to),
                cc=list(cc),
                subject=f"{prefix}{self._case_tag(conv_id)}{title}",
                body=email_body,
                attachments=[],
                reply_to=self._reply_to_for(conv_id),
            )
        except Exception as exc:
            _log.warning(
                "escalation_ladder_send_failed",
                conv_id=conv_id,
                step_no=step.step_no,
                error=str(exc),
            )
            return False, str(exc)
        if accepted is False:  # as a raised send was treated (_NOT_ACCEPTED)
            _log.warning(
                "escalation_ladder_send_failed",
                conv_id=conv_id,
                step_no=step.step_no,
                error=_NOT_ACCEPTED,
            )
            return False, _NOT_ACCEPTED
        return True, ""

    async def send_whatsapp(
        self,
        *,
        conv_id: str,
        leg: str,
        numbers: list[str],
        template: whatsapp_templates.TemplateMessage | None,
        customer_phone: str | None,
        dry_run: bool,
    ) -> WhatsAppResult:
        """Template-only WhatsApp to *numbers* via the one guarded sender."""
        return await send_escalation_whatsapp(
            self._settings,
            self._twilio,
            conv_id=conv_id,
            leg=leg,
            numbers=numbers,
            template=template,
            customer_phone=customer_phone,
            dry_run=dry_run,
        )

    async def raise_phone_task(
        self,
        *,
        conv_id: str,
        step: EscalationStep,
        contacts: list[str],
        deadline: datetime,
    ) -> bool:
        """Step 5: the SOP says telephone, so the CRM raises a task, not mail.

        Placing the call automatically is Package C's job and is deliberately
        out of scope here. What this owes the agent is everything they need to
        make it: who to ring, what the case is, and the one-hour clock that
        starts when they do. `follow_up_at` puts it in the existing My-Tasks
        view rather than inventing a surface for one step of one flow.

        Best-effort like every other leg. Returns whether the note landed --
        the sweep stamps the step either way, because a repeated step-5 note
        every five minutes would be worse than a missed one.
        """
        if self._post_message is None:
            _log.info("escalation_phone_task_unwired", conv_id=conv_id)
            return False

        who = ", ".join(contacts) if contacts else "the dealer principal, then the owner"
        note = textwrap.dedent(f"""\
            ☎️ FINAL ESCALATION -- TELEPHONE REQUIRED

            The dealer has not responded through {step.delay_working_hours:.0f} working
            hours of written escalation. Under the SOP this step is a phone call,
            not an email.

            Call, in order: {who}
            Response required within 1 hour of the call.
            Failure to respond is a non-compliance under the Daily Complaint Clause.

            Record the outcome of the call on this case.
        """)
        try:
            await self._post_message(conv_id, {"content": note, "private": True})
        except Exception as exc:
            _log.warning("escalation_phone_task_note_failed", conv_id=conv_id, error=str(exc))
            return False

        # The deadline is a separate best-effort write: an agent who has the
        # note has what they need to act, so a failed attribute write must not
        # cost them the note.
        try:
            await self._cw(conv_id, {"follow_up_at": deadline.isoformat()})
        except Exception as exc:
            _log.warning("escalation_phone_task_deadline_failed", conv_id=conv_id, error=str(exc))
        return True

    async def _send_wa(
        self,
        pic: PicEntry,
        *,
        conv_id: str,
        title: str,
        category: str | None = None,
        dealer: str | None = None,
    ) -> None:
        if self._twilio is None:
            return
        to = "whatsapp:" + pic.primary_whatsapp.removeprefix("whatsapp:")
        text = f"🔔 New escalation (case {conv_id}): {title}. Please review and action."
        try:
            tmpl = whatsapp_templates.pic_alert(
                self._settings, conv_id=conv_id, category=category, dealer=dealer
            )
            if tmpl is not None:
                await self._twilio.send_template(to, tmpl)
            else:
                await self._twilio.send_message(conversation_id=to, text=text)
        except Exception as exc:
            _log.warning("escalation_wa_failed", to=to, error=str(exc))

    async def notify_escalation(
        self,
        *,
        conv_id: str,
        title: str,
        body: str,
        department: str | None,
        dealer: str | None,
        customer_email: str | None,
        ack_transport: str = "email",
        customer_subject: str | None = None,
        customer_in_reply_to: str | None = None,
        actor_name: str | None = None,
        actor_user_id: int | None = None,
        sla_status: str | None = None,
        actor_source: str | None = None,
    ) -> None:
        """Escalation fan-out (EM-7) for a conversation a human labelled
        `escalate` -- reached only via the /escalation/notify endpoint, called
        from agent/'s maybe_escalate(). Independent of notify(), which is the
        AI's own autonomous escalation path and is never touched here.

        Three independent, best-effort sends: customer ack, PIC email, dealer
        forward. Each failure is logged and does not affect the others.

        ``ack_transport`` decides only how the CUSTOMER is acknowledged --
        ``email`` (mail, the pre-P2 behaviour and the default), ``conversation``
        (an outgoing message in the thread) or ``none`` (voice: the caller has
        already been spoken to). The PIC and dealer legs never depended on the
        channel and are unaffected by it.

        ``customer_in_reply_to`` threads the acknowledgement onto the mail the
        customer actually sent. Like ``customer_subject`` it is the customer
        leg's alone: the PIC and dealer legs are new threads to different
        people, and threading them onto the customer's mail would be wrong.

        ``customer_subject`` is the customer leg's subject and ONLY the
        customer leg's. ``title`` is the first ~100 characters of the
        customer's own first message: exactly what a PIC triaging an inbox
        wants to see, and exactly what the customer must not be sent -- a
        2026-08-19 live run mailed him his own words cut mid-word. Absent
        (an agent service that predates this) falls back to the old
        ``f"Update on your case: {title}"`` so that deploy stays
        byte-identical.
        """
        # Who/what the audit rows attribute the escalation to (FIX-17). Absent
        # (an agent service that predates it) leaves the service actor.
        audit_ctx = {
            "actor_name": actor_name,
            "actor_user_id": actor_user_id,
            "sla_status": sla_status,
            "actor_source": actor_source,
        }
        if self._settings.email_escalation_ack_enabled:
            if ack_transport == "email" and customer_email:
                ok, error = await self._send_customer_ack(
                    customer_email,
                    conv_id=conv_id,
                    title=title,
                    customer_subject=customer_subject,
                    in_reply_to=customer_in_reply_to,
                )
                await self._record_delivery(
                    conv_id,
                    leg="customer_ack",
                    recipients=[customer_email],
                    transport="email",
                    ok=ok,
                    error=error,
                    **audit_ctx,
                )
            elif ack_transport == "conversation":
                await self._send_chat_ack(conv_id, title=title)

        # Collected ONCE for both internal legs -- two fetches of the same
        # files would double the download cost for no benefit. Never passed to
        # the customer ack: they sent these files, and mailing them back is at
        # best noise and at worst a privacy surprise when a case has been
        # touched by several people.
        attachments, skipped = await self._collect_attachments(conv_id)

        if self._settings.escalation_email_enabled:
            pic = await self._resolve_pic(department)
            if pic is not None:
                recipients = await self._pic_recipients(pic, department)
                ok, error = self._send_email(
                    pic,
                    conv_id=conv_id,
                    title=title,
                    body=body,
                    attachments=attachments,
                    skipped=skipped,
                    recipients=recipients,
                )
                await self._record_delivery(
                    conv_id,
                    leg="pic",
                    recipients=recipients,
                    transport="email",
                    ok=ok,
                    error=error,
                    **audit_ctx,
                )

        if dealer:
            ok, error, dealer_emails = await self._send_dealer_forward(
                dealer,
                conv_id=conv_id,
                title=title,
                body=body,
                customer_email=customer_email,
                attachments=attachments,
                skipped=skipped,
            )
            if dealer_emails:
                await self._record_delivery(
                    conv_id,
                    leg="dealer",
                    recipients=dealer_emails,
                    transport="email",
                    ok=ok,
                    error=error,
                    **audit_ctx,
                )

    async def notify_targets(
        self,
        *,
        content: EscalationContent,
        departments: list[str],
        dealers: list[str],
        ack_transport: str | None,
        customer_subject: str | None,
        audit_ctx: dict[str, Any],
        attach_files: bool = True,
        sent_to: dict[str, list[str]] | None = None,
    ) -> dict[str, bool]:
        """Email one escalation round to a list of departments and dealers.

        Returns ``{target_key: sent_ok}`` for every distinct department and
        dealer passed in (``keys_for`` order: departments, then dealers). A
        leg is ok only when ``send()`` returned True: the caller records ok
        targets as notified and never mails them again, so a refused send
        reported as ok would leave someone never told. Choosing who is new,
        recording them and serialising concurrent rounds is the caller's job.

        Per leg, the same rules as ``notify_escalation``: a department mails
        its PIC (widened by the on-duty check) and CCs its personnel when
        ``escalation_cc_pic``, gated by ``escalation_email_enabled``; a dealer
        mails its group and CCs its personnel when ``escalation_cc_dealer``,
        never the customer. A target nobody can be mailed at reports False
        with an audit row saying why. ``ack_transport`` (None = no
        acknowledgement) acknowledges the customer once, as there. Attachments
        are collected once for every leg, and not at all when ``attach_files``
        is False. With ``escalation_html_email_enabled`` each leg is the
        rendered email; otherwise today's plain-text mail. When ``sent_to`` is
        given, each ok leg gets ``sent_to[key] = to + cc`` as routed (minus
        blocked addresses, lowercased, de-duplicated, To first); failed legs
        get no entry. Never raises.
        """
        conv_id = content.conv_id
        if content.escalated_at is None:
            content = replace(content, escalated_at=self._now_label())
        ctx = {k: audit_ctx.get(k) for k in _AUDIT_CTX_KEYS}
        keys = keys_for(departments, dealers)

        if ack_transport is not None and self._settings.email_escalation_ack_enabled:
            await self._ack_round(content, ack_transport, customer_subject, ctx)

        attachments: list[tuple[str, bytes, str]] = []
        skipped: list[str] = []
        if attach_files:
            try:
                attachments, skipped = await self._collect_attachments(conv_id)
            except Exception as exc:  # collect() is best-effort; belt and braces
                _log.warning(
                    "escalation_targets_attachments_failed", conv_id=conv_id, error=str(exc)
                )

        escalated_to = join_names([display_name(k) for k in keys])
        crm_link = crm_case_link(self._settings, conv_id)
        results: dict[str, bool] = {}
        blocked = blocked_recipients(self._settings)
        for key in keys:
            leg = "dealer" if key.startswith("dealer:") else "pic"
            to: list[str] = []
            try:
                to, cc, error = await self._target_route(key, content)
                ok = False
                if to:
                    ok, error = await self._send_strict(
                        "escalation_target_send_failed",
                        conv_id,
                        to=to,
                        cc=cc,
                        attachments=list(attachments),
                        reply_to=self._reply_to_for(conv_id),
                        **self._target_mail(
                            key, content, escalated_to, crm_link, attachments, skipped
                        ),
                    )
            except Exception as exc:  # a dead store costs this leg, not the round
                _log.warning(
                    "escalation_target_failed", conv_id=conv_id, target=key, error=str(exc)
                )
                ok, error = False, str(exc)
            await self._record_delivery(
                conv_id, leg=leg, recipients=to, transport="email", ok=ok, error=error, **ctx
            )
            results[key] = ok
            if (
                ok
                and leg == "pic"
                and getattr(self._settings, "escalation_whatsapp_enabled", False)
            ):
                await self._pic_whatsapp_leg(key.partition(":")[2], content, dealers, ctx)
            if ok and sent_to is not None:
                routed = dict.fromkeys(a.strip().lower() for a in [*to, *cc])
                sent_to[key] = [a for a in routed if a and a not in blocked]
        return results

    async def _pic_whatsapp_leg(
        self,
        slug: str,
        content: EscalationContent,
        dealers: list[str],
        ctx: dict[str, Any],
    ) -> None:
        """WhatsApp the PIC's numbers once their email went (pic_alert template).

        Fail-open and result-neutral: never touches ``results``/``sent_to`` and
        never records ``ok=False`` (that would stamp a send failure and post a
        failure note about the email). The caller records an ok leg as notified
        and never re-sends it, so this goes at most once per PIC per case.
        Dry run reads the env ``ESCALATION_POLICY_DRY_RUN`` directly: this leg
        has no ladder config.
        """
        conv_id = content.conv_id
        try:
            pic = await self._resolve_pic(slug)
            numbers = list(pic.pic_whatsapp) if pic is not None else []
            if not numbers:
                return
            template = whatsapp_templates.pic_alert(
                self._settings,
                conv_id=conv_id,
                category=slug,
                dealer=", ".join(dealers) or None,
            )
            result = await self.send_whatsapp(
                conv_id=conv_id,
                leg="pic_whatsapp",
                numbers=numbers,
                template=template,
                customer_phone=content.customer_phone,
                dry_run=bool(getattr(self._settings, "escalation_policy_dry_run", False)),
            )
            if result.status == "mock" and result.numbers:
                await self._record_delivery(
                    conv_id,
                    leg="pic_whatsapp",
                    recipients=result.numbers,
                    transport="whatsapp",
                    ok=False,
                    mocked=True,
                    **ctx,
                )
            elif result.status == "sent" and result.numbers:
                await self._record_delivery(
                    conv_id,
                    leg="pic_whatsapp",
                    recipients=result.numbers,
                    transport="whatsapp",
                    ok=True,
                    **ctx,
                )
        except Exception as exc:
            _log.warning(
                "escalation_pic_whatsapp_failed",
                conv_id=conv_id,
                target=slug,
                error=type(exc).__name__,
            )

    def _now_label(self) -> str:
        """Now as the email shows it, "10 Dec 2026, 09:12", tenant-local."""
        name = getattr(self._settings, "reporting_timezone", "UTC") or "UTC"
        try:
            tz = ZoneInfo(name)
        except Exception:
            tz = ZoneInfo("UTC")
        now = datetime.now(tz)
        return f"{now.day} {now:%b %Y, %H:%M}"

    async def _ack_round(
        self,
        content: EscalationContent,
        ack_transport: str,
        customer_subject: str | None,
        ctx: dict[str, Any],
    ) -> None:
        """notify_escalation's acknowledgement for one round. The mail ack is
        sent through _send_strict, not _send_customer_ack, so its audit row
        carries send()'s real verdict; subject and body are the same."""
        conv_id = content.conv_id
        if ack_transport == "conversation":
            await self._send_chat_ack(conv_id, title=content.title)
            return
        if ack_transport != "email" or not content.customer_email:
            return
        ok, error = await self._send_strict(
            "escalation_customer_ack_failed",
            conv_id,
            to=[content.customer_email],
            cc=[],
            subject=customer_subject or f"Update on your case: {content.title}",
            body=await self._resolve_ack_template(),
            attachments=[],
            reply_to=self._reply_to_for(conv_id),
            in_reply_to=content.customer_in_reply_to,
        )
        await self._record_delivery(
            conv_id,
            leg="customer_ack",
            recipients=[content.customer_email],
            transport="email",
            ok=ok,
            error=error,
            **ctx,
        )

    async def _target_route(
        self, key: str, content: EscalationContent
    ) -> tuple[list[str], list[str], str]:
        """``(to, cc, reason)`` for one target key; ``reason`` says why nobody
        can be mailed, and ``to`` is then empty."""
        kind, _, slug = key.partition(":")
        if kind == "dealer":
            to, cc = await self._dealer_route(
                slug, conv_id=content.conv_id, customer_email=content.customer_email
            )
            return to, cc, "" if to else "no dealer email configured"
        if not self._settings.escalation_email_enabled:
            return [], [], "PIC escalation email is switched off"
        pic = await self._resolve_pic(slug)
        if pic is None:
            return [], [], f"no PIC configured for department {slug}"
        to = await self._pic_recipients(pic, slug)
        cc = list(pic.cc_emails) if self._settings.escalation_cc_pic else []
        return to, cc, "" if to else "the PIC has no email address"

    def _target_mail(
        self,
        key: str,
        content: EscalationContent,
        escalated_to: str,
        crm_link: str | None,
        attachments: list[tuple[str, bytes, str]],
        skipped: list[str],
    ) -> dict[str, Any]:
        """Subject, body and (flag on) html of one leg."""
        conv_id = content.conv_id
        if getattr(self._settings, "escalation_html_email_enabled", False):
            rendered = render_internal(
                content,
                target_label=target_name(key),
                escalated_to=escalated_to,
                crm_link=crm_link,
                attachment_names=[a[0] for a in attachments],
                skipped=skipped,
            )
            return {"subject": rendered.subject, "body": rendered.text, "html": rendered.html}
        # Today's mail: the summary is the transcript as the agent service
        # builds it ("Sender: text" lines), led by the agent's own message.
        summary = "\n".join(f"{t.sender}: {t.text}" for t in content.transcript) or (
            f"Conversation #{conv_id} was escalated by an agent."
        )
        if content.agent_message:
            who = content.agent_name or "the agent"
            summary = f"Message from {who}: {content.agent_message}\n\n{summary}"
        dealer = key.startswith("dealer:")
        prefix = "[Escalation - Dealer Forward]" if dealer else "[Escalation]"
        build = self._dealer_body if dealer else self._pic_body
        return {
            "subject": f"{prefix} {self._case_tag(conv_id)}{content.title}",
            "body": build(conv_id=conv_id, title=content.title, body=summary, skipped=skipped),
        }

    async def _send_strict(self, event: str, conv_id: str, **mail: Any) -> tuple[bool, str]:
        """One notify_targets send: ok only when send() returned True.

        send() returns False without raising when there is no SMTP host,
        every recipient is blocked, the message cannot be built or the server
        refuses. Here that is a failure; here, unlike the legacy helpers
        (which fail only on an explicit False), anything but True is.

        The send runs in a worker thread: SMTP is blocking I/O (connect,
        STARTTLS, login, upload of the attachments) and notify_targets is
        called from a request handler on the backend's single event loop,
        which the phone bridge's live audio shares. Thread-safe because
        SmtpEmailSender keeps no per-send state: settings are only read and
        each send builds its own message and opens its own connection.
        """
        try:
            accepted = await asyncio.to_thread(self._email_sender.send, **mail)
        except Exception as exc:
            _log.warning(event, conv_id=conv_id, error=str(exc))
            return False, str(exc)
        if accepted is True:
            return True, ""
        _log.warning(event, conv_id=conv_id, error="not accepted")
        return False, _NOT_ACCEPTED

    async def _resolve_ack_template(self) -> str:
        """Operator-edited template from the tenant store, else the env
        default -- mirrors assist/router.py's `_resolve_model` pattern.

        Fail-open: any store error (unreachable Firestore, etc.) is caught
        inside get_effective_settings and degrades that key to source="env",
        so this only raises on a programmer error (an unregistered key), not
        on a store outage -- but the try/except here is belt-and-suspenders
        against that too, since a missing acknowledgement email is worse
        than one that used the env default it would have used anyway.
        """
        if self._tenant_settings_store is not None:
            try:
                return await get_effective_value(
                    self._tenant_settings_store, self._settings, "email_escalation_ack_template"
                )
            except Exception as exc:
                _log.warning("escalation_ack_template_resolve_failed", error=str(exc))
        return self._settings.email_escalation_ack_template

    async def _send_customer_ack(
        self,
        to_email: str,
        *,
        conv_id: str,
        title: str,
        customer_subject: str | None = None,
        in_reply_to: str | None = None,
    ) -> tuple[bool, str]:
        # No _case_tag here, deliberately: the customer thread must stay
        # clean -- only the invisible Reply-To carries the correlation token.
        try:
            accepted = self._email_sender.send(
                to=[to_email],
                cc=[],
                subject=customer_subject or f"Update on your case: {title}",
                body=await self._resolve_ack_template(),
                attachments=[],
                reply_to=self._reply_to_for(conv_id),
                in_reply_to=in_reply_to,
            )
        except Exception as exc:
            _log.warning("escalation_customer_ack_failed", to_email=to_email, error=str(exc))
            return False, str(exc)
        if accepted is False:  # as a raised send was treated (_NOT_ACCEPTED)
            _log.warning("escalation_customer_ack_failed", to_email=to_email, error=_NOT_ACCEPTED)
            return False, _NOT_ACCEPTED
        return True, ""

    async def _send_chat_ack(self, conv_id: str, *, title: str) -> None:
        """Acknowledge the customer in the conversation thread.

        This MUST be an outgoing public message. A private note would leave the
        conversation looking handled while the customer received nothing --
        exactly the failure commit `0aa643d` shipped on the reply path, and the
        reason `test_escalation_chat_ack.py` asserts the payload rather than
        the call.

        Best-effort like every other leg: a Chatwoot rejection is logged and
        the PIC and dealer legs still fire.
        """
        del title  # the thread already shows what the case is about
        if self._post_message is None:
            _log.info("escalation_chat_ack_unwired", conv_id=conv_id)
            return
        content = (self._settings.escalation_ack_chat_template or "").strip()
        if not content:
            # An operator emptying the template is an opt-out, not a mandate to
            # post an empty message at the customer.
            return
        try:
            await self._post_message(
                conv_id,
                {"content": content, "private": False, "message_type": "outgoing"},
            )
        except Exception as exc:
            _log.warning("escalation_chat_ack_failed", conv_id=conv_id, error=str(exc))

    async def _dealer_route(
        self, dealer_slug: str, *, conv_id: str, customer_email: str | None
    ) -> tuple[list[str], list[str]]:
        """(To, CC) of a dealer forward; ``([], [])`` when the dealer has no
        address. Store record first, then the env map."""
        emails: list[str] = []
        cc: list[str] = []
        if self._dealer_store is not None:
            record = await self._dealer_store.get(dealer_slug.lower())
            if record is not None:
                emails = list(record.emails)
                if self._settings.escalation_cc_dealer:
                    # getattr, not attribute access: this leg must not fail on
                    # a record shape that predates cc_emails. Losing the CC is
                    # a nuisance; losing the dealer forward is not.
                    cc = list(getattr(record, "cc_emails", None) or [])
        if not emails:
            emails = list(self._dealer_email_map.get(dealer_slug.lower()) or [])
        if not emails:
            return [], []
        # This mail carries the full transcript. If the dealer's CC list happens
        # to hold the customer's own address, that transcript would go straight
        # back to them -- drop it rather than trust the routing config.
        if customer_email:
            target = customer_email.strip().lower()
            kept = [a for a in cc if a.strip().lower() != target]
            if len(kept) != len(cc):
                _log.warning(
                    "escalation_dealer_cc_dropped_customer",
                    dealer=dealer_slug,
                    conv_id=conv_id,
                )
            cc = kept
        return emails, cc

    async def _send_dealer_forward(
        self, dealer_slug: str, *, conv_id: str, title: str, body: str,
        customer_email: str | None = None,
        attachments: list | None = None,
        skipped: list[str] | None = None,
    ) -> tuple[bool, str, list[str]]:
        emails, cc = await self._dealer_route(
            dealer_slug, conv_id=conv_id, customer_email=customer_email
        )
        if not emails:
            _log.info("escalation_dealer_unmapped", dealer=dealer_slug)
            return False, "no dealer email configured", []
        email_body = self._dealer_body(
            conv_id=conv_id, title=title, body=body, skipped=skipped or []
        )

        try:
            accepted = self._email_sender.send(
                to=emails,
                cc=cc,
                subject=f"[Escalation - Dealer Forward] {self._case_tag(conv_id)}{title}",
                body=email_body,
                attachments=list(attachments or []),
                reply_to=self._reply_to_for(conv_id),
            )
        except Exception as exc:
            _log.warning("escalation_dealer_forward_failed", dealer=dealer_slug, error=str(exc))
            return False, str(exc), emails
        if accepted is False:  # as a raised send was treated (_NOT_ACCEPTED)
            _log.warning("escalation_dealer_forward_failed", dealer=dealer_slug, error=_NOT_ACCEPTED)
            return False, _NOT_ACCEPTED, emails
        return True, "", emails

    async def _write_case_state(self, conv_id: str) -> None:
        try:
            await self._cw(conv_id, {CHATWOOT_CASE_STATE_ATTR: CaseState.WIP.value})
        except Exception as exc:
            _log.warning("escalation_case_state_write_failed", conv_id=conv_id, error=str(exc))

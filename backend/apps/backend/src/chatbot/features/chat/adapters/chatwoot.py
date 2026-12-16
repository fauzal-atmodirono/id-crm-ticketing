from __future__ import annotations

import asyncio
import hmac
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx
import structlog
from google.cloud import firestore

from chatbot.features.chat.models import AgentMessageEvent, HandoffOpenPayload
from chatbot.features.chat.ports import (
    ChatPort,
    ConversationLogPort,
    ConversationLogResult,
    HumanAgentBridgePort,
    TicketingPort,
)
from chatbot.features.routing.channels import canonical_channel

if TYPE_CHECKING:
    from chatbot.features.chat.escalation_notifier import EscalationNotifier
    from chatbot.features.chat.pic_registry import PicRegistry
    from chatbot.features.routing.service import RoutingService
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

_PRIORITY_MAP = {"low": "low", "medium": "medium", "high": "high", "urgent": "urgent"}

# Ceiling on ChatwootAdapter._ticket_locks (see _ticket_lock). Locks are
# held for the duration of one GET+POST pair, so the live set is tiny --
# this only stops the MAP from growing without bound over a long-lived
# process, and only unlocked entries are ever evicted.
_TICKET_LOCK_CAP = 512

# additional_attributes marker stamped on conversations created by an AI
# escalation/handoff (not a fresh customer chat). The agent sync service reads
# this off the conversation_created webhook to skip its AI-disclaimer greeting —
# that greeting belongs on the bot's first reply, not on the human-handoff
# conversation (where it would surface as the agent's opening message).
_AI_HANDOFF_ATTRS = {"ai_handoff": True}

# Conversation statuses that still count as "live" — an existing one is reused so
# a returning customer stays in the same thread. A resolved conversation is a
# closed ticket, so the next contact opens a fresh one instead.
_ACTIVE_STATUSES = frozenset({"open", "pending", "snoozed"})

# Package C Task 4 review fix: features.metrics.mapping.CATEGORY_TO_DIVISION's
# canonical values ("Aftersales") are what transcript_classifier.classify()
# validates/returns, and what set_ticket_classification below writes into
# `case_category` and the `division_<slug>` label. But the Cases List UI's
# `division` custom attribute (fork patch 0043) is populated everywhere else
# by the demo seeder (deploy/scripts/seed_demo_data) in the deck's DISPLAY
# vocabulary, which differs from canonical in exactly this one case
# ("After Sales" vs "Aftersales") — every other division's display and
# canonical spelling are identical. Left untranslated, a phone-classified
# Aftersales conversation would show as a second, separate "Aftersales"
# filter option next to the seeder's "After Sales" in the same dropdown.
_DIVISION_DISPLAY = {"Aftersales": "After Sales"}


class ConversationListing(list):
    """A list of conversations plus a ``truncated`` flag: True when the page cap
    was hit or a later page failed, so callers can say "showing the first N"
    instead of presenting a partial list as complete."""

    truncated: bool = False


def _conversations_from(res: Any) -> list[dict[str, Any]]:
    """Normalize a Chatwoot conversation-list response to a list of dicts.

    The account API wraps results as ``{"payload": [...]}``; some endpoints
    return a bare array. Tolerate both.
    """
    if isinstance(res, list):
        return [c for c in res if isinstance(c, dict)]
    if isinstance(res, dict):
        payload = res.get("payload")
        if isinstance(payload, list):
            return [c for c in payload if isinstance(c, dict)]
    return []


def _contact_id_from(res: dict[str, Any] | None) -> int | None:
    """Extract a contact id from a Chatwoot contact-create response.

    The account-level create returns ``{"payload": {"contact": {"id": ...}}}``;
    older/other shapes put ``id`` at the top level.
    """
    if not res:
        return None
    contact = (
        res.get("payload", {}).get("contact") if isinstance(res.get("payload"), dict) else None
    )
    candidate = (contact or res).get("id")
    return int(candidate) if candidate is not None else None


class ChatwootAdapter(ChatPort, TicketingPort, ConversationLogPort, HumanAgentBridgePort):
    """Chatwoot-backed adapter. A Chatwoot *conversation* is the unit of work:
    escalation = an assigned, prioritized, labelled conversation (there is no
    ticket object). Conversations are keyed by ``source_id == session_id`` in the
    configured API-channel inbox.
    """

    def __init__(
        self,
        settings: Settings,
        pic_registry: PicRegistry | None = None,  # type: ignore[type-arg]  # Any to avoid circular import
        escalation_notifier: EscalationNotifier | None = None,  # type: ignore[type-arg]
    ) -> None:
        self._settings = settings
        self._pic_registry = pic_registry
        self._escalation_notifier = escalation_notifier
        self._paused_sessions: set[str] = set()
        self._pause_fs_client: firestore.Client | None = None
        self._conv_by_session: dict[str, str] = {}
        self._routing_service: RoutingService | None = None
        self._channel_cache: str | None = None
        # Whole-branch review fix (Important 8): per-conversation mutex for
        # the read-modify-write helpers -- see _ticket_lock().
        self._ticket_locks: dict[str, asyncio.Lock] = {}

    def _synth_customer_email(self, session_id: str) -> str:
        """Deterministic synthetic email for a session's Chatwoot contact.

        Web/WhatsApp customers have no real email, but downstream ticketing keyed
        by email needs one. Sanitize the session id to a valid local-part.
        """
        local = re.sub(r"[^a-zA-Z0-9._-]", "", session_id) or "customer"
        return f"{local}@{self._settings.chatwoot_customer_email_domain}"

    def _escalation_labels(self) -> list[str]:
        """Labels applied to an escalated conversation.

        Comma-separated so one escalation can carry both our own marker
        (``ai-escalation``) and any additional label an operator wants applied
        (e.g. for filtering agents' views).
        """
        return [
            label.strip()
            for label in self._settings.chatwoot_escalation_label.split(",")
            if label.strip()
        ]

    def _is_complaint(self, reason: str | None, urgency: str | None) -> bool:
        """A handoff is a complaint (-> escalation notification + complaint label)
        only when the AI flagged dissatisfaction or high urgency. A plain "talk to
        a human" request stays a live Chatwoot conversation, so agents aren't
        handed a confusing complaint for a conversation they should be having in
        the chat.
        """
        if urgency and urgency.strip().lower() in {"high", "urgent", "critical"}:
            return True
        if reason:
            complaint_reasons = {
                r.strip().lower()
                for r in self._settings.chatwoot_complaint_reasons.split(",")
                if r.strip()
            }
            if reason.strip().lower() in complaint_reasons:
                return True
        return False

    async def _resolve_conv_channel(self) -> str:
        """Resolve the routing channel for AI-escalated conversations.

        All such conversations are created in the configured
        ``chatwoot_inbox_id`` inbox, so the channel is that inbox's label.
        Cached for the process lifetime (inbox config is static). Falls back
        to ``"web"`` when the inbox can't be resolved (Chatwoot unreachable,
        not found) — and does NOT cache that fallback, so a transient failure
        retries on the next escalation.
        """
        if self._channel_cache is not None:
            return self._channel_cache
        inbox_id = self._settings.chatwoot_inbox_id
        for inbox in await self.list_inboxes():
            if inbox.get("id") == inbox_id:
                channel = canonical_channel(inbox.get("channel_type"))
                self._channel_cache = channel
                return channel
        return "web"

    async def _conv_inbox_id(self, conv_id: str) -> int | None:
        """The conversation's own inbox, falling back to the configured one.

        Only read when inbox-membership routing is on, so the default path
        costs no extra GET.
        """
        if not self._settings.routing_inbox_membership_enabled:
            return None
        fallback = self._settings.chatwoot_inbox_id or None
        conv = await self._request("GET", f"/conversations/{conv_id}")
        inbox_id = conv.get("inbox_id") if isinstance(conv, dict) else None
        return inbox_id if isinstance(inbox_id, int) else fallback

    async def _assign_conversation(self, conv_id: str, fallback_team_id: int | None = None) -> None:
        """Assign to an agent (routing) or a team (fallback).

        When routing_enabled and a RoutingService is wired, resolve the real
        inbox channel (cached) and pick an available agent honoring channel
        priority. The channel resolution only runs inside this branch — no extra
        GET when routing is off. Otherwise assign the fallback team — which the
        caller may set to a PIC-derived team (open_handoff) so Phase 2
        department→PIC routing is preserved. create_ticket passes no fallback,
        so it uses the global chatwoot_agent_team_id.
        """
        if self._settings.routing_enabled and self._routing_service is not None:
            channel = await self._resolve_conv_channel()
            inbox_id = await self._conv_inbox_id(conv_id)
            agent_id = (
                await self._routing_service.pick_agent(channel, inbox_id=inbox_id)
                if inbox_id is not None
                else await self._routing_service.pick_agent(channel)
            )
            if agent_id is not None:
                await self._request(
                    "POST",
                    f"/conversations/{conv_id}/assignments",
                    {"assignee_id": agent_id},
                )
                return
        team_id = (
            fallback_team_id
            if fallback_team_id is not None
            else (self._settings.chatwoot_agent_team_id or None)
        )
        if team_id:
            await self._request(
                "POST",
                f"/conversations/{conv_id}/assignments",
                {"team_id": team_id},
            )

    async def _pic_label(self, department: str | None) -> str | None:
        """Return the ``pic_<name_slug>`` label for the resolved PIC, or None.

        Satisfies spec item 12: tag the escalated conversation with the PIC's
        identity so agents can filter/route by PIC in Chatwoot. Uses the same
        lower-snake convention as the other dimension labels.
        """
        if self._pic_registry is None or not department:
            return None
        key = department.removeprefix("dept_")
        pic = await self._pic_registry.lookup(key)
        if pic is None:
            return None
        slug = pic.pic_name.strip().lower().replace(" ", "_")
        return f"pic_{slug}"

    def _complaint_labels(self, reason: str | None, urgency: str | None) -> list[str]:
        """The `escalate` complaint label, applied only for genuine complaints
        (see `_is_complaint`) so a plain "talk to a human" handoff doesn't carry
        it.
        """
        label = self._settings.chatwoot_complaint_label.strip()
        if label and self._is_complaint(reason, urgency):
            return [label]
        return []

    async def _fire_escalation(
        self,
        conv_id: str,
        title: str,
        body: str,
        urgency: str | None,
        reason: str | None,
        department: str | None = None,
    ) -> None:
        """Fire escalation side-effects (email + CC, WA alert, case_state).

        Chatwoot-first: the notification always fires for a complaint, and
        references the Chatwoot conversation. No-op when the case is not a
        complaint. Errors from side-effects are swallowed so the turn never
        breaks.
        """
        if not self._is_complaint(reason, urgency):
            return

        # Fire escalation side-effects (email + CC, WA alert, case_state write).
        # PIC resolution (for the email/WA target) happens inside the notifier.
        if self._escalation_notifier is not None:
            await self._escalation_notifier.notify(
                conv_id=conv_id,
                title=title,
                body=body,
                department=department,
            )

    @staticmethod
    def _dimension_labels(
        division: str | None,
        department: str | None,
        sla_minutes: int | None,
    ) -> list[str]:
        """Encode the AI classification as Chatwoot conversation labels.

        category/subcategory moved to custom attributes (case_category/
        case_subcategory) — see the custom_attributes block at each call site.
        Uses the SAME tag-name convention the Zendesk metrics ``mapping.py``
        already parses (``division_*``, ``dept_*``, ``sla_<int>``) so the batch
        sync can read the dimensions straight back off the conversation. These
        are merged into the SINGLE final labels call alongside the escalation
        labels — a separate labels POST would needlessly re-fire the
        conversation_updated webhook.
        """

        def _norm(v: str) -> str:
            return v.strip().lower().replace(" ", "_")

        labels: list[str] = []
        if division:
            labels.append(f"division_{_norm(division)}")
        if department:
            labels.append(f"dept_{_norm(department)}")
        if sla_minutes is not None:
            labels.append(f"sla_{sla_minutes}")
        return labels

    def _base(self) -> str:
        return (
            f"{self._settings.chatwoot_api_url.rstrip('/')}"
            f"/api/v1/accounts/{self._settings.chatwoot_account_id}"
        )

    async def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        null_ok: bool = False,
    ) -> dict[str, Any] | None:
        """The JSON body, ``{}`` for an empty one, None on any failure.
        ``null_ok``: a 2xx whose body is JSON ``null`` (Chatwoot's answer to
        ``{"assignee_id": null}``) is ``{}`` too, not the failure None."""
        if not self._settings.chatwoot_enabled:
            _log.info("chatwoot_disabled_skipping_request", path=path)
            return None
        url = f"{self._base()}{path}"
        # Send the token in BOTH header forms. Some reverse proxies (e.g. the
        # shared instance's) strip request headers containing underscores, which
        # would drop `api_access_token`; Rails maps the dash form to the same
        # value, so `Api-Access-Token` survives the proxy. Sending both works
        # whether Chatwoot is reached directly or through such a proxy.
        token = self._settings.chatwoot_api_token
        headers = {
            "Content-Type": "application/json",
            "api_access_token": token,
            "Api-Access-Token": token,
        }
        try:
            async with httpx.AsyncClient() as client:
                res = await client.request(method, url, json=payload, headers=headers, timeout=10.0)
                res.raise_for_status()
                body = res.json() if res.content else {}
                return {} if body is None and null_ok else body
        except Exception as e:
            _log.error("chatwoot_request_failed", method=method, path=path, error=str(e))
            return None

    async def post_multipart_message(
        self,
        conv_id: str,
        payload: dict[str, Any],
        attachments: list[tuple[str, bytes, str]],
    ) -> dict[str, Any] | None:
        """POST a message with binary ``attachments[]`` via ``multipart/form-data``
        (used by ``Reply to dealer & team`` so files emailed to a dealer are also
        attached onto the marked private note in Chatwoot)."""
        if not self._settings.chatwoot_enabled:
            _log.info("chatwoot_disabled_skipping_multipart", conv_id=conv_id)
            return None
        url = f"{self._base()}/conversations/{conv_id}/messages"
        token = self._settings.chatwoot_api_token
        headers = {
            "api_access_token": token,
            "Api-Access-Token": token,
        }
        # httpx requires `data` to be a Mapping (dict) when sending multipart
        # with AsyncClient; passing a list of tuples makes httpx treat `data` as
        # a sync byte stream and raise RuntimeError on AsyncClient.post().
        data: dict[str, str | list[str]] = {
            "content": str(payload.get("content") or ""),
            "message_type": str(payload.get("message_type") or "outgoing"),
            "private": "true" if payload.get("private") else "false",
        }
        attrs = payload.get("content_attributes")
        if isinstance(attrs, dict):
            for k, v in attrs.items():
                if isinstance(v, list):
                    items = [str(item) for item in v if item is not None]
                    if items:
                        data[f"content_attributes[{k}][]"] = items
                elif v is not None:
                    data[f"content_attributes[{k}]"] = str(v)
        files = [
            ("attachments[]", (fname, content, mime))
            for fname, content, mime in attachments
        ]
        try:
            async with httpx.AsyncClient() as client:
                res = await client.post(url, data=data, files=files, headers=headers, timeout=30.0)
                res.raise_for_status()
                return res.json() if res.content else {}
        except Exception as e:
            _log.error("chatwoot_multipart_message_failed", conv_id=conv_id, error=str(e))
            return None

    def _ticket_lock(self, ticket_id: str) -> asyncio.Lock:
        """Per-conversation mutex for the GET->union->POST helpers below.

        Whole-branch review fix (Important 8): ``_merge_custom_attributes``
        and ``add_ticket_tag`` are read-modify-write cycles against
        endpoints that REPLACE the whole object/set. Making each one
        merge-safe fixed the "one writer erases another key" bug, but not
        the interleaving one: two concurrent writers on the SAME
        conversation can both GET the old state, then both POST their own
        union, and whichever lands second silently drops the other's key.
        The windows genuinely overlap on the phone path -- ``finalize()``
        writes ``external_id``/``case_category``/a ``division_<slug>``
        label at hangup while the Twilio recording-status callback writes
        ``recording_url`` and the dial-status callback writes an
        ``unanswered_handoff`` tag, all within a second or two of each
        other.

        Serialising per ticket id closes that window for the deployment
        this actually ships as: ONE backend container per tenant, so every
        writer for a given conversation is in this process. RESIDUE, stated
        plainly: this is a process-local lock, so it does NOT protect
        against a second replica, a restart mid-write, or the sibling
        ``agent/`` service writing the same conversation. A true fix needs
        either Chatwoot-side merge semantics or an optimistic-concurrency
        retry on a version/etag, neither of which the Application API
        offers today.

        The lock map is bounded (unlike ``_conv_by_session`` used to be):
        once it exceeds ``_TICKET_LOCK_CAP``, currently-unlocked entries
        are dropped. Dropping an unlocked lock is safe -- a later writer
        simply makes a fresh one. What's actually guaranteed is narrower
        than "a held lock is never evicted": ``locked()`` only reflects
        whether a lock is CURRENTLY acquired, not whether someone is
        queued for it -- ``asyncio.Lock.release()`` clears that flag
        before the next waiter actually resumes, so a lock with a pending
        waiter can briefly report ``locked() == False``. If the sweep
        above runs in that exact window -- which needs the map to already
        be past ``_TICKET_LOCK_CAP`` (512) live conversations -- it can
        evict a lock a waiter is about to acquire, and the next caller for
        that ticket then mints a fresh, different ``Lock`` object,
        reopening the interleaving window this method exists to close.
        Residual, not eliminated: rare (needs both the size threshold and
        that exact scheduling window) and self-healing (the same
        read-modify-write pattern this lock protects tolerates the loss of
        one writer's key the same way it always did pre-lock).
        """
        lock = self._ticket_locks.get(ticket_id)
        if lock is None:
            # No await between the get and the set, so this is atomic with
            # respect to other coroutines: two callers cannot end up with
            # two different Lock objects for the same ticket.
            lock = asyncio.Lock()
            self._ticket_locks[ticket_id] = lock
        if len(self._ticket_locks) > _TICKET_LOCK_CAP:
            for key in [k for k, v in self._ticket_locks.items() if not v.locked()]:
                if key != ticket_id:
                    del self._ticket_locks[key]
        return lock

    async def _post_labels_union(
        self, conv_id: str, labels: list[str], *, skip_on_read_failure: bool = False
    ) -> None:
        """Apply a BATCH of labels in one POST without replacing the set.

        Whole-branch review fix (Important 9): ``create_ticket`` and
        ``open_handoff`` both POSTed ``{"labels": [...]}`` directly --
        the fifth instance of this codebase's recurring footgun, since
        Chatwoot's labels endpoint REPLACES the whole set. The
        conversation they write to is one ``_find_or_create_conversation``
        may have REUSED, so a second escalation on the same session wiped
        `csat_*`/`nps_*`/a prior `division_*`/`dealer_*`. Not reachable
        from the phone path, but live on the WhatsApp/web escalation path.

        The batching rationale in both call sites is sound and preserved:
        ONE labels POST, so a downstream sync acting on
        ``conversation_updated`` fires once rather than once per label.
        This just unions the current set into that same single POST.

        DELIBERATELY UNLIKE ``add_ticket_tag``'s read-failure rule, which
        skips the write entirely: the labels this carries are the
        ESCALATION trigger, so skipping means the handoff never fires and
        the customer waits forever -- strictly worse than the label loss it
        would avoid. On a read failure this therefore posts the new labels
        anyway (today's exact behaviour, logged), never silently doing
        nothing. Serialised under the per-conversation lock like every
        other read-modify-write here (see ``_ticket_lock``).

        ``skip_on_read_failure=True`` (``add_labels``, the L2 callback label)
        takes ``add_ticket_tag``'s rule instead: nothing depends on that
        label firing, so a failed read skips the write rather than risk
        wiping the set. The default keeps the escalation callers' behaviour.
        """
        async with self._ticket_lock(conv_id):
            res = await self._request("GET", f"/conversations/{conv_id}/labels")
            current: list[str] = []
            if res is None:
                if self._settings.chatwoot_enabled:
                    _log.error("chatwoot_labels_read_failed", conversation_id=conv_id)
                if skip_on_read_failure:
                    return
            else:
                payload = res.get("payload") if isinstance(res, dict) else None
                current = [str(x) for x in payload] if isinstance(payload, list) else []
            union = list(dict.fromkeys([*current, *labels]))
            await self._request("POST", f"/conversations/{conv_id}/labels", {"labels": union})

    async def _merge_custom_attributes(self, ticket_id: str, attributes: dict[str, Any]) -> None:
        """Merge-set conversation custom attributes without clobbering
        existing ones. Chatwoot's custom-attributes endpoint REPLACES the
        whole object -- ``ConversationsController#custom_attributes`` does
        ``@conversation.custom_attributes = params.permit(custom_attributes:
        {})[:custom_attributes]``, an assignment, not a merge. Same footgun
        this codebase has now hit three times: the labels endpoint
        (``add_ticket_tag``, above), and ``agent/app/clients/chatwoot.py``'s
        ``set_custom_attributes`` in the sibling service (that docstring
        quotes the exact Rails line). GET the conversation, union its
        current ``custom_attributes`` with the new ones (new values win on
        conflict), POST the union. EVERY custom-attribute writer in this
        adapter (``create_ticket``, ``open_handoff``,
        ``set_ticket_external_id``, ``set_ticket_classification``,
        ``set_call_recording``) goes through this one helper -- a caller
        writing one key must never silently erase every other key already
        on the conversation (classification, external_id, a live recording,
        lifecycle_state stamped by the sibling service, csat/nps, ...).

        Fail the write ENTIRELY if the read fails -- do NOT fall back to
        posting just ``attributes``: posting a set we cannot prove is
        complete is exactly the clobber this exists to prevent, merely
        narrowed to the read-failure window. Losing this one write is
        recoverable (a later call re-establishes it); wiping a real
        conversation's attributes is not.

        Deliberately excluded from the ERROR path: Chatwoot being
        DELIBERATELY disabled (``chatwoot_enabled=False``) also makes
        ``_request`` return ``None`` (it never issues the GET at all), but
        that is expected, quiet behaviour, not a failure -- logging it at
        ERROR would fire on every single write for such a tenant and look
        like a standing outage. Mirrors ``PhoneBridge._create_ticket_at_
        start``'s identical disabled-vs-failed distinction.

        Held under the per-conversation lock (see ``_ticket_lock``) so a
        concurrent writer cannot read the same "before" state and then post
        a union that drops this one's keys.
        """
        async with self._ticket_lock(ticket_id):
            res = await self._request("GET", f"/conversations/{ticket_id}")
            if res is None:
                if self._settings.chatwoot_enabled:
                    _log.error("chatwoot_custom_attributes_read_failed", ticket_id=ticket_id)
                else:
                    _log.info(
                        "chatwoot_custom_attributes_write_skipped_disabled", ticket_id=ticket_id
                    )
                return
            existing = res.get("custom_attributes") if isinstance(res, dict) else None
            current = existing if isinstance(existing, dict) else {}
            merged = {**current, **attributes}
            await self._request(
                "POST",
                f"/conversations/{ticket_id}/custom_attributes",
                {"custom_attributes": merged},
            )

    async def _find_or_create_contact(
        self,
        session_id: str,
        customer_name: str | None = None,
        customer_phone: str | None = None,
        *,
        attach_by_phone: bool = False,
    ) -> int | None:
        """Return a Chatwoot contact id for the session, creating one if needed.

        The Application-API conversation create needs a contact to hang the
        conversation off (its ConversationBuilder requires a contact_inbox). We
        key the contact by ``identifier == session_id`` so repeat escalations
        for the same customer reuse one contact; a duplicate-identifier 422 on
        create is recovered by searching for the existing contact.
        """
        payload: dict[str, Any] = {
            "inbox_id": self._settings.chatwoot_inbox_id,
            "name": customer_name or "Customer",
            "identifier": session_id,
            "email": self._synth_customer_email(session_id),
        }
        if customer_phone:
            payload["phone_number"] = customer_phone
        res = await self._request("POST", "/contacts", payload)
        contact_id = _contact_id_from(res)
        if contact_id is not None:
            return contact_id
        # Create returned no id (most commonly a duplicate-identifier 422). Fall
        # back to searching for the contact we previously created. Encode the query
        # — WhatsApp session ids contain '+', which would otherwise decode to a
        # space server-side and miss the contact.
        search = await self._request(
            "GET", f"/contacts/search?q={quote(session_id, safe='')}", None
        )
        for contact in (search or {}).get("payload") or []:
            if contact.get("identifier") == session_id and contact.get("id") is not None:
                return int(contact["id"])
        if customer_phone and attach_by_phone and session_id.startswith("phone-"):
            # 2026-11-09 caller context: Chatwoot keeps phone_number unique per
            # account, so a create carrying a number that already belongs to a
            # customer 422s. When -- and ONLY when -- the phone bridge vouches
            # that this is the caller's own number (network caller ID, an
            # allowlisted demo number, or a told number whose name matched),
            # attach to that customer: exact digits-only, country-code
            # tolerant match, the rule Customer 360 uses. Every other caller
            # passing a phone (web/WhatsApp leads, book_test_drive: a number
            # the visitor TYPED) never sets attach_by_phone, so its 422 still
            # ends in "no contact", exactly as before.
            return await self._contact_id_by_phone(customer_phone)
        return None

    async def _contact_id_by_phone(self, phone: str) -> int | None:
        from chatbot.features.chat.customer360_router import (  # noqa: PLC0415 -- avoid an import cycle
            _phones_match,
        )

        for contact in await self.search_contacts(phone):
            if contact.get("id") is not None and _phones_match(phone, contact.get("phone_number")):
                return int(contact["id"])
        return None

    async def update_contact(self, contact_id: int, payload: dict[str, Any]) -> bool:
        """PUT a contact update. Chatwoot MERGES ``custom_attributes`` on this
        endpoint (``ContactsController#contact_custom_attributes``), unlike the
        conversation custom-attributes endpoint, so no read-modify-write is
        needed here. True when Chatwoot accepted it."""
        res = await self._request("PUT", f"/contacts/{contact_id}", payload)
        return res is not None

    async def get_conversation(self, ticket_id: str) -> dict[str, Any] | None:
        """GET one conversation payload (meta.sender, labels, custom and
        additional attributes); None on any failure. Used by the handoff
        note (features/chat/handoff_note.py)."""
        res = await self._request("GET", f"/conversations/{ticket_id}")
        return res if isinstance(res, dict) else None

    async def set_conversation_priority(self, ticket_id: str, priority: str) -> None:
        """Set the conversation priority (low/medium/high/urgent); anything
        else is sent as medium, like create_ticket's mapping."""
        await self._request(
            "POST",
            f"/conversations/{ticket_id}/toggle_priority",
            {"priority": _PRIORITY_MAP.get(priority.lower(), "medium")},
        )

    async def set_conversation_attributes(self, ticket_id: str, attributes: dict[str, Any]) -> None:
        """Public merge-set of conversation custom attributes (see
        ``_merge_custom_attributes``)."""
        await self._merge_custom_attributes(ticket_id, attributes)

    async def _existing_conversation_id(
        self, contact_id: int | None, session_id: str | None = None
    ) -> str | None:
        """Return an existing ACTIVE conversation id for this contact, if any.

        Only open/pending/snoozed conversations in our inbox are reused — a prior
        RESOLVED conversation is a closed ticket, so the next contact starts a
        fresh one. This is what prevents a cache-clearing restart from creating a
        duplicate live conversation for a session that already has one.
        """
        if contact_id is None:
            return None
        res = await self._request("GET", f"/contacts/{contact_id}/conversations", None)
        inbox_id = self._settings.chatwoot_inbox_id
        active = [
            c
            for c in _conversations_from(res)
            if c.get("status") in _ACTIVE_STATUSES and c.get("inbox_id") in (inbox_id, None)
        ]
        if session_id is not None:
            # 2026-11-09 caller context: a phone call that attaches to an
            # EXISTING customer is its own case -- that customer's other open
            # case must not be reused (finalize() would post the call
            # transcript into it and resolve it). Only this call's own
            # conversation (a retried create) is reused, recognised by the
            # session id stamped into additional_attributes on create
            # (Chatwoot's conversation JSON carries no source_id). Callers
            # pass session_id only for a phone session (every call, since
            # 2026-11-09), so every other path is unchanged.
            active = [
                c
                for c in active
                if (c.get("additional_attributes") or {}).get("session_id") == session_id
            ]
        else:
            # Never reuse a phone call's conversation for another session (a
            # WhatsApp message from a customer whose call case is open).
            active = [
                c
                for c in active
                if not str(
                    (c.get("additional_attributes") or {}).get("session_id") or ""
                ).startswith("phone-")
            ]
        if not active:
            return None
        latest = max(active, key=lambda c: c.get("last_activity_at") or c.get("created_at") or 0)
        cid = latest.get("id")
        return str(cid) if cid is not None else None

    async def _find_or_create_conversation(
        self,
        session_id: str,
        customer_name: str | None = None,
        customer_phone: str | None = None,
        *,
        search_existing: bool = True,
        additional_attributes: dict[str, Any] | None = None,
        attach_by_phone: bool = False,
    ) -> str:
        """Return the conversation id for a session, creating it in the API-channel
        inbox if it does not exist yet.

        Passing ``contact_id`` + ``inbox_id`` + ``source_id == session_id`` lets
        Chatwoot build the contact_inbox for us while keeping the source_id equal
        to the session id, so the mapping stays deterministic. On a cache miss we
        first reuse an existing active conversation (``search_existing``) so a
        restart does not create a duplicate; ``rotate_conversation_ticket`` sets it
        False to force a brand-new conversation. ``additional_attributes`` is merged
        into the create body (only applied when a NEW conversation is created — a
        reused one keeps its original attributes).
        """
        if session_id in self._conv_by_session:
            return self._conv_by_session[session_id]
        contact_id = await self._find_or_create_contact(
            session_id, customer_name, customer_phone, attach_by_phone=attach_by_phone
        )
        # Every phone call stamps its session id (2026-11-09): with or
        # without the caller's number it is the marker the agent's lifecycle
        # and the auto-summary use to tell a call from a chat, and it is the
        # only way a retried create can find its own conversation (Chatwoot's
        # conversation JSON has no source_id).
        own_session_only = session_id.startswith("phone-")
        if own_session_only:
            additional_attributes = {**(additional_attributes or {}), "session_id": session_id}
        if search_existing:
            existing = await self._existing_conversation_id(
                contact_id, session_id if own_session_only else None
            )
            if existing is not None:
                self._conv_by_session[session_id] = existing
                return existing
        payload: dict[str, Any] = {
            "source_id": session_id,
            "inbox_id": self._settings.chatwoot_inbox_id,
        }
        if contact_id is not None:
            payload["contact_id"] = contact_id
        if additional_attributes:
            payload["additional_attributes"] = additional_attributes
        res = await self._request("POST", "/conversations", payload)
        if res and "id" in res:
            conv_id = str(res["id"])
            self._conv_by_session[session_id] = conv_id
            return conv_id
        # No id back. When Chatwoot is enabled this is a real failure (network,
        # auth, bad inbox) — make it observable and do NOT cache the fallback so
        # a later turn retries the create instead of firing 404s at a bogus id.
        if self._settings.chatwoot_enabled:
            _log.warning("chatwoot_conversation_create_failed", session_id=session_id)
        return session_id

    # --- Customer 360 lookup (public reads; no create/mutate side effects) ---
    async def search_contacts(self, query: str) -> list[dict[str, Any]]:
        """Search Chatwoot contacts by free-text query (name/email/phone/identifier).

        Wraps the same ``/contacts/search`` endpoint ``_find_or_create_contact``
        already calls internally on its duplicate-identifier fallback path, but
        exposed publicly and generalized to any query string (not just a session
        id) so callers like the Customer 360 lookup can search by phone number.
        """
        res = await self._request("GET", f"/contacts/search?q={quote(query, safe='')}", None)
        payload = (res or {}).get("payload") if isinstance(res, dict) else None
        return [c for c in (payload or []) if isinstance(c, dict)]

    async def get_contact(self, contact_id: int) -> dict[str, Any] | None:
        """GET one contact (Customer 360 pick-list selection); None on any
        failure or absence. Chatwoot wraps the record in ``payload``."""
        res = await self._request("GET", f"/contacts/{int(contact_id)}", None)
        if not isinstance(res, dict):
            return None
        payload = res.get("payload")
        contact = payload if isinstance(payload, dict) else res
        return contact if contact.get("id") is not None else None

    async def list_contact_conversations(self, contact_id: int) -> list[dict[str, Any]]:
        """Return ALL conversations (any status, any inbox) for a contact.

        Unlike ``_existing_conversation_id`` (which filters to our inbox's
        active-only conversations to decide whether to reuse one for a new
        message), this is a read-only cross-channel history view for Customer
        360 — resolved conversations and other inboxes are included on purpose.
        """
        res = await self._request("GET", f"/contacts/{contact_id}/conversations", None)
        return _conversations_from(res)

    async def find_contacts_by_vehicle_no(self, variants: list[str]) -> list[dict[str, Any]]:
        """Contacts whose ``vehicle_no`` custom attribute contains any variant.

        One ``POST /contacts/filter`` call (Chatwoot runs it as a single SQL
        query) instead of paging every conversation. This is the attribute the
        Cases list "Car Plate" column reads (patch 0043:
        ``meta.sender.custom_attributes.vehicle_no``). ``variants`` are
        alternative spellings of one plate (callers pass compact and spaced
        forms) OR-ed together, since Chatwoot's ``contains`` cannot ignore
        whitespace itself. First page only: a plate identifies one customer.
        """
        wanted = [v for v in dict.fromkeys(variants) if v]
        if not wanted:
            return []
        body = {
            "payload": [
                {
                    "attribute_key": "vehicle_no",
                    "filter_operator": "contains",
                    "values": [v],
                    "query_operator": "OR" if i < len(wanted) - 1 else None,
                }
                for i, v in enumerate(wanted)
            ]
        }
        res = await self._request("POST", "/contacts/filter", body)
        payload = (res or {}).get("payload") if isinstance(res, dict) else None
        return [c for c in (payload or []) if isinstance(c, dict)]

    async def find_conversations_by_vehicle_plate(
        self, variants: list[str]
    ) -> list[dict[str, Any]]:
        """Conversations whose ``vehicle_plate`` custom attribute contains any
        variant (Customer 360 C360-002: a plate captured on a case but never
        copied onto the contact). One ``POST /conversations/filter`` call;
        ``case_fields`` stores the plate compact upper-case, callers also pass
        spaced spellings for plates typed by hand. First page only. Each row
        carries ``meta.sender`` -- the contact. Fails open to ``[]`` (e.g. a
        tenant without the ``vehicle_plate`` attribute definition, which
        Chatwoot answers with a 4xx).
        """
        wanted = [v for v in dict.fromkeys(variants) if v]
        if not wanted:
            return []
        body = {
            "payload": [
                {
                    "attribute_key": "vehicle_plate",
                    "filter_operator": "contains",
                    "values": [v],
                    "query_operator": "OR" if i < len(wanted) - 1 else None,
                }
                for i, v in enumerate(wanted)
            ]
        }
        res = await self._request("POST", "/conversations/filter", body)
        return _conversations_from(res)

    async def list_conversations(self, *, max_pages: int = 5) -> list[dict[str, Any]]:
        """Page the account conversations endpoint, filtered to our inbox.

        Same endpoint/response shape ``presence.fetch_agent_open_counts`` and
        ``metrics.sync.fetch_conversations`` already page (``{"data":
        {"payload": [...]}}``, no ``next_page`` field — stop on an empty page).
        ``max_pages`` caps latency for this live-request lookup path (unlike
        the batch BigQuery sync, which pages to exhaustion); a Customer 360
        vehicle-number search only needs a best-effort recent-conversation
        match, not a full historical scan.
        """
        conversations: list[dict[str, Any]] = []
        inbox_id = self._settings.chatwoot_inbox_id
        for page_num in range(1, max_pages + 1):
            res = await self._request("GET", f"/conversations?status=all&page={page_num}")
            if not isinstance(res, dict):
                break
            data = res.get("data")
            batch = data.get("payload") if isinstance(data, dict) else res.get("payload")
            if not isinstance(batch, list) or not batch:
                break
            conversations.extend(
                c for c in batch if isinstance(c, dict) and c.get("inbox_id") in (inbox_id, None)
            )
        return conversations

    async def list_conversations_by_status(
        self,
        status: str,
        *,
        assignee_type: str | None = None,
        label: str | None = None,
        max_pages: int = 2,
    ) -> ConversationListing:
        """Conversations in one status across ALL inboxes (read-only; the AI
        activity monitor). Unlike ``list_conversations`` this does not filter to
        our inbox. Raises on a failed first page so callers can tell an outage
        from an empty list; later-page failures just truncate."""
        out = ConversationListing()
        for page_num in range(1, max_pages + 1):
            path = f"/conversations?status={quote(status, safe='')}&page={page_num}"
            if assignee_type:
                path += f"&assignee_type={quote(assignee_type, safe='')}"
            if label:
                # Server-side label filter, so a page cap cannot hide them.
                path += f"&labels[]={quote(label, safe='')}"
            res = await self._request("GET", path)
            if not isinstance(res, dict):
                if page_num == 1:
                    raise RuntimeError("chatwoot conversation list unavailable")
                out.truncated = True  # a later page failed
                break
            data = res.get("data")
            batch = data.get("payload") if isinstance(data, dict) else res.get("payload")
            if not isinstance(batch, list) or not batch:
                break
            out.extend(c for c in batch if isinstance(c, dict))
            if page_num == max_pages:
                out.truncated = True  # cap reached with a non-empty last page
        return out

    # --- ChatPort ---
    async def send_message(self, conversation_id: str, text: str) -> None:
        _log.info("sending_chatwoot_message", conversation_id=conversation_id)
        await self._request(
            "POST",
            f"/conversations/{conversation_id}/messages",
            {"content": text, "message_type": "outgoing"},
        )

    # --- TicketingPort ---
    async def create_ticket(
        self,
        session_id: str,
        title: str,
        body: str,
        urgency: str,
        customer_name: str | None = None,
        customer_email: str | None = None,  # noqa: ARG002
        customer_phone: str | None = None,
        category: str | None = None,
        subcategory: str | None = None,
        case_type: str | None = None,
        vehicle_model: str | None = None,
        division: str | None = None,
        department: str | None = None,
        sla_minutes: int | None = None,
    ) -> str:
        conv_id = await self._find_or_create_conversation(
            session_id, customer_name, customer_phone, additional_attributes=_AI_HANDOFF_ATTRS
        )
        # Post the customer's issue as an INCOMING message (before labelling, which
        # is what fires the webhook) so a downstream sync can identify the customer
        # from an incoming message and title the ticket.
        await self.forward_customer_message(conv_id, session_id, title)
        priority = _PRIORITY_MAP.get(urgency.lower(), "medium")
        await self._request(
            "POST", f"/conversations/{conv_id}/toggle_priority", {"priority": priority}
        )
        await self._assign_conversation(conv_id)
        await self.add_private_note(conv_id, f"[AI escalation] {title}\n\n{body}")
        # Fire escalation side-effects (email + CC, WA alert, case_state) —
        # Chatwoot-only.
        await self._fire_escalation(conv_id, title, body, urgency, None, department=department)
        # case_category/case_subcategory/case_type/vehicle_model + sla_minutes as
        # custom attributes — case_category/subcategory/case_type/vehicle_model
        # are List-type Chatwoot attribute definitions (see
        # chatwoot-config/provision_case_taxonomy.py), so Chatwoot's own native
        # sidebar enforces single-select exclusivity.
        custom_attrs: dict[str, Any] = {}
        if sla_minutes is not None:
            custom_attrs["sla_minutes"] = sla_minutes
        if category:
            custom_attrs["case_category"] = category
        if subcategory:
            custom_attrs["case_subcategory"] = subcategory
        if case_type:
            custom_attrs["case_type"] = case_type
        if vehicle_model:
            custom_attrs["vehicle_model"] = vehicle_model
        if custom_attrs:
            # Merge-safe (see _merge_custom_attributes): _find_or_create_
            # conversation above can REUSE an existing active conversation
            # (search_existing defaults True), which may already carry
            # attributes from a prior escalation on the same session -- a
            # plain assign here would blank those.
            await self._merge_custom_attributes(conv_id, custom_attrs)
        # Apply the escalation labels LAST: a downstream sync may act on a
        # conversation_updated carrying the escalate label, so nothing must update
        # the conversation after this or each update re-triggers that sync.
        # The AI-classification dimension labels ride in this SAME single call so
        # the batch metrics sync can read them back — a separate labels POST would
        # needlessly re-fire the webhook.
        dimension_labels = self._dimension_labels(division, department, sla_minutes)
        pic_lbl = await self._pic_label(department)
        # Merge-safe (Important 9): _find_or_create_conversation above may
        # have REUSED an active conversation that already carries labels
        # (csat_*/nps_*, a prior division_*/dealer_*) -- a bare assign here
        # deletes them. Still exactly one POST; see _post_labels_union.
        await self._post_labels_union(
            conv_id,
            list(
                dict.fromkeys(
                    dimension_labels
                    + ([pic_lbl] if pic_lbl else [])
                    + self._escalation_labels()
                    + self._complaint_labels(None, urgency)
                )
            ),
        )
        return conv_id

    async def add_private_note(self, ticket_id: str, text: str) -> None:
        _log.info("adding_chatwoot_private_note", ticket_id=ticket_id)
        await self._request(
            "POST",
            f"/conversations/{ticket_id}/messages",
            {"content": text, "message_type": "outgoing", "private": True},
        )

    async def list_teams(self) -> list[dict[str, Any]] | None:
        """Chatwoot teams as ``[{"id", "name"}]``.

        ``None`` means the lookup FAILED (``_request`` swallows HTTP errors and
        returns None); ``[]`` means Chatwoot really has no teams. Callers that
        cache must tell the two apart. Never raises.
        """
        try:
            data = await self._request("GET", "/teams")
            if not isinstance(data, list):
                return None
            return [
                {"id": t["id"], "name": str(t.get("name") or "")}
                for t in data
                if isinstance(t, dict) and isinstance(t.get("id"), int)
            ]
        except Exception as e:  # noqa: BLE001 - fail-open by contract
            _log.warning("chatwoot_list_teams_failed", error=str(e))
            return None

    async def list_team_member_ids(self, team_id: int) -> list[int] | None:
        """User ids on a team. ``None`` = lookup failed, ``[]`` = genuinely empty."""
        try:
            data = await self._request("GET", f"/teams/{team_id}/team_members")
            if not isinstance(data, list):
                return None
            return [u["id"] for u in data if isinstance(u, dict) and isinstance(u.get("id"), int)]
        except Exception as e:  # noqa: BLE001 - fail-open by contract
            _log.warning("chatwoot_list_team_members_failed", team_id=team_id, error=str(e))
            return None

    async def assign_conversation(
        self, conversation_id: str, *, assignee_id: int | None, team_id: int | None
    ) -> bool:
        """Assign a conversation to an agent and/or a team. Best-effort: never raises.

        Up to two POSTs, in an order that keeps Chatwoot's team auto-assign
        from picking (and notifying) a random member:

        - a person (the answered flow, an agent callback, an escalation to a
          person): the person FIRST, then the team. The team POST keeps an
          assignee who is a member of the team.
        - a team only (the team callback): the team first, then
          ``{"assignee_id": null}`` to clear any assignee, auto-assigned or
          previous.

        Each POST is attempted even if the other failed. Returns True only if
        every POST succeeded (a 2xx, whatever its body).
        """
        path = f"/conversations/{conversation_id}/assignments"

        async def _post(body: dict[str, Any]) -> bool:
            return (await self._request("POST", path, body, null_ok=True)) is not None

        try:
            if assignee_id is not None:
                ok = await _post({"assignee_id": assignee_id})
                if team_id is not None:
                    ok = await _post({"team_id": team_id}) and ok
                return ok
            if team_id is None:
                return True
            ok = await _post({"team_id": team_id})
            return await _post({"assignee_id": None}) and ok
        except Exception as e:  # noqa: BLE001 - fail-open by contract
            _log.warning("chatwoot_assign_conversation_failed", error=str(e))
            return False

    async def add_labels(self, conversation_id: str, labels: list[str]) -> None:
        """Union ``labels`` into the conversation's set (never replaces). If
        the current set cannot be read the write is skipped (logged), as in
        ``add_ticket_tag``: posting only ``labels`` would replace the whole
        set. Never raises."""
        try:
            await self._post_labels_union(conversation_id, labels, skip_on_read_failure=True)
        except Exception as e:  # noqa: BLE001 - best-effort write
            _log.warning("chatwoot_add_labels_failed", error=str(e))

    def _pause_client(self) -> firestore.Client:
        # ONE client reused across pause reads/writes: the AI activity monitor
        # checks many sessions per refresh, and a client per call is a
        # connection setup each time.
        if self._pause_fs_client is None:
            self._pause_fs_client = firestore.Client(
                project=self._settings.firestore_project_id,
                database=self._settings.firestore_database_id,
            )
        return self._pause_fs_client

    async def pause_ai_for_session(self, session_id: str) -> None:
        _log.info("pausing_ai_for_session", session_id=session_id)
        self._paused_sessions.add(session_id)
        await self._persist_pause(session_id, paused=True)

    async def unpause_ai_for_session(self, session_id: str) -> None:
        _log.info("unpausing_ai_for_session", session_id=session_id)
        self._paused_sessions.discard(session_id)
        # Resolving closes the ticket: forget the cached conversation so the next
        # contact opens a fresh one instead of landing in the resolved thread.
        self._conv_by_session.pop(session_id, None)
        await self._persist_pause(session_id, paused=False)

    async def is_ai_paused(self, session_id: str) -> bool:
        if session_id in self._paused_sessions:
            return True
        if self._settings.handoff_store != "firestore":
            return False
        try:
            client = self._pause_client()
            snap = await asyncio.to_thread(
                lambda: client.collection("paused_sessions").document(session_id).get()
            )
            if snap.exists and snap.get("paused") is True:  # type: ignore[union-attr]
                self._paused_sessions.add(session_id)
                return True
        except Exception as e:
            _log.error("failed_to_read_pause_state", session_id=session_id, error=str(e))
        return False

    async def _persist_pause(self, session_id: str, *, paused: bool) -> None:
        if self._settings.handoff_store != "firestore":
            return
        try:
            client = self._pause_client()
            doc = client.collection("paused_sessions").document(session_id)
            if paused:
                await asyncio.to_thread(lambda: doc.set({"paused": True}))
            else:
                await asyncio.to_thread(doc.delete)
        except Exception as e:
            _log.error("failed_to_persist_pause_state", session_id=session_id, error=str(e))

    # --- ConversationLogPort ---
    async def ensure_conversation_ticket(
        self,
        session_id: str,
        subject: str,  # noqa: ARG002
        customer_name: str | None,
        customer_phone: str | None,
        *,
        attach_by_phone: bool = False,
    ) -> str:
        """``attach_by_phone`` (phone bridge only): the number is the caller's
        own, so a phone-number conflict attaches to that contact."""
        return await self._find_or_create_conversation(
            session_id, customer_name, customer_phone, attach_by_phone=attach_by_phone
        )

    async def rotate_conversation_ticket(
        self,
        session_id: str,
        subject: str,  # noqa: ARG002
        customer_name: str | None,
        customer_phone: str | None,
    ) -> str:
        # Force a brand-new conversation (skip active-conversation reuse) — this is
        # the explicit "close this thread, open a fresh one" path.
        self._conv_by_session.pop(session_id, None)
        return await self._find_or_create_conversation(
            session_id, customer_name, customer_phone, search_existing=False
        )

    async def find_conversation_ticket(  # noqa: PLR0911 -- one return per lookup outcome
        self, session_id: str, *, phone: str | None = None
    ) -> str | None:
        """Resolve an EXISTING conversation for this session WITHOUT ever
        creating one (Package C Task 5 review fix, Critical 2). Used by the
        recording-status callback, which can fire well after the call ends
        -- and after the conversation may already have been resolved by
        finalize() -- on a different process than the one that handled the
        WebSocket, so the in-process ``_conv_by_session`` cache cannot be
        relied on alone.

        Unlike ``_existing_conversation_id`` (used by ``_find_or_create_
        conversation``'s reuse check, which is deliberately ACTIVE-only --
        a resolved conversation is a closed ticket that the next customer
        message should NOT land back in), this checks every status: a
        conversation that finalize() already resolved is exactly the one a
        recording made during that same call belongs to.

        Matches on ``source_id == session_id`` -- the exact field
        ``_find_or_create_conversation`` sets on create, so this is a
        precise lookup, not a heuristic. Returns None (never a fabricated
        id) when no contact or no matching conversation exists, so the
        caller can skip rather than risk attaching data to -- or worse,
        creating -- the wrong conversation.

        Whole-branch review minor: this READS ``_conv_by_session`` (a hit is
        the cheap common case on the same process that handled the call)
        but no longer WRITES to it. Every phone call has a unique
        ``phone-<CallSid>`` session id, so writing here added one permanent
        entry per call to a map nothing ever evicts -- and the id written
        could be a RESOLVED conversation, which is correct for this
        callback but wrong for ``_find_or_create_conversation``'s
        active-only reuse rule that shares the same map. Not caching costs
        two GETs on a path that runs at most twice per call.
        """
        if session_id in self._conv_by_session:
            return self._conv_by_session[session_id]
        search = await self._request(
            "GET", f"/contacts/search?q={quote(session_id, safe='')}", None
        )
        contact_id: int | None = None
        for contact in (search or {}).get("payload") or []:
            if contact.get("identifier") == session_id and contact.get("id") is not None:
                contact_id = int(contact["id"])
                break
        if contact_id is None and phone and session_id.startswith("phone-"):
            # A call attached to an existing customer's contact has no
            # phone-<CallSid> contact: the caller's number finds the contact,
            # and only the session stamp (never "latest conversation") picks
            # the conversation.
            contact_id = await self._contact_id_by_phone(phone)
            if contact_id is None:
                return None
            res = await self._request("GET", f"/contacts/{contact_id}/conversations", None)
            for conv in _conversations_from(res):
                if (conv.get("additional_attributes") or {}).get("session_id") == session_id:
                    cid = conv.get("id")
                    return str(cid) if cid is not None else None
            return None
        if contact_id is None:
            return None
        res = await self._request("GET", f"/contacts/{contact_id}/conversations", None)
        for conv in _conversations_from(res):
            source_id = conv.get("source_id")
            # Chatwoot's conversation JSON carries no source_id, so the
            # session id stamped into additional_attributes on create (caller
            # context) is what actually matches after a restart.
            stamped = (conv.get("additional_attributes") or {}).get("session_id")
            if stamped == session_id or (source_id is not None and str(source_id) == session_id):
                cid = conv.get("id")
                if cid is not None:
                    return str(cid)
        return None

    async def append_conversation_comment(
        self, ticket_id: str, text: str, status: str | None = None
    ) -> ConversationLogResult:
        res = await self._request(
            "POST",
            f"/conversations/{ticket_id}/messages",
            {"content": text, "message_type": "outgoing", "private": True},
        )
        if res is None:
            return ConversationLogResult.FAILED
        if status == "solved":
            await self._request(
                "POST", f"/conversations/{ticket_id}/toggle_status", {"status": "resolved"}
            )
        # NOTE: unlike Zendesk tickets, a Chatwoot conversation still accepts
        # messages after being resolved, so there is no "closed" state that
        # forces rotation — we never return TICKET_CLOSED. None == transient
        # failure (FAILED); any dict == accepted (OK).
        return ConversationLogResult.OK

    async def add_ticket_tag(self, ticket_id: str, tag: str) -> None:
        """Add ONE tag without clobbering the conversation's other labels.

        Chatwoot's labels endpoint REPLACES the whole set -- POSTing
        ``{"labels": [tag]}`` (the old body here) doesn't add `tag`, it
        DELETES every other label on the conversation (PIC, escalation,
        dealer, category, an earlier csat/nps tag, a division_<slug> this
        same call sequence just wrote in ``set_ticket_classification`` --
        anything). This is the same footgun `agent/app/clients/chatwoot.py`
        documents and works around for the sibling `custom_attributes`
        endpoint (`set_custom_attributes`) and this same `labels` endpoint
        (`add_labels`) -- both live in a different service, so the fix has
        to be duplicated here rather than shared. Every caller in THIS
        codebase (csat.py, nps.py, set_ticket_classification's division
        label) wants additive behaviour, matching this method's own
        Protocol docstring ("does not replace tags") -- so GET the current
        set and POST the union.

        Fail-open on the READ, not by falling back to posting just `[tag]`:
        if the GET fails we cannot know what's already there, and posting a
        set we can't prove is complete would silently wipe everything else.
        Losing this one tag is recoverable (nothing here treats it as fatal);
        wiping a real conversation's labels is not. So: log and skip the
        write entirely rather than guess.

        Held under the per-conversation lock (see ``_ticket_lock``, Important
        8): ``finalize()``'s ``division_<slug>`` and the dial-status
        callback's ``unanswered_handoff`` are two concurrent tag writes on
        the same conversation, and interleaved GET->union->POST cycles drop
        whichever landed second's tag.

        Whole-branch review minor: the read-failure log now makes the same
        disabled-vs-failed distinction ``_merge_custom_attributes`` does. A
        tenant that deliberately runs with ``chatwoot_enabled=False`` was
        otherwise emitting a standing ERROR on every single tag write.
        """
        async with self._ticket_lock(ticket_id):
            res = await self._request("GET", f"/conversations/{ticket_id}/labels")
            if res is None:
                if self._settings.chatwoot_enabled:
                    _log.error("chatwoot_add_ticket_tag_read_failed", ticket_id=ticket_id, tag=tag)
                else:
                    _log.info(
                        "chatwoot_add_ticket_tag_skipped_disabled", ticket_id=ticket_id, tag=tag
                    )
                return
            payload = res.get("payload") if isinstance(res, dict) else None
            current = [str(x) for x in payload] if isinstance(payload, list) else []
            union = list(dict.fromkeys([*current, tag]))  # preserve order, dedup
            await self._request("POST", f"/conversations/{ticket_id}/labels", {"labels": union})

    async def has_ticket_tag(self, ticket_id: str, tag: str) -> bool:
        """Review fix (Important 3): lets a caller make a write idempotent
        by checking whether it already ran, without a separate dedupe
        store. Same GET this uses internally as `add_ticket_tag`'s read
        step. Fails to ``False`` (assume not tagged yet) on any read
        failure -- same "can't prove the negative, so don't block on it"
        shape as everywhere else in this file; a caller using this to
        skip a duplicate write on retry just risks one duplicate on a
        Chatwoot outage, never a permanently-skipped write."""
        res = await self._request("GET", f"/conversations/{ticket_id}/labels")
        payload = res.get("payload") if isinstance(res, dict) else None
        current = [str(x) for x in payload] if isinstance(payload, list) else []
        return tag in current

    async def post_public_reply(self, ticket_id: str, text: str, status: str | None = None) -> None:
        await self.send_message(ticket_id, text)
        if status == "solved":
            await self._request(
                "POST", f"/conversations/{ticket_id}/toggle_status", {"status": "resolved"}
            )

    async def set_ticket_external_id(self, ticket_id: str, external_id: str) -> None:
        # Chatwoot has no external_id on conversations; store it as a custom
        # attribute. Merge-safe (see _merge_custom_attributes) -- this must
        # not erase classification/recording/lifecycle attributes already
        # written by other callers on the SAME conversation.
        await self._merge_custom_attributes(ticket_id, {"external_id": external_id})

    async def set_ticket_classification(
        self,
        ticket_id: str,
        *,
        case_type: str | None = None,
        division: str | None = None,
        concern: str | None = None,
        sentiment: str | None = None,
    ) -> None:
        # Package C Task 4 (review fix): `division` alone is NOT enough for
        # Package E's reporting to pick this conversation up --
        # features.metrics.mapping.map_chatwoot_conversation_to_row reads
        # either a `division_<slug>` LABEL or the `case_category` custom
        # attribute, never the `division` attribute (that one is the Cases
        # List UI's own field, fork patch 0043). So this writes THREE things,
        # each in the spelling its one reader expects:
        #   - `division` custom attribute: DISPLAY spelling (_DIVISION_DISPLAY),
        #     matching what the demo seeder already writes there, so the Cases
        #     List UI's division filter doesn't grow a duplicate entry.
        #   - `case_category` custom attribute: CANONICAL spelling (division,
        #     verbatim -- classify() already validated it against
        #     mapping.CATEGORY_TO_DIVISION's own vocabulary), which mapping.py
        #     reads directly.
        #   - `division_<slug>` label, via the SAME `_dimension_labels`
        #     convention real-traffic AI classification already uses, so a
        #     phone-classified division lands in the exact same warehouse
        #     bucket as everything else instead of a byte-different one.
        # case_type needs no extra write -- mapping.py already reads it
        # straight off the `case_type` custom attribute. `_merge_custom_
        # attributes` (and add_ticket_tag, built the same way) already fail
        # open on a read failure, so no try/except is needed at this layer.
        custom_attrs: dict[str, str] = {}
        if case_type:
            custom_attrs["case_type"] = case_type
        if division:
            custom_attrs["division"] = _DIVISION_DISPLAY.get(division, division)
            custom_attrs["case_category"] = division
        if concern:
            custom_attrs["concern"] = concern
        if sentiment:
            # P7 task 1: its own attribute, not folded into `concern` --
            # features.metrics.mapping and any future reporting need "sentiment"
            # to mean exactly the classified level, not share a key with an
            # unrelated free-text field.
            custom_attrs["sentiment"] = sentiment
        if custom_attrs:
            await self._merge_custom_attributes(ticket_id, custom_attrs)
        if division:
            for label in self._dimension_labels(division, None, None):
                await self.add_ticket_tag(ticket_id, label)

    async def set_call_recording(
        self,
        ticket_id: str,
        *,
        recording_sid: str,
        recording_duration: str,
        recording_url: str,
    ) -> None:
        # Package C Task 5 compliance: recordings are gated behind the
        # call_recording.listen permission (features/authz/seed.py), so the
        # raw Twilio URL must NEVER appear in agent-visible conversation
        # text -- this writes custom attributes ONLY, never a comment/note
        # (contrast set_ticket_classification, whose fields are meant to be
        # agent-visible). Merge-safe (see _merge_custom_attributes): this
        # callback typically fires well after finalize() has already
        # written case_type/case_category/external_id on the SAME
        # conversation, so a plain assign here would blank every one of
        # them (and everything Package E's reporting reads) on every
        # recorded call -- a review-caught Critical, not hypothetical.
        # Merging is also what makes this naturally idempotent: a retried
        # callback delivery with the same values just re-unions the same
        # three keys rather than attaching the recording a second time.
        await self._merge_custom_attributes(
            ticket_id,
            {
                "recording_sid": recording_sid,
                "recording_duration": recording_duration,
                "recording_url": recording_url,
            },
        )

    async def set_call_recording_archive(
        self, ticket_id: str, *, audio_object: str, transcript_object: str = ""
    ) -> None:
        """Record where `recording_archive.py` put this call's audio (and
        transcript) in the tenant's bucket: object names only, never the
        bucket and never a URL -- the bucket comes from settings, so a stored
        value cannot point the player anywhere else. Attributes, not a note,
        for the same reason as `set_call_recording`. Read by
        `phone/recording_router.py` to serve the in-CRM player. Merge-safe."""
        attrs = {"call_recording_object": audio_object}
        if transcript_object:
            attrs["call_recording_transcript_object"] = transcript_object
        await self._merge_custom_attributes(ticket_id, attrs)

    async def upsert_call_record(
        self,
        *,
        call_sid: str,
        conversation_display_id: str | int,
        direction: str = "incoming",
        status: str = "completed",
        started_at: str | int | None = None,
        duration_seconds: int | None = None,
        end_reason: str | None = None,
        accepted_by_agent_id: str | int | None = None,
        transcript: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> bool:
        """Idempotently upsert one Proton Twilio Voice call into Chatwoot's
        native `calls` table (`POST /api/v1/accounts/:id/calls/sync`, fork
        patch 0169). Fail-open: returns False when Chatwoot is disabled,
        unreachable, or on an older image without the endpoint."""
        body: dict[str, Any] = {
            "call_sid": call_sid,
            "conversation_display_id": str(conversation_display_id),
            "direction": direction,
            "status": status,
        }
        if started_at is not None:
            body["started_at"] = started_at
        if duration_seconds is not None:
            body["duration_seconds"] = int(duration_seconds)
        if end_reason:
            body["end_reason"] = end_reason
        if accepted_by_agent_id is not None and str(accepted_by_agent_id).strip():
            body["accepted_by_agent_id"] = str(accepted_by_agent_id)
        if transcript:
            body["transcript"] = transcript
        if meta:
            body["meta"] = meta
        res = await self._request("POST", "/calls/sync", body)
        return isinstance(res, dict) and res.get("id") is not None

    async def get_inbox_working_hours(self, inbox_id: int) -> dict[str, Any] | None:
        """GET one inbox's business-hours config for the Task 6 handoff
        gate. Same ``_request`` fail-open shape as ``list_inboxes`` just
        above (returns ``None`` on any failure, including Chatwoot being
        disabled) -- the caller (``HandoffTargetResolver``) treats that
        identically to "no hours configured", i.e. always open."""
        res = await self._request("GET", f"/inboxes/{inbox_id}")
        return res if isinstance(res, dict) else None

    async def get_conversation_assignee(self, ticket_id: str) -> str | None:
        """GET the conversation and return `meta.assignee.id`, or None on any
        failure/absence -- see the port docstring for the P8 task 5 NPS/CSAT
        attribution contract this exists for. Same shape as
        `features.metrics.mapping._chatwoot_agent_id`, which reads the
        identical field off a synced conversation payload."""
        res = await self._request("GET", f"/conversations/{ticket_id}")
        if not isinstance(res, dict):
            return None
        meta = res.get("meta")
        if not isinstance(meta, dict):
            return None
        assignee = meta.get("assignee")
        if isinstance(assignee, dict) and assignee.get("id") is not None:
            return str(assignee["id"])
        return None

    async def get_latest_public_comment(self, ticket_id: str) -> tuple[str, str | None, str | None]:
        res = await self._request("GET", f"/conversations/{ticket_id}/messages")
        payload = res.get("payload", []) if isinstance(res, dict) else []
        incoming = [m for m in payload if m.get("message_type") == 0]  # 0 == incoming
        if not incoming:
            return ("", None, None)
        last = incoming[-1]
        sender = last.get("sender") or {}
        return (last.get("content", ""), sender.get("name"), sender.get("email"))

    # --- HumanAgentBridgePort ---
    async def open_handoff(self, payload: HandoffOpenPayload) -> str:
        conv_id = await self._find_or_create_conversation(
            payload.session_id,
            payload.customer_name,
            payload.customer_phone,
            additional_attributes=_AI_HANDOFF_ATTRS,
        )
        # Post the customer's latest message as an INCOMING message (before
        # labelling, which fires the webhook) so a downstream sync can identify the
        # customer from an incoming message and build the ticket.
        last_customer_text = next(
            (
                m.text
                for m in reversed(payload.transcript)
                if m.role == "user" and (m.text or "").strip()
            ),
            None,
        )
        await self.forward_customer_message(
            conv_id, payload.session_id, last_customer_text or payload.ai_summary
        )
        transcript = "\n".join(f"{m.role}: {m.text}" for m in payload.transcript)
        note = f"[AI handoff] {payload.ai_summary}\n\n--- transcript ---\n{transcript}"
        await self.add_private_note(conv_id, note)
        # Fire escalation side-effects (email + CC, WA alert, case_state) —
        # Chatwoot-only.
        # Title comes from the AI summary; body carries the summary + full transcript.
        await self._fire_escalation(
            conv_id,
            payload.ai_summary,
            note,
            payload.urgency,
            payload.reason,
            department=payload.department,
        )
        await self._request(
            "POST", f"/conversations/{conv_id}/toggle_priority", {"priority": payload.urgency}
        )
        # Use PIC team_id if available; fall back to the global setting.
        team_id_to_use = None
        if self._pic_registry is not None and payload.department:
            _key = payload.department.removeprefix("dept_")
            _pic = await self._pic_registry.lookup(_key)
            if _pic is not None and _pic.chatwoot_team_id is not None:
                team_id_to_use = _pic.chatwoot_team_id
        if team_id_to_use is None:
            team_id_to_use = self._settings.chatwoot_agent_team_id or None
        await self._assign_conversation(conv_id, fallback_team_id=team_id_to_use)
        # case_category/case_subcategory/case_type/vehicle_model + sla_minutes as
        # custom attributes — case_category/subcategory/case_type/vehicle_model
        # are List-type Chatwoot attribute definitions (see
        # chatwoot-config/provision_case_taxonomy.py), so Chatwoot's own native
        # sidebar enforces single-select exclusivity.
        custom_attrs: dict[str, Any] = {}
        if payload.sla_minutes is not None:
            custom_attrs["sla_minutes"] = payload.sla_minutes
        if payload.category:
            custom_attrs["case_category"] = payload.category
        if payload.subcategory:
            custom_attrs["case_subcategory"] = payload.subcategory
        if payload.case_type:
            custom_attrs["case_type"] = payload.case_type
        if payload.vehicle_model:
            custom_attrs["vehicle_model"] = payload.vehicle_model
        if custom_attrs:
            # Merge-safe (see _merge_custom_attributes) -- this conversation
            # may be a reused active one carrying prior attributes.
            await self._merge_custom_attributes(conv_id, custom_attrs)
        # Apply the escalation labels LAST: a downstream sync may act on a
        # conversation_updated carrying the escalate label, so nothing must update
        # the conversation after this or each update re-triggers that sync.
        # The AI-classification dimension labels ride in this SAME single call so
        # the batch metrics sync can read them back — a separate labels POST would
        # needlessly re-fire the webhook.
        dimension_labels = self._dimension_labels(
            payload.division,
            payload.department,
            payload.sla_minutes,
        )
        pic_lbl = await self._pic_label(payload.department)
        # Merge-safe (Important 9) -- see create_ticket's identical comment
        # and _post_labels_union. Still exactly one labels POST.
        await self._post_labels_union(
            conv_id,
            list(
                dict.fromkeys(
                    dimension_labels
                    + ([pic_lbl] if pic_lbl else [])
                    + self._escalation_labels()
                    + self._complaint_labels(payload.reason, payload.urgency)
                )
            ),
        )
        return conv_id

    async def forward_customer_message(
        self,
        conversation_id: str,
        user_external_id: str,  # noqa: ARG002
        text: str,
    ) -> None:
        await self._request(
            "POST",
            f"/conversations/{conversation_id}/messages",
            {"content": text, "message_type": "incoming"},
        )

    async def list_inboxes(self) -> list[dict[str, Any]]:
        """Return all inboxes for the configured Chatwoot account.

        Calls ``GET /api/v1/accounts/{id}/inboxes`` and returns a list of dicts
        each carrying ``{id, name, channel_type}``. On any failure (Chatwoot
        unreachable, not enabled, bad auth) returns ``[]`` so callers can degrade
        cleanly without raising.
        """
        res = await self._request("GET", "/inboxes")
        if not isinstance(res, dict):
            return []
        payload = res.get("payload")
        if not isinstance(payload, list):
            return []
        inboxes: list[dict[str, Any]] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            inbox_id = item.get("id")
            if inbox_id is None:
                continue
            inboxes.append(
                {
                    "id": int(inbox_id),
                    "name": str(item.get("name", "")),
                    "channel_type": str(item.get("channel_type") or item.get("channel", "") or ""),
                }
            )
        return inboxes

    def verify_webhook_signature(self, body: bytes, signature: str | None) -> bool:  # noqa: ARG002
        expected = self._settings.chatwoot_webhook_secret
        if not expected:
            return True
        if not signature:
            return False
        return hmac.compare_digest(signature, expected)

    def parse_webhook_events(self, payload: dict[str, object]) -> list[AgentMessageEvent]:
        if payload.get("event") != "message_created":
            return []
        if payload.get("message_type") != "outgoing" or payload.get("private") is True:
            return []
        content = str(payload.get("content") or "").strip()
        if not content:
            return []
        conv = payload.get("conversation") or {}
        conv_id = str(conv.get("id")) if isinstance(conv, dict) else ""
        sender = payload.get("sender") or {}
        author = (
            str(sender.get("name")) if isinstance(sender, dict) and sender.get("name") else "Agent"
        )
        return [
            AgentMessageEvent(
                conversation_id=conv_id,
                author_name=author,
                text=content,
                timestamp=datetime.now(UTC),
            )
        ]

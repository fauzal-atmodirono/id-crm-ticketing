"""GET/POST /escalation/dialog/{id} -- the CRM's Escalate dialog.

Why a dialog API at all: an escalation is no longer "label the case and one
PIC gets one email". The agent picks several departments and dealers, writes
a message, and a second round on the same case must email only the people the
first round did not reach. GET tells the dialog who can be picked and who was
already told; POST runs one round. Who was told lives on the conversation
(``escalation_targets.TARGETS_ATTR``), not here, so the record survives a
restart and the agent service's label path can read the same record.

POST order, and why it is the order:

1. Every requested department and dealer is checked against the routing
   stores first: an unknown target is a 422 before Chatwoot is touched.
2. The rest runs under the conversation's round lock
   (``escalation_round_lock.round_lock``). A double click is two POSTs racing;
   without the lock both read "nobody notified yet" and both email everyone.
   The lock is shared with the label path (``/escalation/notify`` with
   department/dealer lists), so a dialog round and a hand-added label cannot
   interleave either. One lock per process is enough ONLY because the backend
   runs a single uvicorn worker (see that module before scaling out).
3. The conversation is read inside the lock, so the "already notified" split
   sees every earlier round. Nothing new: nothing is sent or written.
   "Already notified" is the record, or -- on a case escalated without one
   (before this deploy, ``escalate`` added alone, the AI) -- the case's
   ``dept_``/``dealer_`` labels when it carries the stamp or ``escalate``
   (ruling R29, ``escalation_targets.notified_targets``). They count alike
   for GET's list, POST's split and the customer-ack decision, and the
   round's record write seeds them, so the record is complete from then on.
4. Send through ``EscalationNotifier.notify_targets``, which reports per
   target whether ``send()`` really accepted the mail.
5. Record the targets that were sent (and ``escalation_notified_at`` if
   absent) BEFORE adding any label. Each label fires a ``conversation_updated``
   that re-enters the agent service's ``maybe_escalate``; with the stamp
   already on the conversation that echo is skipped instead of emailing the
   same people a second time. The merge writer swallows Chatwoot errors, so
   the record is read back and the labels are skipped when it did not land
   (the same rule as ``escalation_router._label_dealer``): losing a label is
   the lesser failure, the email went. Failed legs are never recorded, so the
   next round retries exactly them. A round that acknowledged the customer
   also writes ``escalation_customer_ack_at`` in the same attribute write, and
   the acknowledgement is only sent while it is absent. That matters when
   every leg failed: no target and no stamp are written (nobody was told, so
   the retry is still a first escalation for the targets), but the customer
   is not acknowledged a second time.
6. One private note summarises the round, failures included. With
   ``TEAM_REPLY_ENABLED`` it is a marked note (``case_notes``) listing who was
   really emailed, so a later dealer reply can be forwarded within that group.

The locked section runs as a shielded task: a caller that disconnects
mid-round must not cancel it between "sent" and "recorded", which would email
the same people again on the next click.

GET must never send or write. It needs only the customer facts (none of which
come from messages) and the newest message page (for the attachment list), so
it reads one message page rather than paging back like an email build does --
the CRM calls it every time an agent opens a conversation.

Chatwoot calls: GET = conversation 1, messages 1, plus the inbox (Twilio only)
and the contact (no vehicle on the conversation) from ``build_content``.
POST with nothing new = conversation 1. POST with new targets = conversation
1, agents 1, messages 1-5 (``build_content``, inbox/contact as above), the
notifier's own calls, merge 2 (the adapter's read + write), read-back 1,
2 per new label (the adapter's read + write), note 1.

Auth: ``cases.manage`` with the caller's own Chatwoot session
(``require_permission_with_identity``): the audit trail and the email name a
person, so the shared secret is never enough, and with RBAC off every call
401s. ``ESCALATE_DIALOG_ENABLED`` off = every route 404s before auth. Data
scope and PII masking follow ``case_fields_router``: a conversation outside
the caller's scope is a 404 on both routes (checked on the conversation the
route reads, before anything is sent), and GET's customer block goes through
the caller's ``PiiPolicy``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Path, status
from pydantic import BaseModel, Field

from chatbot.features.authz.data_scope import (
    Scope,
    build_scope_dependency,
    conversation_dimensions,
)
from chatbot.features.authz.deps import require_permission_with_identity
from chatbot.features.chat.case_notes import build_note, marker_mode, post_note
from chatbot.features.chat.escalation_ack import ack_transport
from chatbot.features.chat.escalation_attachments import (
    DEFAULT_ALLOWED,
    _mimetype,
    _name,
    _rows,
)
from chatbot.features.chat.escalation_content import build_content
from chatbot.features.chat.escalation_round_lock import round_lock
from chatbot.features.chat.escalation_targets import (
    ESCALATE_LABEL,
    acknowledges,
    display_name,
    is_first_escalation,
    join_names,
    keys_for,
    notified_targets,
    round_landed,
    round_update,
    split_new,
    split_sent,
    target_key,
    target_name,
    target_slugs,
)
from chatbot.features.chat.handoff_note import is_phone_conversation
from chatbot.features.chat.master_child import is_child_case, master_of
from chatbot.features.privacy.access import PiiPolicy, build_pii_dependency

if TYPE_CHECKING:
    from chatbot.features.authz.identity import TokenValidator
    from chatbot.features.authz.repository import AuthzRepository
    from chatbot.features.chat.escalation_notifier import EscalationNotifier
    from chatbot.features.chat.escalation_router import _AddLabel, _CWRequest, _MergeAttrs
    from chatbot.features.chat.pic_store import CustomerDealerStore, DealerStore, PicStore
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

_LABEL_PREFIX = {"dept": "dept_", "dealer": "dealer_"}
_KIND_WORD = {"dept": "department", "dealer": "dealer"}

# The dialog opens on an agent's click: the customer-records lookup (one or two
# Firestore reads) may take at most this long, then the dialog opens without it.
_MAPPING_LOOKUP_SECONDS = 1.5


class EscalateIn(BaseModel):
    departments: list[str] = Field(default_factory=list, max_length=10)
    dealers: list[str] = Field(default_factory=list, max_length=10)
    message: str = Field(default="", max_length=2000)
    attach_files: bool = True
    notify_customer: bool = True


def _attrs(conv: dict[str, Any]) -> dict[str, Any]:
    attrs = conv.get("custom_attributes")
    return attrs if isinstance(attrs, dict) else {}


def _slug(value: Any) -> str:
    return str(value or "").strip().lower()


def _channel_type(conv: dict[str, Any]) -> str | None:
    """The raw Chatwoot channel, read the way escalation_content reads it."""
    raw_meta, raw_inbox = conv.get("meta"), conv.get("inbox")
    meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    inbox: dict[str, Any] = raw_inbox if isinstance(raw_inbox, dict) else {}
    value = (
        meta.get("channel")
        or conv.get("channel")
        or conv.get("channel_type")
        or inbox.get("channel_type")
    )
    return str(value) if value else None


def _now() -> str:
    """ISO-8601 UTC like the agent's stamp, to the second (what the dialog shows)."""
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _one_page_reader(request: _CWRequest, *, newest_page_only: bool) -> _CWRequest:
    """A per-request view of ``chatwoot_request`` that fetches each GET path
    once, so the attachment list reuses the message page ``build_content``
    already read. With ``newest_page_only`` older pages (``?before=``) read as
    empty: the dialog's GET needs no title or transcript, so paging back would
    be wasted calls on every conversation the agent opens."""
    seen: dict[str, Any] = {}

    async def _request(method: str, path: str, payload: Any = None, **kw: Any) -> Any:
        if method != "GET":
            return await request(method, path, payload, **kw)
        if newest_page_only and "?before=" in path:
            return {"payload": []}
        if path not in seen:
            seen[path] = await request(method, path, payload, **kw)
        return seen[path]

    return _request


def _attachment_preview(messages: Any, budget_bytes: int) -> list[tuple[str, int | None, str]]:
    """``(name, size, mimetype)`` of what the notifier would attach, by the
    same rules as ``escalation_attachments.collect`` (newest first, the same
    names, allowlist and declared-size budget) but without downloading
    anything; its private helpers are reused so the name the dialog shows is
    the file name the email carries. A zero budget attaches nothing, so
    nothing is offered. ``size`` is None when Chatwoot did not say."""
    if budget_bytes <= 0:
        return []
    rows = messages.get("payload") if isinstance(messages, dict) else messages
    out: list[tuple[str, int | None, str]] = []
    used = 0
    for index, (_stamp, attachment) in enumerate(_rows(rows if isinstance(rows, list) else []), 1):
        mimetype = _mimetype(attachment)
        if mimetype not in DEFAULT_ALLOWED:
            continue
        if not (attachment.get("data_url") or attachment.get("thumb_url")):
            continue
        declared = attachment.get("file_size")
        size = (
            int(declared)
            if isinstance(declared, (int, float)) and not isinstance(declared, bool)
            else None
        )
        if size is not None and used + size > budget_bytes:
            continue
        used += size or 0
        out.append((_name(attachment, index), size, mimetype))
    return out


def _attached_phrase(preview: list[tuple[str, int | None, str]]) -> str:
    if len(preview) > 1:
        return f"{len(preview)} files attached."
    return "Photo attached." if preview[0][2].startswith("image/") else "File attached."


def _round_note(
    conv_id: str,
    ok: list[str],
    failed: list[str],
    message: str | None,
    preview: list[tuple[str, int | None, str]],
) -> str:
    """The round's one private note. Failures are always named (ruling R14)."""
    if ok:
        parts = [
            f"Escalation email sent for case #{conv_id} to "
            f"{join_names([display_name(k) for k in ok])}."
        ]
    else:
        parts = [f"Escalation email for case #{conv_id} was not sent."]
    if message:
        parts.append(f'Message: "{message}".')
    if ok and preview:
        parts.append(_attached_phrase(preview))
    if failed:
        parts.append(f"Not sent to: {join_names([display_name(k) for k in failed])}.")
    return " ".join(parts)


def build_escalate_dialog_router(  # noqa: PLR0915 - route factory, nested handlers share the closure
    *,
    notifier: EscalationNotifier,
    chatwoot_request: _CWRequest,
    settings: Settings,
    pic_store: PicStore | None,
    dealer_store: DealerStore | None,
    merge_attributes: _MergeAttrs,
    customer_dealer_store: CustomerDealerStore | None = None,
    add_label: _AddLabel,
    post_private_note: Callable[[str, str], Awaitable[Any]],
    repo: AuthzRepository | None = None,
    validator: TokenValidator | None = None,
) -> APIRouter:
    """``pic_store``/``dealer_store`` None (ruling R6): that list is empty
    and a request naming one of its targets is a 422."""

    async def _check_enabled() -> None:  # async: no threadpool hop per request
        if not settings.escalate_dialog_enabled:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Escalate dialog is disabled (ESCALATE_DIALOG_ENABLED=false)",
            )

    # Router-level, so the flag answers before the session is even looked at.
    router = APIRouter(tags=["escalation"], dependencies=[Depends(_check_enabled)])
    identity_dep = require_permission_with_identity(
        "cases.manage", repo=repo, validator=validator, settings=settings
    )
    # Same pair as case_fields_router: which conversations the caller may act
    # on (DATA_SCOPED_RBAC_ENABLED) and whether their view of the customer is
    # masked (PII_MASKING_ENABLED). Both flags off: unrestricted, unmasked,
    # no extra lookup.
    data_scope = build_scope_dependency(settings, repo=repo, validator=validator)
    pii_policy = build_pii_dependency(settings, repo=repo, validator=validator)

    async def _read_conversation(conv_id: str) -> dict[str, Any] | None:
        try:
            data = await chatwoot_request("GET", f"/conversations/{conv_id}", None)
        except Exception as exc:
            _log.warning(
                "escalate_dialog_conversation_read_failed", conv_id=conv_id, error=str(exc)
            )
            return None
        return data if isinstance(data, dict) else None

    async def _read_in_scope(conv_id: str, scope: Scope) -> dict[str, Any]:
        """The conversation, or 404 when it is outside the caller's data
        scope -- 404 rather than 403 so an out-of-scope caller cannot probe
        which case ids exist (case_fields_router's rule, including: a scoped
        caller whose read fails gets 404, since an unreadable conversation
        cannot be shown to be theirs). Otherwise 502 when Chatwoot could not
        be read: without the conversation nobody knows who was already told,
        so nothing is sent blind."""
        conv = await _read_conversation(conv_id)
        if not scope.unrestricted and not (conv and scope.permits(conversation_dimensions(conv))):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Case not found")
        if conv is None:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The conversation could not be read from Chatwoot",
            )
        return conv

    async def _options() -> dict[str, dict[str, str]]:
        """``{"dept": {key: name}, "dealer": {key: name}}`` of the targets
        somebody can actually be emailed at: departments whose PIC has an
        email, dealers with at least one email. The same lists GET offers
        and POST validates against, so the two cannot disagree."""
        out: dict[str, dict[str, str]] = {"dept": {}, "dealer": {}}
        if pic_store is not None:
            try:
                pics = await pic_store.list_all()
            except Exception as exc:
                _log.warning("escalate_dialog_pic_store_failed", error=str(exc))
                pics = []
            for pic in pics:
                key = _slug(pic.department)
                if key and str(pic.pic_email or "").strip():
                    out["dept"][key] = target_name(target_key("dept", key))
        if dealer_store is not None:
            try:
                dealers = await dealer_store.list_all()
            except Exception as exc:
                _log.warning("escalate_dialog_dealer_store_failed", error=str(exc))
                dealers = []
            for dealer in dealers:
                key = _slug(dealer.dealer)
                if key and any(str(e or "").strip() for e in dealer.emails or []):
                    out["dealer"][key] = target_name(target_key("dealer", key))
        return out

    def _listed(options: dict[str, str], first: str | None = None) -> list[dict[str, str]]:
        ordered = sorted(options.items(), key=lambda kv: (kv[0] != first, kv[1].lower()))
        return [{"key": key, "name": name} for key, name in ordered]

    async def _agent_name(user_id: int) -> str | None:
        """The escalating agent as Chatwoot names them; None (the email then
        signs off as the brand) when the list cannot be read."""
        try:
            # A JSON list in practice, whatever _CWRequest's annotation says.
            agents: Any = await chatwoot_request("GET", "/agents", None)
        except Exception as exc:
            _log.warning("escalate_dialog_agents_read_failed", error=str(exc))
            return None
        agent: Any
        for agent in agents if isinstance(agents, list) else []:
            if isinstance(agent, dict) and agent.get("id") == user_id:
                name = agent.get("name") or agent.get("available_name")
                return str(name) if name else None
        return None

    @router.get("/escalation/dialog/{conversation_id}")
    async def dialog_state(
        conversation_id: int = Path(gt=0),
        _user_id: int = Depends(identity_dep),
        scope: Scope = Depends(data_scope),  # noqa: B008 - FastAPI dependency
        pii: PiiPolicy = Depends(pii_policy),  # noqa: B008 - FastAPI dependency
    ) -> dict[str, Any]:
        conv_id = str(conversation_id)
        conv = await _read_in_scope(conv_id, scope)
        attrs = _attrs(conv)
        request = _one_page_reader(chatwoot_request, newest_page_only=True)
        options, content = await asyncio.gather(
            _options(),
            build_content(
                request,
                conv_id,
                settings=settings,
                agent_name=None,
                agent_message=None,
                conversation=conv,
            ),
        )
        messages = await request("GET", f"/conversations/{conv_id}/messages", None)
        suggested = _slug(attrs.get("suggested_department"))
        # MOM #20: the dealer the WhatsApp AI matched from what the customer
        # said (dealer_ask.py, AI_ASK_DEALER_ENABLED). Same rule as the
        # department: only an option the dialog can actually send to.
        suggested_dealer = _slug(attrs.get("suggested_dealer"))
        suggested_dealer = suggested_dealer if suggested_dealer in options["dealer"] else ""
        dealer_source = "ai" if suggested_dealer else None
        if not suggested_dealer and customer_dealer_store is not None:
            # Task 17: no AI dealer -> the dealer Proton's own customer records
            # give for this phone / plate. Fail-open and bounded: any error or
            # timeout simply means no suggestion.
            try:
                mapped = _slug(
                    await asyncio.wait_for(
                        customer_dealer_store.find_dealer(
                            content.customer_phone, content.vehicle_plate
                        ),
                        timeout=_MAPPING_LOOKUP_SECONDS,
                    )
                )
            except Exception as exc:
                _log.warning(
                    "escalate_dialog_customer_dealer_lookup_failed",
                    conv_id=conv_id,
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
                mapped = ""
            if mapped in options["dealer"]:
                suggested_dealer, dealer_source = mapped, "mapping"
        customer_dealer = _slug(attrs.get("caller_dealer"))
        customer_dealer_or_none = customer_dealer if customer_dealer in options["dealer"] else None
        labels = conv.get("labels")
        notified = notified_targets(attrs, labels)
        return {
            "case_no": conv_id,
            # The tenant's display masking, as case_fields applies it: a
            # caller without pii.view sees identifier-shaped values masked (a
            # contact named by its phone number); a person's name and the
            # vehicle stay readable by privacy/pii.py's own rules.
            "customer": pii.apply(
                {
                    "name": content.customer_name,
                    "vehicle": content.vehicle,
                    "channel": content.channel,
                }
            ),
            "departments": _listed(options["dept"]),
            "dealers": _listed(options["dealer"], first=customer_dealer_or_none),
            "suggested_department": suggested if suggested in options["dept"] else None,
            "suggested_dealer": suggested_dealer or None,
            # "ai" | "mapping" | null: the dialog shows "AI suggests" or
            # "From customer records" next to the pre-selected dealer.
            "suggested_dealer_source": dealer_source if suggested_dealer else None,
            "customer_dealer": customer_dealer_or_none,
            # A label counted by R29 on a case with no stamp has no time:
            # null, which the dialog shows as a plain "Notified".
            "notified": [
                {"key": key, "name": display_name(key), "at": at or None}
                for key, at in notified.items()
            ],
            "attachments": [
                {"name": name, "size": size}
                for name, size, _type in _attachment_preview(
                    messages, int(settings.escalation_attachment_budget_bytes or 0)
                )
            ],
            # POST's own ack rule, so the dialog never promises the customer
            # an update the round will not send.
            "first_escalation": is_first_escalation(attrs, notified, labels=labels),
        }

    @router.post("/escalation/dialog/{conversation_id}")
    async def escalate(
        body: EscalateIn,
        conversation_id: int = Path(gt=0),
        user_id: int = Depends(identity_dep),
        scope: Scope = Depends(data_scope),  # noqa: B008 - FastAPI dependency
    ) -> dict[str, Any]:
        requested = keys_for(body.departments, body.dealers)
        options = await _options()
        unknown = [
            f"{_KIND_WORD[kind]} '{slug}'"
            for kind, _, slug in (key.partition(":") for key in requested)
            if slug not in options[kind]
        ]
        if unknown:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Nobody to email for {', '.join(unknown)}",
            )
        # shield: a caller that gives up must not cancel the round between
        # "sent" and "recorded" (see the module docstring).
        task = asyncio.ensure_future(
            _locked_round(str(conversation_id), body, requested, user_id, scope)
        )
        return await asyncio.shield(task)

    async def _locked_round(
        conv_id: str, body: EscalateIn, requested: list[str], user_id: int, scope: Scope
    ) -> dict[str, Any]:
        async with round_lock(conv_id):
            # Scope is checked on the conversation the round acts on, read
            # under the lock: nothing is sent for a case the caller may not see.
            conv = await _read_in_scope(conv_id, scope)
            # A child case is escalated on its master (master_child.py):
            # nobody is emailed from here, and the reason names the master.
            if is_child_case(conv, settings):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Case #{conv_id} is handled under master case #{master_of(conv)}. "
                        "Escalate the master case instead."
                    ),
                )
            attrs = _attrs(conv)
            labels = conv.get("labels")
            notified = notified_targets(attrs, labels)
            new, already = split_new(requested, notified)
            out_already = [
                {"key": key, "name": display_name(key), "at": notified[key] or None}
                for key in already
            ]
            if not new:
                return {"sent": [], "already": out_already}

            agent_name = await _agent_name(user_id)
            message = body.message.strip() or None
            request = _one_page_reader(chatwoot_request, newest_page_only=False)
            content = await build_content(
                request,
                conv_id,
                settings=settings,
                agent_name=agent_name,
                agent_message=message,
                conversation=conv,
            )
            ack: str | None = None
            if body.notify_customer and is_first_escalation(attrs, notified, labels=labels):
                ack = "none" if is_phone_conversation(conv) else ack_transport(_channel_type(conv))
            acked = acknowledges(ack)

            sent_to: dict[str, list[str]] = {}
            try:
                results = await notifier.notify_targets(
                    content=content,
                    departments=target_slugs(new, "dept"),
                    dealers=target_slugs(new, "dealer"),
                    ack_transport=ack,
                    customer_subject=f"Update on your case (#{conv_id})",
                    audit_ctx={
                        "actor_name": agent_name,
                        "actor_user_id": user_id,
                        "actor_source": "escalate_dialog",
                    },
                    attach_files=body.attach_files,
                    sent_to=sent_to if settings.team_reply_enabled else None,
                )
            except Exception as exc:  # it never raises; if it did, nobody is recorded
                _log.error("escalate_dialog_notify_failed", conv_id=conv_id, error=str(exc))
                results = {}
            ok, failed = split_sent(new, results)

            if ok or acked:
                await _record_and_label(conv_id, conv, notified, ok, acked=acked)

            preview: list[tuple[str, int | None, str]] = []
            if body.attach_files:
                messages = await request("GET", f"/conversations/{conv_id}/messages", None)
                preview = _attachment_preview(
                    messages, int(settings.escalation_attachment_budget_bytes or 0)
                )
            note_text = _round_note(conv_id, ok, failed, message, preview)
            try:
                if settings.team_reply_enabled:
                    await post_note(
                        chatwoot_request,
                        conv_id,
                        build_note(
                            "escalation_sent",
                            note_text,
                            sender=agent_name or "Proton CRM",
                            groups=[sent_to[k] for k in ok if k in sent_to],
                            mode=marker_mode(settings),
                        ),
                    )
                else:
                    await post_private_note(conv_id, note_text)
            except Exception as exc:
                _log.warning("escalate_dialog_note_failed", conv_id=conv_id, error=str(exc))

            _log.info("escalate_dialog_round", conv_id=conv_id, sent=ok, failed=failed)
            return {
                "sent": [{"key": key, "name": display_name(key), "ok": key in ok} for key in new],
                "already": out_already,
            }

    async def _record_and_label(
        conv_id: str,
        conv: dict[str, Any],
        notified: dict[str, str],
        ok: list[str],
        *,
        acked: bool,
    ) -> None:
        """Record the sent targets (and the acknowledgement) in ONE attribute
        write, confirm the targets landed, THEN label -- the order the label
        echo depends on (module docstring, step 5). With no target sent only
        the acknowledgement is recorded, and nothing is labelled."""
        update = round_update(_attrs(conv), notified, ok, acked=acked, now=_now())
        try:
            await merge_attributes(conv_id, update)
        except Exception as exc:
            _log.warning("escalate_dialog_record_failed", conv_id=conv_id, error=str(exc))
        if not ok:
            return
        after = await _read_conversation(conv_id)
        if after is None or not round_landed(_attrs(after), ok):
            _log.warning("escalate_dialog_labels_skipped_unrecorded", conv_id=conv_id)
            return

        present = {str(label) for label in conv.get("labels") or []}
        wanted = [_LABEL_PREFIX[key.partition(":")[0]] + key.partition(":")[2] for key in ok] + [
            ESCALATE_LABEL
        ]
        for label in wanted:
            if label in present:
                continue
            try:
                await add_label(conv_id, label)
            except Exception as exc:
                _log.warning(
                    "escalate_dialog_label_failed", conv_id=conv_id, label=label, error=str(exc)
                )

    return router

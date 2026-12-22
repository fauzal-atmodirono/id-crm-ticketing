"""GET/POST /escalation/team-reply/{id} -- the CRM's "Reply to dealer & team".

Why a second composer next to the customer reply: a case often needs a word
with the dealer or a colleague ("can you confirm the part ETA?") that the
customer must never see. The agent writes one message, picks the people, and
the CRM emails them from the case's Reply-To so every answer lands back on the
case as a dealer reply (agent service, ``escalation_replies``).

Who may be picked: Escalation Routing contacts and CRM staff only
(``team_reply_recipients.allowed_recipients``). The customer's address and our
own (the case Reply-To, the SMTP From) are never allowed, even when they are
also a staff or dealer address. The server re-checks every address; the
composer's list is a convenience, not the gate.

POST order, and why it is the order:

1. ``TEAM_REPLY_ENABLED`` off = 404 before anything else.
2. The caller's own Chatwoot session with ``cases.manage``: the email and the
   note name a person, so the shared secret is never enough; RBAC off = 401.
3. A blank message (after strip) is a 422 before Chatwoot is touched.
4. The conversation is read in the caller's data scope (404 outside it, 502
   when unreadable): nothing is sent for a case the caller may not see.
5. ``ESCALATION_REPLY_TO_TEMPLATE`` unset = 409. Without the case Reply-To the
   answer could never round-trip onto the case, so the send is refused rather
   than offered. GET refuses the same way so the composer hides the mode.
6. Addresses are stripped and lowercased, Cc loses anything already in To, and
   every one must be in ``allowed`` (422 naming the first that is not).
7. The send and the note that records it run under the conversation's round
   lock in a shielded task: a caller that disconnects between "sent" and
   "recorded" must not cancel the note. The lock is the escalation rounds'
   lock, so a team reply cannot interleave with a round on the same case.
   A send that was not accepted records NO note (nothing happened); a failed
   note is logged only (the email went).

No custom attribute and no label is ever written: a team reply is a message,
not a state change. The one record is the marked private note
(``case_notes``), which also lets a later dealer reply be forwarded within the
group this message went to.

GET never sends or writes. It builds the case facts through a reader that
answers every ``/messages`` path with an empty page, so opening a conversation
costs no message reads. The subject's customer name goes through the caller's
``PiiPolicy`` like the Escalate dialog's customer block.

POST /escalation/forward-reply/{id} -- who calls it and why it lives here.
The agent service calls it (service-to-service, ``x-api-key``; deliberately NOT
on the public Caddy vhost) when a dealer, PIC or staff reply arrives. The
backend, not the agent, decides who was left out: the agent only sees the reply
and cannot know who the original email went to, and a reply's own To/Cc is
sender-controlled, so only the marked notes (``reply_group``) and the allowed
set decide. Under the round lock, in a shielded task: read the conversation ->
the case Reply-To -> the marked notes (up to 5 message reads) -> the sender's
group -> the allowed set -> ``missing_recipients`` -> ``render_forward`` and
send -> one UNMARKED private note. The note is unmarked on purpose: the case
history and later ``reply_group`` lookups must ignore it. It 404s unless both
TEAM_REPLY_ENABLED and TEAM_REPLY_FORWARD_ENABLED are on.

Chatwoot calls: GET = conversation 1, agents 1, plus the inbox (Twilio only)
and the contact (no vehicle on the conversation) from ``build_content``.
POST = conversation 1, agents 1, messages 1-10 (``build_content`` and
``build_history`` share pages), note 1.
"""

from __future__ import annotations

import asyncio
import dataclasses
import mimetypes
import re
from pathlib import Path as FilePath
from typing import TYPE_CHECKING, Any, Callable, Coroutine

import structlog
from fastapi import APIRouter, Depends, HTTPException, Path, Request, status
from pydantic import BaseModel, Field, ValidationError
from starlette.datastructures import UploadFile

from chatbot.features.authz.data_scope import (
    Scope,
    build_scope_dependency,
    conversation_dimensions,
)
from chatbot.features.authz.deps import require_permission_with_identity
from chatbot.features.chat.case_history import build_history
from chatbot.features.chat.case_notes import (
    MarkedNote,
    build_note,
    marker_mode,
    post_note,
    read_note,
)
from chatbot.features.chat.crm_links import case_reply_to, crm_case_link
from chatbot.features.chat.escalate_dialog_router import _attrs, _one_page_reader
from chatbot.features.chat.escalation_attachments import AttachmentFetcher
from chatbot.features.chat.escalation_attachments import collect as collect_attachments
from chatbot.features.chat.escalation_contacts import agent_display_name, read_agents
from chatbot.features.chat.escalation_content import build_content, collect_messages
from chatbot.features.chat.escalation_email import render_forward, render_team_reply
from chatbot.features.chat.escalation_round_lock import round_lock
from chatbot.features.chat.escalation_router import _require_api_key
from chatbot.features.chat.escalation_targets import join_names, notified_targets, target_name
from chatbot.features.chat.team_reply_recipients import (
    Recipient,
    allowed_recipients,
    missing_recipients,
    own_addresses,
    reply_group,
    suggested_recipients,
)
from chatbot.features.metrics.email_sender import blocked_recipients
from chatbot.features.privacy.access import PiiPolicy, build_pii_dependency

if TYPE_CHECKING:
    from chatbot.features.authz.identity import TokenValidator
    from chatbot.features.authz.repository import AuthzRepository
    from chatbot.features.chat.escalation_router import _CWRequest
    from chatbot.features.chat.pic_store import DealerStore, PicStore
    from chatbot.features.metrics.email_sender import SmtpEmailSender
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

_NO_REPLY_TO = "Replies could not reach the case: ESCALATION_REPLY_TO_TEMPLATE is not set"

TEAM_REPLY_MAX_FILES = 10
TEAM_REPLY_MAX_TOTAL_BYTES = 50 * 1024 * 1024  # 50 MB total
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._() -]+")

TEAM_REPLY_ALLOWED_MIMES = frozenset(
    {
        "application/pdf",
        "text/plain",
        "text/csv",
        "application/json",
        "application/rtf",
        "application/zip",
        "application/msword",
        "application/vnd.ms-excel",
        "application/vnd.ms-powerpoint",
        "application/vnd.oasis.opendocument.text",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "image/jpeg",
        "image/png",
        "image/gif",
        "image/webp",
        "image/heic",
        "video/mp4",
        "audio/ogg",
        "audio/mpeg",
        "audio/mp4",
        "audio/wav",
    }
)


def _sanitise_filename(raw: str | None, index: int) -> str:
    name = FilePath(raw or "").name
    cleaned = _SAFE_FILENAME_RE.sub("_", name).strip(" ._")
    return cleaned[:120] or f"attachment-{index + 1}"


def _resolve_mime(upload_ct: str | None, filename: str) -> str:
    ct = (upload_ct or "").split(";")[0].strip().lower()
    if ct and ct != "application/octet-stream":
        return ct
    guessed = (mimetypes.guess_type(filename)[0] or "").lower()
    return guessed or ct or "application/octet-stream"


async def _parse_team_reply_request(
    req: Request,
) -> tuple[TeamReplyIn, list[tuple[str, bytes, str]]]:
    """Accept both ``application/json`` (existing contract) and
    ``multipart/form-data`` (with optional ``files`` uploads)."""
    ctype = (req.headers.get("content-type") or "").lower()
    if ctype.startswith("multipart/form-data"):
        form = await req.form()
        to_vals = [str(v) for v in form.getlist("to") if isinstance(v, str)]
        cc_vals = [str(v) for v in form.getlist("cc") if isinstance(v, str)]
        raw_msg = str(form.get("message") or "")
        raw_hist = str(form.get("include_history") or "true").strip().lower()
        inc_hist = raw_hist not in {"false", "0", "no", "off"}
        try:
            parsed = TeamReplyIn(
                to=to_vals,
                cc=cc_vals,
                message=raw_msg,
                include_history=inc_hist,
            )
        except ValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=exc.errors(),
            ) from exc

        uploads = [u for u in form.getlist("files") if isinstance(u, UploadFile) and (u.filename or "").strip()]
        if len(uploads) > TEAM_REPLY_MAX_FILES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Too many attachments (maximum {TEAM_REPLY_MAX_FILES} files)",
            )
        attachments: list[tuple[str, bytes, str]] = []
        total_bytes = 0
        for idx, up in enumerate(uploads):
            fname = _sanitise_filename(up.filename, idx)
            mime = _resolve_mime(up.content_type, fname)
            if mime not in TEAM_REPLY_ALLOWED_MIMES:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Unsupported file type for '{fname}' ({mime})",
                )
            data = await up.read()
            if not data:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Attachment '{fname}' is empty",
                )
            total_bytes += len(data)
            if total_bytes > TEAM_REPLY_MAX_TOTAL_BYTES:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Total attachment size exceeds 50 MB limit",
                )
            attachments.append((fname, data, mime))
        return parsed, attachments

    try:
        raw_json = await req.json()
        parsed = TeamReplyIn.model_validate(raw_json)
    except HTTPException:
        raise
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=exc.errors(),
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid request body",
        ) from exc
    return parsed, []


class TeamReplyIn(BaseModel):
    to: list[str] = Field(min_length=1, max_length=20)
    cc: list[str] = Field(default_factory=list, max_length=20)
    message: str = Field(min_length=1, max_length=5000)
    include_history: bool = True


class ForwardReplyIn(BaseModel):
    message_id: int
    sender: str
    to: list[str] = Field(default_factory=list, max_length=50)
    cc: list[str] = Field(default_factory=list, max_length=50)
    subject: str = Field(default="", max_length=500)
    text: str = Field(min_length=1, max_length=20000)


def _marked_notes(messages: list[dict[str, Any]]) -> list[MarkedNote]:
    """The marked private notes, newest first."""

    def _order(msg: dict[str, Any]) -> tuple[int, int]:
        mid = msg.get("id")
        return (int(msg.get("created_at") or 0), mid if isinstance(mid, int) else 0)

    ordered = sorted(messages, key=_order, reverse=True)
    return [n for n in (read_note(m) for m in ordered) if n is not None]


def _empty_messages(request: _CWRequest) -> _CWRequest:
    """A view of ``request`` where every ``/messages`` read is an empty page."""

    async def _request(method: str, path: str, payload: Any = None, **kw: Any) -> Any:
        if method == "GET" and "/messages" in path:
            return {"payload": []}
        return await request(method, path, payload, **kw)

    return _request


def _customer_email(conv: dict[str, Any]) -> str | None:
    meta = conv.get("meta")
    sender = meta.get("sender") if isinstance(meta, dict) else None
    email = sender.get("email") if isinstance(sender, dict) else None
    return (str(email).strip().lower() or None) if email else None


def _addresses(values: list[str]) -> list[str]:
    return list(dict.fromkeys(v.strip().lower() for v in values if v and v.strip()))


def build_team_reply_router(  # noqa: PLR0915 - route factory, nested handlers share the closure
    *,
    chatwoot_request: _CWRequest,
    settings: Settings,
    email_sender: SmtpEmailSender,
    pic_store: PicStore | None,
    dealer_store: DealerStore | None,
    repo: AuthzRepository | None = None,
    validator: TokenValidator | None = None,
    post_note_with_attachments: Callable[
        [str, dict[str, Any], list[tuple[str, bytes, str]]], Coroutine[Any, Any, Any]
    ]
    | None = None,
    attachment_fetcher: AttachmentFetcher | None = None,
) -> APIRouter:
    async def _check_enabled() -> None:  # async: no threadpool hop per request
        if not settings.team_reply_enabled:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Team reply is disabled (TEAM_REPLY_ENABLED=false)",
            )

    router = APIRouter(tags=["escalation"])
    identity_dep = require_permission_with_identity(
        "cases.manage", repo=repo, validator=validator, settings=settings
    )
    data_scope = build_scope_dependency(settings, repo=repo, validator=validator)
    pii_policy = build_pii_dependency(settings, repo=repo, validator=validator)

    async def _read_conversation(conv_id: str) -> dict[str, Any] | None:
        try:
            data = await chatwoot_request("GET", f"/conversations/{conv_id}", None)
        except Exception as exc:
            _log.warning("team_reply_conversation_read_failed", conv_id=conv_id, error=str(exc))
            return None
        return data if isinstance(data, dict) else None

    async def _read_in_scope(conv_id: str, scope: Scope) -> dict[str, Any]:
        """The conversation; 404 outside the caller's scope (so ids cannot be
        probed), 502 when Chatwoot cannot be read."""
        conv = await _read_conversation(conv_id)
        if not scope.unrestricted and not (conv and scope.permits(conversation_dimensions(conv))):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Case not found")
        if conv is None:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The conversation could not be read from Chatwoot",
            )
        return conv

    def _require_reply_to(conv_id: str) -> str:
        reply_to = case_reply_to(settings, conv_id)
        if not reply_to:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_NO_REPLY_TO)
        return reply_to

    async def _allowed(
        conv_id: str, conv: dict[str, Any], agents: list[dict[str, Any]]
    ) -> dict[str, Recipient]:
        return await allowed_recipients(
            pic_store=pic_store,
            dealer_store=dealer_store,
            agents=agents,
            customer_email=_customer_email(conv),
            own=own_addresses(settings, conv_id),
            blocked=blocked_recipients(settings),
        )

    def _target_label(conv: dict[str, Any]) -> str | None:
        keys = notified_targets(_attrs(conv), conv.get("labels"))
        return join_names([target_name(k) for k in keys]) or None

    @router.get("/escalation/team-reply/{conversation_id}/recipients")
    async def recipients(
        conversation_id: int = Path(gt=0),
        _enabled: None = Depends(_check_enabled),
        _user_id: int = Depends(identity_dep),
        scope: Scope = Depends(data_scope),  # noqa: B008 - FastAPI dependency
        pii: PiiPolicy = Depends(pii_policy),  # noqa: B008 - FastAPI dependency
    ) -> dict[str, Any]:
        conv_id = str(conversation_id)
        conv = await _read_in_scope(conv_id, scope)
        _require_reply_to(conv_id)
        agents = await read_agents(chatwoot_request)
        allowed = await _allowed(conv_id, conv, agents)
        content = await build_content(
            _empty_messages(chatwoot_request),
            conv_id,
            settings=settings,
            agent_name=None,
            agent_message=None,
            conversation=conv,
        )
        name = pii.apply({"name": content.customer_name})["name"]
        masked = dataclasses.replace(content, customer_name=name)
        subject = render_team_reply(
            masked,
            history=[],
            message="",
            agent_name=None,
            target_label=_target_label(conv),
            crm_link=None,
        ).subject
        to, cc = await suggested_recipients(
            notified_targets(_attrs(conv), conv.get("labels")),
            pic_store=pic_store,
            dealer_store=dealer_store,
            allowed=allowed,
        )
        ordered = sorted(allowed.values(), key=lambda r: (r.kind, r.name.lower(), r.email))
        return {
            "case_no": conv_id,
            "subject": subject,
            "suggested_to": [r.as_dict() for r in to],
            "suggested_cc": [r.as_dict() for r in cc],
            "allowed": [r.as_dict() for r in ordered],
        }

    @router.post("/escalation/team-reply/{conversation_id}")
    async def team_reply(
        request: Request,
        conversation_id: int = Path(gt=0),
        _enabled: None = Depends(_check_enabled),
        user_id: int = Depends(identity_dep),
        scope: Scope = Depends(data_scope),  # noqa: B008 - FastAPI dependency
    ) -> dict[str, Any]:
        body, attachments = await _parse_team_reply_request(request)
        message = body.message.strip()
        if not message:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="The message is empty"
            )
        conv_id = str(conversation_id)
        conv = await _read_in_scope(conv_id, scope)
        reply_to = _require_reply_to(conv_id)
        to = _addresses(body.to)
        cc = [a for a in _addresses(body.cc) if a not in to]
        agents = await read_agents(chatwoot_request)
        allowed = await _allowed(conv_id, conv, agents)
        for address in [*to, *cc]:
            if address not in allowed:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Not an Escalation Routing contact or CRM staff: {address}",
                )
        # shield: a caller that gives up must not cancel between "sent" and
        # "recorded" (see the module docstring).
        task = asyncio.ensure_future(
            _locked_send(
                conv_id,
                conv,
                agent_name=agent_display_name(agents, user_id),
                to=to,
                cc=cc,
                message=message,
                include_history=body.include_history,
                reply_to=reply_to,
                attachments=attachments,
            )
        )
        return await asyncio.shield(task)

    async def _locked_send(
        conv_id: str,
        conv: dict[str, Any],
        *,
        agent_name: str | None,
        to: list[str],
        cc: list[str],
        message: str,
        include_history: bool,
        reply_to: str,
        attachments: list[tuple[str, bytes, str]],
    ) -> dict[str, Any]:
        async with round_lock(conv_id):
            request = _one_page_reader(chatwoot_request, newest_page_only=False)
            content = await build_content(
                request,
                conv_id,
                settings=settings,
                agent_name=agent_name,
                agent_message=message,
                conversation=conv,
            )
            history = (
                await build_history(
                    request, conv_id, settings=settings, customer_name=content.customer_name
                )
                if include_history
                else []
            )
            email = render_team_reply(
                content,
                history=history,
                message=message,
                agent_name=agent_name,
                target_label=_target_label(conv),
                crm_link=crm_case_link(settings, conv_id),
            )
            customer_attachments: list[tuple[str, bytes, str]] = []
            if include_history and attachment_fetcher is not None:
                manual_bytes = sum(len(blob) for _, blob, _ in attachments)
                configured = int(getattr(settings, "escalation_attachment_budget_bytes", 0) or 0)
                cap = configured if configured > 0 else TEAM_REPLY_MAX_TOTAL_BYTES
                remaining = max(0, min(cap, TEAM_REPLY_MAX_TOTAL_BYTES - manual_bytes))
                if remaining > 0:
                    collected, _skipped = await collect_attachments(
                        attachment_fetcher,
                        conv_id,
                        budget_bytes=remaining,
                        customer_only=True,
                        infer_mime_from_name=True,
                    )
                    seen = {(fname.lower(), len(blob)) for fname, blob, _ in attachments}
                    for item in collected:
                        key = (item[0].lower(), len(item[1]))
                        if key not in seen:
                            seen.add(key)
                            customer_attachments.append(item)
            email_attachments = [*attachments, *customer_attachments]
            accepted = await asyncio.to_thread(
                email_sender.send,
                to=to,
                cc=cc,
                subject=email.subject,
                body=email.text,
                attachments=email_attachments,
                reply_to=reply_to,
                html=email.html,
            )
            if accepted is not True:
                _log.warning("team_reply_send_refused", conv_id=conv_id)
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="The email was not sent; nothing was recorded",
                )
            note_body = message
            if attachments:
                names_line = ", ".join(fname for fname, _, _ in attachments)
                note_body = f"{note_body}\n\nAttached ({len(attachments)}): {names_line}"
            if customer_attachments:
                cust_names = ", ".join(fname for fname, _, _ in customer_attachments)
                note_body = (
                    f"{note_body}\n\nIncluded customer attachments "
                    f"({len(customer_attachments)}): {cust_names}"
                )
            note_payload = build_note(
                "team_message",
                note_body,
                sender=agent_name or "Proton CRM",
                groups=[[*to, *cc]],
                mode=marker_mode(settings),
            )
            posted = False
            if attachments and post_note_with_attachments is not None:
                try:
                    res = await post_note_with_attachments(conv_id, note_payload, attachments)
                    posted = res is not None
                except Exception as exc:
                    _log.warning("team_reply_multipart_note_failed", conv_id=conv_id, error=str(exc))
            if not posted:
                await post_note(chatwoot_request, conv_id, note_payload)
            _log.info(
                "team_reply_sent",
                conv_id=conv_id,
                recipients=len(to) + len(cc),
                attachments=len(attachments),
                customer_attachments=len(customer_attachments),
            )
            resp: dict[str, Any] = {"sent": True, "to": to, "cc": cc}
            if attachments:
                resp["attachments"] = [fname for fname, _, _ in attachments]
            if customer_attachments:
                resp["customer_attachments"] = [fname for fname, _, _ in customer_attachments]
            return resp

    async def _check_forward_enabled() -> None:
        if not (settings.team_reply_enabled and settings.team_reply_forward_enabled):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Reply forwarding is disabled (TEAM_REPLY_FORWARD_ENABLED=false)",
            )

    @router.post(
        "/escalation/forward-reply/{conversation_id}",
        dependencies=[Depends(_check_forward_enabled), Depends(_require_api_key(settings))],
    )
    async def forward_reply(
        body: ForwardReplyIn, conversation_id: int = Path(gt=0)
    ) -> dict[str, Any]:
        task = asyncio.ensure_future(_locked_forward(str(conversation_id), body))
        return await asyncio.shield(task)

    async def _locked_forward(conv_id: str, body: ForwardReplyIn) -> dict[str, Any]:
        async with round_lock(conv_id):
            conv = await _read_conversation(conv_id)
            if conv is None:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="The conversation could not be read from Chatwoot",
                )
            reply_to = case_reply_to(settings, conv_id)
            if not reply_to:
                return {"forwarded": [], "reason": "no reply address"}
            sender = body.sender.strip().lower()
            notes = _marked_notes(await collect_messages(chatwoot_request, conv_id))
            group = reply_group(notes, sender)
            if group is None:
                return {"forwarded": [], "reason": "sender is in no recipient group"}
            customer = _customer_email(conv)
            agents = await read_agents(chatwoot_request)
            allowed = await _allowed(conv_id, conv, agents)
            missing = missing_recipients(
                group,
                to=body.to,
                cc=body.cc,
                sender=sender,
                excluded={a for a in (customer, *own_addresses(settings, conv_id)) if a},
                allowed=allowed,
            )
            if not missing:
                return {"forwarded": [], "reason": "everyone was included"}
            email = render_forward(
                conv_id=conv_id,
                reply_subject=body.subject,
                sender=sender,
                to=body.to,
                cc=body.cc,
                text=body.text,
            )
            accepted = await asyncio.to_thread(
                email_sender.send,
                to=missing,
                cc=[],
                subject=email.subject,
                body=email.text,
                attachments=[],
                reply_to=reply_to,
                html=email.html,
            )
            names = ", ".join(missing)
            note = (
                f"Forwarded the reply from {sender} to {names} because it did not include them."
                if accepted is True
                else f"Could not forward the reply from {sender} to {names}; "
                "please forward it by hand."
            )
            await post_note(
                chatwoot_request,
                conv_id,
                {"content": note, "message_type": "outgoing", "private": True},
            )
            _log.info(
                "team_reply_forwarded", conv_id=conv_id, count=len(missing), sent=accepted is True
            )
            return {"forwarded": missing, "sent": accepted is True}

    return router

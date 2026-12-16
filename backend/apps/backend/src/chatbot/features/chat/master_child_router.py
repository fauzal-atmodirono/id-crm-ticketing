"""GET /case-links/{id}, POST/DELETE /case-links/{id}/master -- the CRM's
master and child cases.

The rules and the storage (``master_case_id`` on the child) are explained in
``master_child.py``. This module is the HTTP surface the Chatwoot fork calls
(patch 0138): the conversation header's "Link to master case", the banner on
a child, the "Child cases" card on a master and the one-click suggestion on a
``possible_duplicate`` case.

**Why its own path prefix.** The backend already serves ``/cases/{id}/...``
routes to other services on the shared secret. The CRM vhost forwards a path
prefix to the backend wholesale, so routing ``/cases/*`` there would expose
all of them to the browser. ``/case-links/*`` is new and holds nothing else,
so the Caddy line adds exactly these three routes.

**Link order, and why.** All checks first (both cases readable and in the
caller's scope, every rule in ``master_child.link_problem``, the would-be
child has no children), then the one attribute write, then a read-back, then
the two private notes and the audit row. A note claiming a link that never
landed would be worse than no note, so a write that did not land is a 502
and nothing is noted. Notes and audit are best effort after that: the link
itself is the fact, they are its record.

**One lock for every link and unlink in the process.** Two agents linking
A under B and B under C at the same moment would each pass the one-level
check and leave a two-level chain. Links are rare, so one process-wide lock
costs nothing; it is enough ONLY because the backend runs one uvicorn worker
(the same assumption ``escalation_round_lock`` documents).

**Children unknown = no link.** The would-be child's children are found with
Chatwoot's conversation filter. When that cannot answer (Chatwoot down, or
the attribute definition missing and not creatable) the link is refused with
a 502 rather than risk making a master a child. GET is the opposite: it only
displays, so an unknown list shows as empty.

**Suggestions** come from the agent's duplicate detection: a
``possible_duplicate`` case carries ``related_case_ids`` (the older open
cases it matched). Each is offered as a master unless it is resolved or out
of the caller's scope; one that is itself a child is replaced by its master,
so the suggestion never proposes a link the POST would refuse. A suggestion
is only ever a button; nothing is linked without an agent's click.

Auth: ``cases.manage`` with the caller's own Chatwoot session
(``require_permission_with_identity``) -- the notes and the audit row name a
person. "Any agent who can see both cases may link" (proposal default 4) is
the data scope: both conversations must pass the caller's ``Scope``, else
404, as ``escalate_dialog_router`` does. ``MASTER_CHILD_CASES_ENABLED`` off =
every route 404s before auth, which is how the fork hides everything.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Path, status
from pydantic import BaseModel

from chatbot.features.authz.data_scope import (
    Scope,
    build_scope_dependency,
    conversation_dimensions,
)
from chatbot.features.authz.deps import require_permission_with_identity
from chatbot.features.chat.audit_events import EVENT_CASE_LINK, EVENT_CASE_UNLINK, record_event
from chatbot.features.chat.master_child import (
    DUPLICATE_LABEL,
    MASTER_ATTR,
    RESOLVED,
    case_id,
    channel_label,
    customer_name,
    ensure_attribute_definition,
    find_children,
    labels_of,
    link_problem,
    master_of,
    related_ids,
    status_of,
)
from chatbot.features.privacy.access import PiiPolicy, build_pii_dependency

if TYPE_CHECKING:
    from chatbot.features.authz.identity import TokenValidator
    from chatbot.features.authz.repository import AuthzRepository
    from chatbot.features.chat.escalation_router import _CWRequest, _MergeAttrs
    from chatbot.features.chat.ports import AuditLogPort
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

# How many duplicate suggestions one case shows. Detection rarely finds more
# than one; a long list would be noise next to a one-click button.
_MAX_SUGGESTIONS = 3


class MasterIn(BaseModel):
    # str too: the dialog lets an agent type "#300".
    master_id: int | str


def build_master_child_router(  # noqa: PLR0915 - route factory, nested handlers share the closure
    *,
    chatwoot_request: _CWRequest,
    settings: Settings,
    merge_attributes: _MergeAttrs,
    post_private_note: Callable[[str, str], Awaitable[Any]],
    audit: AuditLogPort | None = None,
    repo: AuthzRepository | None = None,
    validator: TokenValidator | None = None,
) -> APIRouter:
    async def _check_enabled() -> None:  # async: no threadpool hop per request
        if not settings.master_child_cases_enabled:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Master and child cases are disabled (MASTER_CHILD_CASES_ENABLED=false)",
            )

    router = APIRouter(tags=["cases"], dependencies=[Depends(_check_enabled)])
    # Per router (one per app): see "One lock" in the module docstring.
    link_lock = asyncio.Lock()
    identity_dep = require_permission_with_identity(
        "cases.manage", repo=repo, validator=validator, settings=settings
    )
    data_scope = build_scope_dependency(settings, repo=repo, validator=validator)
    pii_policy = build_pii_dependency(settings, repo=repo, validator=validator)

    async def _read(conv_id: int) -> dict[str, Any] | None:
        try:
            data = await chatwoot_request("GET", f"/conversations/{conv_id}", None)
        except Exception as exc:
            _log.warning("master_child_conversation_read_failed", conv_id=conv_id, error=str(exc))
            return None
        return data if isinstance(data, dict) else None

    def _visible(conv: dict[str, Any] | None, scope: Scope) -> bool:
        return conv is not None and (
            scope.unrestricted or scope.permits(conversation_dimensions(conv))
        )

    async def _read_in_scope(conv_id: int, scope: Scope) -> dict[str, Any]:
        """The case the route acts on: 404 outside the caller's scope (as
        escalate_dialog_router: no probing which ids exist), 502 unreadable."""
        conv = await _read(conv_id)
        if not scope.unrestricted and not _visible(conv, scope):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Case not found")
        if conv is None:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The conversation could not be read from Chatwoot",
            )
        return conv

    def _summary(conv: dict[str, Any], pii: PiiPolicy) -> dict[str, Any]:
        return {
            "id": case_id(conv.get("id")),
            "status": status_of(conv) or None,
            "channel": channel_label(conv),
            # A contact named by its phone number is masked for a caller
            # without pii.view, as everywhere else in the CRM.
            "customer": pii.apply(customer_name(conv)),
        }

    async def _suggestions(
        conv: dict[str, Any], own_id: int, scope: Scope, pii: PiiPolicy
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen: set[int] = {own_id}
        for related in related_ids(conv):
            if len(out) >= _MAX_SUGGESTIONS:
                break
            candidate = await _read(related)
            upper = master_of(candidate)
            if upper is not None:
                # Offer the top of the tree, never a child (one level only).
                candidate = await _read(upper)
            cand_id = case_id((candidate or {}).get("id"))
            if cand_id is None or cand_id in seen or not _visible(candidate, scope):
                continue
            seen.add(cand_id)
            if (
                candidate is None
                or status_of(candidate) == RESOLVED
                or master_of(candidate) is not None
            ):
                continue
            out.append(
                {
                    "id": cand_id,
                    "status": status_of(candidate) or None,
                    "customer": pii.apply(customer_name(candidate)),
                }
            )
        return out

    async def _state(
        conv_id: int, conv: dict[str, Any], scope: Scope, pii: PiiPolicy
    ) -> dict[str, Any]:
        current_status = status_of(conv)
        master_id = master_of(conv)
        master: dict[str, Any] | None = None
        children: list[dict[str, Any]] = []
        hidden = 0
        if master_id is not None:
            master_conv = await _read(master_id)
            master = (
                _summary(master_conv, pii)
                if master_conv is not None and _visible(master_conv, scope)
                else {"id": master_id, "status": None, "channel": None, "customer": None}
            )
        else:
            for child in await find_children(chatwoot_request, conv_id) or []:
                if _visible(child, scope):
                    children.append(_summary(child, pii))
                else:
                    hidden += 1
        open_case = current_status != RESOLVED
        can_link = master_id is None and not children and not hidden and open_case
        suggestions: list[dict[str, Any]] = []
        if can_link and DUPLICATE_LABEL in labels_of(conv):
            suggestions = await _suggestions(conv, conv_id, scope, pii)
        return {
            "case_no": conv_id,
            "status": current_status or None,
            "master": master,
            "children": children,
            # Children the caller may not see: counted, so the master still
            # reads as a master, but never named.
            "hidden_children": hidden,
            "suggestions": suggestions,
            "can_link": can_link,
            "can_unlink": master_id is not None and open_case,
        }

    async def _agent_name(user_id: int) -> str:
        try:
            agents: Any = await chatwoot_request("GET", "/agents", None)
        except Exception as exc:
            _log.warning("master_child_agents_read_failed", error=str(exc))
            agents = None
        for agent in agents if isinstance(agents, list) else []:
            if isinstance(agent, dict) and agent.get("id") == user_id:
                name = agent.get("name") or agent.get("available_name")
                if name:
                    return str(name)
        return f"agent #{user_id}"

    async def _note(conv_id: int, text: str) -> None:
        try:
            await post_private_note(str(conv_id), text)
        except Exception as exc:
            _log.warning("master_child_note_failed", conv_id=conv_id, error=str(exc))

    async def _write_master(conv_id: int, value: int | None) -> None:
        """Write ``master_case_id`` and confirm it landed (502 otherwise)."""
        try:
            await merge_attributes(str(conv_id), {MASTER_ATTR: value})
        except Exception as exc:
            _log.warning("master_child_write_failed", conv_id=conv_id, error=str(exc))
        after = await _read(conv_id)
        if after is None or master_of(after) != value:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The link could not be saved in Chatwoot. Try again.",
            )

    @router.get("/case-links/{conversation_id}")
    async def links(
        conversation_id: int = Path(gt=0),
        _user_id: int = Depends(identity_dep),
        scope: Scope = Depends(data_scope),  # noqa: B008 - FastAPI dependency
        pii: PiiPolicy = Depends(pii_policy),  # noqa: B008 - FastAPI dependency
    ) -> dict[str, Any]:
        conv = await _read_in_scope(conversation_id, scope)
        return await _state(conversation_id, conv, scope, pii)

    @router.post("/case-links/{conversation_id}/master")
    async def link(
        body: MasterIn,
        conversation_id: int = Path(gt=0),
        user_id: int = Depends(identity_dep),
        scope: Scope = Depends(data_scope),  # noqa: B008 - FastAPI dependency
        pii: PiiPolicy = Depends(pii_policy),  # noqa: B008 - FastAPI dependency
    ) -> dict[str, Any]:
        master_id = case_id(body.master_id)
        if master_id is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Enter the master case number, for example 300.",
            )
        # shield: a caller that gives up must not cancel between "written"
        # and "noted".
        task = asyncio.ensure_future(_link(conversation_id, master_id, user_id, scope, pii))
        return await asyncio.shield(task)

    async def _link(
        child_id: int, master_id: int, user_id: int, scope: Scope, pii: PiiPolicy
    ) -> dict[str, Any]:
        async with link_lock:
            child = await _read_in_scope(child_id, scope)
            if master_id == child_id:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="A case cannot be its own master.",
                )
            if master_of(child) == master_id:
                return await _state(child_id, child, scope, pii)
            master = await _read(master_id)
            if master is None or not _visible(master, scope):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Case #{master_id} was not found.",
                )
            # Checked before the filter: the cheap rules answer first.
            problem = link_problem(
                child_id=child_id,
                child=child,
                master_id=master_id,
                master=master,
                child_has_children=0,
            )
            if problem is None:
                if not await ensure_attribute_definition(chatwoot_request):
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail="The Master case attribute could not be set up in Chatwoot.",
                    )
                grandchildren = await find_children(chatwoot_request, child_id)
                if grandchildren is None:
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail=f"Could not check whether case #{child_id} has child cases.",
                    )
                problem = link_problem(
                    child_id=child_id,
                    child=child,
                    master_id=master_id,
                    master=master,
                    child_has_children=len(grandchildren),
                )
            if problem is not None:
                raise HTTPException(status_code=problem[0], detail=problem[1])

            await _write_master(child_id, master_id)
            name = await _agent_name(user_id)
            await _note(
                child_id,
                f"Linked to master case #{master_id} by {name}. This case is now handled "
                f"under #{master_id}: replies and escalations happen there, SLA reminders "
                f"stop here, and closing #{master_id} closes this case.",
            )
            await _note(
                master_id, f"Case #{child_id} was linked to this case as a child case by {name}."
            )
            await record_event(
                audit,
                event_type=EVENT_CASE_LINK,
                target=f"conversation:{child_id}",
                ticket_id=str(child_id),
                actor_user_id=user_id,
                actor_name=name,
                actor_source="master_child",
                before={MASTER_ATTR: None},
                after={MASTER_ATTR: master_id},
                remarks=f"Case #{child_id} linked under master case #{master_id}",
            )
            _log.info("master_child_linked", child_id=child_id, master_id=master_id)
            after = await _read(child_id) or child
            return await _state(child_id, after, scope, pii)

    @router.delete("/case-links/{conversation_id}/master")
    async def unlink(
        conversation_id: int = Path(gt=0),
        user_id: int = Depends(identity_dep),
        scope: Scope = Depends(data_scope),  # noqa: B008 - FastAPI dependency
        pii: PiiPolicy = Depends(pii_policy),  # noqa: B008 - FastAPI dependency
    ) -> dict[str, Any]:
        task = asyncio.ensure_future(_unlink(conversation_id, user_id, scope, pii))
        return await asyncio.shield(task)

    async def _unlink(child_id: int, user_id: int, scope: Scope, pii: PiiPolicy) -> dict[str, Any]:
        async with link_lock:
            child = await _read_in_scope(child_id, scope)
            master_id = master_of(child)
            if master_id is None:
                return await _state(child_id, child, scope, pii)
            if status_of(child) == RESOLVED:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Case #{child_id} is resolved, so its master link is kept.",
                )
            await _write_master(child_id, None)
            name = await _agent_name(user_id)
            await _note(
                child_id,
                f"Unlinked from master case #{master_id} by {name}. This case is handled "
                "on its own again, and its SLA reminders restart.",
            )
            await _note(master_id, f"Case #{child_id} was unlinked from this case by {name}.")
            await record_event(
                audit,
                event_type=EVENT_CASE_UNLINK,
                target=f"conversation:{child_id}",
                ticket_id=str(child_id),
                actor_user_id=user_id,
                actor_name=name,
                actor_source="master_child",
                before={MASTER_ATTR: master_id},
                after={MASTER_ATTR: None},
                remarks=f"Case #{child_id} unlinked from master case #{master_id}",
            )
            _log.info("master_child_unlinked", child_id=child_id, master_id=master_id)
            after = await _read(child_id) or child
            return await _state(child_id, after, scope, pii)

    return router

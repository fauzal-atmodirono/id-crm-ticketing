"""Master and child cases: closing the master closes its children.

The links themselves are made in the CRM through the backend
(`backend/.../features/chat/master_child_router.py`): a child carries the
Chatwoot conversation custom attribute `master_case_id` = the master's case
number, and nothing is written on the master. This module is the one piece
that must react to a Chatwoot event rather than an agent's click, so it lives
here, behind the account webhook:

  - **`maybe_close_children`** (`conversation_status_changed` to `resolved`):
    find the master's children with Chatwoot's conversation filter on
    `master_case_id`, and for each one still open, pending or snoozed: post a
    private note "Closed with master case #N.", optionally send the child's
    customer ONE short message (`master_child_notify_customer_enabled`), then
    resolve it.
  - **`maybe_unlink_reopened_child`** (`conversation_status_changed` or
    `conversation_updated` whose `changed_attributes` show the status going
    from `resolved` back to `open` or `pending`): a child that reopens --
    the customer wrote again -- is UNLINKED. See "Reopening" below.
  - **`is_child`**: the question lifecycle (no resolution survey on a child:
    the customer was served on the master) and `sync.maybe_escalate` (a
    child's `escalate` label emails nobody: escalations happen on the master)
    ask.

**Order per child: note, message, resolve.** Each child's own
`conversation_status_changed` then arrives here too, carrying its
`master_case_id`, and is ignored -- a child is never a master (the backend
refuses a two-level link), so the cascade cannot recurse. Its status moved
open -> resolved, which is not a reopen, so it does not unlink it either.

**Idempotency.** Each child is closed at most once per link. Before its note
the cascade takes a claim per (child, master) in `processed_deliveries` (the
insert-or-skip `claim_delivery` the webhook dedupe uses), so neither a
redelivered resolve nor two runs of one resolve at the same moment can post a
second note or resolve it twice; the child's live status is also checked, and
a child already resolved is skipped without a claim. A failed close releases
its claim, so the master's next resolve retries it. The customer message has
its own claim per (child, master), so it is sent at most once per link even
when a close is retried.

**Reopening (proposal decision 5, as decided 11 Dec).** A child that goes from
resolved back to open or pending -- its customer wrote again -- stops being a
child: `master_case_id` is cleared, the child gets the private note "Reopened
by the customer -- now handled as its own case (was under master case #N).",
and the master gets "Child case #M was reopened by the customer and is now
handled on its own." From then on it is a normal case everywhere (SLA,
escalation ladder, Escalate, reports, survey): every engine reads the link
live. The master is not reopened. The unlink also releases the child's two
claims, so an agent who links it again starts a new link. Only a real
resolved -> open/pending change counts: Chatwoot names the previous status in
`changed_attributes`, and without it nothing is unlinked. An agent who reopens
a child by hand reopens it just the same and it is unlinked the same way.
Chatwoot sends two events for one reopen; a claim held for the length of the
unlink makes the second a no-op (it then finds the link already gone).

**Phone calls** get no customer message (nobody is in a chat window to read
it), only the note and the resolve.

Background task invariant: never raises. Chatwoot errors are logged per child
and the next child is still processed. Flag off (`master_child_cases_enabled`)
= nothing at all, before any API call.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from app.clients.deps import get_chatwoot_client
from app.config import get_settings
from app.db.models import AiAction
from app.db.session import async_session_maker
from app.services.dedupe import claim_delivery, release_claim
from app.services.lifecycle import is_phone_call_conversation

logger = logging.getLogger(__name__)

MASTER_ATTR = "master_case_id"
RESOLVED = "resolved"

# Chatwoot pages the conversation filter by 25; four pages is 100 children,
# beyond any real incident. The cap only bounds one background task.
_MAX_PAGES = 4
_PAGE_SIZE = 25

CLOSED_NOTE = "Closed with master case #{master}."
CUSTOMER_MESSAGE = "Your request has been resolved under case #{master}."
REOPENED_CHILD_NOTE = (
    "Reopened by the customer — now handled as its own case (was under master case #{master})."
)
REOPENED_MASTER_NOTE = (
    "Child case #{child} was reopened by the customer and is now handled on its own."
)
# What a reopen moves a conversation to: open, or pending on a bot inbox.
_REOPENED = frozenset({"open", "pending"})
_CLAIM_SOURCE = "master-child"


def _close_claim(child_id: int, master_id: int) -> str:
    return f"master-child-close:{child_id}:{master_id}"


def _notify_claim(child_id: int, master_id: int) -> str:
    return f"master-child-notify:{child_id}:{master_id}"


def case_id(value: Any) -> int | None:
    """A positive case number from an int, an integral float or a numeric
    string (the attribute is editable in the CRM, so anything else is None).
    Same rule as the backend's `master_child.case_id`; copied, not shared,
    per the agent/backend decoupling."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float):
        return int(value) if value.is_integer() and value > 0 else None
    if isinstance(value, str):
        text = value.strip().lstrip("#")
        return int(text) if text.isdigit() and int(text) > 0 else None
    return None


def master_of(conv: Any) -> int | None:
    if not isinstance(conv, dict):
        return None
    attrs = conv.get("custom_attributes")
    return case_id(attrs.get(MASTER_ATTR)) if isinstance(attrs, dict) else None


def is_child(payload: Any) -> bool:
    """True only with the feature on and a master on the conversation."""
    return bool(get_settings().master_child_cases_enabled) and master_of(payload) is not None


async def _find_children(chatwoot: Any, master_id: int) -> list[dict[str, Any]]:
    rows = [
        {
            "attribute_key": MASTER_ATTR,
            "filter_operator": "equal_to",
            "values": [master_id],
            "query_operator": None,
        }
    ]
    found: dict[int, dict[str, Any]] = {}
    for page in range(1, _MAX_PAGES + 1):
        try:
            batch = await chatwoot.filter_conversations(rows, page=page)
        except Exception:
            # No attribute definition yet (nobody ever linked) is a 422 here.
            logger.warning(
                "master_child: children of %s could not be listed (page %s)", master_id, page
            )
            break
        for conv in batch:
            conv_id = case_id(conv.get("id"))
            # Re-checked: a loose filter match must never close a stranger's case.
            if conv_id is not None and conv_id != master_id and master_of(conv) == master_id:
                found[conv_id] = conv
        if len(batch) < _PAGE_SIZE:
            break
    return [found[key] for key in sorted(found)]


async def maybe_close_children(payload: dict) -> None:
    """On a master's resolve, resolve each of its open children. Never raises."""
    settings = get_settings()
    if not settings.master_child_cases_enabled:
        return
    if payload.get("status") != RESOLVED:
        return
    master_id = case_id(payload.get("id"))
    if master_id is None or master_of(payload) is not None:
        return  # no id, or this is a child resolving: it has no children
    try:
        chatwoot = get_chatwoot_client()
        children = await _find_children(chatwoot, master_id)
    except Exception:
        logger.exception("master_child: could not look up children of %s", master_id)
        return
    for child in children:
        try:
            await _close_child(chatwoot, settings, master_id, child)
        except Exception:
            logger.exception(
                "master_child: closing child %s of master %s failed", child.get("id"), master_id
            )


async def _close_child(chatwoot: Any, settings: Any, master_id: int, child: dict) -> None:
    child_id = case_id(child.get("id"))
    if child_id is None:
        return
    # The filter row can be seconds old; the live conversation decides.
    try:
        current = await chatwoot.get_conversation(child_id)
    except Exception:
        logger.warning("master_child: child %s could not be read, skipped", child_id)
        return
    if not isinstance(current, dict) or master_of(current) != master_id:
        return  # unlinked (or relinked) in the meantime
    if str(current.get("status") or "") == RESOLVED:
        return
    # One close per link: a second run of this resolve (redelivered, or
    # running at the same moment and past the status check above) stops here.
    claim = _close_claim(child_id, master_id)
    if not await claim_delivery(claim, _CLAIM_SOURCE):
        return

    try:
        await chatwoot.create_message(
            child_id, CLOSED_NOTE.format(master=master_id), private=True
        )
        if settings.master_child_notify_customer_enabled and not is_phone_call_conversation(
            current
        ):
            await _tell_customer_once(chatwoot, child_id, master_id)
        await chatwoot.toggle_status(child_id, RESOLVED)
    except Exception:
        # Not closed: give the claim back so the master's next resolve retries.
        await _release_quietly(claim)
        raise
    logger.info("master_child: child %s closed with master %s", child_id, master_id)


async def _tell_customer_once(chatwoot: Any, child_id: int, master_id: int) -> None:
    claim = _notify_claim(child_id, master_id)
    if not await claim_delivery(claim, _CLAIM_SOURCE):
        return
    try:
        await chatwoot.create_message(
            child_id, CUSTOMER_MESSAGE.format(master=master_id), private=False
        )
    except Exception:
        logger.warning("master_child: customer message to %s failed, will retry", child_id)
        await _release_quietly(claim)


async def _release_quietly(claim: str) -> None:
    try:
        await release_claim(claim)
    except Exception:
        logger.exception("master_child: could not release claim %s", claim)


# --- a reopened child is unlinked ----------------------------------------------


def _status_change(payload: dict) -> tuple[str | None, str | None]:
    """(previous, current) status from Chatwoot's `changed_attributes`, a
    list of single-key dicts; (None, None) when the event names no status
    change (then nobody can tell a reopen from anything else)."""
    for change in payload.get("changed_attributes") or []:
        if not isinstance(change, dict):
            continue
        status = change.get("status")
        if isinstance(status, dict):
            previous = status.get("previous_value")
            current = status.get("current_value")
            return (
                str(previous) if previous is not None else None,
                str(current) if current is not None else None,
            )
    return None, None


async def maybe_unlink_reopened_child(payload: dict) -> None:
    """A child that goes from resolved back to open or pending is unlinked:
    it is a normal case from then on. Never raises."""
    settings = get_settings()
    if not settings.master_child_cases_enabled:
        return
    previous, current = _status_change(payload)
    status = str(payload.get("status") or current or "")
    if previous != RESOLVED or status not in _REOPENED:
        return  # not a reopen: the cascade's own resolve is open -> resolved
    child_id = case_id(payload.get("id"))
    master_id = master_of(payload)
    if child_id is None or master_id is None:
        return
    # Held only while unlinking: Chatwoot sends a reopen as two events, and the
    # second must not post the notes again. Once the link is gone, the live
    # read below turns any later copy into a no-op, so nothing needs to stay.
    lock = f"master-child-unlink:{child_id}:{master_id}"
    try:
        if not await claim_delivery(lock, _CLAIM_SOURCE):
            return
    except Exception:
        logger.exception("master_child: could not claim the unlink of %s", child_id)
        return
    try:
        await _unlink(get_chatwoot_client(), child_id, master_id)
    except Exception:
        logger.exception(
            "master_child: unlinking reopened child %s from master %s failed",
            child_id,
            master_id,
        )
    finally:
        await _release_quietly(lock)


async def _unlink(chatwoot: Any, child_id: int, master_id: int) -> None:
    live = await chatwoot.get_conversation(child_id)
    if master_of(live) != master_id:
        return  # already unlinked, or relinked elsewhere, in the meantime

    await chatwoot.set_custom_attributes(child_id, {MASTER_ATTR: None})
    # set_custom_attributes logs and skips on a failed read instead of
    # raising, so the notes wait until the link is seen gone.
    if master_of(await chatwoot.get_conversation(child_id)) is not None:
        logger.warning("master_child: link on reopened child %s was not cleared", child_id)
        return
    logger.info("master_child: reopened child %s unlinked from master %s", child_id, master_id)

    # A new link, if an agent makes one, closes and tells the customer afresh.
    await _release_quietly(_close_claim(child_id, master_id))
    await _release_quietly(_notify_claim(child_id, master_id))
    await _record_unlink(child_id, master_id)

    for conv_id, text in (
        (child_id, REOPENED_CHILD_NOTE.format(master=master_id)),
        (master_id, REOPENED_MASTER_NOTE.format(child=child_id)),
    ):
        try:
            await chatwoot.create_message(conv_id, text, private=True)
        except Exception:
            logger.warning("master_child: unlink note on %s failed", conv_id)


async def _record_unlink(child_id: int, master_id: int) -> None:
    """Audit row in ai_actions (the agent's audit table, as lifecycle's survey
    rows): the backend records the CRM's own link/unlink clicks, this is the
    one unlink no agent clicked. Fail-open."""
    try:
        async with async_session_maker() as session:
            session.add(
                AiAction(
                    conversation_ref=f"chatwoot:{child_id}",
                    decision="master_child_unlink",
                    model="master-child",
                    output=json.dumps({"master_case_id": master_id, "reason": "reopened"}),
                )
            )
            await session.commit()
    except SQLAlchemyError:
        logger.exception("master_child: could not record the unlink of %s", child_id)

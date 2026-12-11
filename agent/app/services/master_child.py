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
  - **`is_child`**: the question lifecycle (no resolution survey on a child:
    the customer was served on the master) and `sync.maybe_escalate` (a
    child's `escalate` label emails nobody: escalations happen on the master)
    ask.

**Order per child: note, message, resolve.** Each child's own
`conversation_status_changed` then arrives here too, carrying its
`master_case_id`, and is ignored -- a child is never a master (the backend
refuses a two-level link), so the cascade cannot recurse.

**Idempotency.** The child's status is the guard: a child already resolved is
skipped, so a redelivered or repeated resolve of the master does nothing for
it. The customer message additionally takes a claim per (child, master) in
`processed_deliveries`, so it is sent at most once per link even if the master
is resolved, reopened and resolved again; a failed send releases the claim so
a later resolve can retry it. Re-resolving a master whose child the customer
reopened meanwhile does close that child again (with a fresh note): the link
still says the master is where the issue is handled.

**Reopening (proposal decision 5, default).** A child customer who writes
again after closure reopens the child the normal Chatwoot way; nothing here
reacts to that, and the master is not reopened. The agent sees the banner
"Handled under master case #N" on the reopened child and decides.

**Phone calls** get no customer message (nobody is in a chat window to read
it), only the note and the resolve.

Background task invariant: never raises. Chatwoot errors are logged per child
and the next child is still processed. Flag off (`master_child_cases_enabled`)
= nothing at all, before any API call.
"""

from __future__ import annotations

import logging
from typing import Any

from app.clients.deps import get_chatwoot_client
from app.config import get_settings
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

    await chatwoot.create_message(child_id, CLOSED_NOTE.format(master=master_id), private=True)

    if settings.master_child_notify_customer_enabled and not is_phone_call_conversation(current):
        await _tell_customer_once(chatwoot, child_id, master_id)

    await chatwoot.toggle_status(child_id, RESOLVED)
    logger.info("master_child: child %s closed with master %s", child_id, master_id)


async def _tell_customer_once(chatwoot: Any, child_id: int, master_id: int) -> None:
    claim = f"master-child-notify:{child_id}:{master_id}"
    if not await claim_delivery(claim, "master-child"):
        return
    try:
        await chatwoot.create_message(
            child_id, CUSTOMER_MESSAGE.format(master=master_id), private=False
        )
    except Exception:
        logger.warning("master_child: customer message to %s failed, will retry", child_id)
        await release_claim(claim)

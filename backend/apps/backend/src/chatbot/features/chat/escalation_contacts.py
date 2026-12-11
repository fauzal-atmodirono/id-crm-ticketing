"""Every address the escalation mail can reach, plus CRM staff.

One scan serves ``GET /escalation/contacts`` (the agent's reply-sender
allowlist) and the "Reply to dealer & team" recipient list, so the two can
never disagree about who counts as an Escalation Routing contact. Store reads
are best-effort: a failure gives fewer contacts and a ``degraded`` flag, never
an exception (a 5xx would only make the caller retry the same failing store).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import structlog

from chatbot.features.chat.escalation_targets import target_key

if TYPE_CHECKING:
    from chatbot.features.chat.escalation_content import _CWRequest
    from chatbot.features.chat.pic_store import DealerStore, PicStore

_log = structlog.get_logger(__name__)


async def scan_contacts(
    pic_store: PicStore | None, dealer_store: DealerStore | None
) -> tuple[list[dict[str, Any]], bool]:
    """(contacts, degraded): ``{"email","name","kind","target","targets"}`` rows,
    first entry per address wins for name and kind.

    ``targets`` lists every escalation target (``dept:<department>`` /
    ``dealer:<slug>``, the key format of ``escalation_notified_targets``) the
    address is a contact of; ``target`` is that key when it is exactly one and
    None otherwise (Task 28: the agent credits a reply to a target only when
    the sender belongs to exactly one of the case's notified targets).
    """
    degraded = False
    seen: dict[str, dict[str, Any]] = {}
    out: list[dict[str, Any]] = []

    def _add(email: str | None, name: str, kind: str, target: str) -> None:
        key = (email or "").strip().lower()
        if not key:
            return
        row = seen.get(key)
        if row is None:
            row = {"email": key, "name": name, "kind": kind, "target": None, "targets": []}
            seen[key] = row
            out.append(row)
        if target not in row["targets"]:
            row["targets"].append(target)
            row["target"] = target if len(row["targets"]) == 1 else None

    if pic_store is not None:
        try:
            pics = await pic_store.list_all()
        except Exception:
            _log.warning("escalation_contacts_pic_store_failed")
            degraded = True
            pics = []
        for rec in pics:
            dept = target_key("dept", rec.department.strip().lower())
            _add(rec.pic_email, rec.pic_name, "pic", dept)
            for cc in rec.cc_emails:
                _add(cc, f"{rec.pic_name} (CC)", "pic", dept)

    if dealer_store is not None:
        try:
            dealers = await dealer_store.list_all()
        except Exception:
            _log.warning("escalation_contacts_dealer_store_failed")
            degraded = True
            dealers = []
        for rec in dealers:
            dealer = target_key("dealer", rec.dealer.strip().lower())
            for member in rec.emails:
                _add(member, rec.dealer, "dealer", dealer)
            # The ladder's named roles. Steps 3 and 4 mail a Dealer Principal
            # and a Dealer Owner who may appear NOWHERE in the flat group
            # above -- that is the whole point of the roles. Leaving them off
            # means their replies are refused as unknown senders, so the
            # ladder never learns the dealer engaged and climbs anyway.
            for role, address in (rec.contacts or {}).items():
                _add(address, f"{rec.dealer} ({role.replace('_', ' ')})", "dealer", dealer)
            # A CC'd manager who hits reply-all is answering the escalation too.
            for cc in rec.cc_emails:
                _add(cc, f"{rec.dealer} (CC)", "dealer", dealer)

    return out, degraded


async def read_agents(chatwoot_request: _CWRequest) -> list[dict[str, Any]]:
    """Chatwoot agents (``GET /agents``); [] on any failure."""
    try:
        data = await chatwoot_request("GET", "/agents", None)
    except Exception as exc:
        _log.warning("escalation_agents_read_failed", error=type(exc).__name__)
        return []
    rows = data.get("payload") if isinstance(data, dict) else data
    return [a for a in rows if isinstance(a, dict)] if isinstance(rows, list) else []


def staff_contacts(agents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """CRM staff with an email, as contact rows of kind ``staff`` (no target)."""
    out: list[dict[str, Any]] = []
    for agent in agents:
        email = str(agent.get("email") or "").strip().lower()
        if not email:
            continue
        out.append(
            {
                "email": email,
                "name": str(agent.get("name") or email),
                "kind": "staff",
                "target": None,
                "targets": [],
            }
        )
    return out


def agent_display_name(agents: list[dict[str, Any]], user_id: int) -> str | None:
    for agent in agents:
        if agent.get("id") == user_id:
            return str(agent.get("name") or "").strip() or None
    return None

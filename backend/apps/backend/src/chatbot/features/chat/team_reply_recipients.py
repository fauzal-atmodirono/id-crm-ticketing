"""Who a "Reply to dealer & team" may reach, and who it suggests by default.

Allowed = Escalation Routing contacts (PIC, dealer, their CCs, ladder roles) plus
CRM staff (Chatwoot agents). Everyone else is refused. Two addresses are always
removed: the customer's (nothing internal may ever reach the customer, even when
the same address is also a staff or dealer contact) and our own (the case
Reply-To and the SMTP From, so a reply-all cannot loop back into the CRM inbox
as a new case). Store failures give fewer recipients, never an exception.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from email.utils import parseaddr
from typing import Any, Literal

import structlog

from chatbot.features.chat.case_notes import MarkedNote
from chatbot.features.chat.crm_links import case_reply_to
from chatbot.features.chat.escalation_contacts import scan_contacts, staff_contacts

_log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class Recipient:
    email: str
    name: str
    kind: Literal["pic", "dealer", "staff"]

    def as_dict(self) -> dict[str, str]:
        return {"email": self.email, "name": self.name, "kind": self.kind}


def own_addresses(settings: Any, conv_id: str) -> set[str]:
    out: set[str] = set()
    reply_to = case_reply_to(settings, conv_id)
    if reply_to:
        address = parseaddr(reply_to)[1].strip().lower() or reply_to.strip().lower()
        out.add(address)
        # The bare inbox address too (and so every other case's plus-tag
        # resolves to the same one): an agent account on it would land the
        # mail back in the CRM inbox as a new conversation.
        out.add(re.sub(r"\+[^@]*@", "@", address))
    sender = parseaddr(str(getattr(settings, "smtp_from", "") or ""))[1].strip().lower()
    if sender:
        out.add(sender)
    return out


async def allowed_recipients(
    *,
    pic_store: Any,
    dealer_store: Any,
    agents: list[dict[str, Any]],
    customer_email: str | None,
    own: set[str],
    blocked: set[str] | None = None,
) -> dict[str, Recipient]:
    """Lowercased email -> Recipient; first entry wins. ``blocked`` is the
    operator's EMAIL_BLOCKED_RECIPIENTS: the transport drops those silently, so
    the picker must not offer them (and a POST naming one must 422)."""
    contacts, _degraded = await scan_contacts(pic_store, dealer_store)
    excluded = {a.strip().lower() for a in own} | {(customer_email or "").strip().lower()}
    excluded |= {a.strip().lower() for a in (blocked or set())}
    excluded.discard("")
    out: dict[str, Recipient] = {}
    for row in [*contacts, *staff_contacts(agents)]:
        email = row["email"].strip().lower()
        if not email or email in excluded or email in out:
            continue
        out[email] = Recipient(email=email, name=row["name"], kind=row["kind"])  # type: ignore[arg-type]
    return out


async def suggested_recipients(
    notified: dict[str, str],
    *,
    pic_store: Any,
    dealer_store: Any,
    allowed: dict[str, Recipient],
) -> tuple[list[Recipient], list[Recipient]]:
    """(To, Cc) from the targets already notified, in ``notified`` key order."""
    to: dict[str, Recipient] = {}
    cc: dict[str, Recipient] = {}

    def _put(bucket: dict[str, Recipient], address: str) -> None:
        key = (address or "").strip().lower()
        if key in allowed:
            bucket.setdefault(key, allowed[key])

    for key in notified:
        kind, _, slug = key.partition(":")
        slug = slug.strip()
        try:
            if kind == "dept" and pic_store is not None:
                rec = await pic_store.get(slug)
                if rec is not None:
                    _put(to, rec.pic_email)
                    for address in rec.cc_emails:
                        _put(cc, address)
            elif kind == "dealer" and dealer_store is not None:
                dealer = await dealer_store.get(slug)
                if dealer is not None:
                    for address in dealer.emails:
                        _put(to, address)
                    for address in dealer.cc_emails:
                        _put(cc, address)
        except Exception as exc:
            _log.warning("team_reply_suggest_failed", kind=kind, error=type(exc).__name__)
    return list(to.values()), [r for k, r in cc.items() if k not in to]


def reply_group(notes: Sequence[MarkedNote], sender: str) -> tuple[str, ...] | None:
    """The group a reply's sender was part of: ``notes`` newest first, the first
    group of a ``team_message``/``escalation_sent`` note that contains ``sender``.

    Only marked notes count: they record who an email REALLY went to. The
    reply's own To/Cc is never trusted (the sender controls it)."""
    who = (sender or "").strip().lower()
    for note in notes:
        if note.kind not in ("team_message", "escalation_sent"):
            continue
        for group in note.groups:
            if who in group:
                return group
    return None


def missing_recipients(
    group: Sequence[str],
    *,
    to: Sequence[str],
    cc: Sequence[str],
    sender: str,
    excluded: set[str],
    allowed: Mapping[str, Recipient],
) -> list[str]:
    """``group`` minus the reply's own To/Cc, the sender and ``excluded`` (the
    customer and our own addresses), kept only when still an allowed contact,
    in group order, lowercased."""
    skip = {a.strip().lower() for a in [*to, *cc, sender]} | {a.strip().lower() for a in excluded}
    out: dict[str, None] = {}
    for raw in group:
        address = raw.strip().lower()
        if address and address not in skip and address in allowed:
            out.setdefault(address, None)
    return list(out)

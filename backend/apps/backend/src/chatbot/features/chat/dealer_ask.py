"""MOM #20: the WhatsApp AI asks which dealer the customer uses.

Why: Proton escalates many cases to a dealer, and the agent picks that dealer
in the Escalate dialog -- but there is no customer-to-dealer mapping to fill it
from. The agreed option is to ask: on LOW and MEDIUM priority cases of the kind
a dealer handles, the /chat/turn agent asks the customer once which Proton
dealer or service centre they use, and the agent sees the answer as a
suggestion. Never on HIGH/URGENT (a breakdown or safety case goes to a person
now, not after a question), and never holding up a handoff: a customer who
does not know is handed off anyway.

Three pieces, all behind ``ai_ask_dealer_enabled`` (default off -- the
instruction and the tool list are then byte-identical to before):

- ``ASK_DEALER_RULE``: appended to the per-request instruction by
  ``OrchestratorService._chat_instruction_provider``. The rule is static; the
  model applies it against the priority it classifies on the same turn
  (``classify_ticket_tool``), so no per-priority composition is needed.
- ``record_dealer_tool`` (agents.py) calls ``resolve_dealer`` against the
  configured dealers (Escalation Routing's ``DealerStore`` plus the env dealer
  map). Exactly one match is stored in session state (``dealer_slug`` /
  ``dealer_name``); several come back as ``AMBIGUOUS:`` so the AI can ask
  which; none (or a store error) is ``NO_MATCH`` so the AI accepts the answer
  and moves on. Matching is deliberately looser than the phone path's
  ``match_dealer`` (a one-word answer "Glenmarie" for "proton_glenmarie" must
  work in a chat) -- safe here because the result is only ever a SUGGESTION
  the agent confirms, never a label or an email.
- ``write_suggested_dealer``: on a ``crm-`` handoff the slug goes onto the
  Chatwoot conversation as ``suggested_dealer``. First write wins -- an
  earlier handoff's suggestion, or a value a person set, is never replaced.
  The Escalate dialog (escalate_dialog_router.py, fork patch 0133) shows it
  as "AI suggests". Unlike ``caller_dealer`` it never drives an automatic
  dealer forward.

Fail-open throughout: a store or Chatwoot error costs the suggestion, never
the turn or the handoff.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import structlog

from chatbot.features.chat.phone.caller_context import dealer_display

_log = structlog.get_logger(__name__)

SUGGESTED_DEALER_ATTR = "suggested_dealer"
# Session-state marker: the slug already handed to Chatwoot, so a crm-
# session (which keeps handoff_triggered set on later turns) reads the
# conversation once per suggestion, not once per turn.
SUGGESTED_DEALER_WRITTEN_KEY = "suggested_dealer_written"

MAX_AMBIGUOUS = 5

ASK_DEALER_RULE = (
    "## Customer's dealer\n"
    "When the case is LOW or MEDIUM priority and is the kind a dealer handles "
    "(service, repair, parts, warranty, or vehicle delivery), and the customer "
    "has not already named their dealer, ask once -- before handing off -- "
    "which Proton dealer or service centre they use. Pass their answer to "
    "record_dealer_tool. If it returns AMBIGUOUS, ask which of the listed "
    "dealers they mean (once); if it returns NO_MATCH, accept the answer and "
    "move on. Never ask on HIGH or URGENT cases. If the customer does not "
    "know or does not answer, hand off anyway -- never delay or block a "
    "handoff for this."
)

# Words that name the kind of place, not which one ("Proton Glenmarie service
# centre" -> "glenmarie"), plus chat filler around an answer ("I go to the
# one in Kepong"). Dropped from both sides before comparing.
_FILLER_WORDS = (
    "proton dealer dealers dealership service services servis centre center "
    "pusat showroom branch cawangan outlet workshop bengkel sdn bhd motor "
    "motors auto autos enterprise trading sales edar 3s 4s "
    "the a an at in on near di dekat kat of one my i im m we use usually "
    "always go to is it its that this saya guna pergi yang and dan area kawasan"
)
_FILLER = frozenset(_FILLER_WORDS.split())
_TOKEN = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> frozenset[str]:
    return frozenset(t for t in _TOKEN.findall(str(text or "").lower()) if t not in _FILLER)


@dataclass(frozen=True)
class DealerOption:
    slug: str
    name: str
    area: str = ""


def dealer_options(records: Iterable[Any]) -> list[DealerOption]:
    """``DealerRecord``-shaped objects (``.dealer``, ``.region``), mappings or
    plain slugs -> unique options, first one per slug wins."""
    out: dict[str, DealerOption] = {}
    for rec in records or []:
        if isinstance(rec, str):
            slug, area = rec, ""
        elif isinstance(rec, Mapping):
            slug, area = str(rec.get("dealer") or ""), str(rec.get("region") or "")
        else:
            slug = str(getattr(rec, "dealer", "") or "")
            area = str(getattr(rec, "region", "") or "")
        slug = slug.strip().lower()
        if slug and slug not in out:
            out[slug] = DealerOption(slug=slug, name=dealer_display(slug), area=area.strip())
    return list(out.values())


def match_dealers(said: str, options: list[DealerOption]) -> list[DealerOption]:
    """Every option the customer's words plausibly name, best first.

    An option whose name (filler dropped) equals what was said wins alone
    ("Shah Alam" with dealers shah_alam and shah_alam_seksyen_15). Otherwise
    an option qualifies when its name and the answer contain one another, or
    its area does ("Kuala Lumpur" -> every KL dealer: AMBIGUOUS)."""
    want = _tokens(said)
    if not want:
        return []
    exact = [o for o in options if _tokens(o.name) == want]
    if exact:
        return exact
    hits: list[DealerOption] = []
    for o in options:
        name = _tokens(o.name)
        area = _tokens(o.area)
        if (name and (name <= want or want <= name)) or (area and (area <= want or want <= area)):
            hits.append(o)
    return hits


def resolve_dealer(said: str, records: Iterable[Any]) -> tuple[str, DealerOption | None]:
    """``("MATCH", option)``, ``("AMBIGUOUS: A, B, ...", None)`` or
    ``("NO_MATCH: ...", None)``. Pure: the tool owns the store call."""
    hits = match_dealers(said, dealer_options(records))
    if len(hits) == 1:
        return "MATCH", hits[0]
    if hits:
        names = ", ".join(o.name for o in hits[:MAX_AMBIGUOUS])
        return f"AMBIGUOUS: {names} -- ask the customer which one they mean.", None
    return (
        "NO_MATCH: not one of our configured dealers -- accept the customer's answer and continue.",
        None,
    )


async def write_suggested_dealer(chatwoot: Any, conversation_id: str, slug: str) -> bool:
    """Put ``suggested_dealer`` on the conversation unless one is already
    there. True when the conversation now carries a suggestion (ours or an
    earlier one); False when it could not be read or written -- the caller
    may try again on a later turn. Never raises."""
    try:
        conv = await chatwoot.get_conversation(conversation_id)
        if not isinstance(conv, dict):
            return False
        attrs = conv.get("custom_attributes") or {}
        if isinstance(attrs, Mapping) and str(attrs.get(SUGGESTED_DEALER_ATTR) or "").strip():
            return True
        await chatwoot.set_conversation_attributes(conversation_id, {SUGGESTED_DEALER_ATTR: slug})
        return True
    except Exception as e:
        _log.warning(
            "suggested_dealer_write_failed",
            ticket_id=conversation_id,
            error_type=type(e).__name__,
        )
        return False

"""Suggest-mode draft acceptance (Task 33, RFP 4.56-5 "AI accuracy").

In suggest mode the orchestrator posts the AI's answer as a private note
(`SUGGESTED_REPLY_PREFIX` + text) and reopens the case for a human, who sends
the real reply. What happened to the draft is the most direct accuracy signal
the platform has, and nothing recorded it: the "accuracy" report was a
reopen-rate proxy on AI-resolved cases, which says nothing about suggest mode.

Two entry points, both background tasks on the account webhook:

* `maybe_record_draft_outcome` (`message_created`): on a human's public reply,
  find the latest AI draft BEFORE it. If this reply is the first human public
  reply after that draft, compare the two and stamp the outcome:

  - `as_is`     -- equal once whitespace, case and Markdown emphasis markers are
                   normalised (an agent copying the rendered note loses the
                   `**`; that is still the draft, sent as written);
  - `edited`    -- word-level similarity >= AI_DRAFT_EDITED_MIN_SIMILARITY;
  - `discarded` -- below it.

* `maybe_record_discarded_draft` (`conversation_status_changed` to resolved):
  a draft with no human public reply after it when the case is resolved was
  never used: `discarded`, with no similarity.

Similarity is `difflib.SequenceMatcher` over WORDS, not characters: unrelated
sentences share most letters, so a character ratio rarely drops below ~0.4 and
would call a rewrite "edited"; shared words in order is what an edit keeps.
Default threshold 0.6: an agent who keeps half the draft (ratio 2/3) or wraps
it in a greeting and a sign-off has edited it; one who keeps a few stock words
has not. CJK characters count as one word each, since those scripts have no
spaces to split on.

What is stamped (conversation custom attributes, read by the backend metrics
sync): `ai_draft_outcome`, `ai_draft_similarity` (2 dp, None for a resolve-time
discard), `ai_draft_message_id` -- the judged draft. That id is the
first-write-wins guard PER DRAFT: a draft already judged is never re-judged
(a redelivered webhook, a second reply, the resolve after a reply), while a
newer draft on the same case is judged on its own and replaces the stamp.
Because the write for one draft is always the same value, two tasks racing on
the same draft write the same thing twice -- harmless, unlike a counter.

Only the orchestrator's drafts count (the note prefix); other private notes
(media notes, dealer-reply drafts) are not AI customer drafts. A public message
from the agent bot or one of our lifecycle notices is not a human reply, and
neither is the AI's own handoff acknowledgement: it is posted with the
integration user's token, so it reads as a person's message, and the
orchestrator tags it `content_attributes.proton_ai_handoff` (while this flag is
on) for exactly this check. It is a tag of its own rather than the lifecycle
marker because the orchestrator's turn assembly skips lifecycle-marked
messages; tagging the acknowledgement that way would change which customer
messages the bot answers next.

A stale webhook (the reply to an OLDER draft, delivered after a newer draft
was judged) never overwrites the newer stamp: Chatwoot message ids are
monotonic per account, so a draft whose id is not above the stamped one is
skipped.

Never posts, never changes a status: it reads messages and writes attributes.
Gated by AI_DRAFT_OUTCOME_ENABLED (default off: nothing read or written) and
fail-open: any Chatwoot error is logged and swallowed.
"""

from __future__ import annotations

import difflib
import logging
import re
from typing import Any

from app.clients.deps import get_chatwoot_client
from app.config import get_settings

logger = logging.getLogger(__name__)

# The note the orchestrator posts in suggest mode (both decision paths). The
# orchestrator imports it from here, so the marker cannot drift.
SUGGESTED_REPLY_PREFIX = "🤖 Suggested reply:\n\n"
_DRAFT_MARKER = SUGGESTED_REPLY_PREFIX.strip()

# content_attributes key on the orchestrator's handoff acknowledgement.
AI_HANDOFF_ACK_MARKER = "proton_ai_handoff"

OUTCOME_ATTR = "ai_draft_outcome"
SIMILARITY_ATTR = "ai_draft_similarity"
DRAFT_ID_ATTR = "ai_draft_message_id"

AS_IS = "as_is"
EDITED = "edited"
DISCARDED = "discarded"

_EMPHASIS = re.compile(r"[*_~`]")
_WHITESPACE = re.compile(r"\s+")
# One token per CJK character (no spaces to split on), else runs of letters
# and digits.
_TOKEN = re.compile(r"[぀-ヿ㐀-䶿一-鿿가-힯]|[^\W_]+")


def normalise(text: str) -> str:
    """Lower-case, Markdown emphasis markers dropped, whitespace collapsed."""
    return _WHITESPACE.sub(" ", _EMPHASIS.sub("", text or "")).strip().lower()


def similarity(draft: str, reply: str) -> float:
    """Word-level similarity, 0..1 (difflib ratio over the two token lists)."""
    a = _TOKEN.findall(normalise(draft))
    b = _TOKEN.findall(normalise(reply))
    if not a and not b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def classify(draft: str, reply: str, threshold: float) -> tuple[str, float]:
    if normalise(draft) == normalise(reply):
        return AS_IS, 1.0
    score = round(similarity(draft, reply), 2)
    return (EDITED if score >= threshold else DISCARDED), score


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _is_outgoing(message: dict) -> bool:
    return message.get("message_type") in (1, "outgoing")


def _is_bot(message: dict) -> bool:
    kind = message.get("sender_type") or (message.get("sender") or {}).get("type") or ""
    return str(kind).replace("_", "").lower() == "agentbot"


def _is_automated(message: dict) -> bool:
    """Our own public posts: lifecycle notices and the AI handoff ack."""
    attrs = message.get("content_attributes")
    return isinstance(attrs, dict) and bool(
        attrs.get("proton_lifecycle") or attrs.get(AI_HANDOFF_ACK_MARKER)
    )


def is_human_reply(message: dict) -> bool:
    """A public outgoing message a person wrote (webhook or API shape)."""
    return (
        _is_outgoing(message)
        and not message.get("private")
        and not _is_bot(message)
        and not _is_automated(message)
        and bool((message.get("content") or "").strip())
    )


def _is_draft(message: dict) -> bool:
    return bool(message.get("private")) and (message.get("content") or "").startswith(
        _DRAFT_MARKER
    )


def _draft_text(message: dict) -> str:
    return (message.get("content") or "")[len(_DRAFT_MARKER) :].strip()


async def _messages(chatwoot: Any, conversation_id: int) -> list[dict]:
    raw = await chatwoot.get_messages(conversation_id)
    items = raw.get("payload") if isinstance(raw, dict) else raw
    return [m for m in items or [] if isinstance(m, dict) and _int(m.get("id")) is not None]


async def _judged_draft_id(chatwoot: Any, conversation_id: int) -> int | None:
    conversation = await chatwoot.get_conversation(conversation_id)
    return _int(((conversation or {}).get("custom_attributes") or {}).get(DRAFT_ID_ATTR))


def _already_judged(stamped_id: int | None, draft_id: int) -> bool:
    """This draft, or a newer one, already carries the stamp."""
    return stamped_id is not None and stamped_id >= draft_id


async def maybe_record_draft_outcome(payload: dict) -> None:
    """`message_created`: judge the latest draft against its first human reply."""
    settings = get_settings()
    if not settings.ai_draft_outcome_enabled:
        return
    if payload.get("event") not in (None, "message_created") or not is_human_reply(payload):
        return
    conversation_id = (payload.get("conversation") or {}).get("id")
    reply_id = _int(payload.get("id"))
    if conversation_id is None or reply_id is None:
        return
    try:
        chatwoot = get_chatwoot_client()
        messages = await _messages(chatwoot, conversation_id)
        drafts = [m for m in messages if _is_draft(m) and _int(m["id"]) < reply_id]
        if not drafts:
            return
        draft = max(drafts, key=lambda m: _int(m["id"]))
        draft_id = _int(draft["id"])
        if any(
            is_human_reply(m) and draft_id < _int(m["id"]) < reply_id for m in messages
        ):
            return  # not the first reply after this draft: it was judged then
        if _already_judged(await _judged_draft_id(chatwoot, conversation_id), draft_id):
            return
        outcome, score = classify(
            _draft_text(draft),
            payload.get("content") or "",
            float(settings.ai_draft_edited_min_similarity),
        )
        await chatwoot.set_custom_attributes(
            conversation_id,
            {OUTCOME_ATTR: outcome, SIMILARITY_ATTR: score, DRAFT_ID_ATTR: draft_id},
        )
    except Exception:
        logger.exception(
            "ai_draft_outcome: failed to judge the draft on conversation %s", conversation_id
        )


async def maybe_record_discarded_draft(payload: dict) -> None:
    """Resolved with no human reply after the latest draft: `discarded`."""
    if not get_settings().ai_draft_outcome_enabled or payload.get("status") != "resolved":
        return
    conversation_id = payload.get("id")
    if conversation_id is None:
        return
    try:
        chatwoot = get_chatwoot_client()
        messages = await _messages(chatwoot, conversation_id)
        drafts = [m for m in messages if _is_draft(m)]
        if not drafts:
            return
        draft_id = max(_int(m["id"]) for m in drafts)
        if any(is_human_reply(m) and _int(m["id"]) > draft_id for m in messages):
            return  # replied to: judged on that reply
        if _already_judged(await _judged_draft_id(chatwoot, conversation_id), draft_id):
            return
        await chatwoot.set_custom_attributes(
            conversation_id,
            {OUTCOME_ATTR: DISCARDED, SIMILARITY_ATTR: None, DRAFT_ID_ATTR: draft_id},
        )
    except Exception:
        logger.exception(
            "ai_draft_outcome: failed to record a discarded draft on conversation %s",
            conversation_id,
        )

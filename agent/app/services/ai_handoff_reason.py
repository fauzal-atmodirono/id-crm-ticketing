"""Stamp the AI's own handoff reason onto the conversation (Task 33, RFP 4.56-4).

The model's reason for handing a conversation to a human used to live only in
this service's `ai_actions` table, which the reporting warehouse never sees, so
the "AI escalation reasons" report grouped escalations by the case
SUBCATEGORY instead -- a classification of the problem, not the reason the AI
gave up. The least invasive export is the path every other case fact already
takes: a conversation custom attribute, which the backend's metrics sync
(`features/metrics/mapping.py`) reads into the `conversations` table on its
next run. No new table, no new sync job, no second copy of `ai_actions`.

What is written, and when:

* `ai_handoff_reason` -- a short, normalised code (see `reason_for_chat_turn`
  and `reason_for_decision`), and `ai_handoff_at` (ISO-8601 UTC).
* Only from the orchestrator's own handoff (`_handoff_to_human_via_chatwoot`),
  which is the AI's path alone. An agent adding `escalate` or a dealer label
  is a human escalation and goes nowhere near this module.
* First write wins: a conversation that already carries a reason -- the AI's
  from an earlier handoff, or an operator's -- is never overwritten. The
  first reason is the one that explains why the AI could not finish the case.

Codes are a closed vocabulary on purpose: grouping free text produces one row
per sentence. The backend `/chat/turn` agent already reasons in a fixed set
(`HandoffReason` in backend `features/chat/models.py`); those values pass
through unchanged and anything else it sends is `other`. The legacy
`gemini.decide` router gives free text, so it is bucketed by WHAT the model
did (escalate vs hand off vs no action), not by parsing its prose -- except
the two reasons `gemini.decide` writes itself: "model returned no action"
(the model answered without choosing a tool: `model_no_action`) and "model
unavailable" (every Gemini attempt failed: `ai_unavailable`, the same code
as the chat-agent path's backend outage).

Gated by AI_HANDOFF_REASON_STAMP_ENABLED (default off: nothing read or
written). Fail-open like every background helper: a Chatwoot error is logged
and swallowed, and the stamp runs after the reopen, so it can never delay or
prevent the handoff itself.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from app.clients.deps import get_chatwoot_client
from app.config import get_settings

logger = logging.getLogger(__name__)

HANDOFF_REASON_ATTR = "ai_handoff_reason"
HANDOFF_AT_ATTR = "ai_handoff_at"

# The backend /chat/turn agent's own handoff reasons (HandoffReason).
CHAT_TURN_REASONS = frozenset(
    {"negative_sentiment", "keyword", "help_request", "unknown_retry_limit", "sales_lead"}
)
# The agent service's own fail-open handoffs on the chat-agent path.
AI_UNAVAILABLE = "ai_unavailable"
AI_EMPTY_REPLY = "ai_empty_reply"
OTHER = "other"

# gemini._HANDOFF_NO_ACTION_REASON / _HANDOFF_UNAVAILABLE_REASON, repeated
# rather than imported so this module does not pull the google-genai SDK in;
# test_ai_handoff_reason pins them together.
_NO_ACTION_REASON = "model returned no action"
_UNAVAILABLE_REASON = "model unavailable"


def reason_for_chat_turn(reason: object) -> str:
    """The backend agent's reason, kept when it is one of its known codes."""
    code = str(reason or "").strip().lower()
    return code if code in CHAT_TURN_REASONS else OTHER


def reason_for_decision(action: str, reason: object) -> str:
    """The legacy router's handoff, bucketed by the action the model chose."""
    if action == "escalate_to_ticket":
        return "needs_specialist"
    if action == "handoff_to_human":
        text = str(reason or "").strip()
        if text == _UNAVAILABLE_REASON:
            return AI_UNAVAILABLE
        if text == _NO_ACTION_REASON:
            return "model_no_action"
        return "uncertain"
    return "unrecognised_action"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def stamp_handoff_reason(
    conversation_id: int, code: str | None, chatwoot: Any | None = None
) -> None:
    """Write the reason once. Never raises."""
    if not get_settings().ai_handoff_reason_stamp_enabled or not code:
        return
    try:
        client = chatwoot if chatwoot is not None else get_chatwoot_client()
        conversation = await client.get_conversation(conversation_id)
        existing = (conversation or {}).get("custom_attributes") or {}
        if existing.get(HANDOFF_REASON_ATTR):
            return  # first write wins; an operator's value is never replaced
        await client.set_custom_attributes(
            conversation_id, {HANDOFF_REASON_ATTR: code, HANDOFF_AT_ATTR: _now_iso()}
        )
    except Exception:
        logger.exception(
            "ai_handoff_reason: failed to stamp %r on conversation %s", code, conversation_id
        )

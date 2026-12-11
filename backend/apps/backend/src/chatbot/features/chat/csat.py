"""Shared CSAT recording: the channel-agnostic Zendesk write (comment + tag).

Used by both OrchestratorService.record_csat (text/WhatsApp/email/web) and the
phone bridge, so every channel emits the identical `csat_<score>` tag + comment
that the future metrics dashboard reads.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from chatbot.features.chat.ports import ConversationLogPort

_log = structlog.get_logger(__name__)


async def record_csat_on_ticket(
    port: ConversationLogPort, ticket_id: str, score: int, channel: str
) -> None:
    """Post the CSAT comment + `csat_<score>` tag to a ticket. Best-effort."""
    try:
        await port.append_conversation_comment(
            ticket_id, f"⭐ Customer satisfaction: {score}/5 (via {channel})"
        )
        await port.add_ticket_tag(ticket_id, f"csat_{score}")
    except Exception as e:
        _log.error("record_csat_on_ticket_failed", ticket_id=ticket_id, error=str(e))


async def record_csat_agent_attribution(
    port: ConversationLogPort, ticket_id: str, agent_id: str
) -> None:
    """Stamp the agent a CSAT score is attributed to, as a `csat_agent_<id>`
    tag -- the CSAT sibling of `nps.record_nps_agent_attribution`.

    Task 31: the survey after a human-handled call attributes the rating to
    the agent who ANSWERED the call, who need not be the conversation's
    assignee. `features.metrics.mapping` prefers this tag over the live
    assignee for a CSAT-bearing row, so `v_csat_by_agent` reads it unchanged.
    Best-effort; must never raise. Call it once, when the rating is recorded.
    """
    try:
        await port.add_ticket_tag(ticket_id, f"csat_agent_{agent_id}")
    except Exception as e:
        _log.error("record_csat_agent_attribution_failed", ticket_id=ticket_id, error=str(e))

"""FIX-78: write "[Call ended]" when the caller's call really ends.

The AI bridge's `finalize()` runs when the Media Stream closes. On a human
handoff that is the moment WE redirect the caller to an agent -- the call
goes on (answered, held, transferred) -- so it now writes `HANDED_OVER_NOTE`
there instead, and the call's real end is marked from the two places that
see it:

- a plain `<Dial>` bridge: the dial-status `completed` callback
  (`ChatRouter._dial_status_response`);
- a call moved into a hold/transfer conference: the caller leg's own status
  callback (`/webhooks/phone/caller-status`), which Twilio posts when the
  caller's call ends however it ended -- caller hang-up, last agent leaving,
  the hold cap.

Same gate as the marker it replaces (`phone_transcript_live_enabled`: with
it off the bridge posts the whole transcript and never wrote "[Call ended]"
at all). A private note with no status change: the conversation belongs to
the agent now. Background work, after the Twilio response; never raises.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from chatbot.features.chat.ports import ConversationLogPort
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

CALL_ENDED_NOTE = "[Call ended]"


async def post_call_ended_note(
    settings: Settings, log_port: ConversationLogPort, caller_sid: str
) -> None:
    """Post `CALL_ENDED_NOTE` on the conversation of the phone call whose
    caller leg is `caller_sid`. Never creates a conversation: no ticket
    found is a silent skip, like every other late Twilio callback."""
    if not settings.phone_transcript_live_enabled or not caller_sid:
        return
    try:
        ticket_id = await log_port.find_conversation_ticket(f"phone-{caller_sid}")
        if ticket_id is None:
            _log.info("phone_call_ended_note_no_ticket", call_sid=caller_sid)
            return
        await log_port.append_conversation_comment(ticket_id, CALL_ENDED_NOTE)
    except Exception as e:
        _log.error("phone_call_ended_note_failed", call_sid=caller_sid, error=str(e))

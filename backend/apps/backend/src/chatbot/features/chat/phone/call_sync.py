"""Fail-open sync helper for Chatwoot v4.20+ native `/calls` records.

Proton's Twilio Voice path stays on `proton-backend` (`/voice/phone/incoming`)
so the Gemini Live AI Voice Bot, SOP DTMF IVR, 24/7 RSA bypass, hold/transfer
softphone, and GCS recording archival remain intact. This helper mirrors each
call's lifecycle state into Chatwoot's native `calls` table via patch 0169's
idempotent `POST /api/v1/accounts/:id/calls/sync` endpoint so `/calls` serves
as the unified Calls Hub.

Every failure is logged and swallowed — a slow or older Chatwoot instance must
never delay call audio or break teardown.
"""

from __future__ import annotations

from typing import Any

import structlog

_log = structlog.get_logger(__name__)

_MAX_TRANSCRIPT_CHARS = 20_000


def parse_duration_seconds(raw: Any) -> int | None:
    """Parse Twilio's string RecordingDuration into a non-negative int."""
    if raw is None or raw == "":
        return None
    try:
        val = int(float(str(raw).strip()))
    except (ValueError, TypeError):
        return None
    return val if val >= 0 else None


async def sync_call_to_chatwoot(
    log_port: Any,
    *,
    call_sid: str,
    ticket_id: str | int | None,
    direction: str = "incoming",
    status: str = "completed",
    started_at: str | int | None = None,
    duration_seconds: int | None = None,
    end_reason: str | None = None,
    accepted_by_agent_id: str | int | None = None,
    transcript: str | None = None,
    meta: dict[str, Any] | None = None,
) -> bool:
    """Best-effort, duck-typed upsert of one call into Chatwoot's `calls` table."""
    sid = (call_sid or "").strip()
    if not sid or ticket_id is None or str(ticket_id).strip() == "":
        return False
    writer = getattr(log_port, "upsert_call_record", None)
    if writer is None:
        return False
    clipped_transcript = (
        transcript[:_MAX_TRANSCRIPT_CHARS]
        if isinstance(transcript, str) and transcript.strip()
        else None
    )
    clean_meta = {k: str(v) for k, v in (meta or {}).items() if v is not None and str(v).strip()}
    try:
        return bool(
            await writer(
                call_sid=sid,
                conversation_display_id=str(ticket_id),
                direction=direction,
                status=status,
                started_at=started_at,
                duration_seconds=duration_seconds,
                end_reason=end_reason,
                accepted_by_agent_id=accepted_by_agent_id,
                transcript=clipped_transcript,
                meta=clean_meta or None,
            )
        )
    except Exception as exc:
        _log.warning(
            "chatwoot_call_sync_failed",
            call_sid=sid,
            ticket_id=str(ticket_id),
            status=status,
            error=str(exc),
        )
        return False

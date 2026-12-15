"""Chatwoot webhook receiver.

Verifies the HMAC signature, dedupes by `X-Chatwoot-Delivery`, and dispatches
sync work to a FastAPI background task keyed off the `event` field so the
response returns immediately — the slow downstream API calls never run
inline in the request/response path.
"""

import json
import logging

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from app.config import get_settings
from app.security import verify_chatwoot_signature
from app.services import (
    ai_draft_outcome,
    bounce_handler,
    case_ref,
    dept_suggestion,
    duplicate_detection,
    escalation_replies,
    lifecycle,
    master_child,
    media_notes,
    orchestrator,
    sync,
)
from app.services.dedupe import claim_delivery

logger = logging.getLogger(__name__)

router = APIRouter()

_CONTACT_EVENTS = {"contact_created", "contact_updated"}
_STATUS_ONLY_EVENTS = {"conversation_status_changed", "conversation_resolved"}


def _is_imported_conversation_payload(payload: dict) -> bool:
    """True when a Chatwoot webhook payload belongs to a historical import
    (`imported_case_id` custom attribute or `source_id` starting with `import-`).
    Historical imports carry their own original case_ref, taxonomy, timestamps,
    and messages, so automated webhooks must not mutate or spam them.
    """
    if not isinstance(payload, dict):
        return False
    conv = payload.get("conversation")
    targets = [payload] + ([conv] if isinstance(conv, dict) else [])
    for obj in targets:
        attrs = obj.get("custom_attributes")
        if isinstance(attrs, dict) and attrs.get("imported_case_id"):
            return True
        contact_inbox = obj.get("contact_inbox")
        if isinstance(contact_inbox, dict):
            src = contact_inbox.get("source_id")
            if isinstance(src, str) and src.startswith("import-"):
                return True
        meta = obj.get("meta")
        if isinstance(meta, dict):
            src = meta.get("source_id")
            if isinstance(src, str) and src.startswith("import-"):
                return True
    return False


@router.post("/webhooks/chatwoot")
async def chatwoot_webhook(request: Request, background_tasks: BackgroundTasks):
    settings = get_settings()
    body = await request.body()

    signature = request.headers.get("X-Chatwoot-Signature")
    timestamp = request.headers.get("X-Chatwoot-Timestamp")
    delivery_id = request.headers.get("X-Chatwoot-Delivery")

    if not verify_chatwoot_signature(
        settings.chatwoot_webhook_secret, timestamp, body, signature
    ):
        raise HTTPException(status_code=401, detail="invalid signature")

    if not await claim_delivery(delivery_id, "chatwoot"):
        logger.info("chatwoot_webhook: duplicate delivery %s, skipping", delivery_id)
        return {"ok": True}

    try:
        payload = json.loads(body) if body else {}
    except ValueError:
        logger.warning("chatwoot_webhook: could not parse JSON body, skipping")
        return {"ok": True}

    if _is_imported_conversation_payload(payload):
        logger.info(
            "chatwoot_webhook: skipping automated tasks for imported case event=%r",
            payload.get("event"),
        )
        return {"ok": True}

    settings_flags = get_settings()
    event = payload.get("event")
    if event in _CONTACT_EVENTS:
        background_tasks.add_task(sync.upsert_contact, payload)
        # FIX-46: a vehicle_no typed onto the contact after its case was
        # created is a new duplicate signal for that contact's open cases.
        if event == "contact_updated" and settings_flags.duplicate_detection_enabled:
            background_tasks.add_task(
                duplicate_detection.maybe_detect_duplicates_on_contact_update, payload
            )
    elif event == "conversation_updated":
        background_tasks.add_task(sync.maybe_escalate, payload)
        background_tasks.add_task(sync.maybe_stamp_dealer_escalation, payload)
        # P6 task 10: an agent-set follow_up_at custom attribute is validated
        # here, the same event a custom-attribute edit fires on.
        background_tasks.add_task(sync.maybe_validate_follow_up_date, payload)
        # FIX-46: a vehicle plate/chassis case field filled in after the case
        # exists is a new duplicate signal.
        if settings_flags.duplicate_detection_enabled:
            background_tasks.add_task(
                duplicate_detection.maybe_detect_duplicates_on_update, payload
            )
        # Master and child cases: a reopened child is unlinked. Checked on both
        # status events; the task itself makes the second one a no-op.
        if settings_flags.master_child_cases_enabled and payload.get("status") in (
            "open",
            "pending",
        ):
            background_tasks.add_task(master_child.maybe_unlink_reopened_child, payload)
    elif event == "conversation_created":
        # Readable case reference; the task is a no-op while the pattern is empty.
        background_tasks.add_task(case_ref.assign_case_ref, payload)
        if settings_flags.lifecycle_enabled:
            background_tasks.add_task(lifecycle.on_conversation_created, payload)
        if settings_flags.duplicate_detection_enabled:
            background_tasks.add_task(duplicate_detection.maybe_detect_duplicates, payload)
    elif event == "message_created":
        background_tasks.add_task(
            escalation_replies.maybe_link_escalation_reply, payload
        )
        background_tasks.add_task(dept_suggestion.maybe_suggest_department, payload)
        # P1: record whether the case arrived inside business hours. Dispatched
        # here rather than on conversation_updated because the requirement is
        # about ARRIVAL, and conversation_updated fires on every label write.
        background_tasks.add_task(sync.maybe_stamp_business_hours, payload)
        # Stops the customer-update clock a dealer/PIC reply started. Here
        # rather than on conversation_updated because only the message stream
        # can tell an outgoing public reply from the private notes that carry
        # the dealer's answer and its AI draft.
        background_tasks.add_task(sync.maybe_stamp_customer_update, payload)
        # 4.39: a delivery-status notification means an escalation email never
        # arrived. The DSN lands in this same Email inbox, so it is read here
        # rather than needing a dedicated bounce mailbox.
        background_tasks.add_task(bounce_handler.maybe_handle_bounce, payload)
        # Task 33 (RFP 4.56-5): a human's first public reply after an AI
        # suggest-mode draft decides that draft's outcome. Reads only.
        if settings_flags.ai_draft_outcome_enabled:
            background_tasks.add_task(ai_draft_outcome.maybe_record_draft_outcome, payload)
        # RFP 4.20: private notes that transcribe voice notes and read
        # photos/videos/PDFs. Queued LAST (final review M4): Starlette runs a
        # request's background tasks one after another, and this one makes
        # backend/Gemini calls, so the cheap stamps above must not wait behind
        # it. The bot reply is a different webhook (/webhooks/chatwoot/bot)
        # and never waits on it.
        background_tasks.add_task(media_notes.maybe_post_media_notes, payload)
    elif event in _STATUS_ONLY_EVENTS:
        background_tasks.add_task(sync.record_conversation_status, payload)
        # Master and child cases: resolving a master resolves its children,
        # and a child that reopens is unlinked.
        if settings_flags.master_child_cases_enabled and payload.get("status") == "resolved":
            background_tasks.add_task(master_child.maybe_close_children, payload)
        if settings_flags.master_child_cases_enabled and payload.get("status") in (
            "open",
            "pending",
        ):
            background_tasks.add_task(master_child.maybe_unlink_reopened_child, payload)
        if settings_flags.lifecycle_enabled and payload.get("status") == "resolved":
            background_tasks.add_task(lifecycle.on_human_resolved, payload)
        # Task 33: a draft nobody replied with by resolve time was discarded.
        if settings_flags.ai_draft_outcome_enabled and payload.get("status") == "resolved":
            background_tasks.add_task(ai_draft_outcome.maybe_record_discarded_draft, payload)
    else:
        logger.info("chatwoot_webhook: unhandled event %r, ignoring", event)

    return {"ok": True}


@router.post("/webhooks/chatwoot/bot")
async def chatwoot_bot_webhook(request: Request, background_tasks: BackgroundTasks):
    """Agent-bot outgoing webhook: Chatwoot calls this (signed with the bot's
    own secret, not the account webhook secret) for events on conversations
    this bot is assigned to. Same verify -> dedupe -> 200-fast -> background
    shape as `/webhooks/chatwoot`; the AI decision-making happens entirely in
    the background task (`orchestrator.handle_bot_event`), never inline here.
    """
    settings = get_settings()
    body = await request.body()

    signature = request.headers.get("X-Chatwoot-Signature")
    timestamp = request.headers.get("X-Chatwoot-Timestamp")
    delivery_id = request.headers.get("X-Chatwoot-Delivery")

    if not verify_chatwoot_signature(
        settings.chatwoot_bot_secret, timestamp, body, signature
    ):
        raise HTTPException(status_code=401, detail="invalid signature")

    if not await claim_delivery(delivery_id, "chatwoot-bot"):
        logger.info(
            "chatwoot_bot_webhook: duplicate delivery %s, skipping", delivery_id
        )
        return {"ok": True}

    try:
        payload = json.loads(body) if body else {}
    except ValueError:
        logger.warning("chatwoot_bot_webhook: could not parse JSON body, skipping")
        return {"ok": True}

    background_tasks.add_task(orchestrator.handle_bot_event, payload)
    return {"ok": True}

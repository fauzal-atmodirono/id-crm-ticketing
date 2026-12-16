"""Conversation lifecycle state machine for the Proton process-flow SOP.

Layered on top of Chatwoot's pending/open/resolved status, this drives the
per-conversation flow: disclaimer on create → (scanner) idle warn → auto-close →
"is your case resolved? YES/NO" → rating survey → resolved. State lives in the
`conversation_lifecycle` table (app.services.lifecycle_store) and is mirrored to
a `lifecycle_state` Chatwoot custom attribute for agent visibility.

Everything here is fail-open: a downstream failure logs and returns, it never
raises out of the background task / scanner tick that called it. Message
templates default to the SOP verbatim text and are overridden by the proton
assistant persona messages where those exist.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime

from sqlalchemy.exc import SQLAlchemyError

from app.clients.deps import get_chatwoot_client, get_proton_config_client
from app.config import get_settings
from app.db.models import AiAction
from app.db.session import async_session_maker
from app.services import categorize, lifecycle_store

logger = logging.getLogger(__name__)

# Lifecycle states (see the design doc's state machine).
ACTIVE = "active"
IDLE_WARNED = "idle_warned"
AWAITING_RESOLUTION = "awaiting_resolution"
AWAITING_SURVEY = "awaiting_survey"
CLOSED = "closed"

# Marker stamped on every customer-facing lifecycle message (disclaimer, idle
# warn/close, resolution prompt, surveys). The brain-swap orchestrator reads it
# to tell these system notices apart from the bot's own conversational replies
# so they never mask the customer's turn (see orchestrator._latest_incoming_text).
_LIFECYCLE_MARKER = {"proton_lifecycle": True}

# SOP verbatim message defaults (overridable via proton persona messages).
DISCLAIMER_DEFAULT = (
    "DISCLAIMER: "
    "Our customer support chatbot uses artificial intelligence (AI) to assist "
    "you. Responses are generated automatically based on your input. We do not "
    "guarantee the accuracy, completeness or timeliness of the information "
    "provided. You are encouraged to verify the content independently. For "
    "specific concerns or complex issues, please contact our live agent for "
    "further assistance."
)
IDLE_WARNING_DEFAULT = "Your chat will close in {{minutes}} minutes if we do not hear from you."
IDLE_CLOSE_DEFAULT = "Closed due to inactivity."
RESOLUTION_PROMPT_DEFAULT = "Is your case resolved? Please reply YES or NO."
SURVEY_AI_DEFAULT = "Thank you. Please rate our AI assistant from 1 to 5."
SURVEY_AGENT_DEFAULT = "Thank you. Please rate our support agent from 1 to 5."
THANKS_DEFAULT = "Thank you for your feedback!"
ASSIGN_AGENT_DEFAULT = "Thank you. We will assign an agent to assist you further."


def _created_by_ai_handoff(payload: dict) -> bool:
    """True when the backend stamped this conversation as an AI escalation/handoff.

    The backend ChatwootAdapter sets ``additional_attributes.ai_handoff`` when it
    creates a Chatwoot conversation to hand a chat to a human. Such a conversation
    is not a fresh customer contact — the customer already saw the AI disclaimer on
    the bot's first reply — so re-posting the disclaimer here would surface as the
    human agent's opening message on the customer's screen.
    """
    attrs = payload.get("additional_attributes")
    return bool(isinstance(attrs, dict) and attrs.get("ai_handoff"))


# Prefix of the backend phone bridge's session ids (`phone-<CallSid>`).
_PHONE_SESSION_PREFIX = "phone-"


def is_phone_call_conversation(conv: object) -> bool:
    """True when this conversation holds a phone call made through the backend
    phone bridge (Twilio Media Streams + Gemini Live).

    The caller is on the phone, never in a chat window, so the chat lifecycle
    (AI disclaimer, idle warning/close, resolution prompt, rating surveys) has
    nobody to talk to: posted into the call's conversation it only reads, to
    the agent working the case, like messages the customer was sent. Three
    markers, any one is enough, most reliable first:

      - ``additional_attributes.session_id`` = ``phone-<CallSid>``: stamped by
        the backend ChatwootAdapter in the create body of every phone-call
        conversation, so it is already on the ``conversation_created`` payload.
        (Before 2026-11-09 it was stamped only when the caller's number was
        known, which is why the calls seen live had EMPTY attributes.)
      - ``custom_attributes.external_id`` = ``phone-<CallSid>``: written by the
        bridge when the call ends -- covers call conversations created before
        the stamp above existed, on their resolve event.
      - ``custom_attributes.caller_phone_source``: written by the caller-context
        feature on a call whose caller was identified.
    """
    if not isinstance(conv, dict):
        return False
    add = conv.get("additional_attributes")
    if isinstance(add, dict) and str(add.get("session_id") or "").startswith(
        _PHONE_SESSION_PREFIX
    ):
        return True
    custom = conv.get("custom_attributes")
    if isinstance(custom, dict):
        if str(custom.get("external_id") or "").startswith(_PHONE_SESSION_PREFIX):
            return True
        if custom.get("caller_phone_source"):
            return True
    return False


def _is_escalation_reply(payload: dict) -> bool:
    """True when this brand-new conversation is really an emailed reply to an
    escalation we sent, not a fresh customer enquiry.

    A dealer's or PIC's reply comes back through the ordinary Email inbox, so
    Chatwoot files it as a new conversation and this handler would answer it
    with the customer-facing "Dear Customer" SOP acknowledgement (business
    hours, the call-centre number) -- boilerplate that makes no sense in an
    external dealer's mailbox. The escalation mail carries a correlation token
    (`…+case<id>@…` in Reply-To, `[CASE-<id>]` in the subject) that the reply
    quotes back, which is the only thing distinguishing the two.

    Two independent signals, because neither alone is reliable here:

      - the conversation's own `additional_attributes.mail_subject`, which
        Chatwoot writes when it creates the conversation from the inbound
        mail, so it is always populated by the time this event fires. Every
        internal (PIC/dealer) escalation mail carries the `[CASE-n]` subject
        tag -- see the backend EscalationNotifier._case_tag -- which is
        exactly the mail whose reply must not be answered with customer
        boilerplate.
      - the payload's `messages` array, which additionally catches the
        plus-addressed `…+case<id>@…` Reply-To. That covers the customer ack
        (deliberately sent with no visible subject tag), but the array holds
        the conversation's last message at *dispatch* time and an inbound
        email's message row is written just after the conversation's, so it
        can legitimately be empty on this event. It is a bonus signal, never
        the only one.

    Fail-open in the direction that matters: any missing/odd payload shape
    means "no evidence this is a reply", so a genuine first-contact customer
    email still gets its acknowledgement.
    """
    # Imported here, not at module scope: escalation_replies imports this
    # module for its lifecycle constants, and a top-level import both ways
    # would be a cycle. `extract_case_id` is a pure function, so a local
    # import costs nothing but the lookup.
    from app.services.escalation_replies import extract_case_id

    candidates: list[dict] = []

    subject = (payload.get("additional_attributes") or {}).get("mail_subject")
    if isinstance(subject, str) and subject:
        candidates.append({"content_attributes": {"email": {"subject": subject}}})

    messages = payload.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict):
                continue
            # Only an inbound message can carry a token someone replied to; a
            # message with no message_type at all is treated as inbound, since
            # a new conversation's first message always is.
            if message.get("message_type") not in (None, 0, "incoming"):
                continue
            candidates.append(message)

    try:
        return any(extract_case_id(c) is not None for c in candidates)
    except Exception:  # pragma: no cover - extract_case_id is total
        logger.debug("lifecycle: case-token check failed", exc_info=True)
        return False


def _resolve_message(messages: dict | None, key: str, default: str) -> str:
    """Operator override if present and non-empty, else the hard-coded default."""
    if messages:
        val = messages.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return default


def _resolve_lifecycle_message(
    timing: dict | None, msgs: dict | None, key: str, default: str
) -> str:
    """Per-inbox override -> persona message -> SOP default. The per-inbox store
    key is f"{key}_message"; `key` is the persona key (e.g. "idle_close")."""
    per = (timing or {}).get(f"{key}_message")
    if isinstance(per, str) and per.strip():
        return per
    return _resolve_message(msgs, key, default)


def render_idle_warning(text: str, minutes: int) -> str:
    """Replace the {{minutes}} token with the effective close-grace value.
    A message without the token is returned unchanged (backward compatible)."""
    if minutes <= 0:
        # Zero grace (out-of-hours default): "in 0 minutes" reads as a bug.
        return (
            text.replace("in {{minutes}} minutes", "shortly")
            .replace("in {{minutes}} minute", "shortly")
            .replace("{{minutes}} minutes", "shortly")
            .replace("{{minutes}}", "shortly")
        )
    return text.replace("{{minutes}}", str(minutes))


async def _fetch_assistant_messages(inbox_id: int | None) -> dict | None:
    """Fetch operator-configured assistant messages for inbox_id, fail-open to None."""
    proton = get_proton_config_client()
    if proton is None or inbox_id is None:
        return None
    try:
        return await proton.get_assistant_messages(inbox_id)
    except Exception:
        logger.debug(
            "lifecycle: could not fetch assistant messages for inbox %s", inbox_id,
            exc_info=True,
        )
        return None


async def _fetch_lifecycle_timing(inbox_id: int | None) -> dict | None:
    """Fetch per-inbox lifecycle timing overrides for inbox_id, fail-open to None."""
    proton = get_proton_config_client()
    if proton is None or inbox_id is None:
        return None
    try:
        return await proton.get_assistant_lifecycle_timing(inbox_id)
    except Exception:
        logger.debug(
            "lifecycle: could not fetch lifecycle timing for inbox %s", inbox_id,
            exc_info=True,
        )
        return None


async def _mirror_state(conversation_id: int, state: str) -> None:
    """Best-effort mirror of the lifecycle state into a Chatwoot custom
    attribute for agent visibility. Never raises."""
    try:
        chatwoot = get_chatwoot_client()
        await chatwoot.set_custom_attributes(
            conversation_id, {"lifecycle_state": state}
        )
    except Exception:
        logger.debug(
            "lifecycle: could not mirror state for conversation %s", conversation_id,
            exc_info=True,
        )


async def _welcome_text(inbox_id: int | None) -> str:
    """Persona welcome_message if configured, else the SOP disclaimer."""
    proton = get_proton_config_client()
    if proton is not None and inbox_id is not None:
        try:
            msgs = await proton.get_assistant_messages(inbox_id)
            if msgs and msgs.get("welcome"):
                return msgs["welcome"]
        except Exception:
            logger.debug("lifecycle: could not fetch welcome message", exc_info=True)
    return DISCLAIMER_DEFAULT


async def _inbox_channel(inbox_id: int | None) -> str | None:
    """Resolve the inbox channel_type (e.g. 'Channel::Email'), fail-open None."""
    if inbox_id is None:
        return None
    try:
        inbox = await get_chatwoot_client().get_inbox(inbox_id)
        return inbox.get("channel_type")
    except Exception:
        logger.warning(
            "lifecycle: could not resolve channel for inbox %s; defaulting to chat/disclaimer path",
            inbox_id,
            exc_info=True,
        )
        return None


async def on_conversation_created(payload: dict) -> None:
    """Seed the lifecycle row ACTIVE and post the AI disclaimer/welcome once.

    Called as a background task from the Chatwoot webhook `conversation_created`
    event. Fail-open: any missing field or downstream error logs and returns.
    """
    conversation_id = payload.get("id")
    if conversation_id is None:
        logger.info("lifecycle: conversation_created without id, skipping")
        return

    channel = payload.get("channel")
    inbox_id = payload.get("inbox_id")

    try:
        await lifecycle_store.seed_active(conversation_id, channel=channel)
    except Exception:
        logger.exception(
            "lifecycle: failed to seed active row for conversation %s",
            conversation_id,
        )
        return
    await _mirror_state(conversation_id, ACTIVE)

    # A phone call's conversation (see `is_phone_call_conversation`): no
    # disclaimer, and CLOSED straight away so the scanner never idle-warns it
    # and the resolve hook never sends it a rating survey -- their payloads
    # need not carry the marker for that to hold.
    if is_phone_call_conversation(payload):
        logger.info(
            "lifecycle: conversation %s is a phone call; no chat lifecycle", conversation_id
        )
        await _close_quietly(conversation_id)
        return

    # AI escalation/handoff conversations are created by the backend when a chat is
    # handed to a human. The disclaimer belongs on the bot's first reply (shown in
    # the customer UI), not here — posting it would arrive as the human agent's
    # opening message. Seed/track the conversation, but post no greeting.
    if _created_by_ai_handoff(payload):
        logger.info(
            "lifecycle: conversation %s created by AI handoff; skipping greeting",
            conversation_id,
        )
        return

    settings = get_settings()
    channel_type = await _inbox_channel(inbox_id)

    # Email inbox: post the SOP once-per-thread auto-acknowledgement instead of
    # the AI disclaimer. Dedup is structural — conversation_created fires once
    # per conversation and seed_active only acts on a new row, so thread replies
    # and agent replies never re-trigger.
    # When email_autoack is disabled, post nothing and return — the AI disclaimer
    # text is wrong for an email thread, so we never fall through to it here.
    if channel_type == "Channel::Email":
        if not settings.email_autoack_enabled:
            return
        # A dealer/PIC (or the customer) replying to an escalation mail is not
        # a new enquiry — see `_is_escalation_reply`. The conversation is still
        # seeded and tracked above; only the customer-facing greeting is
        # suppressed. `escalation_replies` closes and resolves this throwaway
        # conversation shortly afterwards.
        if _is_escalation_reply(payload):
            logger.info(
                "lifecycle: conversation %s is an escalation reply; skipping auto-ack",
                conversation_id,
            )
            return
        # Operator-edited template (tenant store) wins over the env default;
        # an unset/blank store value is not a signal to send nothing, it just
        # means "not configured" — fall back to env, same as every other
        # store-backed override in this module.
        text = settings.email_autoack_template
        proton = get_proton_config_client()
        if proton is not None:
            try:
                stored = await proton.get_email_autoack_template()
            except Exception:
                stored = None
            if stored:
                text = stored
        if not text:
            logger.warning(
                "lifecycle: email_autoack_enabled but template is empty for conversation %s; nothing posted",
                conversation_id,
            )
    else:
        if not settings.lifecycle_disclaimer_enabled:
            return
        text = await _welcome_text(inbox_id)

    if not text:
        return
    try:
        await get_chatwoot_client().create_message(
            conversation_id, text, private=False, content_attributes=_LIFECYCLE_MARKER
        )
    except Exception:
        logger.exception(
            "lifecycle: failed to post disclaimer/auto-ack for conversation %s",
            conversation_id,
        )


_YES_TOKENS = {"yes", "y", "ya", "yeah", "yep", "resolved", "ok", "okay", "sudah"}
_NO_TOKENS = {"no", "n", "nope", "not", "unresolved", "belum", "tidak"}


def parse_yes_no(text: str) -> bool | None:
    tokens = {t.strip(".,!?") for t in (text or "").lower().split()}
    if tokens & _YES_TOKENS:
        return True
    if tokens & _NO_TOKENS:
        return False
    return None


def parse_rating(text: str) -> int | None:
    for token in (text or "").replace("/", " ").split():
        cleaned = token.strip(".,!?")
        if cleaned.isdigit():
            value = int(cleaned)
            if 1 <= value <= 5:
                return value
    return None


async def _record_survey(
    conversation_id: int, variant: str, score: int | None, raw: str
) -> None:
    """Log the survey result to ai_actions (reuses the existing audit table).
    Fail-open: a DB blip must not break the flow."""
    output = str(score) if score is not None else json.dumps({"unparsed": raw})
    try:
        async with async_session_maker() as session:
            session.add(
                AiAction(
                    conversation_ref=f"chatwoot:{conversation_id}",
                    decision=f"survey_{variant}",
                    model="lifecycle",
                    output=output,
                )
            )
            await session.commit()
    except SQLAlchemyError:
        logger.exception(
            "lifecycle: failed to record survey for conversation %s", conversation_id
        )


async def _close_quietly(conversation_id: int) -> None:
    """Mark the lifecycle finished without posting anything. Fail-open."""
    try:
        await lifecycle_store.transition(conversation_id, CLOSED)
    except Exception:
        logger.exception("lifecycle: failed to close conversation %s", conversation_id)
        return
    await _mirror_state(conversation_id, CLOSED)


async def _post(conversation_id: int, text: str) -> None:
    """Post a public message, swallowing transient errors."""
    try:
        chatwoot = get_chatwoot_client()
        await chatwoot.create_message(
            conversation_id, text, private=False, content_attributes=_LIFECYCLE_MARKER
        )
    except Exception:
        logger.exception("lifecycle: failed to post message to %s", conversation_id)


async def _resolve(conversation_id: int) -> None:
    try:
        chatwoot = get_chatwoot_client()
        await chatwoot.toggle_status(conversation_id, "resolved")
    except Exception:
        logger.exception("lifecycle: failed to resolve conversation %s", conversation_id)


async def _reopen(conversation_id: int) -> None:
    try:
        chatwoot = get_chatwoot_client()
        await chatwoot.toggle_status(conversation_id, "open")
    except Exception:
        logger.exception("lifecycle: failed to reopen conversation %s", conversation_id)


async def abandon_survey(conversation_id: int) -> None:
    """The customer wrote something that is not a 1-5 rating while a survey
    was waiting: they are back with a new enquiry, not answering it. End the
    survey without recording a response (it was never answered) and hand the
    conversation back to the bot's lifecycle (ACTIVE), so the idle warn/close
    and resolution prompts run for the new enquiry."""
    logger.info(
        "lifecycle: survey abandoned for conversation %s (new message, no rating)",
        conversation_id,
    )
    await lifecycle_store.transition(conversation_id, ACTIVE)
    await _mirror_state(conversation_id, ACTIVE)


async def handle_lifecycle_reply(
    conversation_id: int,
    text: str,
    state: str,
    inbox_id: int | None = None,
) -> None:
    """Route a customer reply for a conversation mid-lifecycle. Called from the
    orchestrator's pre-check (before its pending-only filter) so it fires even
    on open/resolved conversations."""
    settings = get_settings()
    msgs = await _fetch_assistant_messages(inbox_id)
    timing = await _fetch_lifecycle_timing(inbox_id)

    if state == AWAITING_RESOLUTION:
        answer = parse_yes_no(text)
        if answer is False or answer is None:
            # Not resolved (or unclear → err toward a human): reopen for an agent.
            await _post(
                conversation_id,
                _resolve_lifecycle_message(timing, msgs, "assign_agent", ASSIGN_AGENT_DEFAULT),
            )
            await _reopen(conversation_id)
            await lifecycle_store.transition(conversation_id, CLOSED)
            await _mirror_state(conversation_id, CLOSED)
            return
        # answer is True → resolved by the bot.
        if settings.lifecycle_survey_enabled:
            await _post(
                conversation_id,
                _resolve_lifecycle_message(timing, msgs, "survey_ai", SURVEY_AI_DEFAULT),
            )
            await lifecycle_store.transition(
                conversation_id, AWAITING_SURVEY, survey_variant="ai"
            )
            await _mirror_state(conversation_id, AWAITING_SURVEY)
        else:
            await lifecycle_store.transition(conversation_id, CLOSED)
            await _mirror_state(conversation_id, CLOSED)
            await categorize.maybe_categorize(conversation_id)
            await _resolve(conversation_id)
        return

    if state == AWAITING_SURVEY:
        row = await lifecycle_store.get_row(conversation_id)
        variant = row.survey_variant if row is not None else "ai"
        score = parse_rating(text)
        await _record_survey(conversation_id, variant or "ai", score, text)
        await _post(
            conversation_id,
            _resolve_lifecycle_message(timing, msgs, "thanks", THANKS_DEFAULT),
        )
        # CLOSED is set BEFORE resolving so the resulting status webhook sees a
        # terminal lifecycle and on_human_resolved skips (no double survey).
        await lifecycle_store.transition(conversation_id, CLOSED)
        await _mirror_state(conversation_id, CLOSED)
        await categorize.maybe_categorize(conversation_id)
        await _resolve(conversation_id)
        return


_SOCIAL_CHANNELS = ("Channel::FacebookPage", "Channel::Instagram")


def _to_epoch(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
            except ValueError:
                return None
    return None


def _newest_incoming(messages) -> float | None:
    incoming: list[float] = []
    for m in messages if isinstance(messages, list) else []:
        if not isinstance(m, dict) or m.get("message_type") not in (0, "incoming"):
            continue
        t = _to_epoch(m.get("created_at"))
        if t is not None:
            incoming.append(t)
    return max(incoming) if incoming else None


async def _last_customer_time(payload: dict, conversation_id: int) -> tuple[float | None, str | None]:
    """Epoch of the customer's newest incoming message, plus a note on a failed fetch.

    The webhook carries only the conversation's LAST message, usually the
    agent's own reply, and last_activity_at is bumped by agent activity. So when
    the payload holds no incoming message, read the real history; only then fall
    back to last_activity_at (fail-open)."""
    found = _newest_incoming(payload.get("messages"))
    if found is not None:
        return found, None
    note = None
    try:
        data = await get_chatwoot_client().get_messages(conversation_id)
        if isinstance(data, dict):
            data = data.get("payload")
        found = _newest_incoming(data)
        if found is not None:
            return found, None
    except Exception:
        note = "fetch_failed"
        logger.warning(
            "lifecycle: could not fetch messages for conversation %s (reason=fetch_failed)",
            conversation_id,
        )
    return _to_epoch(payload.get("last_activity_at")), note


async def on_human_resolved(payload: dict) -> None:
    """When a human resolves a conversation, post the agent-performance survey.

    Skipped when the lifecycle already ended (CLOSED) or is mid-survey — this is
    what prevents the bot's own survey-complete resolve from re-triggering a
    survey. Fail-open."""
    settings = get_settings()
    if not settings.lifecycle_survey_enabled:
        return
    conversation_id = payload.get("id")
    if conversation_id is None or payload.get("status") != "resolved":
        return
    if is_phone_call_conversation(payload):
        # Nobody to ask: the caller rated the call (or not) on the call itself.
        await _close_quietly(conversation_id)
        return
    # A child case closes with its master (master_child.py): the customer was
    # served on the master, so a survey here would rate a case nobody worked.
    from app.services.master_child import is_child  # lazy: it imports this module

    if is_child(payload):
        await _close_quietly(conversation_id)
        return

    try:
        state = await lifecycle_store.get_state(conversation_id)
    except Exception:
        logger.exception(
            "lifecycle: failed to read state for conversation %s in on_human_resolved",
            conversation_id,
        )
        return
    if state in (CLOSED, AWAITING_SURVEY, AWAITING_RESOLUTION):
        return  # lifecycle already owns the ending

    inbox_id: int | None = payload.get("inbox_id")
    channel_type = await _inbox_channel(inbox_id)
    if channel_type in _SOCIAL_CHANNELS:
        last, _ = await _last_customer_time(payload, conversation_id)
        window = settings.lifecycle_social_window_hours * 3600
        reason = None
        if last is None:
            reason = "no_incoming_time"
        elif time.time() - last >= window:
            reason = "outside_window"
        if reason:
            # Meta rejects a send outside its reply window (or one we cannot
            # prove is inside it): drop only the survey and end the lifecycle.
            logger.info(
                "lifecycle_survey_skipped_outside_social_window conversation=%s channel=%s reason=%s",
                conversation_id,
                channel_type,
                reason,
            )
            await _close_quietly(conversation_id)
            return
    msgs = await _fetch_assistant_messages(inbox_id)
    timing = await _fetch_lifecycle_timing(inbox_id)
    await _post(
        conversation_id,
        _resolve_lifecycle_message(timing, msgs, "survey_agent", SURVEY_AGENT_DEFAULT),
    )
    try:
        await lifecycle_store.transition(
            conversation_id, AWAITING_SURVEY, survey_variant="agent"
        )
    except Exception:
        logger.exception(
            "lifecycle: failed to transition conversation %s to AWAITING_SURVEY",
            conversation_id,
        )
        return
    await _mirror_state(conversation_id, AWAITING_SURVEY)

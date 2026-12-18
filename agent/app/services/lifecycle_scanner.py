"""Periodic scanner that drives idle → warn → auto-close transitions.

The agent service is otherwise webhook-only; this adds one asyncio loop
(started from the app lifespan when LIFECYCLE_ENABLED) that ticks every
`lifecycle_scan_interval_seconds` over pending + open conversations. For each
chat-like, bot-phase (unassigned) conversation it computes idle time from
Chatwoot's `last_activity_at` and applies the next transition. Idempotent: the
transition only fires from the matching current state, so a re-scan can't
double-post. Fail-open: any per-conversation error is logged and skipped.

Email is excluded (async by nature; the SOP email flow has no idle-close).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from app.clients.deps import get_chatwoot_client
from app.config import get_settings
from app.services import business_hours, categorize, lifecycle, lifecycle_store

logger = logging.getLogger(__name__)

_SKIP_CHANNELS = {"Channel::Email"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def decide_idle_action(
    state: str,
    idle_minutes: float,
    state_age_minutes: float,
    warn_after: float,
    close_after: float,
    confirm_after: float,
    grace_after: float | None = None,
    replied_since_warning: bool = False,
) -> str | None:
    if state == lifecycle.ACTIVE and idle_minutes >= warn_after:
        return "warn"
    if state == lifecycle.IDLE_WARNED:
        if idle_minutes >= close_after:
            return "close"
        # The warning is itself a message, so Chatwoot's last_activity_at is
        # reset when it is posted and `idle >= warn+grace` alone only fires
        # warn+grace minutes AFTER the warning (~16 min live for a promised 5).
        # Measure the promised grace from the warning (state age) instead, so
        # the close lands within one sweep of warn+grace.
        # Only when the customer stayed silent: if the bot webhook reset to
        # ACTIVE was missed, a customer who did reply must not be closed.
        if (
            grace_after is not None
            and state_age_minutes >= grace_after
            and not replied_since_warning
        ):
            return "close"
    if state in (lifecycle.AWAITING_RESOLUTION, lifecycle.AWAITING_SURVEY):
        if state_age_minutes >= confirm_after:
            # Both states time out to a silent close. For AWAITING_SURVEY this
            # means the customer didn't rate in time → close without recording
            # a survey score, by design (no rating is better than a stale one).
            return "resolve_timeout"
    return None


# Posting the warning bumps last_activity_at a moment before the state row is
# stamped; activity later than warned_at + this is a real customer message.
_WARN_REPLY_TOLERANCE_SECONDS = 30


def _replied_since_warning(row, conv: dict) -> bool:
    """True when Chatwoot saw activity after the warning we posted (a customer
    reply). Fail-safe towards NOT closing when the timestamps say so; with no
    row/timestamps there is nothing to compare, so assume no reply."""
    if row is None:
        return False
    warned_at = row.warned_at or row.state_changed_at
    last = conv.get("last_activity_at")
    if warned_at is None or not last:
        return False
    if warned_at.tzinfo is None:
        warned_at = warned_at.replace(tzinfo=timezone.utc)
    return float(last) > warned_at.timestamp() + _WARN_REPLY_TOLERANCE_SECONDS


def _returned_to_bot_after_close(row, conv: dict) -> bool:
    """True when a CLOSED conversation is the bot's again with something new.

    Only `pending` counts: Chatwoot moves a resolved conversation on a bot
    inbox to `pending` when the customer writes again. An `open` CLOSED
    conversation is waiting for a human (e.g. the customer answered NO to the
    resolution prompt) and must not be idle-warned and closed in the queue.
    New activity is required too, so a close whose resolve call failed (still
    `pending`, nothing since) cannot restart the warn/close cycle.
    """
    if conv.get("status") != "pending":
        return False
    closed_at = row.state_changed_at
    last = conv.get("last_activity_at")
    if closed_at is None or not last:
        return False
    if closed_at.tzinfo is None:
        closed_at = closed_at.replace(tzinfo=timezone.utc)
    return float(last) > closed_at.timestamp() + _WARN_REPLY_TOLERANCE_SECONDS


def _payload_list(raw) -> list:
    if isinstance(raw, dict):
        data = raw.get("data")
        if isinstance(data, dict) and isinstance(data.get("payload"), list):
            return data["payload"]
        if isinstance(raw.get("payload"), list):
            return raw["payload"]
    return raw if isinstance(raw, list) else []


def _minutes_since(epoch_seconds, now: datetime) -> float | None:
    if not epoch_seconds:
        return None
    return (now.timestamp() - float(epoch_seconds)) / 60.0


# Chatwoot pages conversation lists (25 per page, newest activity first), so
# reading only page 1 silently skipped the STALEST conversations -- exactly the
# ones the idle close and the stale-handoff resolve exist for. Read until an
# empty page; the cap only bounds a runaway (40 x 25 = 1000 per status).
_MAX_PAGES = 40


async def _list_all_pages(chatwoot, status: str) -> list:
    """Every `status` conversation across all pages. A failed page keeps what
    was already read (logged), so one bad request never empties the scan."""
    out: list = []
    for page in range(1, _MAX_PAGES + 1):
        try:
            batch = _payload_list(
                await chatwoot.list_conversations(
                    status=status, assignee_type="all", page=page
                )
            )
        except Exception:
            logger.exception(
                "lifecycle_scanner: failed to list %s conversations (page %s)", status, page
            )
            break
        if not batch:
            break
        for conv in batch:
            # The listed status is authoritative for this tick; the CLOSED
            # reset below needs it even if the payload omits the field.
            if isinstance(conv, dict):
                conv.setdefault("status", status)
        out += batch
    else:
        logger.warning(
            "lifecycle_scanner: %s conversations exceed %s pages; the rest are not scanned",
            status, _MAX_PAGES,
        )
    return out


async def scan_once() -> None:
    settings = get_settings()
    chatwoot = get_chatwoot_client()
    now = _now()
    inbox_cache: dict[int, dict] = {}

    conversations: list = []
    # `pending` means "the bot owns this". Where that bot is a third party
    # (aeon360), our idle warning is an outgoing message from a user, which
    # reads to it as a human takeover — it cancels the AI mid-sentence and
    # flips the conversation to `open`. Sweeping only `open` leaves the bot's
    # conversations alone and still auto-closes the human-owned ones.
    statuses = ("open",) if settings.lifecycle_skip_pending else ("pending", "open")
    for status in statuses:
        conversations += await _list_all_pages(chatwoot, status)

    for conv in conversations:
        try:
            await _process_one(conv, settings, chatwoot, now, inbox_cache)
        except Exception:
            logger.exception(
                "lifecycle_scanner: failed processing conversation %s",
                conv.get("id") if isinstance(conv, dict) else conv,
            )


async def _get_inbox(chatwoot, inbox_id, cache: dict) -> dict:
    if inbox_id not in cache:
        cache[inbox_id] = await chatwoot.get_inbox(inbox_id)
    return cache[inbox_id]


async def _process_one(conv, settings, chatwoot, now, inbox_cache) -> None:
    if not isinstance(conv, dict):
        return
    # Historical imports carry `imported_case_id` and backdated timestamps
    # (often months or years old); never warn, auto-close, or survey them.
    custom_attrs = conv.get("custom_attributes") or {}
    if isinstance(custom_attrs, dict) and custom_attrs.get("imported_case_id"):
        return
    conversation_id = conv.get("id")
    inbox_id = conv.get("inbox_id")
    if conversation_id is None or inbox_id is None:
        return

    inbox = await _get_inbox(chatwoot, inbox_id, inbox_cache)
    channel = inbox.get("channel_type")
    if channel in _SKIP_CHANNELS:
        return

    # Assigned (handed-off) conversations belong to a human — the bot idle
    # warn/close flow does not run on them. But an abandoned handoff must not
    # dead-end (the customer's later messages funnel into the still-open thread
    # while the bot stays silent), so after a longer idle SLA we silently
    # auto-resolve it. Gated: 0 disables → assigned conversations left untouched
    # (today's behavior). Email is already excluded above.
    #
    # A phone call never gets it: each call is its own conversation, so
    # resolving one hands nothing back to the AI, and an assigned call can be an
    # L2 callback task that must stay queued until someone rings back.
    if lifecycle.is_phone_call_conversation(conv):
        return
    if (conv.get("meta") or {}).get("assignee"):
        timing = await lifecycle._fetch_lifecycle_timing(inbox_id) or {}
        await _maybe_resolve_stale_handoff(conv, settings, now, timing)
        return

    # Open + unassigned conversations on our own bot tenants have been handed off
    # to the human queue and are waiting for an agent to attend — never warn or
    # auto-close the customer for inactivity while they wait for a human agent.
    if not settings.lifecycle_skip_pending and conv.get("status") == "open":
        return

    row = await lifecycle_store.get_row(conversation_id)
    if row is None:
        await lifecycle_store.seed_active(conversation_id, channel=channel)
        state = lifecycle.ACTIVE
        state_changed_at = now
    else:
        state = row.state
        state_changed_at = row.state_changed_at
    if state == lifecycle.CLOSED:
        if not _returned_to_bot_after_close(row, conv):
            return
        # WhatsApp reuses one conversation per contact: a customer coming back
        # after we closed it is a new chat for the bot, so the idle flow
        # starts over instead of skipping this conversation forever.
        await lifecycle_store.transition(conversation_id, lifecycle.ACTIVE)
        await lifecycle._mirror_state(conversation_id, lifecycle.ACTIVE)
        state = lifecycle.ACTIVE
        state_changed_at = now

    idle = _minutes_since(conv.get("last_activity_at"), now)
    if idle is None:
        return
    # state_changed_at from sqlite may be tz-naive; normalize to UTC.
    if state_changed_at.tzinfo is None:
        state_changed_at = state_changed_at.replace(tzinfo=timezone.utc)
    state_age = (now - state_changed_at).total_seconds() / 60.0

    in_hours = business_hours.is_within_business_hours(inbox, now)

    # Per-inbox overrides (fail-open): a value present (incl. 0) wins over the
    # env default; None/absent inherits the global default so behavior with no
    # stored timing is byte-identical to before.
    timing = await lifecycle._fetch_lifecycle_timing(inbox_id) or {}
    if timing.get("inactivity_enabled") is False:
        return  # inactivity & auto-close disabled for this inbox

    def _pick(key: str, default: int) -> int:
        v = timing.get(key)
        return v if isinstance(v, int) and not isinstance(v, bool) else default

    warn_after = _pick("idle_warn_minutes", settings.lifecycle_idle_warn_minutes)
    grace = (
        _pick("idle_close_grace_minutes", settings.lifecycle_idle_close_grace_minutes)
        if in_hours
        else _pick(
            "idle_close_out_of_hours_grace_minutes",
            settings.lifecycle_idle_close_out_of_hours_grace_minutes,
        )
    )
    close_after = warn_after + grace
    confirm_after = _pick("confirm_grace_minutes", settings.lifecycle_confirm_grace_minutes)

    action = decide_idle_action(
        state, idle, state_age, warn_after, close_after, confirm_after,
        grace_after=grace,
        replied_since_warning=_replied_since_warning(row, conv),
    )
    if action is None:
        return

    msgs = await lifecycle._fetch_assistant_messages(inbox_id)

    if action == "warn":
        warning = lifecycle._resolve_lifecycle_message(
            timing, msgs, "idle_warning", lifecycle.IDLE_WARNING_DEFAULT
        )
        await lifecycle._post(
            conversation_id, lifecycle.render_idle_warning(warning, grace)
        )
        # Stamp AFTER the post, with a fresh clock: `now` is the sweep start, and
        # on a slow sweep the post (which bumps last_activity_at) can land well
        # past it, which _replied_since_warning would misread as a customer reply.
        await lifecycle_store.transition(
            conversation_id, lifecycle.IDLE_WARNED, warned_at=_now()
        )
        await lifecycle._mirror_state(conversation_id, lifecycle.IDLE_WARNED)
    elif action == "close":
        await lifecycle._post(
            conversation_id,
            lifecycle._resolve_lifecycle_message(timing, msgs, "idle_close", lifecycle.IDLE_CLOSE_DEFAULT),
        )
        await lifecycle._post(
            conversation_id,
            lifecycle._resolve_lifecycle_message(timing, msgs, "resolution_prompt", lifecycle.RESOLUTION_PROMPT_DEFAULT),
        )
        await lifecycle_store.transition(conversation_id, lifecycle.AWAITING_RESOLUTION)
        await lifecycle._mirror_state(conversation_id, lifecycle.AWAITING_RESOLUTION)
    elif action == "resolve_timeout":
        await lifecycle_store.transition(conversation_id, lifecycle.CLOSED)
        await lifecycle._mirror_state(conversation_id, lifecycle.CLOSED)
        await categorize.maybe_categorize(conversation_id)
        await lifecycle._resolve(conversation_id)


async def _maybe_resolve_stale_handoff(
    conv: dict, settings, now: datetime, timing: dict | None = None
) -> None:
    """Silently auto-resolve a handed-off (assigned) conversation idle past
    ``lifecycle_assigned_idle_resolve_minutes`` so an abandoned handoff self-clears.
    Resolving hands the conversation back to the AI: Chatwoot moves a resolved
    conversation on a bot inbox to `pending` on the customer's next message.

    The inbox's own ``assigned_idle_resolve_minutes`` (CRM → Inbox → Business
    Hours) wins over the env value when set, 0 included (0 = never for that
    inbox); unset inherits the env value.

    No-op when the SLA is 0/disabled or the conversation isn't idle enough. Sets
    CLOSED before resolving so the resulting resolved webhook's survey
    (``lifecycle.on_human_resolved``) is suppressed — no human actually handled
    it, so an agent-rating survey would be wrong. Idle is measured from
    ``last_activity_at`` (any message, agent or customer, resets it), so this only
    fires when both sides have gone quiet.
    """
    override = (timing or {}).get("assigned_idle_resolve_minutes")
    minutes = (
        override
        if isinstance(override, int) and not isinstance(override, bool)
        else settings.lifecycle_assigned_idle_resolve_minutes
    )
    if minutes <= 0:
        return
    conversation_id = conv.get("id")
    idle = _minutes_since(conv.get("last_activity_at"), now)
    if idle is None or idle < minutes:
        return
    # No "already CLOSED, skip" guard: a conversation listed as open/pending is
    # not resolved, whatever its lifecycle row says. That guard excluded every
    # conversation an agent reopened after a past close (proton conv 108: CLOSED
    # since 13 Aug, reopened 26 Nov, never handed back). Phone calls, which are
    # CLOSED at creation, are excluded by the caller instead. A resolve that
    # failed is simply retried next tick.
    await lifecycle_store.transition(conversation_id, lifecycle.CLOSED)
    await lifecycle._mirror_state(conversation_id, lifecycle.CLOSED)
    await lifecycle._resolve(conversation_id)


async def run_scanner() -> None:
    settings = get_settings()
    logger.info("lifecycle_scanner: started (interval=%ss)", settings.lifecycle_scan_interval_seconds)
    while True:
        try:
            await scan_once()
        except Exception:
            logger.exception("lifecycle_scanner: scan tick failed")
        await asyncio.sleep(settings.lifecycle_scan_interval_seconds)

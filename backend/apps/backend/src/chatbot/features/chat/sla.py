"""SLA-timer escalation engine for PROTON on Chatwoot.

PROTON migrated off Zendesk (which fires SLA triggers natively) to Chatwoot,
which has NO server-side SLA engine. This module replaces that missing capability
with an in-app APScheduler job that periodically scans the Chatwoot conversations
and fires SLA breaches INTERNALLY, recording each as an append-only transition on
the case ``AuditLogPort`` (and optionally alerting the PIC over WhatsApp/Twilio).

Two breaches are detected:

* ``SLA_BREACH_NO_RESPONSE`` — a conversation still ``open`` with no first agent
  reply, older than the response threshold.
* ``SLA_BREACH_UNRESOLVED`` — a conversation not yet ``resolved``, older than the
  resolution threshold.

Source of truth
    The live Chatwoot conversations list (``metrics.sync.fetch_conversations``,
    scoped to ``chatwoot_inbox_id``). Age is derived from the conversation's
    ``created_at`` (unix epoch seconds). "Has a first agent response" is derived
    from the conversation itself: Chatwoot surfaces ``first_reply_created_at`` once
    an agent replies (mirrors ``metrics.mapping``), so an ``open`` conversation
    with that field unset and no ``FIRST_RESPONSE`` audit entry counts as
    un-responded.

Thresholds
    Per-conversation ``sla_minutes`` (from the ``sla_<int>`` label or the
    ``custom_attributes.sla_minutes`` value written at escalation time) is
    preferred for the RESOLUTION threshold when present; otherwise the global
    ``sla_resolution_hours`` default applies. The NO-RESPONSE threshold always
    uses the global ``sla_response_hours`` (first-response SLA is a policy, not a
    per-ticket resolution budget).

Dedup
    Append-and-scan: before firing, the engine reads the ticket's audit trail via
    ``AuditLogPort.list_for_ticket`` and skips if an entry with the same breach
    ``to_state`` already exists. This is the simplest robust mechanism (no extra
    Firestore collection or fired-marker store to keep consistent) and works
    identically against the in-memory and Firestore audit logs, since the audit
    log is already the durable record of everything the engine does.
"""

from __future__ import annotations

import asyncio
import json as _json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog
from apscheduler.schedulers.background import BackgroundScheduler

from chatbot.features.chat.customer_update import (
    CUSTOMER_UPDATE_DUE_STATE,
    CUSTOMER_UPDATE_WARNING_STATE,
    compute_customer_update_clock,
)
from chatbot.features.chat.master_child import is_child_case
from chatbot.features.chat.ports import AuditEntry, AuditLogPort
from chatbot.features.chat.sla_clock import InboxCache, elapsed_minutes
from chatbot.features.chat import whatsapp_templates
from chatbot.features.chat.sla_policy_repository import SlaPolicyRepository
from chatbot.features.metrics.mapping import _chatwoot_sla_minutes
from chatbot.features.metrics.sync import fetch_conversations

if TYPE_CHECKING:
    from chatbot.features.chat.adapters.twilio_channel import TwilioChannelAdapter
    from chatbot.features.chat.pic_registry import PicRegistry
    from chatbot.features.metrics.email_sender import SmtpEmailSender
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

# Breach markers double as the audit ``to_state`` AND the dedup key.
NO_RESPONSE_BREACH = "SLA_BREACH_NO_RESPONSE"
UNRESOLVED_BREACH = "SLA_BREACH_UNRESOLVED"
TIER2_ESCALATION = "TIER2_ESCALATION"
FIRST_RESPONSE_STATE = "FIRST_RESPONSE"
REMINDER_WARNING_STATE = "REMINDER_WARNING"
# P1: an explicit "someone has responded to the customer" event, recorded by
# the escalation reply linker. Deliberately distinct from FIRST_RESPONSE_STATE:
# Appendix B asks separately for an acknowledgement (B-WA-14) and a customer
# update (B-EM-05), and one signal cannot answer both questions.
ACKNOWLEDGED_STATE = "ACKNOWLEDGED"

_SECONDS_PER_HOUR = 3600

# Maps the Chatwoot channel_type string to a short key used in the
# sla_ack_minutes_by_channel_json config map.  Unknown channel_types
# fall through to ``_conversation_channel`` returning None, which
# causes the global sla_response_hours to be used (fail-open).
_CHANNEL_MAP = {
    "Channel::Whatsapp": "whatsapp",
    "Channel::TwilioSms": "whatsapp",
    "Channel::Voice": "call",
    "Channel::Api": "call",  # voice/IVR bridged via the API channel; adjust per deployment
    "Channel::FacebookPage": "facebook",
    "Channel::Instagram": "instagram",
    "Channel::Email": "email",
}


def _parse_ack_minutes(raw: str) -> dict[str, float]:
    """Parse a JSON string mapping channel keys to per-channel ack minutes.

    Returns an empty dict for any invalid / empty input (fail-open: the caller
    then falls back to the global sla_response_hours for every conversation).
    """
    if not raw:
        return {}
    try:
        data = _json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, float] = {}
    for key, value in data.items():
        try:
            out[str(key)] = float(value)
        except (ValueError, TypeError):
            continue
    return out


def _conversation_channel(conv: dict[str, Any]) -> str | None:
    """Resolve a Chatwoot conversation dict to a short channel key.

    Looks at ``conv["meta"]["channel"]`` (the field Chatwoot returns in the
    conversations list API) and normalises it via ``_CHANNEL_MAP``.  Returns
    None for unknown channel types so the caller uses the global default.
    """
    _meta = conv.get("meta")
    meta: dict[str, Any] = _meta if isinstance(_meta, dict) else {}
    raw = meta.get("channel") or conv.get("channel")
    if not raw:
        return None
    return _CHANNEL_MAP.get(str(raw))


def _conversation_age_seconds(
    conv: dict[str, Any],
    now: datetime,
    inbox: dict[str, Any] | None = None,
    *,
    working_hours: bool = False,
) -> float | None:
    """Age of a Chatwoot conversation in seconds, from its epoch ``created_at``.

    With ``working_hours=False`` (the default, and what every pre-P1 caller
    gets) this is wall-clock seconds, byte-identical to the arithmetic this
    function has always done — see
    ``test_sla_clock.py::test_working_hours_false_matches_the_old_age_seconds_arithmetic_exactly``.

    With ``working_hours=True`` the elapsed time is measured on the inbox's
    configured business hours instead, so an SLA target of "2 hours" means 2
    *working* hours. The body delegates to ``sla_clock.elapsed_minutes`` rather
    than the call sites changing, which keeps the ``age > threshold``
    comparisons below identical in shape — only the source of ``age`` moves.
    """
    created = conv.get("created_at")
    if not isinstance(created, (int, float, str)):
        return None
    try:
        created_at = datetime.fromtimestamp(float(created), tz=UTC)
    except (ValueError, TypeError, OSError):
        return None
    return elapsed_minutes(created_at, now, inbox or {}, working_hours=working_hours) * 60


def _has_first_agent_response(conv: dict[str, Any], prior_states: set[str]) -> bool:
    """True when an agent has already replied to this conversation.

    Derived from the conversation itself (Chatwoot sets ``first_reply_created_at``
    on the first outgoing agent message) OR from a previously recorded
    ``FIRST_RESPONSE`` audit transition (the webhook path records it), so the scan
    agrees with the live-webhook signal even if the API field lags.
    """
    if conv.get("first_reply_created_at"):
        return True
    return FIRST_RESPONSE_STATE in prior_states


def _has_acknowledgement(
    conv: dict[str, Any], prior_states: set[str], *, enabled: bool
) -> bool:
    """True when the customer has been acknowledged, for the ack-breach gate.

    With ``enabled=False`` this is exactly ``_has_first_agent_response`` — the
    only signal the engine had before P1 — so the dark path is unchanged.

    With it on, an explicit ``ACKNOWLEDGED`` transition also counts. An agent
    reply still counts too: replying obviously acknowledges, and dropping that
    would turn the flag into a source of *new* breaches on cases a human had
    already answered. The flag can therefore only ever suppress an ack breach,
    never create one.
    """
    if _has_first_agent_response(conv, prior_states):
        return True
    return enabled and ACKNOWLEDGED_STATE in prior_states


async def _prior_states(audit: AuditLogPort, ticket_id: str) -> set[str]:
    """All ``to_state`` values already recorded for a ticket (dedup + response)."""
    entries = await audit.list_for_ticket(ticket_id)
    return {e.to_state for e in entries}


async def scan_conversations(  # noqa: PLR0912, PLR0915
    settings: Settings,
    audit: AuditLogPort,
    *,
    now: datetime | None = None,
    fetch: Callable[[Settings], list[dict[str, Any]]] | None = None,
    alert: Callable[[str, str, str, list[str]], Any] | None = None,
    level2_alert: Callable[[str, str, str], Any] | None = None,
    policy_repo: SlaPolicyRepository | None = None,
    inbox_cache: InboxCache | None = None,
) -> list[AuditEntry]:
    """Scan Chatwoot conversations once and fire any un-fired SLA breaches.

    Returns the list of breach ``AuditEntry`` rows appended this run (empty when
    nothing breached / everything already fired). ``now``, ``fetch`` and ``alert``
    are injectable so tests use short thresholds, a fake clock, and a mocked
    Chatwoot fetch instead of waiting real hours.

    ``policy_repo``, when provided, is resolved per-conversation (scoped to the
    conversation's ``inbox_id``) and its non-None ``response_hours``/
    ``resolution_hours``/``tier2_hours``/``reminder_warning_minutes``/
    ``ack_minutes_by_channel_json`` fields override the equivalent
    ``settings.sla_*``/``settings.escalation_tier2_hours``/
    ``settings.tasks_reminder_warning_minutes`` values for that conversation
    only. When ``policy_repo`` is None, or ``resolve()`` returns None / an
    all-None-fields result for a given inbox, behavior is byte-identical to
    the env-only path (this is a hard requirement — this engine drives live
    SLA breach alerts).

    ``engine_enabled`` is applied as a per-conversation OPT-OUT: when the
    resolved policy for a conversation's inbox has ``engine_enabled is False``,
    that conversation is skipped entirely (treated as "SLA engine disabled for
    this inbox"). ``engine_enabled`` of ``None`` (unset) or ``True`` never
    changes behavior. This is distinct from the GLOBAL ``sla_engine_enabled``
    gate in ``start_sla_scheduler``, which still governs whether the scheduler
    (and therefore any scan at all) exists in the first place — a per-inbox
    OPT-IN when the global gate is off remains structurally out of scope (see
    ``start_sla_scheduler``'s docstring): that check runs once, before any scan
    or conversation loop exists, so there is nothing to opt back into per-inbox
    without restructuring the scheduler gate itself.

    Known limitation: ``pic_whatsapp`` from the policy store is NOT applied
    here. It is baked into the ``alert`` callback before it reaches this
    function (built once per scan in ``_build_pic_alert``, called from
    ``run_sla_scan_job``/``start_sla_scheduler`` with no per-conversation inbox
    context) — applying a per-inbox override would require threading
    ``twilio_adapter`` into this function and rebuilding the alert closure per
    conversation, which is out of scope for this task.
    """
    clock = now or datetime.now(UTC)
    conversations = (fetch or fetch_conversations)(settings)

    # Parse the per-channel ack override map once per scan (the settings-level
    # fallback; a per-conversation policy-store map, when present, takes
    # precedence below). Empty / bad JSON returns {} so every conversation
    # falls back to response_threshold (global).
    ack_minutes_by_channel = _parse_ack_minutes(settings.sla_ack_minutes_by_channel_json)

    # P1: with sla_working_hours_enabled on, every threshold below is measured
    # on the inbox's configured business hours instead of the wall clock. The
    # cache is built ONCE here, outside the conversation loop — resolving hours
    # per conversation would turn one inbox fetch into a fetch per conversation
    # (~100x API amplification on a real tenant). With the flag off no inbox is
    # fetched at all, so the dark path costs nothing.
    working_hours_on = bool(getattr(settings, "sla_working_hours_enabled", False))
    cache = inbox_cache if inbox_cache is not None else InboxCache(None)

    # P1: whether an explicit ACKNOWLEDGED transition satisfies the ack breach.
    # Off by default, and off means the pre-P1 first-reply-only gate.
    ack_state_on = bool(getattr(settings, "sla_acknowledgement_enabled", False))

    fired: list[AuditEntry] = []
    for conv in conversations:
        conv_id = conv.get("id")
        if conv_id is None:
            continue
        ticket_id = str(conv_id)
        status = str(conv.get("status") or "")

        # A child case is handled under its master (master_child.py): the
        # master's SLA clock is the one that counts, so the child fires no
        # breach, reminder or alert. Unlinking removes the attribute and the
        # next scan picks the case up again. Flag off: never a child.
        if is_child_case(conv, settings):
            continue

        # Resolve the operator-configured policy store scoped to this
        # conversation's inbox (tenant-default merged under inbox-specific).
        # When policy_repo is None, or resolve() returns None / leaves a field
        # unset, the equivalent settings.sla_* value is used unchanged — this
        # keeps behavior byte-identical to the pre-policy-store engine.
        #
        # Resolved BEFORE `age` because P1's working-hours decision feeds the
        # age calculation itself, not just the thresholds compared against it.
        resolved_policy = None
        if policy_repo is not None:
            resolved_policy = await policy_repo.resolve(conv.get("inbox_id"))

        # An explicit per-inbox working_hours_enabled wins over the global
        # switch in BOTH directions; None (unset) inherits it.
        conv_working_hours = (
            resolved_policy.working_hours_enabled
            if resolved_policy is not None and resolved_policy.working_hours_enabled is not None
            else working_hours_on
        )

        inbox_hours = await cache.get(conv.get("inbox_id")) if conv_working_hours else {}
        age = _conversation_age_seconds(
            conv, clock, inbox_hours, working_hours=conv_working_hours
        )
        if age is None:
            continue

        # Per-inbox opt-out: an explicit engine_enabled=False in the policy
        # store disables SLA scanning for this conversation's inbox only.
        # None (unset) or True never changes behavior. This is separate from
        # the global sla_engine_enabled gate in start_sla_scheduler, which
        # still controls whether the scheduler runs at all.
        if resolved_policy is not None and resolved_policy.engine_enabled is False:
            continue

        response_hours = (
            resolved_policy.response_hours
            if resolved_policy is not None and resolved_policy.response_hours is not None
            else settings.sla_response_hours
        )
        resolution_hours = (
            resolved_policy.resolution_hours
            if resolved_policy is not None and resolved_policy.resolution_hours is not None
            else settings.sla_resolution_hours
        )
        response_threshold = response_hours * _SECONDS_PER_HOUR
        resolution_threshold_default = resolution_hours * _SECONDS_PER_HOUR

        conv_ack_minutes_by_channel = (
            _parse_ack_minutes(resolved_policy.ack_minutes_by_channel_json)
            if resolved_policy is not None and resolved_policy.ack_minutes_by_channel_json
            else ack_minutes_by_channel
        )

        prior = await _prior_states(audit, ticket_id)
        session_id = f"chatwoot-conv-{ticket_id}"

        # Per-conversation SLA (minutes) overrides the global resolution default.
        sla_minutes = _chatwoot_sla_minutes(conv, _labels(conv))
        resolution_threshold = (
            sla_minutes * 60 if sla_minutes is not None else resolution_threshold_default
        )

        # Per-channel ack threshold: use the channel override (minutes→seconds)
        # when present, else fall back to the response_threshold computed above
        # (global, or the policy-store response_hours override).
        # Unknown channel_type or empty map → default (fail-open).
        channel = _conversation_channel(conv)
        ack_override = conv_ack_minutes_by_channel.get(channel) if channel else None
        conv_response_threshold = (
            ack_override * 60 if ack_override is not None else response_threshold
        )

        # NO first agent response: conversation still open, no agent reply yet,
        # older than the effective per-channel (or global) ack threshold.
        if (
            status == "open"
            and not _has_acknowledgement(conv, prior, enabled=ack_state_on)
            and age > conv_response_threshold
            and NO_RESPONSE_BREACH not in prior
        ):
            entry = await _fire(
                audit,
                ticket_id=ticket_id,
                session_id=session_id,
                to_state=NO_RESPONSE_BREACH,
                remark=(
                    f"No first agent response after "
                    f"{conv_response_threshold / 60:.1f}m (age {age / 60:.1f}m)"
                ),
                clock=clock,
                alert=alert,
                labels=_labels(conv),
            )
            fired.append(entry)

        # 48h unresolved: conversation not resolved and older than the resolution SLA.
        if status != "resolved" and age > resolution_threshold and UNRESOLVED_BREACH not in prior:
            entry = await _fire(
                audit,
                ticket_id=ticket_id,
                session_id=session_id,
                to_state=UNRESOLVED_BREACH,
                remark=(
                    f"Unresolved past SLA ({resolution_threshold / _SECONDS_PER_HOUR:.1f}h; "
                    f"age {age / _SECONDS_PER_HOUR:.1f}h)"
                ),
                clock=clock,
                alert=alert,
                labels=_labels(conv),
            )
            fired.append(entry)

        # Tier-2 escalation: if an UNRESOLVED_BREACH was already fired and is
        # older than escalation_tier2_hours, fire the level2_alert callback
        # EXACTLY ONCE — gated on TIER2_ESCALATION not yet in the audit trail.
        # After firing, we record a TIER2_ESCALATION audit entry so subsequent
        # scans skip it (mirrors the UNRESOLVED_BREACH dedup pattern exactly).
        if (
            level2_alert is not None
            and UNRESOLVED_BREACH in prior
            and TIER2_ESCALATION not in prior
        ):
            tier2_hours = (
                resolved_policy.tier2_hours
                if resolved_policy is not None and resolved_policy.tier2_hours is not None
                else settings.escalation_tier2_hours
            )
            tier2_threshold = tier2_hours * _SECONDS_PER_HOUR
            # Find the age of the UNRESOLVED_BREACH entry.
            all_entries = await audit.list_for_ticket(ticket_id)
            breach_entry = next(
                (e for e in all_entries if e.to_state == UNRESOLVED_BREACH), None
            )
            if breach_entry is not None:
                try:
                    breach_at = datetime.fromisoformat(breach_entry.at)
                    breach_age = (clock - breach_at).total_seconds()
                except (ValueError, TypeError):
                    breach_age = 0.0
                if breach_age >= tier2_threshold:
                    remark = f"Unresolved breach older than {tier2_hours}h; re-alerting level-2"
                    # Record the marker BEFORE calling the alert so a crash in
                    # the alert callback does not leave the dedup entry missing.
                    tier2_entry = AuditEntry(
                        ticket_id=ticket_id,
                        session_id=session_id,
                        actor="sla-engine",
                        from_state=UNRESOLVED_BREACH,
                        to_state=TIER2_ESCALATION,
                        at=clock.isoformat(),
                        remark=remark,
                        event_type="sla_alert",
                        actor_name="sla-engine",
                        target=f"case:{ticket_id}",
                        sla_status=TIER2_ESCALATION,
                    )
                    await audit.append(tier2_entry)
                    _log.info(
                        "sla_tier2_escalation_recorded", ticket_id=ticket_id
                    )
                    try:
                        result = _call_level2(
                            level2_alert, ticket_id, remark, _labels(conv)
                        )
                        if asyncio.iscoroutine(result):
                            await result
                    except Exception as exc:
                        _log.warning(
                            "level2_alert_failed",
                            ticket_id=ticket_id,
                            error=str(exc),
                        )

        # Phase 6: fire a one-time "approaching SLA" warning reminder when the
        # conversation is inside the warning window (not yet breached). Rides the
        # same `alert` callback as breaches (→ WhatsApp when configured). Deduped
        # via REMINDER_WARNING_STATE in the audit trail, exactly like the breaches.
        if settings.tasks_reminder_whatsapp_enabled and status != "resolved":
            reminder_warning_minutes = (
                resolved_policy.reminder_warning_minutes
                if resolved_policy is not None
                and resolved_policy.reminder_warning_minutes is not None
                else settings.tasks_reminder_warning_minutes
            )
            warning_threshold_sec = reminder_warning_minutes * 60
            resolution_remaining = resolution_threshold - age
            if (
                0 < resolution_remaining < warning_threshold_sec
                and REMINDER_WARNING_STATE not in prior
            ):
                reminder_entry = await _fire(
                    audit,
                    ticket_id=ticket_id,
                    session_id=session_id,
                    to_state=REMINDER_WARNING_STATE,
                    remark=(
                        f"SLA reminder: {resolution_remaining / 60:.0f} min until resolution SLA "
                        f"(warning threshold {reminder_warning_minutes} min)"
                    ),
                    clock=clock,
                    alert=alert,
                    labels=_labels(conv),
                )
                fired.append(reminder_entry)

        # The customer-update clock. Deliberately outside every threshold
        # above: those all run from `created_at` and are satisfied by the
        # first agent reply, which on an escalated case happened long before
        # the dealer answered. This one starts at the dealer's answer and asks
        # a different question -- has the customer been told yet (B-EM-05).
        # Off by default; `compute_customer_update_clock` returns the empty
        # clock and nothing below fires.
        update_clock = compute_customer_update_clock(
            conv, settings, clock, inbox=inbox_hours, working_hours=conv_working_hours
        )
        if update_clock.started_at is not None and not update_clock.satisfied:
            if update_clock.breached and CUSTOMER_UPDATE_DUE_STATE not in prior:
                fired.append(
                    await _fire(
                        audit,
                        ticket_id=ticket_id,
                        session_id=session_id,
                        to_state=CUSTOMER_UPDATE_DUE_STATE,
                        remark=(
                            "The dealer/PIC answered "
                            f"{(update_clock.elapsed_minutes or 0) / 60:.1f}h ago and the "
                            "customer has not been updated"
                        ),
                        clock=clock,
                        alert=alert,
                        labels=_labels(conv),
                    )
                )
            elif update_clock.warning_due and CUSTOMER_UPDATE_WARNING_STATE not in prior:
                fired.append(
                    await _fire(
                        audit,
                        ticket_id=ticket_id,
                        session_id=session_id,
                        to_state=CUSTOMER_UPDATE_WARNING_STATE,
                        remark=(
                            f"{(update_clock.remaining_minutes or 0):.0f} min left to pass "
                            "the dealer's answer on to the customer"
                        ),
                        clock=clock,
                        alert=alert,
                        labels=_labels(conv),
                    )
                )

    if fired:
        _log.info("sla_scan_fired", count=len(fired))
    return fired


def _labels(conv: dict[str, Any]) -> list[str]:
    raw = conv.get("labels")
    if isinstance(raw, list):
        return [str(t) for t in raw]
    return []


async def _fire(
    audit: AuditLogPort,
    *,
    ticket_id: str,
    session_id: str,
    to_state: str,
    remark: str,
    clock: datetime,
    alert: Callable[[str, str, str, list[str]], Any] | None,
    labels: list[str],
) -> AuditEntry:
    """Append one breach transition and (best-effort) alert the PIC.

    ``labels`` carries the conversation's Chatwoot labels (e.g. ``dept_<slug>``)
    through to the alert callback so it can route to the right PIC group
    (Task 15) without this function needing to know about routing itself.
    """
    entry = AuditEntry(
        ticket_id=ticket_id,
        session_id=session_id,
        actor="sla-engine",
        from_state="OPEN",
        to_state=to_state,
        at=clock.isoformat(),
        remark=remark,
        event_type="sla_alert",
        actor_name="sla-engine",
        target=f"case:{ticket_id}",
        sla_status=to_state,
    )
    await audit.append(entry)
    event = "sla_reminder_recorded" if to_state == REMINDER_WARNING_STATE else "sla_breach_recorded"
    _log.info(event, ticket_id=ticket_id, breach=to_state)
    if alert is not None:
        try:
            result = alert(ticket_id, to_state, remark, labels)
            if asyncio.iscoroutine(result):
                await result
        except Exception as e:  # an alert failure must never abort the scan
            _log.warning("sla_alert_failed", ticket_id=ticket_id, error=str(e))
    return entry


def run_sla_scan_job(
    settings: Settings,
    audit: AuditLogPort,
    *,
    twilio_adapter: TwilioChannelAdapter | None = None,
    policy_repo: SlaPolicyRepository | None = None,
    pic_registry: PicRegistry | None = None,
    email_sender: SmtpEmailSender | None = None,
    note_poster: Callable[[str, str], Any] | None = None,
) -> list[AuditEntry]:
    """Synchronous entry point for the scheduler. Best-effort: never raises."""
    alert = _build_pic_alert(
        settings,
        twilio_adapter,
        pic_registry=pic_registry,
        email_sender=email_sender,
        note_poster=note_poster,
    )
    level2_alert = _build_level2_alert(
        settings, twilio_adapter, pic_registry=pic_registry, email_sender=email_sender
    )
    try:
        return asyncio.run(
            scan_conversations(
                settings,
                audit,
                alert=alert,
                level2_alert=level2_alert,
                policy_repo=policy_repo,
            )
        )
    except Exception as e:  # a failed scheduled scan must never crash the app
        _log.error("sla_scan_job_failed", error=str(e))
        return []


_DEPT_LABEL_PREFIX = "dept_"


def _alert_email(
    settings: Settings, ticket_id: str, subject: str, remark: str
) -> tuple[str, str]:
    """(subject, body) for an SLA or tier-2 alert email.

    With ``sla_alert_case_link_enabled`` on, the subject leads with
    ``[CASE-n]`` (the token the agent's escalation-reply linker matches, so a
    reply lands on the case) and the body gains the public CRM link when
    ``crm_public_url`` is set (MOM 10 Dec #16). Off: today's text exactly.
    """
    body = f"{remark}\n\nReference: Chatwoot conversation #{ticket_id}"
    # getattr: tier-2 callers and tests pass narrow settings stubs.
    if not getattr(settings, "sla_alert_case_link_enabled", False):
        return subject, body
    link = whatsapp_templates.crm_case_link(settings, ticket_id)
    if link and link != "-":
        body += f"\nOpen case #{ticket_id} in the CRM: {link}"
    return f"[CASE-{ticket_id}] {subject}", body


def _build_pic_alert(
    settings: Settings,
    twilio_adapter: TwilioChannelAdapter | None,
    *,
    pic_registry: PicRegistry | None = None,
    email_sender: SmtpEmailSender | None = None,
    note_poster: Callable[[str, str], Any] | None = None,
) -> Callable[[str, str, str, list[str]], Any] | None:
    """Build the SLA alert callback: WhatsApp ping, PIC-group email, and a
    private note on the conversation.

    Returns None when no leg is configured (no WhatsApp number, and both
    ``sla_alert_email_enabled``/``sla_alert_note_enabled`` off, or the
    matching collaborator is unwired), so the scan records the audit
    transition and attempts nothing -- today's behaviour exactly. Every leg
    is independent and best-effort: one failing must not suppress the
    others, because these are the only signals an operator gets that a case
    is breaching. The email leg additionally depends on resolving a
    department from the conversation's own ``dept_<slug>`` label via
    ``pic_registry`` -- an unmapped department simply skips the email, it
    must never skip the note. ``pic_registry.lookup`` is Firestore-backed and
    can itself raise (network/parse failure); that is caught separately from
    the ``email_sender.send`` call so a lookup failure can never propagate
    out of ``_alert`` and take the note leg down with it.
    """
    pic_number = settings.sla_pic_whatsapp
    wa_to = "whatsapp:" + pic_number.removeprefix("whatsapp:") if pic_number else ""
    want_wa = bool(wa_to) and twilio_adapter is not None
    want_email = bool(settings.sla_alert_email_enabled) and email_sender is not None
    want_note = bool(settings.sla_alert_note_enabled) and note_poster is not None
    if not (want_wa or want_email or want_note):
        return None

    async def _alert(ticket_id: str, to_state: str, remark: str, labels: list[str]) -> None:
        text = f"⚠️ SLA breach ({to_state}) on case {ticket_id}. {remark}"

        if want_wa:
            try:
                assert twilio_adapter is not None  # want_wa implies this
                tmpl = whatsapp_templates.sla_alert(
                    settings, conv_id=ticket_id, state=to_state, remark=remark
                )
                if tmpl is not None:
                    await twilio_adapter.send_template(wa_to, tmpl)
                else:
                    await twilio_adapter.send_message(conversation_id=wa_to, text=text)
            except Exception as e:
                _log.warning("sla_alert_wa_failed", ticket_id=ticket_id, error=str(e))

        if want_email and pic_registry is not None:
            pic: Any = None
            department: str | None = None
            try:
                department = next(
                    (
                        lbl[len(_DEPT_LABEL_PREFIX) :]
                        for lbl in labels
                        if lbl.startswith(_DEPT_LABEL_PREFIX)
                    ),
                    None,
                )
                pic = await pic_registry.lookup(department) if department else None
            except Exception as e:
                # PicRegistry is Firestore-backed (network/parse failure
                # possible) -- a lookup failure must not take the note leg
                # down with it, so this is caught separately from the send
                # below rather than left to propagate out of _alert.
                _log.warning("sla_alert_pic_lookup_failed", ticket_id=ticket_id, error=str(e))
            if pic is None:
                _log.info(
                    "sla_alert_no_pic_for_dept", ticket_id=ticket_id, department=department
                )
            else:
                try:
                    assert email_sender is not None  # want_email implies this
                    # Same CC gate as the escalation-email path
                    # (escalation_notifier.py) -- one setting governs whether
                    # the "relevant personnel" CC group is used anywhere.
                    cc = list(pic.cc_emails or []) if settings.escalation_cc_pic else []
                    subject, body = _alert_email(
                        settings, ticket_id, f"[SLA] {to_state} on case {ticket_id}", remark
                    )
                    email_sender.send(
                        to=[pic.pic_email],
                        cc=cc,
                        subject=subject,
                        body=body,
                        attachments=[],
                    )
                except Exception as e:
                    _log.warning("sla_alert_email_failed", ticket_id=ticket_id, error=str(e))

        if want_note:
            try:
                assert note_poster is not None  # want_note implies this
                result = note_poster(ticket_id, text)
                if asyncio.iscoroutine(result):
                    await result
            except Exception as e:
                _log.warning("sla_alert_note_failed", ticket_id=ticket_id, error=str(e))

    return _alert


def _call_level2(
    level2_alert: Callable[..., Any], ticket_id: str, remark: str, labels: list[str]
) -> Any:
    """Invoke the level-2 callback, passing labels only if it accepts them.

    P2 task 7 made tier-2 department-aware, but the callback is injectable and
    older callers (and every existing test) pass a three-argument function.
    Sniffing the signature keeps those working rather than making a
    department-routing feature a breaking change for anyone who never wanted
    it.
    """
    try:
        import inspect  # noqa: PLC0415 - only on the tier-2 path

        accepts_labels = len(inspect.signature(level2_alert).parameters) >= 4
    except (TypeError, ValueError):
        accepts_labels = False
    if accepts_labels:
        return level2_alert(ticket_id, TIER2_ESCALATION, remark, labels)
    return level2_alert(ticket_id, TIER2_ESCALATION, remark)


def _build_level2_alert(
    settings: Settings,
    twilio_adapter: TwilioChannelAdapter | None,
    *,
    pic_registry: PicRegistry | None = None,
    email_sender: SmtpEmailSender | None = None,
) -> Callable[..., Any] | None:
    """Build the level-2 alert callback.

    Tier-2 exists because the first alert went unanswered, so sending it to the
    same person again is the one thing it must not do. When the department has
    an ``escalation_manager_email`` configured (Escalation Routing admin), the
    alert goes there. Without one it falls back to the global
    ``escalation_level2_whatsapp`` number and logs the department, so an
    unconfigured department is visible rather than silently re-pinging the PIC.

    Returns None only when neither leg is available at all.
    """
    target = settings.escalation_level2_whatsapp
    wa_to = "whatsapp:" + target.removeprefix("whatsapp:") if target else ""
    want_wa = bool(wa_to) and twilio_adapter is not None
    want_manager = pic_registry is not None and email_sender is not None
    if not (want_wa or want_manager):
        return None

    async def _alert(
        ticket_id: str, to_state: str, remark: str, labels: list[str] | None = None
    ) -> None:  # noqa: ARG001
        text = f"⚠️ TIER-2 escalation on case {ticket_id}. {remark}"

        if want_manager:
            department = next(
                (
                    lbl[len(_DEPT_LABEL_PREFIX) :]
                    for lbl in (labels or [])
                    if lbl.startswith(_DEPT_LABEL_PREFIX)
                ),
                None,
            )
            manager = ""
            if department:
                try:
                    assert pic_registry is not None  # want_manager implies this
                    entry = await pic_registry.lookup(department)
                    manager = getattr(entry, "escalation_manager_email", "") or ""
                except Exception as exc:
                    _log.warning(
                        "tier2_manager_lookup_failed", ticket_id=ticket_id, error=str(exc)
                    )
            if manager:
                try:
                    assert email_sender is not None  # want_manager implies this
                    subject, body = _alert_email(
                        settings,
                        ticket_id,
                        f"[TIER-2] Unanswered escalation on case {ticket_id}",
                        remark,
                    )
                    email_sender.send(
                        to=[manager],
                        cc=[],
                        subject=subject,
                        body=body,
                        attachments=[],
                    )
                except Exception as exc:
                    _log.warning(
                        "tier2_manager_email_failed", ticket_id=ticket_id, error=str(exc)
                    )
            else:
                _log.info(
                    "tier2_no_manager_for_dept",
                    ticket_id=ticket_id,
                    department=department,
                )

        if want_wa:
            try:
                assert twilio_adapter is not None  # want_wa implies this
                tmpl = whatsapp_templates.sla_alert(
                    settings, conv_id=ticket_id, state="TIER-2", remark=remark
                )
                if tmpl is not None:
                    await twilio_adapter.send_template(wa_to, tmpl)
                else:
                    await twilio_adapter.send_message(conversation_id=wa_to, text=text)
            except Exception as exc:
                _log.warning("tier2_wa_failed", ticket_id=ticket_id, error=str(exc))

    return _alert


def start_sla_scheduler(
    settings: Settings,
    audit: AuditLogPort,
    *,
    twilio_adapter: TwilioChannelAdapter | None = None,
    scheduler: Any | None = None,
    job: Callable[[], object] | None = None,
    policy_repo: SlaPolicyRepository | None = None,
    pic_registry: PicRegistry | None = None,
    email_sender: SmtpEmailSender | None = None,
    note_poster: Callable[[str, str], Any] | None = None,
) -> Any | None:
    """Start the in-app SLA scan scheduler when enabled; else return None.

    Mirrors ``metrics.scheduler.start_metrics_scheduler``: guarded behind
    ``sla_engine_enabled`` (default False, so nothing runs unless opted in) and
    injectable (``scheduler`` / ``job``) for tests.

    Note: ``sla_engine_enabled`` is only ever read here, once, globally, before
    any scan (or scheduler) exists. A per-inbox ``engine_enabled=False``
    OPT-OUT is applied per-conversation inside ``scan_conversations`` (see its
    docstring). A per-inbox OPT-IN when this global gate is off remains out of
    scope: there is no scan loop to opt back into when the scheduler was never
    started.
    """
    if not settings.sla_engine_enabled:
        return None
    sched = scheduler or BackgroundScheduler()
    run = job or (
        lambda: run_sla_scan_job(
            settings,
            audit,
            twilio_adapter=twilio_adapter,
            policy_repo=policy_repo,
            pic_registry=pic_registry,
            email_sender=email_sender,
            note_poster=note_poster,
        )
    )
    sched.add_job(
        run,
        trigger="interval",
        minutes=settings.sla_scan_interval_minutes,
        id="chatwoot_sla_scan",
        next_run_time=datetime.now(UTC),  # first scan shortly after startup
        replace_existing=True,
    )
    sched.start()
    _log.info(
        "sla_scheduler_started",
        interval_minutes=settings.sla_scan_interval_minutes,
        response_hours=settings.sla_response_hours,
        resolution_hours=settings.sla_resolution_hours,
    )
    return sched

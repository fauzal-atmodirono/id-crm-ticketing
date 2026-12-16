"""Chatwoot-side sync and notification helpers (Chatwoot-only; no external
ticketing backend).

  - EM-7 two-thread email-channel escalation notification
    (`maybe_escalate` / `_maybe_notify_escalation`).
  - Dealer-label escalation timestamping for reporting
    (`maybe_stamp_dealer_escalation`).
  - Per-ticket follow-up REMINDER DATE validation
    (`maybe_validate_follow_up_date`) -- an agent's own note that a case
    needs attention on some future date, stored as
    `custom_attributes.follow_up_at`. Deliberately kept separate from
    `custom_attributes.sla_minutes`: that is a policy-set *duration* read by
    the backend's deadline engine; this is an agent-set *date* with no
    bearing on any SLA. See `backend/apps/backend/src/chatbot/features/
    tasks/deadline.py` for where the two are proven never to merge.
  - `upsert_contact` / `record_conversation_status`: no-op stubs kept as the
    Chatwoot router's dispatch targets for contact/status events, so the
    router doesn't need to change and a future Chatwoot-side integration has
    a place to hook in.

Every entry point here is designed to run as a FastAPI background task: it
takes an already-parsed webhook payload and never raises out to the caller
for expected "nothing to do" cases (missing fields, unknown ids) — those are
logged and skipped, not treated as errors.
"""

import logging
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app.clients.deps import get_chatwoot_client, get_proton_config_client
from app.config import get_settings
from app.services.business_hours import is_within_business_hours, next_working_instant
from app.services.master_child import is_child

logger = logging.getLogger(__name__)

# Dealer labels are applied manually today (an agent picks `dealer_<slug>`
# from Chatwoot's native label picker) -- see `maybe_stamp_dealer_escalation`.
_DEALER_LABEL = re.compile(r"^dealer_(.+)$")
_DEPT_LABEL = re.compile(r"^dept_(.+)$")

_WHITESPACE_RUN = re.compile(r"\s+")

# Once-per-escalation guard for the EM-7 fan-out. See `maybe_escalate`.
_NOTIFIED_ATTR = "escalation_notified_at"
# Who has been sent the escalation email, per target: {"dept:aftersales":
# "<when>", "dealer:petaling_jaya": "<when>"}. Written by the backend (the
# Escalate dialog and the label path of /escalation/notify), read here so a
# label added later calls the backend only for someone not yet told. Shape and
# key rules: backend features/chat/escalation_targets.py.
_TARGETS_ATTR = "escalation_notified_targets"
# When the customer was acknowledged; also backend-written. Cleared with the
# two above when `escalate` is removed (see `_rearm_escalation_guard`).
_ACK_ATTR = "escalation_customer_ack_at"
_ESCALATE_LABEL = "escalate"

# Once-per-conversation intake stamp. See `maybe_stamp_business_hours`.
_BUSINESS_HOURS_ATTR = "received_in_business_hours"

# The dealer/PIC reply that starts the customer-update clock, written by
# `escalation_replies.py`, and the stamp that stops it. See
# `maybe_stamp_customer_update` and the backend's
# `features/chat/customer_update.py`.
_REPLIED_ATTR = "escalation_replied_at"
_CUSTOMER_UPDATED_ATTR = "customer_updated_at"

# Operator-set follow-up reminder DATE. See `maybe_validate_follow_up_date`.
_FOLLOW_UP_ATTR = "follow_up_at"

# Bookmark of the last `follow_up_at` value this module has already validated
# and accepted. Chatwoot resends the FULL `custom_attributes` set on every
# `conversation_updated` event (see `_rearm_escalation_guard`'s docstring
# above for where this is established), so a `follow_up_at` an operator set
# last week arrives again, unchanged, on every later event for that
# conversation -- a customer reply, a label change, our own
# `dealer_escalated_at` write, anything. Without something to tell "changed
# by an operator" apart from "echoed back by Chatwoot", the first such event
# to land *after* the date comes due looks identical, on the wire, to an
# operator just having typed in a stale date -- and gets rejected, which
# destroys the reminder at exactly the moment it was supposed to fire.
#
# This stamp is that memory, following the same once-per-value pattern as
# `_NOTIFIED_ATTR` above: written back to the conversation only when a
# genuinely new value is accepted, and read straight off the SAME event's
# `custom_attributes` (Chatwoot echoes the stamp back too), so recognising
# "nothing changed" costs zero extra API calls and converges in one step.
_FOLLOW_UP_VALIDATED_ATTR = "follow_up_at_validated_value"


def _single_line(text: str, limit: int = 100) -> str:
    """Collapse *text* onto one line, for use as an email Subject header.

    The title we send to the backend ends up in `msg["Subject"]`, and
    `EmailMessage.__setitem__` raises ValueError on any value containing CR/LF
    ("values may not contain linefeed or carriage return characters"). An
    Email-channel conversation's first incoming message IS the raw email body,
    which is virtually always multi-line -- so an unsanitised title made every
    real email escalation fail to send. Collapsing (rather than cutting at the
    first newline) preserves the same leading content the subject always
    carried; only the line breaks go.
    """
    return _WHITESPACE_RUN.sub(" ", text).strip()[:limit]


async def upsert_contact(payload: dict) -> None:
    """Handle a Chatwoot `contact_created`/`contact_updated` event.

    No-op: see module docstring. Kept as the router's dispatch target.
    """
    return None


def _previous_status(payload: dict) -> str | None:
    """The status this conversation held before the change, or None.

    Chatwoot reports it under `changed_attributes`, a list of single-key dicts.
    None means we cannot tell what happened -- and without that, a reopen is
    indistinguishable from a close, so the caller skips rather than guesses.
    """
    for change in payload.get("changed_attributes") or []:
        if not isinstance(change, dict):
            continue
        status_change = change.get("status")
        if isinstance(status_change, dict):
            previous = status_change.get("previous_value")
            return str(previous) if previous is not None else None
    return None


def _as_count(value: object) -> int:
    """Stored reopen count as an int. Anything unparseable is 0.

    Chatwoot round-trips custom attributes as strings often enough that "3"
    is a real shape, and letting int() raise here would abort the whole task
    and lose the increment.
    """
    try:
        return max(0, int(str(value)))
    except (TypeError, ValueError):
        return 0


async def record_conversation_status(payload: dict) -> None:
    """Handle a Chatwoot `conversation_status_changed`/`conversation_resolved`
    event.

    Was a no-op stub, kept as the router's dispatch target "so a future
    Chatwoot-side integration has a place to hook in" (see module docstring).
    This is that integration.

    Counts REOPENS. `reopen_count` has been a warehouse column and a
    `v_reopen_rate` view since Phase 3, and nothing ever wrote it -- the mapper
    reads it from `additional_attributes`, and no code put it there, so the
    reopen rate has been a chart of zeroes that renders perfectly.

    A reopen is a **resolved -> not-resolved** transition and nothing else:
    open -> pending is an agent moving a live case around, open -> resolved is
    the case being closed. Counting either would inflate a quality metric the
    client reads.

    Fail-open like every helper here. Duplicate webhook deliveries are already
    dropped upstream by `claim_delivery`, which matters more than usual: a
    reopen rate that drifts upward because a delivery arrived twice looks
    exactly like a service getting worse.
    """
    settings = get_settings()
    if not settings.reopen_tracking_enabled:
        return

    status = str(payload.get("status") or "")
    previous = _previous_status(payload)
    if previous is None:
        logger.info(
            "record_conversation_status: no previous status on conversation %s; "
            "cannot distinguish a reopen from a close, skipping",
            payload.get("id"),
        )
        return
    if previous != "resolved" or status == "resolved":
        return

    conversation_id = payload.get("id")
    if conversation_id is None:
        return

    try:
        chatwoot = get_chatwoot_client()
        conversation = await chatwoot.get_conversation(conversation_id)
        existing = (conversation or {}).get("custom_attributes") or {}
        await chatwoot.set_custom_attributes(
            conversation_id,
            {
                "reopen_count": _as_count(existing.get("reopen_count")) + 1,
                "last_reopened_at": datetime.now(timezone.utc).isoformat(),
            },
        )
    except Exception:
        logger.exception(
            "record_conversation_status: failed to record reopen on conversation %s",
            conversation_id,
        )


def _assignee(conversation: dict | None) -> dict:
    meta = (conversation or {}).get("meta") or {}
    assignee = meta.get("assignee") or {}
    return assignee if isinstance(assignee, dict) else {}


def _assignee_name(conversation: dict | None) -> str | None:
    return _assignee(conversation).get("name") or None


def _assignee_id(conversation: dict | None) -> int | None:
    value = _assignee(conversation).get("id")
    return value if isinstance(value, int) else None


def _label_target_keys(labels: list[str]) -> list[str]:
    """`dept_aftersales` / `dealer_petaling_jaya` labels as the backend's
    target keys (`dept:aftersales`, `dealer:petaling_jaya`), in label order,
    each once. Same normalisation as escalation_targets.keys_for, so a key
    read from the record compares equal to the one built from its label."""
    keys: list[str] = []
    for label in labels:
        text = str(label).strip().lower()
        for kind, pattern in (("dept", _DEPT_LABEL), ("dealer", _DEALER_LABEL)):
            match = pattern.match(text)
            slug = match.group(1).strip() if match else ""
            if slug and f"{kind}:{slug}" not in keys:
                keys.append(f"{kind}:{slug}")
    return keys


def _notified_target_keys(attrs: dict) -> set[str] | None:
    """The keys in the conversation's `escalation_notified_targets` record,
    or None when there is no record (absent, cleared to null, empty, or not
    a mapping -- an operator can edit custom attributes by hand)."""
    record = attrs.get(_TARGETS_ATTR)
    if not isinstance(record, dict):
        return None
    keys = {str(k).strip().lower() for k in record if str(k).strip()}
    return keys or None


async def _maybe_notify_escalation(
    conversation_id: int, labels: list[str], payload: dict
) -> None:
    """EM-7: ask the backend to send the escalation (customer ack + PIC/dealer
    forward) for a conversation an agent has labelled `escalate`.

    With ``escalation_all_channels_enabled`` off this is Email-only, exactly as
    before. With it on, every channel escalates and the *customer
    acknowledgement* picks its transport from the channel -- mail on an Email
    inbox, a message in the thread on WhatsApp/social/web, nothing at all on
    voice (the caller was already spoken to). The PIC and dealer legs never
    depended on the channel and are unchanged either way.

    Fail-open throughout: any missing config, unreachable service, or
    resolution failure just means no escalation fires -- never raises, matching
    every other background-task helper in this module.
    """
    settings = get_settings()
    if not settings.email_escalation_enabled:
        return

    proton = get_proton_config_client()
    if proton is None:
        return

    try:
        chatwoot = get_chatwoot_client()
        conversation = await chatwoot.get_conversation(conversation_id)
        inbox_id = (conversation or {}).get("inbox_id")
        if inbox_id is None:
            return
        inbox = await chatwoot.get_inbox(inbox_id)
    except Exception:
        logger.exception(
            "maybe_escalate: failed to resolve channel for conversation %s", conversation_id
        )
        return

    # With the flag off this is the original Email-only gate. With it on, the
    # channel is reported to the backend rather than resolved here: the backend
    # is what dispatches to a transport, so it owns that mapping (see
    # features/chat/escalation_ack.py). Duplicating the table in both services
    # would mean two places to update when a channel is added, and the two
    # deploy independently.
    channel_type = (inbox or {}).get("channel_type")
    if not settings.escalation_all_channels_enabled and channel_type != "Channel::Email":
        return

    # Once-per-escalation guard. The stamp and the per-target record are read
    # off the conversation we just fetched for the channel check -- no extra
    # call and, importantly, no new failure mode: if that GET had failed we
    # would already have returned above, so a "stamp read failure" can never
    # be what suppresses a genuine first escalation. The guard is checked
    # after the channel check so a conversation we are not escalating is
    # never stamped.
    #
    #   record present            -> call only for the dept_/dealer_ labels
    #                                ADDED in this event (the `label_list`
    #                                change in `changed_attributes`) that the
    #                                record does not hold, and send only
    #                                those (ruling R27). An event with no
    #                                label change -- the dialog's own record
    #                                write, an SLA flip (null
    #                                `changed_attributes`), a bare `escalate`
    #                                re-add -- sends nothing. A label that
    #                                predates the record (a case escalated
    #                                before it existed) is never re-sent: it
    #                                is not missing from the record, it was
    #                                handled by the escalation that stamped
    #                                the case.
    #   no record, stamp present  -> skip: an escalation from before the
    #                                record existed, exactly as today
    #   neither                   -> today's first-escalation call, with
    #                                every label as lists
    #
    # The record is written only by the backend with ESCALATE_DIALOG_ENABLED
    # on, so with that flag off this is today's stamp-only guard.
    existing = (conversation or {}).get("custom_attributes") or {}
    notified = _notified_target_keys(existing)
    if notified is not None:
        send_keys = [
            key
            for key in _label_target_keys(_labels_added(payload))
            if key not in notified
        ]
        if not send_keys:
            logger.info(
                "maybe_escalate: no department/dealer label added on conversation %s "
                "that was not already notified, skipping",
                conversation_id,
            )
            return
        # The single fields name the same people, so a backend with the flag
        # off (a rollback) emails the new target, not an earlier one again.
        department = next(
            (k.split(":", 1)[1] for k in send_keys if k.startswith("dept:")), None
        )
        dealer = next(
            (k.split(":", 1)[1] for k in send_keys if k.startswith("dealer:")), None
        )
    elif existing.get(_NOTIFIED_ATTR):
        logger.info(
            "maybe_escalate: conversation %s already notified for this escalation, "
            "skipping",
            conversation_id,
        )
        return
    else:
        send_keys = _label_target_keys(labels)
        department = next(
            (m.group(1) for lbl in labels if (m := _DEPT_LABEL.match(lbl))), None
        )
        dealer = next(
            (m.group(1) for lbl in labels if (m := _DEALER_LABEL.match(lbl))), None
        )

    title = f"Escalated conversation #{conversation_id}"
    body = f"Conversation #{conversation_id} was escalated by an agent."
    customer_in_reply_to: str | None = None
    try:
        raw_messages = await chatwoot.get_messages(conversation_id)
        if isinstance(raw_messages, dict):
            message_list = raw_messages.get("payload") or []
        else:
            message_list = raw_messages or []

        first_incoming_text: str | None = None
        transcript_lines: list[str] = []
        for message in message_list:
            if message.get("private"):
                continue
            sender_name = (message.get("sender") or {}).get("name", "Customer")
            text = message.get("content") or ""
            transcript_lines.append(f"{sender_name}: {text}")

            if first_incoming_text is None and message.get("message_type") == 0:
                first_incoming_text = text
                # Chatwoot stores the inbound mail's RFC Message-ID here
                # (verified against chatwoot_proton.messages.source_id, which
                # holds e.g. `CAB5fbLT...@mail.gmail.com` -- bare, no angle
                # brackets; `content_attributes.email.message_id` is empty).
                # It threads the acknowledgement onto the customer's own mail
                # instead of starting a new one from "Support". Absent on a
                # non-email inbox, which just means no threading.
                raw_source_id = message.get("source_id")
                if raw_source_id:
                    customer_in_reply_to = str(raw_source_id)

        if first_incoming_text:
            title = _single_line(first_incoming_text)
        if transcript_lines:
            body = "\n".join(transcript_lines[-10:])
    except Exception:
        logger.exception(
            "maybe_escalate: failed to build email-escalation transcript for "
            "conversation %s; falling back to generic title/body",
            conversation_id,
        )

    result = await proton.notify_email_escalation(
        conversation_id=conversation_id,
        title=title,
        body=body,
        department=department,
        dealer=dealer,
        channel_type=channel_type,
        # `title` is the customer's own first message, truncated by
        # `_single_line` to fit a Subject header. That is what a PIC wants to
        # see in a crowded inbox and the last thing the customer should
        # receive: a 2026-08-19 live run mailed him back his own words, cut
        # mid-word at 100 characters. The two legs get two subjects.
        customer_subject=f"Update on your case (#{conversation_id})",
        customer_in_reply_to=customer_in_reply_to,
        # FIX-17: the conversation's current assignee is the closest thing the
        # agent service knows to "who escalated"; the backend prefers the
        # Chatwoot label-activity author when it can find one.
        actor_name=_assignee_name(conversation),
        actor_user_id=_assignee_id(conversation),
        # str(): the attribute is operator-editable and may hold a number;
        # the backend field is a string. Empty/absent -> None (not sent).
        sla_status=(str(existing["sla_status"]) if existing.get("sla_status") else None),
        # Every department/dealer to escalate to (all labels on a first
        # escalation, only the newly added ones on a recorded case), not just
        # the first of each. With ESCALATE_DIALOG_ENABLED the backend emails
        # only those missing from the record and records them; with it off
        # it ignores these.
        departments=[k.split(":", 1)[1] for k in send_keys if k.startswith("dept:")],
        dealers=[k.split(":", 1)[1] for k in send_keys if k.startswith("dealer:")],
    )
    if not result.accepted:
        # Deliberately notify-then-stamp, and only on a confirmed send.
        #
        # The two orderings trade different failures against each other.
        # Stamping first would suppress this escalation forever if the send
        # then failed -- a customer complaint that silently reaches nobody,
        # with no error surface anywhere (every leg of this path is
        # fail-open). Stamping afterwards instead risks a duplicate mail if
        # two `conversation_updated` events for the same conversation are
        # ever processed concurrently and both read an unstamped row.
        #
        # We take the duplicate. A duplicate is visible, self-correcting and
        # already the behaviour operators know from label re-toggling; a
        # dropped escalation is neither. The race is also narrow in practice:
        # identical webhook deliveries are already dropped by `claim_delivery`,
        # so it needs two *distinct* Chatwoot events landing inside the same
        # few hundred milliseconds.
        return

    if existing.get(_NOTIFIED_ATTR):
        # A later label on an already-escalated case: the stamp says when the
        # escalation began and stays; the backend recorded the new target
        # itself. Writing nothing also avoids a read-modify-write of the
        # attributes racing an Escalate dialog round on the same case.
        return

    if result.recorded:
        # Ruling R30: the backend's label path wrote this round's record AND
        # the stamp, in one write under its per-conversation round lock, and
        # read them back. The write below reads every custom attribute and
        # posts them all back, outside that lock, so a dialog round recorded
        # in between would be put back to the older record -- and its targets
        # emailed again. The stamp is already there: write nothing.
        logger.info(
            "maybe_escalate: backend recorded the round on conversation %s, not stamping",
            conversation_id,
        )
        return

    try:
        await get_chatwoot_client().set_custom_attributes(
            conversation_id, {_NOTIFIED_ATTR: datetime.now(timezone.utc).isoformat()}
        )
    except Exception:
        # The mail is already out; a failed stamp only costs a possible
        # duplicate on the next update, never a lost escalation.
        logger.exception(
            "maybe_escalate: failed to stamp %s on conversation %s",
            _NOTIFIED_ATTR,
            conversation_id,
        )


def _as_labels(value: object) -> list[str]:
    """A `label_list` value as a list: Chatwoot sends arrays, but a
    comma-joined string is read too; anything else (including null) is no
    labels."""
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, list):
        return [str(label).strip() for label in value]
    return []


def _label_change(payload: dict) -> tuple[list[str], list[str]] | None:
    """`(previous, current)` labels if THIS event changed the labels, else
    None.

    Chatwoot reports what changed under `changed_attributes`: its webhook
    listener maps the model's `previous_changes` to a list of single-key
    dicts, and a label edit is the `label_list` entry with the label arrays
    before and after. The value can also be null: Chatwoot's applied SLA
    (enterprise applied_sla.rb) dispatches `conversation_updated` with no
    change set on every SLA status change, and proton runs SLA policies.
    Null, absent, not a list, or no `label_list` entry all mean "this event
    did not change the labels" -- never a guess at what did.
    """
    changes = payload.get("changed_attributes")
    if not isinstance(changes, list):
        return None
    for change in changes:
        labels = change.get("label_list") if isinstance(change, dict) else None
        if isinstance(labels, dict):
            return (
                _as_labels(labels.get("previous_value")),
                _as_labels(labels.get("current_value")),
            )
    return None


def _labels_added(payload: dict) -> list[str]:
    """The labels THIS event added, in their current order; none when the
    event did not change the labels (see `_label_change`)."""
    change = _label_change(payload)
    if change is None:
        return []
    previous, current = change
    return [label for label in current if label not in previous]


def _escalate_removed(payload: dict) -> bool:
    """Whether THIS event took the `escalate` label off the conversation:
    it was in the event's previous labels (the caller has already seen that
    it is not in the current ones). An event without a label change -- an
    attribute write, or an SLA flip whose `changed_attributes` is null -- is
    never a removal."""
    change = _label_change(payload)
    return change is not None and _ESCALATE_LABEL in change[0]


async def _rearm_escalation_guard(conversation_id: int, payload: dict) -> None:
    """Clear the escalation record once `escalate` is gone, so a genuine
    later re-escalation of the same case notifies again.

    Two cases, told apart by the per-target record (`_TARGETS_ATTR`), which
    only the backend writes and only with ESCALATE_DIALOG_ENABLED on:

    * No record -- every case with that flag off, and every case escalated
      before it: today's rule, unchanged. The stamp is cleared on any event
      that arrives without `escalate`. Level-triggered on purpose: a clear
      that failed, or a removal event that never arrived, is retried by the
      next event instead of leaving a stale stamp that silently suppresses
      the next escalation.
    * A record -- the Escalate dialog or the label path escalated this case.
      Cleared only when this event REMOVED `escalate` (`_escalate_removed`),
      never merely because it is absent. The dialog writes its record
      (targets, stamp, acknowledgement) BEFORE it adds `escalate`, so that
      write's own `conversation_updated`, and each `dept_`/`dealer_` label it
      adds before `escalate`, arrive with the record and without the label.
      Clearing on those wiped the round the dialog had just recorded, and the
      `escalate` label's echo then found an unrecorded case and emailed
      everyone a second time. The same holds for an event with no label
      change at all, such as an SLA status flip (null `changed_attributes`)
      landing in that window. The cost: a removal whose clear fails is not
      retried, so the next escalation emails only people not yet told (never
      a dropped escalation for anyone new).

    Whatever is present of the stamp, the record and the acknowledgement
    stamp is cleared in ONE write (ruling R24): leaving the record would make
    the re-escalation email nobody already told, and leaving the
    acknowledgement would skip the customer -- "remove `escalate` to re-arm"
    keeps meaning a fresh escalation. Only keys actually present are cleared,
    so a case without a record sees today's one-key write.

    Reads everything straight off the webhook payload (Chatwoot's conversation
    event data carries `custom_attributes` and `changed_attributes`), so the
    overwhelmingly common case -- an ordinary `conversation_updated` on a
    conversation that was never escalated -- costs zero API calls. A payload
    that happens not to carry `custom_attributes` simply doesn't re-arm: the
    guard then behaves as a plain once-per-conversation one, which is the safe
    degradation.

    Writing None rather than deleting the key is deliberate: Chatwoot's
    custom-attributes endpoint assigns the whole object and our client merges,
    so a null is how you clear one key without a read-modify-delete race. Every
    reader here tests truthiness, and the resulting `conversation_updated`
    echo re-enters this function with nothing left to clear, so it converges
    in one step rather than looping.
    """
    attrs = payload.get("custom_attributes")
    if not isinstance(attrs, dict):
        return
    if _notified_target_keys(attrs) is not None:
        if not _escalate_removed(payload):
            return
    elif not attrs.get(_NOTIFIED_ATTR):
        return
    clear = {
        key: None for key in (_NOTIFIED_ATTR, _TARGETS_ATTR, _ACK_ATTR) if attrs.get(key)
    }
    try:
        await get_chatwoot_client().set_custom_attributes(conversation_id, clear)
    except Exception:
        logger.exception(
            "maybe_escalate: failed to clear %s on conversation %s",
            ", ".join(clear),
            conversation_id,
        )


async def maybe_escalate(payload: dict) -> None:
    """Handle a Chatwoot `conversation_updated` event: fire the EM-7
    email-channel escalation notification when the `escalate` label is
    present. Escalation stays entirely inside Chatwoot / the agent-bot's
    handoff path -- there is no external ticketing backend to sync to.

    Edge-triggered, not level-triggered: the fan-out runs once per escalation
    and is re-armed when the `escalate` label is removed. `conversation_updated`
    fires on every label/attribute/status write, and nothing removes `escalate`
    on its own -- so without the guard the reply linker's own writes back onto
    the escalated conversation (its stamp, its label, the reopen on the
    customer branch) would re-run the whole fan-out and send the end customer
    a second `Update on your case:` email, plus a duplicate PIC and dealer
    forward, on every single reply.

    Once the backend keeps a per-target record (`escalation_notified_targets`,
    ESCALATE_DIALOG_ENABLED), a `dept_`/`dealer_` label added to an escalated
    case calls the backend again, for that new person only -- see the guard
    table in `_maybe_notify_escalation`.
    """
    conversation_id = payload.get("id")
    labels = payload.get("labels") or []
    if conversation_id is None:
        return
    if _ESCALATE_LABEL not in labels:
        await _rearm_escalation_guard(conversation_id, payload)
        return

    # A child case (master_child.py) is escalated on its master: its own
    # `escalate` label emails nobody.
    if is_child(payload):
        logger.info(
            "maybe_escalate: conversation %s is a child case, escalate the master",
            conversation_id,
        )
        return

    await _maybe_notify_escalation(conversation_id, labels, payload)


def _arrival_time(created: object) -> datetime:
    """When the customer's message arrived, in UTC.

    Chatwoot's webhooks are not consistent about `created_at`: some send epoch
    seconds (a number, or a number in a string), and message_created has been
    seen sending ISO-8601 ("2026-12-09T07:42:22.004Z", proton 9 Dec). Both are
    read; anything unreadable falls back to now rather than skipping the stamp.
    """
    if isinstance(created, (int, float)):
        return datetime.fromtimestamp(float(created), tz=timezone.utc)
    if isinstance(created, str) and created.strip():
        text = created.strip()
        try:
            return datetime.fromtimestamp(float(text), tz=timezone.utc)
        except ValueError:
            pass
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            logger.warning("maybe_stamp_business_hours: unreadable created_at %r", text)
        else:
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


async def maybe_stamp_business_hours(payload: dict) -> None:
    """Handle a Chatwoot `message_created` event: on the FIRST inbound customer
    message, record whether the case arrived inside the inbox's configured
    business hours.

    Why intake is the only correct moment: an operator can edit an inbox's
    working hours at any time, so the same question asked at report time
    ("would this have been in hours under TODAY's config?") is a different
    question from the one the requirement asks ("was it in hours when it
    arrived?"). The flag is a fact about arrival, so it is written once and
    never overwritten -- the same never-overwrite discipline as
    `maybe_stamp_dealer_escalation` below.

    Dispatched from `message_created`, NOT `conversation_updated`: the latter
    fires on every subsequent label write, long after arrival.

    Writes three attributes:
      * `received_in_business_hours` (bool)
      * `received_at_local`  (ISO-8601, in the inbox's timezone)
      * `attend_after`       (ISO-8601) -- only when out of hours

    Fail-open throughout: any Chatwoot error is logged and swallowed, matching
    every other background-task helper in this module.
    """
    settings = get_settings()
    if not settings.business_hours_stamp_enabled:
        return

    conversation = payload.get("conversation") or {}
    conversation_id = conversation.get("id")
    if conversation_id is None:
        return

    # Only a real inbound customer message marks arrival. An agent's reply or a
    # private note is not the customer contacting us.
    if payload.get("message_type") != "incoming" or payload.get("private"):
        return

    try:
        chatwoot = get_chatwoot_client()
        existing = ((await chatwoot.get_conversation(conversation_id)) or {}).get(
            "custom_attributes"
        ) or {}
        # `in`, not truthiness: False is a real answer and must count as stamped.
        if _BUSINESS_HOURS_ATTR in existing:
            return

        inbox_id = conversation.get("inbox_id")
        inbox = (await chatwoot.get_inbox(inbox_id)) or {} if inbox_id is not None else {}

        arrived_at = _arrival_time(payload.get("created_at"))

        tz_name = inbox.get("timezone") or "UTC"
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = timezone.utc

        in_hours = is_within_business_hours(inbox, arrived_at)
        attrs: dict = {
            _BUSINESS_HOURS_ATTR: in_hours,
            "received_at_local": arrived_at.astimezone(tz).isoformat(),
        }
        if not in_hours:
            attrs["attend_after"] = next_working_instant(arrived_at, inbox).isoformat()

        await chatwoot.set_custom_attributes(conversation_id, attrs)
    except Exception:
        logger.exception(
            "maybe_stamp_business_hours: failed for conversation %s",
            conversation_id,
        )


async def maybe_stamp_customer_update(payload: dict) -> None:
    """Handle a Chatwoot `message_created` event: stamp `customer_updated_at`
    the first time an agent tells the customer something AFTER a dealer or PIC
    answered the escalation.

    This is the stop signal for the backend's customer-update clock
    (`features/chat/customer_update.py`), which starts at
    `escalation_replied_at`. It lives here rather than in the backend because
    only this service sees the message stream closely enough to make the
    distinction that matters: the two things that arrive immediately after a
    dealer's reply are the linked reply and the AI draft, and both are
    PRIVATE NOTES. A backend rule inferring "the customer was updated" from
    recent activity would be satisfied by the very notes that start the
    clock, and the clock would clear itself the instant it started.

    So: outgoing, not private, and only on a case whose clock is running.
    Never overwritten -- the first update is the one the SLA is measured
    against; a chattier agent must not be able to move their own deadline.

    Fail-open throughout, like every other background task here.
    """
    settings = get_settings()
    if not settings.escalation_customer_update_enabled:
        return

    conversation = payload.get("conversation") or {}
    conversation_id = conversation.get("id")
    if conversation_id is None:
        return

    # An outgoing public message is the only thing that reaches the customer.
    # A private note is the agent talking to the team, which is exactly what
    # this must not count.
    if payload.get("message_type") != "outgoing" or payload.get("private"):
        return

    try:
        chatwoot = get_chatwoot_client()
        existing = ((await chatwoot.get_conversation(conversation_id)) or {}).get(
            "custom_attributes"
        ) or {}

        # No clock running -> nothing to stop. Checked against the live
        # conversation rather than the webhook's embedded copy, which on
        # message_created can predate the reply linker's own stamp.
        if not existing.get(_REPLIED_ATTR):
            return
        if existing.get(_CUSTOMER_UPDATED_ATTR):
            return

        await chatwoot.set_custom_attributes(
            conversation_id,
            {_CUSTOMER_UPDATED_ATTR: datetime.now(timezone.utc).isoformat()},
        )
    except Exception:
        logger.exception(
            "maybe_stamp_customer_update: failed for conversation %s", conversation_id
        )


async def maybe_stamp_dealer_escalation(payload: dict) -> None:
    """Handle a Chatwoot `conversation_updated` event: stamp a
    `dealer_escalated_at` custom attribute the first time a `dealer_<slug>`
    label appears on the conversation, so the BI turnaround-time view has a
    real escalation timestamp to diff against `resolved_at`. Idempotent
    (never overwrites an existing stamp) and fail-open -- a Chatwoot API
    error here must never affect the rest of the webhook dispatch."""
    conversation_id = payload.get("id")
    labels = payload.get("labels") or []
    if conversation_id is None or not any(_DEALER_LABEL.match(lbl) for lbl in labels):
        return

    try:
        chatwoot = get_chatwoot_client()
        conversation = await chatwoot.get_conversation(conversation_id)
        existing = (conversation or {}).get("custom_attributes") or {}
        if existing.get("dealer_escalated_at"):
            return  # already stamped -- never overwrite

        await chatwoot.set_custom_attributes(
            conversation_id,
            {"dealer_escalated_at": datetime.now(timezone.utc).isoformat()},
        )
    except Exception:
        logger.exception(
            "maybe_stamp_dealer_escalation: failed for conversation %s",
            conversation_id,
        )


def _parse_follow_up_date(raw: str) -> datetime:
    """Parse an operator-supplied ISO-8601 date or date-time.

    A bare date (``2026-08-15``) is accepted and treated as midnight; a naive
    date-time is treated as UTC. Raises ``ValueError`` on anything else --
    callers turn that into an operator-facing message rather than letting it
    propagate.
    """
    parsed = datetime.fromisoformat(raw.strip())
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


async def _reject_follow_up_date(conversation_id: int, message: str) -> None:
    """Clear the just-rejected `follow_up_at` and tell the agent why.

    Clearing (rather than leaving the bad value in place) matters: an
    unparseable or past date left standing would silently never fire as a
    reminder, which is worse than no reminder at all because nothing else
    ever surfaces the mistake. The private note is the one channel
    guaranteed visible on the case the agent is already looking at.
    """
    try:
        chatwoot = get_chatwoot_client()
        await chatwoot.set_custom_attributes(conversation_id, {_FOLLOW_UP_ATTR: None})
        await chatwoot.create_message(conversation_id, message, private=True)
    except Exception:
        logger.exception(
            "maybe_validate_follow_up_date: failed to reject invalid follow-up "
            "date on conversation %s",
            conversation_id,
        )


async def maybe_validate_follow_up_date(payload: dict) -> None:
    """Handle a Chatwoot `conversation_updated` event: validate an
    operator-set `follow_up_at` conversation custom attribute -- a per-ticket
    reminder DATE an agent chooses, distinct from
    `custom_attributes.sla_minutes` (a policy-set *duration* the backend's
    deadline engine reads; see that module's docstring for why the two must
    never merge).

    Chatwoot writes whatever the CRM panel gives it straight through -- there
    is no server-side validation on their end -- so this IS the write
    boundary: an unparseable string or a date already in the past is
    corrected back to cleared (never left standing, see
    `_reject_follow_up_date`) rather than silently accepted or silently
    dropped.

    Validation only ever runs against an operator EDIT, never against an
    echo. Chatwoot resends the whole `custom_attributes` set on every
    `conversation_updated` (see `_FOLLOW_UP_VALIDATED_ATTR` above), so a
    `follow_up_at` that was valid when chosen and has since come due arrives
    again unchanged on the very next unrelated event -- and "the date is now
    in the past" is true of it, exactly as true as it is of a stale value an
    operator just typed in. Only the value's presence in this event tells
    those apart, and `_FOLLOW_UP_VALIDATED_ATTR` supplies that: a value that
    matches the last one this module accepted is left alone, due or not --
    that is the reminder working, not a mistake to correct. A value that
    doesn't match (first time seen, or genuinely changed) is validated fresh.

    Liberal in what "cleared" means on the wire: an empty string, an
    explicit null, or the key being absent from this event's
    `custom_attributes` altogether all count as "nothing to validate" --
    Chatwoot's custom-attribute API sends whatever the CRM panel's
    date-picker clear action gives it, and that has been observed to vary.
    A deliberate clear does not scrub `_FOLLOW_UP_VALIDATED_ATTR`: the only
    way the stale stamp could then wrongly suppress validation is if an
    operator later retypes, character for character, the exact same string
    that was previously accepted -- a narrower failure mode than the one
    this fix closes, and one a genuinely different value (even one second
    off) never hits.

    Fail-open like every helper in this module: a Chatwoot API error here is
    logged and swallowed, never raised out of the background task.
    """
    settings = get_settings()
    if not settings.follow_up_date_enabled:
        return

    conversation_id = payload.get("id")
    if conversation_id is None:
        return

    attrs = payload.get("custom_attributes")
    if not isinstance(attrs, dict) or _FOLLOW_UP_ATTR not in attrs:
        # Attribute wasn't part of this update, or the payload carries no
        # custom_attributes at all -- nothing for us to validate.
        return

    raw = attrs.get(_FOLLOW_UP_ATTR)
    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        return  # a deliberate clear -- valid, cancels the reminder

    raw_str = raw if isinstance(raw, str) else str(raw)

    if attrs.get(_FOLLOW_UP_VALIDATED_ATTR) == raw_str:
        # Chatwoot echoing back a value we already validated -- not a new
        # instruction from an operator. See the docstring above; this is the
        # fix for the "reminder deleted the moment it comes due" finding.
        return

    try:
        follow_up_dt = _parse_follow_up_date(raw_str)
    except ValueError:
        await _reject_follow_up_date(
            conversation_id,
            f'Follow-up date "{raw_str}" could not be understood. Use an '
            "ISO-8601 date or date-time, for example 2026-08-15 or "
            "2026-08-15T09:00:00+08:00.",
        )
        return

    now = datetime.now(timezone.utc)
    if follow_up_dt <= now:
        await _reject_follow_up_date(
            conversation_id,
            f"Follow-up date {raw_str} is in the past (now is "
            f"{now.isoformat(timespec='seconds')}). Choose a date/time after "
            "now.",
        )
        return

    # A valid, genuinely new future date -- already stored correctly by
    # Chatwoot, nothing to correct. Stamp it as validated so a later
    # `conversation_updated` that merely echoes this same value back
    # (including one delivered after the date has come due) is recognised
    # as an echo rather than re-validated and wrongly rejected.
    try:
        await get_chatwoot_client().set_custom_attributes(
            conversation_id, {_FOLLOW_UP_VALIDATED_ATTR: raw_str}
        )
    except Exception:
        logger.exception(
            "maybe_validate_follow_up_date: failed to stamp validated "
            "follow-up date on conversation %s",
            conversation_id,
        )


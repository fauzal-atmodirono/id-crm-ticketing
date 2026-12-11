"""Link an emailed reply back onto the conversation it was escalated from.

Escalation mail leaves with a correlation token (`Reply-To:
…+case<id>@…` plus a `[CASE-<id>]` subject tag -- see the backend's
EscalationNotifier). The reply comes back through the tenant's ordinary
Email inbox, so Chatwoot files it as a NEW conversation with no connection
to the original. This module puts that connection back: it reads the token,
verifies the sender, copies the reply onto the original conversation, and
resolves the throwaway one.

Fail-open like every other background task here: an unparseable payload, an
unknown sender, or an unreachable backend means the reply is simply not
linked -- logged and skipped, never raised. For the sender check that
posture is also the safe one: refusing to link an unverifiable sender is
what stops someone guessing a conversation id to inject a private note.
"""

import logging
import re
from datetime import datetime, timezone
from email.utils import parseaddr

from app.clients.deps import get_chatwoot_client, get_proton_config_client
from app.config import get_settings
from app.services import lifecycle, lifecycle_store
from app.services.case_notes import build_note
from app.services.dedupe import claim_delivery, record_attempt, release_claim

logger = logging.getLogger(__name__)

# Deliberately `escalation_replied`, NOT `dealer_replied`: three consumers
# parse the `dealer_<slug>` label namespace and would read "replied" as a
# real dealer slug -- the BigQuery mapping's `_first_tag(labels,
# _DEALER_TAG)` (backend metrics/mapping.py) would report `dealer =
# "replied"` on a PIC-only escalation, and `sync.maybe_stamp_dealer_
# escalation` would stamp `dealer_escalated_at` on a case never sent to a
# dealer. Both silently corrupt the dealer turnaround-time reporting, so the
# marker stays outside that namespace. The attribute is named to match.
_REPLIED_ATTR = "escalation_replied_at"
# Task 28: which notified target answered, `{"dealer:kl": "<iso>", "dept:cs":
# "<iso>"}` (the key format of `escalation_notified_targets`). Recorded on every
# real reply, not only the first, so the response ranking can credit each
# dealer/department for its OWN answer. The case-level stamp above stays the
# first reply from anyone, because the ladder and the acknowledgement read it.
_REPLIED_TARGETS_ATTR = "escalation_replied_targets"
_TARGETS_ATTR = "escalation_notified_targets"
_REPLIED_LABEL = "escalation_replied"
_ORPHAN_LABEL = "escalation_reply"

# Identical to the backend's escalation_email.FORWARD_BANNER (both tests pin
# the same literal). It leads every forwarded copy, so a copy that comes back
# (someone replied all to it, an auto-responder echoed it) is recognised.
FORWARD_BANNER = "Forwarded by Proton CRM because the reply did not include you. Please reply all."
# Per case, per hour. The banner and the subject check stop a forward from
# being forwarded again, but two auto-responders that slip past the subject
# check would otherwise answer each other's forwards forever.
_FORWARD_CAP_PER_HOUR = 5
# The backend's ForwardReplyIn limits; a longer value would 422 and lose the
# forward, so the agent clamps before the POST.
_MAX_SUBJECT = 500
_MAX_TEXT = 20000
_MAX_ADDRESSES = 50

# Subject prefixes autoresponders use, lowercased. Deliberately prefixes and
# not substrings: "our automatic reply system failed" is a human writing
# about one, and matching it anywhere in the line would suppress a real
# answer. English plus the Malay forms a Proton dealer's mailbox produces.
_AUTO_REPLY_SUBJECTS = (
    "automatic reply",
    "auto reply",
    "autoreply",
    "auto-reply",
    "out of office",
    "out-of-office",
    "away from my mail",
    "on leave",
    "balasan automatik",
    "tidak di pejabat",
)

# `support+case42@host` in a To/Cc header — the primary correlation key.
_ADDRESS_TOKEN = re.compile(r"\+case(\d+)@", re.IGNORECASE)
# `[CASE-42]` in the subject — the fallback for relays that strip
# plus-addressing.
_SUBJECT_TOKEN = re.compile(r"\[CASE-(\d+)\]", re.IGNORECASE)

# Simple trail markers that are always a sign of quoted content.
_SIMPLE_TRAIL_MARKERS = (
    re.compile(r"^On .{0,200}\bwrote:\s*$", re.MULTILINE),
    re.compile(r"^-{2,}\s*Original Message\s*-{2,}\s*$", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^_{5,}\s*$", re.MULTILINE),
)


def _email_meta(message: dict) -> dict:
    attrs = message.get("content_attributes")
    if not isinstance(attrs, dict):
        return {}
    meta = attrs.get("email")
    return meta if isinstance(meta, dict) else {}


def extract_case_id(message: dict) -> int | None:
    """The escalated conversation id this message is a reply to, or None.

    Checks the To/Cc addresses first (a header the sender cannot edit by
    accident), then the subject tag.
    """
    meta = _email_meta(message)
    for key in ("to", "cc"):
        addresses = meta.get(key)
        if isinstance(addresses, str):
            addresses = [addresses]
        if not isinstance(addresses, list):
            continue
        for address in addresses:
            match = _ADDRESS_TOKEN.search(str(address))
            if match:
                return int(match.group(1))
    match = _SUBJECT_TOKEN.search(str(meta.get("subject") or ""))
    return int(match.group(1)) if match else None


def is_auto_reply(message: dict) -> bool:
    """Is this an out-of-office / vacation autoresponder rather than a person?

    This matters more than it looks. A dealer's "I am on leave until Monday"
    is delivered by the same mailbox, from the same allowlisted address, as
    their real answer -- so without this check it stamps
    `escalation_replied_at`, which halts the escalation ladder, records an
    acknowledgement against the SLA, and starts the customer-update clock.
    An away message would satisfy the entire escalation policy.

    Two detectors, because Chatwoot's parsed `content_attributes.email` does
    not reliably carry raw headers:

    * RFC 3834 `Auto-Submitted` (anything but `no`) and the de-facto
      `X-Autoreply` / `X-Autorespond`, read from the email metadata or a
      `headers` map when Chatwoot happens to include them; and
    * the subject prefixes every mail client in practice uses, which is what
      actually catches these on a Chatwoot Email inbox today.

    False negatives are the acceptable failure: a missed auto-reply means a
    reminder that should have been suppressed still goes out, which is
    noise. A false positive would drop a real dealer answer on the floor.
    """
    meta = _email_meta(message)
    headers = meta.get("headers") if isinstance(meta.get("headers"), dict) else {}
    lookup = {str(k).lower().replace("-", "_"): v for k, v in {**meta, **headers}.items()}

    auto_submitted = str(lookup.get("auto_submitted") or "").strip().lower()
    if auto_submitted and auto_submitted != "no":
        return True
    if any(lookup.get(key) for key in ("x_autoreply", "x_autorespond", "x_auto_response_suppress")):
        return True

    subject = str(meta.get("subject") or "").strip().lower()
    # Strip the reply/forward prefixes a mail client may have stacked on
    # top, so "Re: Automatic reply: ..." is still caught.
    while subject.startswith(("re:", "fwd:", "fw:")):
        subject = subject.split(":", 1)[1].strip()
    return subject.startswith(_AUTO_REPLY_SUBJECTS)


def strip_quoted_trail(text: str) -> str:
    """Drop everything from the first quote marker onward.

    Keeps the reply the sender actually typed, so neither the private note
    nor the AI draft re-ingests the whole thread. If stripping would leave
    nothing (the sender top-quoted with no new text), the original is
    returned instead -- an over-eager strip that silently drops the reply is
    worse than a noisy note.
    """
    cut = len(text)

    # Check simple markers: "On ... wrote:", "-----Original Message-----", underscores
    for marker in _SIMPLE_TRAIL_MARKERS:
        match = marker.search(text)
        if match and match.start() < cut:
            cut = match.start()

    # Check "From:" only if followed by Sent:/To:/Subject: within 4 lines
    # (to avoid cutting at "From: ..." in prose paragraphs)
    for match in re.finditer(r"^From: .+$", text, re.MULTILINE):
        end_of_line = match.end()
        remaining_text = text[end_of_line:]
        # Split to get lines after this match
        lines_after = remaining_text.split('\n', 5)  # Max 5 parts
        next_4_lines = lines_after[1:5]  # Skip first part (rest of current line)

        # Check if any of the next 4 lines start with an email header
        has_email_header = any(
            line.lstrip().startswith(('Sent:', 'To:', 'Subject:'))
            for line in next_4_lines
        )
        if has_email_header and match.start() < cut:
            cut = match.start()

    # Check ">" - find trailing quoted block that extends to end of text.
    # Walk backwards from the end to avoid false positives when isolated quotes
    # appear earlier in the body.
    lines = text.split('\n')
    # Find the last non-blank line
    last_non_blank_idx = len(lines) - 1
    while last_non_blank_idx >= 0 and not lines[last_non_blank_idx].strip():
        last_non_blank_idx -= 1

    # If the last non-blank line is quoted, find the start of the trailing block
    if last_non_blank_idx >= 0 and lines[last_non_blank_idx].lstrip().startswith('>'):
        block_start_idx = last_non_blank_idx
        # Walk backwards through blank/quoted lines to find block start
        while block_start_idx > 0:
            prev_line = lines[block_start_idx - 1]
            if not prev_line.strip() or prev_line.lstrip().startswith('>'):
                block_start_idx -= 1
            else:
                break

        # Calculate text position of the block start
        cut_position = sum(len(lines[i]) for i in range(block_start_idx)) + block_start_idx
        if cut_position < cut:
            cut = cut_position

    stripped = text[:cut].strip()
    return stripped or text.strip()


async def maybe_link_escalation_reply(payload: dict) -> None:
    """Handle a Chatwoot `message_created` event: if this is an emailed
    reply carrying an escalation token, copy it onto the escalated
    conversation and close the throwaway one it arrived in.

    Two senders are trusted to link: the conversation's own contact (the
    customer replying to their own ack -- an incoming message is attempted
    first, unstamped since a customer may reply more than once, but Chatwoot
    only allows message_type="incoming" on Api-channel inboxes, so on the
    Channel::Email inboxes this loop actually runs on it always falls back to
    a private note carrying the customer's own words, with the conversation
    reopened either way) and an address in the escalation contact allowlist
    (dealer/PIC -- posted as a private note, stamped and labelled so a
    second internal reply doesn't pile on). These two are checked in that
    order: an address that happens
    to be both the conversation's contact and an allowlisted dealer/PIC is
    classified as the customer, and the allowlist is never consulted for
    it -- a sensible default (the customer's own words go in the customer
    thread), not a security gap, since the allowlist path is strictly more
    restrictive. A reply from neither -- or one that arrives while the
    allowlist itself is unreachable -- is left unlinked: this endpoint has
    no other proof the reply is real, so silently doing nothing is the only
    safe default. Every other "can't tell what this is" case (missing
    token, missing inbox, downstream HTTP failure) is likewise a skip,
    never a raise -- this runs as a background task and an exception here
    only produces an unretrieved-exception log, not a retry.
    """
    settings = get_settings()
    if not settings.escalation_reply_linking_enabled:
        return
    if payload.get("message_type") != "incoming":
        return

    case_id = extract_case_id(payload)
    if case_id is None:
        return

    sender_email = str((payload.get("sender") or {}).get("email") or "").strip().lower()
    if not sender_email:
        return

    reply_conv_id = (payload.get("conversation") or {}).get("id")
    inbox_id = (payload.get("inbox") or {}).get("id")
    if inbox_id is None:
        return

    chatwoot = get_chatwoot_client()
    try:
        inbox = await chatwoot.get_inbox(inbox_id)
        if (inbox or {}).get("channel_type") != "Channel::Email":
            return

        conversation = await chatwoot.get_conversation(case_id)
        if conversation is None:
            logger.info("escalation_replies: conversation %s not found", case_id)
            return
        existing = (conversation or {}).get("custom_attributes") or {}
        contact_email = str(
            ((conversation.get("meta") or {}).get("sender") or {}).get("email") or ""
        ).strip().lower()
        is_customer = bool(contact_email) and sender_email == contact_email

        sender_name = sender_email
        first_reply = not existing.get(_REPLIED_ATTR)
        if not is_customer:
            # The stamp only gates the internal-reply path: a customer
            # replying to their own ack is a normal, repeatable event, but a
            # second dealer/PIC note past the first stamp would just be
            # duplicate noise on top of whatever a human already did with it.
            # With TEAM_REPLY_ENABLED every reply is linked; only the first
            # one stamps, labels, acknowledges and drafts.
            if not first_reply and not settings.team_reply_enabled:
                logger.info(
                    "escalation_replies: conversation %s already linked a reply, skipping",
                    case_id,
                )
                # No second note, but a different target's answer is still its
                # own on-time reply: record it (never raises).
                if not is_auto_reply(payload):
                    await _write_reply_targets(case_id, sender_email, payload)
                return

            proton = get_proton_config_client()
            if proton is None:
                return
            contacts = await proton.get_escalation_contacts()
            if contacts is None:
                logger.warning(
                    "escalation_replies: contact allowlist unavailable, not linking reply "
                    "from %s to conversation %s",
                    sender_email,
                    case_id,
                )
                return
            if sender_email not in contacts:
                logger.info(
                    "escalation_replies: sender %s is not an escalation contact, skipping",
                    sender_email,
                )
                # Surfaced, but only as a pointer. Copying the body onto the
                # case is exactly what the allowlist exists to prevent --
                # a conversation id is guessable, so anyone who can send mail
                # could otherwise inject text into a stranger's case. Naming
                # the address and where to read it lets an agent judge it
                # without this service having judged it for them.
                try:
                    await chatwoot.create_message(
                        case_id,
                        (
                            f"An emailed reply for this case arrived from {sender_email}, "
                            "which is not on the escalation contact list, so it was not "
                            f"linked. Read it on conversation {reply_conv_id} and add the "
                            "address to Escalation Routing if it is genuine."
                        ),
                        private=True,
                    )
                except Exception:
                    logger.exception(
                        "escalation_replies: failed to surface unknown sender %s on "
                        "conversation %s",
                        sender_email,
                        case_id,
                    )
                return
            sender_name = contacts.get(sender_email) or sender_email

        text = strip_quoted_trail(str(payload.get("content") or ""))
        if not text:
            return

        if is_customer:
            # The customer's own words belong in the customer thread as an
            # inbound message, not as an agent note -- and posting one would
            # also reopen the conversation exactly as a real inbound message
            # would. But Chatwoot only accepts message_type="incoming" on
            # Api-channel inboxes; this loop only ever runs on Channel::Email
            # (checked above), so in production that post always 422s
            # ("Incoming messages are only allowed in Api inboxes"). Attempt
            # it anyway -- it is correct and would succeed if this ever runs
            # on an Api inbox -- and fall back to a private note carrying the
            # customer's own text when Chatwoot rejects it. Either way,
            # reopen the conversation directly: that's the part of "reads as
            # an inbound message" still deliverable on any inbox, and it
            # covers both the success case (belt-and-braces, in case some
            # future Chatwoot version silently drops the auto-reopen) and
            # the fallback case (a private note does not reopen anything on
            # its own).
            try:
                await chatwoot.create_message(
                    case_id, text, private=False, message_type="incoming"
                )
            except Exception:
                logger.info(
                    "escalation_replies: incoming post to conversation %s was "
                    "rejected (expected on a Channel::Email inbox -- Chatwoot "
                    "only allows message_type=incoming on Api inboxes); "
                    "falling back to a private note",
                    case_id,
                )
                await chatwoot.create_message(
                    case_id,
                    f"Customer's own reply (from {sender_email}, could not be "
                    f"posted inline -- see conversation {reply_conv_id}):\n\n{text}",
                    private=True,
                )
            await chatwoot.toggle_status(case_id, "open")
        elif is_auto_reply(payload):
            # An away message is not an answer. It arrives from the same
            # allowlisted address as a real reply, so without this branch it
            # would stamp escalation_replied_at -- halting the escalation
            # ladder, satisfying the acknowledgement SLA and starting the
            # customer-update clock, all on "I am on leave until Monday".
            #
            # The note still goes on: an agent seeing that the dealer contact
            # is away is useful, and is the cue to escalate by another route.
            # No stamp, no acknowledgement, no draft -- and deliberately no
            # `escalation_replied` label, so the ladder keeps climbing.
            logger.info(
                "escalation_replies: auto-reply from %s on conversation %s; noted but "
                "not treated as an acknowledgement",
                sender_email,
                case_id,
            )
            if settings.team_reply_enabled and not first_reply:
                # TEAM_REPLY_ENABLED links every reply, so a repeating
                # out-of-office would add a note per message to a case that
                # already has a real reply. The first auto-reply is still noted.
                logger.info(
                    "escalation_replies: case %s already has a reply, not noting the "
                    "auto-reply again",
                    case_id,
                )
            else:
                await chatwoot.create_message(
                    case_id,
                    (
                        f"Automatic reply from {sender_name} <{sender_email}> "
                        "(not counted as a response; the escalation clock is still "
                        f"running):\n\n{text}"
                    ),
                    private=True,
                )
        else:
            # Deliberately note-then-stamp, not the reverse: if
            # create_message fails, the exception below aborts before the
            # stamp is written, so a retry of this event can still land the
            # note. Stamping first would risk permanently losing the reply
            # if the note post failed after the stamp had already landed.
            if settings.team_reply_enabled:
                content, attrs = build_note(
                    "dealer_reply",
                    text,
                    sender=f"{sender_name} <{sender_email}>",
                    mode=settings.case_note_marker,
                )
                await chatwoot.create_message(
                    case_id, content, private=True, content_attributes=attrs
                )
            else:
                await chatwoot.create_message(
                    case_id,
                    f"Reply from {sender_name} <{sender_email}>:\n\n{text}",
                    private=True,
                )
            # Everything below is first-reply semantics: a later reply (linked
            # only under TEAM_REPLY_ENABLED) is just a note.
            if first_reply:
                # ONE write: the case-level stamp and the per-target record (or
                # the empty post-fix marker) land together or not at all. Written
                # later, the marker could be lost to a failing label, ack or
                # draft, leaving the case read as pre-fix for good.
                await chatwoot.set_custom_attributes(
                    case_id,
                    {
                        _REPLIED_ATTR: datetime.now(timezone.utc).isoformat(),
                        **await _reply_targets_update(case_id, sender_email, payload, True),
                    },
                )
                await chatwoot.add_labels(case_id, [_REPLIED_LABEL])

                # A PIC or dealer replying IS the acknowledgement Appendix B
                # asks for, and until now it left no trace the SLA engine could
                # read -- the case still counted as un-answered because no
                # *agent* had typed in Chatwoot. Recorded last and best-effort:
                # it is a reporting signal, and losing it must never cost the
                # note above.
                if settings.escalation_reply_acknowledgement_enabled:
                    await proton.record_acknowledgement(
                        case_id,
                        actor=sender_email,
                        remark=f"Reply from {sender_name} <{sender_email}>",
                    )

                if settings.escalation_reply_draft_enabled:
                    await _post_draft(case_id, text)

            if not first_reply:
                await _write_reply_targets(case_id, sender_email, payload)
            await _maybe_forward(case_id, payload, sender_email, text)

        # Tidy away the throwaway conversation the reply landed in -- but only
        # if it really is a throwaway. Chatwoot does not always file a reply as
        # a new conversation: its SupportMailbox looks up `In-Reply-To` against
        # existing message source ids and, when it hits, threads the reply back
        # onto the ORIGINAL conversation. `reply_conv_id` is then the customer's
        # own live case, and labelling it `escalation_reply`, ending its
        # lifecycle and resolving it would close the case the customer just
        # wrote into -- and swallow the rating survey they should get when it is
        # genuinely resolved later. Nothing needs tidying in that case anyway:
        # the reply is already on the right conversation.
        if reply_conv_id is not None and reply_conv_id != case_id:
            await chatwoot.add_labels(reply_conv_id, [_ORPHAN_LABEL])
            await _close_reply_lifecycle(reply_conv_id)
            await chatwoot.toggle_status(reply_conv_id, "resolved")
    except Exception:
        logger.exception(
            "escalation_replies: failed to link reply to conversation %s", case_id
        )


# `_credited_target` outcomes besides a target key: nobody on this case is to be
# credited (staff, a sender on no target of the existing record, ambiguous, an
# echoed forward copy), or it cannot be said (no record yet, a failed lookup, no
# backend, an older backend).
_NOBODY = None
_UNKNOWN = object()


async def _credited_target(
    case_id: int, notified: set[str], sender_email: str, payload: dict
) -> str | None | object:
    """The single notified target this verified sender answers for.

    Returns the target key; `None` (nobody to credit) for CRM staff, a sender
    on no target of the case's existing record, an ambiguous sender (several:
    logged) or an echoed forward copy; or `_UNKNOWN` when it cannot be said (no
    backend, a failed fetch, an older backend without `targets`, or a case with
    no `escalation_notified_targets` record at all). The banner is checked on
    the text with its quoted trail stripped (what `_maybe_forward` checks): a
    genuine reply-all that merely QUOTES a forwarded copy carries the banner
    only in the quote, and is credited.

    No record is `_UNKNOWN`, not nobody: the case can GAIN a record later (an
    Escalate dialog round, or a label via `/escalation/notify`, seeds the
    earlier label targets at the original time). An empty marker written now
    would make it read post-fix from then on, and the department the AI
    escalated to, whose first reply was never credited, would turn into a miss
    once its window closed. With no marker the case stays legacy and the
    backend credits that single earlier target with the case-level stamp.
    """
    if not notified:
        return _UNKNOWN
    # Known gap, rare: a reply BOTTOM-posted under a quoted forward still carries
    # the banner after the strip (it cuts from the first quote marker or drops a
    # TRAILING `>` block, and a cut that leaves nothing returns the whole text),
    # so that real answer is credited to nobody.
    if FORWARD_BANNER in strip_quoted_trail(str(payload.get("content") or "")):
        return _NOBODY
    proton = get_proton_config_client()
    if proton is None:
        return _UNKNOWN
    by_email = await proton.get_escalation_contact_targets()
    if by_email is None or sender_email not in by_email:
        return _UNKNOWN
    matches = [t for t in by_email[sender_email] if t in notified]
    if len(matches) > 1:
        logger.info(
            "escalation_replies: sender %s belongs to %d notified targets on conversation "
            "%s; reply not attributed to any",
            sender_email,
            len(matches),
            case_id,
        )
    return matches[0] if len(matches) == 1 else _NOBODY


async def _reply_targets_update(
    case_id: int, sender_email: str, payload: dict, first_reply: bool
) -> dict:
    """The attribute update recording which notified target a linked internal
    reply answers: `{escalation_replied_targets: {...}}`, or `{}` for no write.
    Never raises.

    A reply is credited only to the one notified target the verified sender
    belongs to (`_credited_target`); first write wins per key. The attribute's
    PRESENCE (even `{}`) is what tells the backend a case is post-fix, so a
    missing stamp means "did not answer" (measured by window) and not "answered
    before stamps existed" (the legacy single-target rule). Hence:

    * credited: write the key (any reply);
    * nobody to credit: write `{}` only on the case's FIRST linked reply;
    * could not attribute (no `escalation_notified_targets` record yet, lookup
      failed, older backend): write nothing, the case stays legacy, which is
      right for a single-target case. Because of the next rule this is for
      good: a failed lookup on the first reply keeps the case legacy for its
      whole life (conservative by design; a later reply never converts it);
    * a LATER reply on a case that has no attribute is a pre-fix case (the
      case-level stamp predates per-target stamps, or its first reply could not
      be attributed): write nothing at all, or the case would be converted and
      its earlier target measured against a follow-up.

    The value is built from a FRESH read taken right before the write, never
    the handler-start copy, so a stamp or a dialog round written meanwhile is
    kept (ruling R30: a stale re-post could roll back `escalation_notified_
    targets` and get its people emailed again). The backend's round lock is not
    reachable from this service; the caller posts ONLY this attribute, merged
    onto a fresh read by `set_custom_attributes`.
    """
    try:
        chatwoot = get_chatwoot_client()
        conversation = await chatwoot.get_conversation(case_id)
        attrs = (conversation or {}).get("custom_attributes") or {}
        if not first_reply and not isinstance(attrs.get(_REPLIED_TARGETS_ATTR), dict):
            return {}
        raw = attrs.get(_TARGETS_ATTR)
        notified = (
            {str(k).strip().lower() for k in raw if isinstance(k, str)}
            if isinstance(raw, dict)
            else set()
        )
        credited = await _credited_target(case_id, notified, sender_email, payload)
        if credited is _UNKNOWN:
            return {}

        # Fresh again, immediately before the write.
        fresh = await chatwoot.get_conversation(case_id)
        stored = ((fresh or {}).get("custom_attributes") or {}).get(_REPLIED_TARGETS_ATTR)
        current = dict(stored) if isinstance(stored, dict) else {}
        if isinstance(credited, str):
            if current.get(credited):
                return {}
            current[credited] = datetime.now(timezone.utc).isoformat()
        elif isinstance(stored, dict) or not first_reply:
            return {}
        return {_REPLIED_TARGETS_ATTR: current}
    except Exception:
        logger.exception(
            "escalation_replies: failed to work out the replying target on conversation %s",
            case_id,
        )
        return {}


async def _write_reply_targets(case_id: int, sender_email: str, payload: dict) -> None:
    """Write a LATER reply's attribution (the first reply's rides in the same
    write as the case stamp). Never raises."""
    try:
        update = await _reply_targets_update(case_id, sender_email, payload, False)
        if update:
            await get_chatwoot_client().set_custom_attributes(case_id, update)
    except Exception:
        logger.exception(
            "escalation_replies: failed to record the replying target on conversation %s",
            case_id,
        )


def _addresses(value: object) -> list[str]:
    """The lowercased addresses of a To/Cc value (one string or a list)."""
    items = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    out: list[str] = []
    for item in items:
        address = (parseaddr(str(item))[1] or str(item)).strip().lower()
        if address:
            out.append(address)
    return out


async def _maybe_forward(case_id: int, payload: dict, sender_email: str, text: str) -> None:
    """Ask the backend to forward this internal reply to whoever it left out.

    Runs after the dealer_reply note, only when TEAM_REPLY_ENABLED and
    TEAM_REPLY_FORWARD_ENABLED are both on. The backend decides who was left
    out (it knows who the original email went to); the agent only reports the
    reply, so a sender-controlled To/Cc is never trusted for that.

    Skips, each logged: a forward copy that came back (the banner), a message
    with no id, a reply already reported (the claim: once per reply, so a
    redelivered webhook cannot forward twice) and a case over its hourly cap
    (two auto-responders the subject check misses would otherwise answer each
    other's forwards forever). Never raises: a failed forward must not undo the
    link, the stamp or the label.
    """
    settings = get_settings()
    if not (settings.team_reply_enabled and settings.team_reply_forward_enabled):
        return
    try:
        if FORWARD_BANNER in text:
            logger.info("escalation_replies: conversation %s reply is a forward copy", case_id)
            return
        message_id = payload.get("id")
        if not isinstance(message_id, int):
            logger.info("escalation_replies: reply has no message id, not forwarding")
            return
        if not await claim_delivery(f"reply-forward:{message_id}", "team-reply-forward"):
            logger.info("escalation_replies: reply %s already reported", message_id)
            return
        prefix = f"reply-forward-case:{case_id}"
        # Record first and decide on the returned count: counting and then
        # recording lets two concurrent replies both slip under the cap.
        if await record_attempt(prefix, "team-reply-forward", 3600) > _FORWARD_CAP_PER_HOUR:
            logger.warning("escalation_replies: forward cap reached for conversation %s", case_id)
            await _forward_note(case_id, sender_email)
            return
        proton = get_proton_config_client()
        if proton is None:
            return
        meta = _email_meta(payload)
        result = await proton.forward_reply(
            case_id,
            message_id=message_id,
            sender=sender_email,
            to=_addresses(meta.get("to"))[:_MAX_ADDRESSES],
            cc=_addresses(meta.get("cc"))[:_MAX_ADDRESSES],
            subject=str(meta.get("subject") or "")[:_MAX_SUBJECT],
            text=text[:_MAX_TEXT],
        )
        if result is None:
            # The backend never saw (or refused) the report: keeping the claim
            # would make the loss permanent, so free it for a redelivery and
            # tell the agent to forward by hand.
            await release_claim(f"reply-forward:{message_id}")
            await _forward_note(case_id, sender_email)
    except Exception:
        logger.exception("escalation_replies: forward request failed for conversation %s", case_id)


async def _forward_note(case_id: int, sender_email: str) -> None:
    """Private note telling the agent a forward was not requested. Never raises."""
    try:
        await get_chatwoot_client().create_message(
            case_id,
            f"Could not ask for the forward of the reply from {sender_email}; "
            "please forward it by hand.",
            private=True,
        )
    except Exception:
        logger.exception("escalation_replies: forward note failed for conversation %s", case_id)


async def _close_reply_lifecycle(reply_conv_id: int) -> None:
    """End the throwaway conversation's lifecycle before it is resolved.

    `on_conversation_created` seeded this conversation ACTIVE like any other
    new Email thread. Resolving an ACTIVE conversation fires
    `conversation_resolved` -> `lifecycle.on_human_resolved`, which (with
    `LIFECYCLE_SURVEY_ENABLED`, on by default) posts the public
    agent-performance survey -- ie. emails an external dealer or PIC a request
    to rate a Proton agent 1-5. Moving the row to CLOSED first lands it in
    that handler's existing terminal-state guard, which is the same mechanism
    the bot's own survey-complete resolve already relies on; no new suppression
    logic and nothing that can affect a real customer conversation.

    Must run BEFORE `toggle_status`: the guard is read when the resulting
    webhook is handled, so a close written afterwards can lose the race.

    Fail-open on its own, not inside the caller's try: a DB blip here would
    otherwise abort the resolve and leave the throwaway conversation sitting
    open in the agent's inbox, which is a worse outcome than an unwanted
    survey. No `lifecycle_state` mirror either -- this conversation is about
    to be resolved and closed, and the write would only cost another Chatwoot
    round-trip plus another `conversation_updated` echo.
    """
    try:
        await lifecycle_store.transition(reply_conv_id, lifecycle.CLOSED)
    except Exception:
        logger.exception(
            "escalation_replies: failed to close lifecycle for reply conversation %s",
            reply_conv_id,
        )


async def _post_draft(case_id: int, reply_text: str) -> None:
    """Post a KB-grounded customer-facing draft as a second private note.

    Best-effort: the linked note above is the deliverable, the draft is a
    convenience. A backend failure logs and returns.
    """
    proton = get_proton_config_client()
    if proton is None:
        return
    draft = await proton.suggest_reply(
        str(case_id), [f"The dealer replied: {reply_text}"]
    )
    if not draft:
        return
    await get_chatwoot_client().create_message(
        case_id,
        f"Suggested customer reply (draft — review before sending):\n\n{draft}",
        private=True,
    )

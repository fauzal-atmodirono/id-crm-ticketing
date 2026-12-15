"""Orchestrates a single phone call: Twilio Media Stream ⇄ Gemini Live."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import structlog

from chatbot.features.chat.csat import record_csat_on_ticket
from chatbot.features.chat.handoff_note import (
    DealerLine,
    HandoffNote,
    apply_priority,
    conversation_path,
    format_handoff_note,
    handoff_priority,
)
from chatbot.features.chat.nps import record_nps_agent_attribution, record_nps_on_ticket
from chatbot.features.chat.phone.after_hours import ai_path_after_hours_twiml
from chatbot.features.chat.phone.agent_client_resolver import AgentClientResolver, ChainedResolver
from chatbot.features.chat.phone.audio_codec import (
    mulaw8k_to_pcm16k,
    pcm8k_to_mulaw8k,
    pcm24k_to_mulaw8k,
    pcm24k_to_pcm8k,
)
from chatbot.features.chat.phone.call_control import CallControl
from chatbot.features.chat.phone.call_end_note import CALL_ENDED_NOTE
from chatbot.features.chat.phone.call_sync import sync_call_to_chatwoot
from chatbot.features.chat.phone.caller_context import (
    NO_MATCH_GUIDANCE,
    SOURCE_CALLER_ID,
    SOURCE_SPOKEN,
    CallerContext,
    CallerDetails,
    dealer_display,
    language_name,
    mask,
    match_dealer,
    names_contradict,
    names_match,
    normalise_mobile,
    parse_caller_details,
    spoken_match_guidance,
    spoken_match_vehicles,
)
from chatbot.features.chat.phone.handoff_csat_tools import parse_csat_score, parse_nps_score
from chatbot.features.chat.phone.handoff_target import (
    HandoffTargetResolver,
    dial_twiml,
    queue_hold_twiml,
    within_business_hours,
)
from chatbot.features.chat.phone.human_survey import AI_SURVEYED_TAG
from chatbot.features.chat.phone.ivr_router import ivr_base_url
from chatbot.features.chat.phone.kb_tool import dispatch_kb_search
from chatbot.features.chat.phone.live_events import (
    AudioOut,
    InputTranscript,
    Interrupted,
    OutputTranscript,
    ToolCall,
    TurnComplete,
)
from chatbot.features.chat.phone.recording_glossary import PROTON_MODEL_NAMES
from chatbot.features.chat.phone.transcript_classifier import classify
from chatbot.features.chat.phone.transcript_sink import TranscriptSink
from chatbot.features.chat.ports import ConversationLogResult

if TYPE_CHECKING:
    from chatbot.features.chat.phone.audio_ambience import RoomAmbienceProcessor
    from chatbot.features.chat.phone.caller_context import CallerContextService
    from chatbot.features.chat.phone.gemini_live import LiveSession
    from chatbot.features.chat.phone.softphone_registry import SoftphoneRegistry
    from chatbot.features.chat.ports import ConversationLogPort, KnowledgePort
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

# Any Proton model name, as a whole token and case-blind ("x50", "S70",
# "e.MAS 7"): a kb_search query that already has one is about THAT model.
_PROTON_MODEL_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    + "|".join(re.escape(n) for n in sorted(PROTON_MODEL_NAMES, key=len, reverse=True))
    + r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)


def _names_a_proton_model(query: str) -> bool:
    return _PROTON_MODEL_RE.search(query) is not None

# Cap on the two things finalize() awaits on the websocket teardown path: the
# in-flight call-start ticket-create task, and the flush-worker drain. Both
# are, worst case, a handful of sequential Chatwoot HTTP calls at the
# adapter's own 10s-per-call timeout -- without a ceiling, a blackholed
# Chatwoot at hangup could hold the teardown path open for 10s per queued
# block (or ~30s for the ticket create alone) instead of bounded to this.
_FLUSH_DRAIN_TIMEOUT_SECONDS = 10.0

# Bound on the post-call transcript classification (Task 4): a one-shot
# Gemini call in finalize(), same shape as the two bounds above -- an
# unbounded wait here could hold the websocket teardown path open for
# however long a slow/hanging Gemini call takes. A classifier is not a
# source of truth, so timing out is just another failure mode: it falls
# back to today's exact binary status rule, same as any other classify()
# failure.
_CLASSIFY_TIMEOUT_SECONDS = 10.0

# Whole-branch review fix (Important 7): the three awaits above are each
# bounded, but everything finalize() does AFTER the drain was not -- the
# fallback ticket create (3-4 sequential HTTP calls), classification write
# (GET+POST merge) plus the division label (GET+POST), the closing comment
# plus toggle_status, set_ticket_external_id (another merge) and CSAT
# (comment + union-tag), all at the adapter's own 10s-per-call timeout and
# applied PER PHASE. Worst case that is ~200s of teardown, which under a
# Chatwoot brownout with concurrent calls pins one WebSocket handler task
# per call. One ceiling over the whole tail caps that; on expiry the
# transcript is logged (truncated -- see _log_transcript) so the call is
# still recoverable. 60s is deliberately generous: it must not fire on a
# merely-slow Chatwoot, only on a wedged one.
_FINALIZE_TAIL_TIMEOUT_SECONDS = 60.0

# Whole-branch review fix (Important 11): call transcripts are customer
# voice content on a PDPA-scoped feature. The rest of this package keeps
# recording URLs out of agent-visible text and behind a
# `call_recording.listen` permission; writing the same content untruncated
# into plain application logs would undo that. The failure paths that log a
# transcript do so to make the call RECOVERABLE, and a few hundred
# characters plus the true length is enough to identify and triage the
# call without dumping the whole conversation into log storage.
_LOG_TRANSCRIPT_MAX_CHARS = 400

# FIX-78: finalize()'s short closing comment when the stream ended because
# the caller was redirected to a human (a dial or the call queue), not
# because they hung up. The call goes on -- answered, held, transferred --
# so "[Call ended]" here (proton conv 336, written before the agent even
# answered) told agents a live call was over. "[Call ended]" itself is now
# written when the caller's call really ends: see `call_end_note.py`.
HANDED_OVER_NOTE = "[AI handed the call over — the caller is still on the line]"

# Review fix (Important 1): unlike the ticket-create/recording-start tasks
# above (both detached, precisely so a slow Chatwoot/Twilio call never
# stalls audio), `_attempt_transfer` runs INLINE inside `pump()` -- it's
# the only coroutine forwarding Gemini audio to Twilio, and there's a real
# {"status": ...} the model needs back before it can react, so it can't
# simply be detached the same way. Bounding both awaits keeps a
# blackholed Chatwoot or Twilio from turning "the caller hears a couple
# seconds of dead air during a transfer" (expected -- a live redirect is
# not free) into "the caller hears dead air indefinitely". Both are
# shorter than ChatwootAdapter._request's own 10s timeout so THESE bounds
# are the ones that actually fire; a real Twilio/Chatwoot API call is
# typically sub-second, so these are generous, not tight. A timeout here is
# just another failure mode -- same as any other resolve()/redirect()
# failure, it falls back to today's exact "ticket_created" behaviour.
#
# Whole-branch review fix (Important 6): the resolve() half is no longer
# the routine cost it was. `HandoffTargetResolver.prefetch()` is fired as
# a detached task at call start (see handle_twilio), so by the time a
# handoff tool call arrives -- always many seconds into a call -- the
# business-hours answer is already cached and resolve() returns without
# any HTTP at all. This bound now only covers the cold path (prefetch
# disabled, still in flight, or expired), so the inline dead air on the
# common path is just the redirect. The redirect bound is in turn dropped
# from 5.0 to 3.0 so the worst case a caller can hear is ~3s of silence,
# not ~10s; `call_control._TWILIO_HTTP_TIMEOUT_SECONDS` was lowered
# alongside it to stay SHORTER than this bound, preserving Task 6's
# invariant that a slow redirect FAILS on the SDK side (leaving
# `_transfer_dialed` consistent) rather than being abandoned mid-flight by
# this bound.
#
# Whole-branch review fix (Important 8): this ONE bound now covers up to
# THREE network lookups when the softphone chain is cold (assignee,
# registry, business hours), not the single lookup it was sized for. A
# slow-but-not-failing one could consume the whole budget by itself and
# starve the PSTN fallback of a chance to even try. `agent_client_resolver.
# ChainedResolver` now applies its own per-resolver sub-bound
# (`_RESOLVER_TIMEOUT_SECONDS`) so a slow resolver costs a ring stage, not
# the fallback -- this outer bound remains the audio-pump guarantee of
# last resort.
_HANDOFF_RESOLVE_TIMEOUT_SECONDS = 5.0
_HANDOFF_REDIRECT_TIMEOUT_SECONDS = 3.0

# Caller context (2026-11-09): a handoff on a call whose conversation is still
# being created waits at most this long for it, so the ringing softphone can
# carry the conversation id. Inline in pump(), hence short.
_HANDOFF_TICKET_WAIT_SECONDS = 2.0
# How many numbers one call may look up through lookup_caller -- enough for
# a misheard number or two, not enough to walk the customer base.
_MAX_CALLER_LOOKUPS = 3
# deny_caller_identity waits at most this long for a caller write already running.
_DENY_WRITE_WAIT_SECONDS = 2.0


# Barge-in (2026-11-09): after the Live API reports an interruption, audio and
# output transcript of the CANCELLED answer can still be in flight. They are
# dropped until the caller's new turn shows up (any input transcript), the
# model closes its turn, or this window passes -- whichever is first. The
# window is derived from the VAD silence window (_interrupt_drop_seconds):
# the real next answer only starts after the caller has finished speaking
# PLUS that silence, and the interruption fires when the caller STARTS
# speaking, so a window shorter than the silence can never swallow it.
_INTERRUPT_DROP_MAX_SECONDS = 1.0
_INTERRUPT_DROP_SILENCE_SHARE = 0.8

# The PDPA notice played over the stream (phone_fast_start_enabled): if
# Twilio never confirms it played (its "mark" echo), stop holding the model's
# audio this long after the notice should have ended -- and never record.
_ANNOUNCEMENT_GRACE_SECONDS = 5.0

# Scripts spoken on a Malaysian line (English / Bahasa Melayu are Latin,
# Chinese is Han, Tamil is Tamil). A caller row whose content is mostly
# outside these -- the 27 Oct call transcribed background noise as Hindi --
# is kept on the record but marked unclear, and does not count as the caller
# having spoken. Digits are content in any script (a phone number, a price).
_SERVED_SCRIPTS = (
    "LATIN",
    "CJK",
    "HIRAGANA",
    "KATAKANA",
    "FULLWIDTH",
    "BOPOMOFO",
    "TAMIL",
)


def _served(c: str) -> bool:
    return c.isdigit() or unicodedata.name(c, "").startswith(_SERVED_SCRIPTS)


def is_unclear_transcript(text: str) -> bool:
    """True for a caller row that is noise rather than speech: no letters or
    digits at all, or mostly characters of a script nobody here speaks.
    Decided per ROW (see PhoneBridge._close_user_row), never per fragment."""
    content = [c for c in text if c.isalnum()]
    if not content:
        return True
    return sum(1 for c in content if _served(c)) * 2 < len(content)


def _log_transcript(body: str) -> str:
    """Truncate a transcript for structured logging (Important 11).

    Every site that logs a transcript does so on a failure path, to keep
    the call recoverable when Chatwoot never got it. That goal is met by a
    prefix plus the true length; the full customer-voice body does not
    belong in unguarded application logs on a PDPA-scoped feature.
    """
    if len(body) <= _LOG_TRANSCRIPT_MAX_CHARS:
        return body
    return f"{body[:_LOG_TRANSCRIPT_MAX_CHARS]}... [truncated, {len(body)} chars total]"


class PhoneBridge:
    def __init__(  # noqa: PLR0915 -- one statement per piece of per-call state
        self,
        live: LiveSession,
        knowledge_port: KnowledgePort,
        conversation_log_port: ConversationLogPort,
        send_twilio: Callable[[dict[str, object]], Awaitable[None]],
        settings: Settings,
        *,
        clock: Callable[[], float] | None = None,
        call_control: CallControl | None = None,
        handoff_resolver: HandoffTargetResolver | None = None,
        softphone_registry: SoftphoneRegistry | None = None,
        presence_fetcher: Any | None = None,
        call_queue: Any | None = None,
        caller_service: CallerContextService | None = None,
        caller_context: CallerContext | None = None,
        dealer_slugs: list[str] | None = None,
        announcement_mark: str | None = None,
        announcement_seconds: float = 0.0,
        announcement_sent_at: float | None = None,
        timing: dict[str, Any] | None = None,
        stream_started_at: float | None = None,
        greeting_prompt: str | None = None,
        outbound_ambience: RoomAmbienceProcessor | None = None,
    ) -> None:
        self._live = live
        self._now = clock or time.monotonic
        self._outbound_ambience = outbound_ambience
        # 2026-11-09 turn-taking. `announcement_mark` is set when router.py
        # played the PDPA recording notice over the stream itself (fast
        # start) and asked Twilio to echo this mark once it has played:
        # until then the model's audio is held here (Twilio would queue it
        # behind the notice anyway, but a barge-in "clear" would wipe the
        # notice too), and recording does not start.
        self._announcement_mark = announcement_mark
        self._announcement_pending = announcement_mark is not None
        self._announcement_seconds = announcement_seconds
        # time.monotonic() when router.py sent the notice frames; the watchdog
        # deadline counts from there (the bridge is built after the Live
        # connect, seconds later).
        self._announcement_sent_at = announcement_sent_at
        self._announcement_watchdog: asyncio.Task[None] | None = None
        self._held_audio: list[dict[str, object]] = []
        # Monotonic deadline of the post-interruption drop window, or None.
        self._drop_until: float | None = None
        # The next ASSISTANT text starts a new transcript row (after a turn
        # end or an interruption) instead of being glued onto the last one.
        self._assistant_turn_ended = False
        # R40: while the notice plays, caller audio is dropped (never sent to
        # Gemini, never transcribed); this is set once it has played (mark
        # echo) or is given up on (watchdog) -- a handoff waits for it.
        self._announcement_done = asyncio.Event()
        if not self._announcement_pending:
            self._announcement_done.set()
        silence = settings.gemini_live_vad_silence_duration_ms / 1000
        self._interrupt_drop_seconds = min(
            _INTERRUPT_DROP_MAX_SECONDS, _INTERRUPT_DROP_SILENCE_SHARE * silence
        )
        # The caller row being spoken: (index in self.transcript, raw text),
        # judged unclear-or-speech as a whole when it closes (R41).
        self._user_row: tuple[int, str] | None = None
        self._user_row_streaming = False
        self._caller_spoke = False
        self._greeted = False
        self._greeting_prompt = greeting_prompt
        self._greet_after_notice = False
        # One phone_call_timing log per call (no numbers, no PII).
        self._timing = timing
        self._stream_started_at = stream_started_at
        self._timing_logged = False
        # 2026-11-16 call gaps: the silence a caller hears after they stop
        # talking (last caller fragment -> next model audio), one
        # phone_turn_timing line per assistant turn. None = no caller words
        # pending (the greeting, or the gap already logged).
        self._last_caller_at: float | None = None
        self._turn_no = 0
        # True from the assistant's first forwarded audio until TurnComplete /
        # Interrupted: fragments arriving meanwhile (late transcription, line
        # noise) are not a new caller turn and must not log a phantom gap.
        self._assistant_speaking = False
        # 2026-11-09 caller context. `caller_service` is passed only when
        # phone_caller_context_enabled is on; None keeps every code path
        # below exactly as it was (anonymous ticket, no caller tools, the old
        # handoff note). `caller_context` is the pre-greeting lookup for a
        # verified number (None = no usable caller ID: the model asks and
        # calls lookup_caller).
        self._caller_service = caller_service
        self._caller_ctx = caller_context
        self._caller_phone: str | None = caller_context.phone if caller_context else None
        self._caller_source: str = caller_context.source if caller_context else SOURCE_SPOKEN
        self._dealer_slugs = list(dealer_slugs or [])
        self.caller_details = CallerDetails()
        self._caller_dealer_slug: str | None = None
        self._caller_lookups = 0
        # Fix round 1: a number is only CONFIRMED -- allowed to put the call on
        # that number's contact and to fill that contact's fields -- when the
        # network says so (caller ID), it is an allowlisted demo number
        # (web_call_as), or the caller told it AND the name they gave matched
        # the record server-side (lookup_caller / save_caller_details). A told
        # number that is not confirmed is kept on the call's own conversation
        # as unverified and nothing else.
        self._caller_confirmed = (
            caller_context is not None and caller_context.source != SOURCE_SPOKEN
        )
        # The number contact writes are pinned to (fix round 2): the one that
        # was confirmed, never a number told later in the call.
        self._confirmed_phone: str | None = self._caller_phone if self._caller_confirmed else None
        # The last told-number lookup, and the numbers whose one name check
        # (R38) this call has already used -- per NUMBER, so re-telling the
        # same number buys no second guess.
        self._spoken_pending: CallerContext | None = None
        # PHONE_CALLER_ID_DENIAL_ENABLED: the matched contact's name once the
        # caller said they are not that person (None = never denied).
        self._identity_denied_name: str | None = None
        self._contact_writes_blocked = False
        self._spoken_tried: set[str] = set()
        # Set once the caller is confirmed (or no longer worth waiting for); a
        # call with no confirmed number defers its conversation create until
        # then, so the conversation lands on the right contact.
        self._caller_known = asyncio.Event()
        if (self._caller_phone and self._caller_confirmed) or caller_service is None:
            self._caller_known.set()
        self._caller_write_task: asyncio.Task[None] | None = None
        self._caller_write_pending = False
        # 2026-11-09 handoff note (features/chat/handoff_note.py): with
        # handoff_note_enabled the structured note is posted at the handoff
        # (so the answering agent has it, with the live transcript link),
        # and finalize() posts it only if that never landed.
        self._handoff_note_task: asyncio.Task[None] | None = None
        self._handoff_note_posted = False
        self._knowledge = knowledge_port
        self._log_port = conversation_log_port
        self._send_twilio = send_twilio
        self._settings = settings
        # Package C Task 5: injectable for tests (never construct a real
        # Twilio client from a test -- see call_control.py's own docstring);
        # defaults to a real CallControl otherwise. CallControl's own
        # constructor is cheap and never raises -- it only builds the
        # underlying twilio.rest.Client lazily, on first actual API call --
        # so constructing one here unconditionally is safe even when
        # phone_recording_enabled is off.
        self._call_control = call_control if call_control is not None else CallControl(settings)
        # Package C Task 6: same injectable-for-tests shape as call_control
        # above. Constructing one unconditionally is safe even when
        # phone_handoff_enabled is off -- resolve() checks the flag first
        # and never touches the log port otherwise.
        self._softphone_registry = softphone_registry
        # Lets the resolver fan out when a conversation has no assignee -- the
        # normal case for an inbound phone call.
        self._presence_fetcher = presence_fetcher
        # B-IVR-08 / FIX-60: the call queue store (router.py passes it only
        # when PHONE_QUEUE_ENABLED is on and a store is wired). None = the
        # no-target branch of _attempt_transfer behaves exactly as before.
        self._call_queue = call_queue
        # Final review C1/M1: the queue visit + status callback are opened in
        # their own task once a redirect has succeeded, shielded from pump()'s
        # cancellation (the redirect tears the stream down at once);
        # finalize() settles it, like every other detached task here.
        self._queue_visit_task: asyncio.Task[None] | None = None
        # Final review I6: the caller was sent to the after-hours message +
        # voicemail; finalize() leaves the `[Handoff unanswered]` marker.
        self._after_hours_redirected = False
        self._rebuild_handoff_resolver(handoff_resolver)
        # Review fix (Important 2): once a redirect has actually been
        # accepted by Twilio, the call is mid-<Dial> -- a SECOND
        # request_human_handoff arriving before the websocket tears down
        # (e.g. the model retries after a slow first response) must not
        # issue a second calls.update(), which would replace the
        # in-progress <Dial> and restart the ring from zero. Mirrors
        # _recording_start_attempted's "at most once" shape, but keyed on
        # SUCCESS (a failed attempt should still be retryable) rather than
        # "was attempted".
        self._transfer_dialed = False
        self.stream_sid: str | None = None
        self.call_sid: str | None = None
        self.transcript: list[tuple[str, str]] = []
        self.handoff: dict[str, str] | None = None
        self.csat_score: int | None = None
        # P8 task 5: mutually exclusive with csat_score in practice -- the
        # tool list built in router.py's phone_stream offers exactly ONE of
        # submit_csat/submit_nps per call (never both), based on whether the
        # call was sampled for NPS before the Gemini Live session opened.
        self.nps_score: int | None = None
        # Ticket created at call start (Task 3), not just at hangup, so a
        # live transcript has somewhere to stream into. None until the
        # "start" event fires with the flag on, or (fallback) until
        # finalize() creates it the old way.
        self.ticket_id: str | None = None
        self._sink = TranscriptSink(
            flush_seconds=settings.phone_transcript_flush_seconds,
            now=clock or time.monotonic,
        )
        # Queued live-transcript blocks are posted by a single detached
        # worker task, one at a time, so Chatwoot latency never stalls the
        # audio pump AND blocks land in the order they were spoken (posting
        # each block as its own concurrent task would race on the network).
        self._flush_queue: asyncio.Queue[str] = asyncio.Queue()
        self._flush_worker: asyncio.Task[None] | None = None
        # Ticket creation at "start" is fire-and-forget (see handle_twilio):
        # a blackholed Chatwoot must not hold up Gemini's greeting or the
        # first bytes of caller audio. finalize() awaits this task so it
        # never races finalize()'s own decision to reuse vs. fall back.
        self._ticket_create_task: asyncio.Task[None] | None = None
        # Package C Task 5: recording is attempted at most ONCE per call
        # (unlike the ticket-create task above, which retries on the next
        # "start" event if it failed). A Twilio recording is a real, billed
        # resource, so a reconnect/duplicate "start" event must not risk
        # kicking off a second concurrent recording on the same call.
        self._recording_start_attempted = False
        # Fire-and-forget, same shape as _ticket_create_task -- see
        # _maybe_start_recording. finalize() awaits this (bounded) purely so
        # it isn't silently destroyed mid-flight on a fast hangup; nothing
        # downstream depends on its result.
        self._recording_task: asyncio.Task[None] | None = None
        # Whole-branch review fix (Important 6): warms
        # HandoffTargetResolver's business-hours answer OFF the audio path,
        # so `_attempt_transfer` -- which runs INLINE in pump(), the sole
        # Gemini->Twilio forwarder -- doesn't pay a `GET /inboxes/{id}` on
        # every handoff while caller audio keeps arriving and nothing goes
        # back. Fire-and-forget, same shape as the two tasks above; nothing
        # downstream depends on it (resolve() still does the check itself
        # if the cache is cold).
        self._handoff_prefetch_task: asyncio.Task[None] | None = None
        # True once ANY live block has been successfully posted (during
        # pump() or finalize()'s own forced flush) -- lets finalize() avoid
        # posting the whole transcript a second time when it's already in
        # the ticket turn-by-turn.
        self._live_blocks_posted = False
        # True once ANY live block failed to post (exception, a non-OK
        # ConversationLogResult, or no ticket to post to). Deliberately
        # tracked SEPARATELY from _live_blocks_posted: some blocks can
        # succeed while another fails (e.g. a transient blip mid-call), and
        # in that case the failed turn would be permanently missing from
        # the ticket if finalize() trusted _live_blocks_posted alone and
        # skipped the full-transcript fallback. One duplicated transcript
        # on a degraded call is a far better outcome than a silently
        # missing turn on a customer's record.
        self._live_blocks_failed = False
        # Lazily built, cached google-genai client for post-call transcript
        # classification (Task 4). Only ever touched from finalize() when
        # phone_transcript_classification_enabled is on -- see _genai().
        self._genai_client: Any | None = None

    def _rebuild_handoff_resolver(self, injected: Any | None = None) -> None:
        """Compose the handoff resolver chain: the assigned agent's softphone
        first, the static PSTN hunt group behind it.

        Order is the feature. Stage 1 returning None is the normal case (no
        assignee, nobody registered, flag off) and must fall through to the
        behaviour every tenant has today -- which is why this is a chain and
        not a replacement.

        `injected` keeps the existing test seam: a caller that passes its own
        resolver gets exactly that resolver, unchained.

        Reviewer note (fix round 1, Finding 1): this is called explicitly --
        from `__init__` once, and again by any test that reassigns
        `self._settings` on an already-built bridge (see
        `test_softphone_disabled_is_byte_identical_to_today`) -- rather than
        via a `_settings` property/setter. Nothing in production reassigns
        `_settings` on a live bridge, so an automatic-rebuild-on-assignment
        setter was side-effecting complexity on a hot-path class for a need
        that was purely a test-fixture artifact.
        """
        if injected is not None:
            self._handoff_resolver = injected
            return
        pstn = HandoffTargetResolver(self._settings, self._log_port)
        if not self._settings.phone_agent_softphone_enabled or self._softphone_registry is None:
            self._handoff_resolver = pstn
            return
        self._handoff_resolver = ChainedResolver(
            [
                AgentClientResolver(
                    self._settings,
                    self._log_port,
                    self._softphone_registry,
                    lambda: self.ticket_id,
                    self._presence_fetcher,
                ),
                pstn,
            ]
        )

    def _handoff_parameters(self) -> dict[str, str]:
        """Context the ringing browser shows BEFORE the agent accepts.

        `reason`/`summary` are model-generated; `handoff_target._parameters_xml`
        escapes them. Truncated because Twilio caps the total TwiML size and a
        rambling summary on a live call is not worth a TwiML error.
        """
        handoff = self.handoff or {}
        params = {
            "conversation_id": str(self.ticket_id or ""),
            "reason": str(handoff.get("reason") or "")[:200],
            "summary": str(handoff.get("summary") or "")[:400],
        }
        if self._caller_service is not None:
            # Caller context: who is on the line, so the agent's ringing card
            # shows it and accepting opens their Customer 360 (fork 0091).
            # `caller` is the same key FIX-15's transfer already uses for the
            # customer's number.
            who, vehicle, dealer = self._caller_summary()
            params["caller"] = self._caller_phone or ""
            params["caller_name"] = who[:80]
            params["vehicle"] = vehicle[:80]
            params["dealer"] = dealer[:80]
            if self._caller_phone and (
                self._caller_source != SOURCE_CALLER_ID or not self._caller_confirmed
            ):
                # Told by the caller / chosen in the demo console, not proven
                # by the network: the card says so (fork 0091).
                params["caller_unverified"] = "1"
            if self._caller_phone and self._caller_confirmed:
                # Only a confirmed number may auto-open its Customer 360 on
                # Accept (fork 0091); an unconfirmed one is a stranger's.
                params["caller_confirmed"] = "1"
        return {k: v for k, v in params.items() if v}

    # --- caller context (2026-11-09) ---------------------------------------

    def _single_candidate(self) -> Any | None:
        return self._caller_ctx.single if self._caller_ctx is not None else None

    def _effective_dealer_slug(self) -> str | None:
        """What the caller said (confidently matched) wins; else the known
        customer's last dealer label."""
        if self._caller_dealer_slug:
            return self._caller_dealer_slug
        single = self._single_candidate()
        return single.last_dealer if single is not None and single.last_dealer else None

    def _caller_summary(self) -> tuple[str, str, str]:
        """(who, vehicle, dealer) for the handoff note and ring parameters.
        Full values -- these go to the CRM / an authenticated agent, never to
        the model or the logs."""
        d = self.caller_details
        who = self._caller_name()
        model, plate = self._caller_vehicle()
        vehicle = " ".join(x for x in (model, plate) if x)
        slug = self._effective_dealer_slug()
        dealer = dealer_display(slug) if slug else d.dealer_text
        return who, vehicle, dealer

    def _caller_name(self) -> str:
        single = self._single_candidate()
        return self.caller_details.name or (single.name if single is not None else "")

    def _caller_vehicle(self) -> tuple[str, str]:
        """(model, plate): what the caller said, completed from the known
        customer's only car when it does not contradict it."""
        d = self.caller_details
        single = self._single_candidate()
        model, plate = d.model, d.plate
        if single is not None and len(single.vehicles) == 1:
            v = single.vehicles[0]
            if not plate and (not model or model.lower() == v.model.lower()):
                plate = v.plate
            model = model or v.model
        return model, plate

    def _note_dealer(self) -> DealerLine:
        """The handoff note's dealer: confirmed only when the caller named
        it and it matched; the usual dealer from history is shown as not
        confirmed (controller ruling 9 Nov: never labelled from history)."""
        if self._caller_dealer_slug:
            return DealerLine(slug=self._caller_dealer_slug, confirmed=True)
        single = self._single_candidate()
        if single is not None and single.last_dealer:
            return DealerLine(slug=single.last_dealer, confirmed=False)
        return DealerLine(text=self.caller_details.dealer_text)

    def _handoff_note(self, ticket_id: str) -> HandoffNote:
        handoff = self.handoff or {}
        reason = handoff.get("reason", "")
        summary = handoff.get("summary", "")
        model, plate = self._caller_vehicle()
        if self._identity_denied_name:
            summary = f"{summary} (Caller said they are not {self._identity_denied_name}.)".strip()
        return HandoffNote(
            channel="Phone call",
            reason=reason,
            summary=summary,
            priority=handoff_priority(texts=[reason, summary]),
            name=self._caller_name(),
            mobile=self._caller_phone or "",
            mobile_unverified=bool(self._caller_phone)
            and (self._caller_source != SOURCE_CALLER_ID or bool(self._identity_denied_name)),
            vehicle_model=model,
            vehicle_plate=plate,
            dealer=self._note_dealer(),
            transcript_path=conversation_path(self._settings.chatwoot_account_id, ticket_id),
        )

    async def _post_handoff_note(self, ticket_id: str) -> None:
        """The one structured note + priority + the phone marker (external_id
        = phone-<CallSid>, which /escalation/notify reads to send no written
        customer ack for a call). Idempotent per call.

        ``_handoff_note_posted`` is set only on ConversationLogResult.OK, so
        a swallowed Chatwoot failure (FAILED, no exception) leaves finalize()
        to retry the note. Residual edge, kept on purpose: if the handoff
        task is cancelled by finalize()'s settle timeout AFTER Chatwoot
        accepted the post but before the flag is set, finalize() posts the
        note a second time -- a duplicate note beats a missing one."""
        if self._handoff_note_posted:
            return
        note = self._handoff_note(ticket_id)
        result = await self._log_port.append_conversation_comment(
            ticket_id, format_handoff_note(note), status="open"
        )
        if result != ConversationLogResult.OK:
            _log.warning("phone_handoff_note_not_posted", call_sid=self.call_sid)
            return
        self._handoff_note_posted = True
        try:
            await apply_priority(self._log_port, ticket_id, note.priority)
            if self.call_sid:
                await self._log_port.set_ticket_external_id(ticket_id, f"phone-{self.call_sid}")
        except Exception as e:
            _log.warning("phone_handoff_note_extras_failed", call_sid=self.call_sid, error=str(e))

    def _schedule_handoff_note(self) -> None:
        if not self._settings.handoff_note_enabled or self._handoff_note_task is not None:
            return
        self._handoff_note_task = asyncio.create_task(self._handoff_note_when_ticket())

    async def _handoff_note_when_ticket(self) -> None:
        try:
            if self.ticket_id is None and self._ticket_create_task is not None:
                await asyncio.gather(self._ticket_create_task, return_exceptions=True)
            if self._caller_write_task is not None:
                # So a just-said name/plate is in the note.
                await asyncio.gather(self._caller_write_task, return_exceptions=True)
            if self.ticket_id is None:
                return  # finalize() posts it
            await self._post_handoff_note(self.ticket_id)
        except Exception as e:
            _log.warning("phone_handoff_note_deferred", call_sid=self.call_sid, error=str(e))

    async def _settle_handoff_note_task(self) -> None:
        if self._handoff_note_task is None:
            return
        try:
            await asyncio.wait_for(self._handoff_note_task, timeout=_FLUSH_DRAIN_TIMEOUT_SECONDS)
        except Exception as e:
            _log.error("phone_finalize_handoff_note_failed", call_sid=self.call_sid, error=str(e))

    def _ticket_customer(self) -> tuple[str | None, str | None]:
        """(customer_name, customer_phone) for ensure_conversation_ticket."""
        if self._caller_service is None or not self._caller_phone or not self._caller_confirmed:
            # An unconfirmed told number never picks the contact (fix round 1).
            return None, None
        single = self._single_candidate()
        return (single.name or None) if single is not None else None, self._caller_phone

    def _attach_kw(self, customer_phone: str | None) -> dict[str, bool]:
        """`attach_by_phone=True` (the adapter may attach to the contact that
        owns the number) only for a confirmed number. Every ConversationLogPort
        implementation accepts the keyword (Zendesk/NoOp ignore it); it is
        still sent only when true so a flag-off call's create is
        byte-identical to before."""
        if customer_phone and self._caller_confirmed and customer_phone == self._confirmed_phone:
            return {"attach_by_phone": True}
        return {}

    def _confirm_spoken(self, said_name: str) -> bool:
        """Confirm the pending told number if exactly one of its contacts has
        a first name matching what the caller said (server-side, never the
        model's judgement)."""
        ctx = self._spoken_pending
        if ctx is None or not said_name or ctx.phone in self._spoken_tried:
            return False
        # R38: one name check per number per call, whatever its outcome.
        self._spoken_tried.add(ctx.phone)
        hits = [c for c in ctx.candidates if names_match(said_name, c.name)]
        if len(hits) != 1:
            if self._caller_service is not None:
                self._caller_service.record_spoken_failure(ctx.phone)
            return False
        self._caller_ctx = CallerContext(phone=ctx.phone, source=SOURCE_SPOKEN, candidates=hits)
        self._caller_phone = ctx.phone
        self._caller_confirmed = True
        self._confirmed_phone = ctx.phone
        self._caller_known.set()
        return True

    def _unconfirm_spoken(self) -> None:
        """Drop a told-number confirmation (a new number was told, or the
        caller's name contradicts it). From here on nothing is written to any
        contact and no record name is shown next to the number. If the
        conversation already exists it stays on the contact it was created
        on -- Chatwoot cannot move it -- but it gets no further contact
        writes."""
        if self._caller_source != SOURCE_SPOKEN:
            return
        self._caller_ctx = None
        self._caller_confirmed = False
        self._confirmed_phone = None
        if self.ticket_id is None:
            self._caller_known.clear()

    async def _deferred_ticket_create(self, call_sid: str) -> None:
        """No caller ID: give the caller a chance to say their number
        (lookup_caller) so the conversation is created on THEIR contact; a
        handoff, hangup or the deadline stops the wait. The live transcript
        is not lost meanwhile -- the sink keeps buffering until a ticket
        exists, then posts what it has."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(
                self._caller_known.wait(),
                timeout=self._settings.phone_caller_number_wait_seconds,
            )
        await self._create_ticket_at_start(call_sid)

    async def _handle_deny_caller_identity(self) -> dict[str, Any]:
        """The caller says they are not the matched contact. Mirrors
        `_unconfirm_spoken` but for ANY confirmed match (caller ID too): the
        identity, name prefix and contact writes stop for the rest of the
        call. The phone number and its source stay on the case, no contact
        data is touched, and the denial is recorded on the case. A conversation
        that already exists stays on the contact it was created on (Chatwoot
        cannot move it)."""
        if (
            self._caller_service is None
            or not self._settings.phone_caller_id_denial_enabled
        ):
            return {"error": "unknown tool: deny_caller_identity"}
        ctx = self._caller_ctx
        if not self._caller_confirmed or ctx is None or not ctx.candidates:
            return {"status": "nothing_to_clear"}
        single = ctx.single
        # First name only: the case belongs to the new caller now.
        denied = (single.first_name or single.name) if single is not None else ""
        self._identity_denied_name = denied or "the registered contact"
        # Blocks any write still queued behind a save_caller_details that came
        # before this call, then waits (bounded) for one already running.
        self._contact_writes_blocked = True
        task = self._caller_write_task
        if task is not None and not task.done():
            await asyncio.wait({task}, timeout=_DENY_WRITE_WAIT_SECONDS)
        if self.caller_details.name and names_match(self.caller_details.name, denied):
            self.caller_details = dataclasses.replace(self.caller_details, name="")
        self._caller_ctx = None
        self._caller_confirmed = False
        self._confirmed_phone = None
        if self.ticket_id is None:
            self._caller_known.clear()
        _log.info("phone_caller_identity_denied", call_sid=self.call_sid)
        self._schedule_caller_write()
        return {
            "status": "cleared",
            "guidance": "Apologise briefly, ask the caller's name, and treat them as a new "
            "caller. Never use the earlier name, car or dealer; call save_caller_details "
            "with what they tell you.",
        }

    async def _handle_lookup_caller(self, args: dict[str, object]) -> dict[str, Any]:  # noqa: PLR0911 -- one return per tool outcome
        if self._caller_service is None:
            return {"error": "unknown tool: lookup_caller"}
        if self._caller_lookups >= _MAX_CALLER_LOOKUPS:
            return {
                "status": "limit_reached",
                "guidance": "Do not look up another number; continue as a new caller.",
            }
        phone = normalise_mobile(str(args.get("mobile_number") or ""))
        said_name = " ".join(str(args.get("caller_name") or "").split())
        if phone is None:
            self._caller_lookups += 1
            return {
                "status": "invalid_number",
                "guidance": "That is not a complete mobile number. Ask the caller to repeat it "
                "digit by digit, or continue without it.",
            }
        if not said_name:
            return {
                "status": "need_name",
                "guidance": "Ask the caller for their name first, then call lookup_caller "
                "again with mobile_number and caller_name.",
            }
        self._caller_lookups += 1
        if (
            self._caller_confirmed
            and phone == self._confirmed_phone
            and self._caller_ctx is not None
            and self._caller_ctx.single is not None
        ):
            # The already-confirmed number told again: same answer, no new
            # name check.
            return self._match_response(self._caller_ctx.single)
        # A new number replaces whatever was told before; a confirmation of
        # an earlier number is dropped.
        self._caller_source = SOURCE_SPOKEN
        self._unconfirm_spoken()
        self._spoken_pending = None
        self._caller_phone = phone
        matched = False
        if phone in self._spoken_tried:
            # Its one name check was used earlier in this call (round 3).
            _log.info("phone_caller_lookup_retry_refused", phone=mask(phone))
        elif self._caller_service.allow_spoken_lookup(phone):
            ctx = await self._caller_service.lookup(phone, SOURCE_SPOKEN)
            self._spoken_pending = ctx
            matched = self._confirm_spoken(said_name)
        else:
            _log.warning("phone_caller_lookup_rate_limited", phone=mask(phone))
        _log.info(
            "phone_caller_lookup_tool", call_sid=self.call_sid, phone=mask(phone), matched=matched
        )
        # Record the told number on the case even if nothing else is said.
        self._schedule_caller_write()
        if not matched or self._caller_ctx is None or self._caller_ctx.single is None:
            # The same answer for "no such number" and "wrong name": the
            # tool is not an oracle for who owns a number.
            return {"status": "no_match", "guidance": NO_MATCH_GUIDANCE}
        return self._match_response(self._caller_ctx.single)

    @staticmethod
    def _match_response(c: Any) -> dict[str, Any]:
        result: dict[str, Any] = {"status": "match", "vehicles": spoken_match_vehicles(c)}
        if c.last_dealer:
            result["usual_dealer"] = dealer_display(c.last_dealer)
        result["guidance"] = spoken_match_guidance(c)
        return result

    def _handle_save_caller_details(self, args: dict[str, object]) -> dict[str, Any]:
        if self._caller_service is None:
            return {"error": "unknown tool: save_caller_details"}
        details = parse_caller_details(dict(args))
        if details.name and self._caller_source == SOURCE_SPOKEN and self._spoken_pending:
            # A told number: a name that CONTRADICTS its confirmation (a
            # distinctive word that does not fit) undoes it; a shorter one
            # ("Muhammad" after "Muhammad Hafiz") does not. It never
            # CONFIRMS one -- the lookup's caller_name was the one try (R38).
            single = self._single_candidate() if self._caller_confirmed else None
            if single is not None and names_contradict(details.name, single.name):
                self._unconfirm_spoken()
        self.caller_details = self.caller_details.merged(details)
        if details.dealer_text:
            self._caller_dealer_slug = match_dealer(details.dealer_text, self._dealer_slugs)
        self._schedule_caller_write()
        return {"status": "saved", "dealer_matched": bool(self._caller_dealer_slug)}

    def _schedule_caller_write(self) -> None:
        """CRM writes for what the caller said run detached (the tool reply
        must not wait on Chatwoot) and one after another (later details are
        merged over earlier ones in order)."""
        if self._caller_service is None:
            return
        self._caller_write_pending = True
        prev = self._caller_write_task
        self._caller_write_task = asyncio.create_task(self._run_caller_write(prev))

    async def _run_caller_write(self, prev: asyncio.Task[None] | None) -> None:
        if prev is not None:
            await asyncio.gather(prev, return_exceptions=True)
        try:
            await asyncio.wait_for(
                self._write_caller_when_ticket(),
                timeout=self._settings.phone_caller_save_timeout_seconds,
            )
        except Exception as e:
            # Left pending: finalize() applies it once the ticket exists. Info,
            # not warning: waiting for a not-yet-created conversation is normal.
            _log.info(
                "phone_caller_write_deferred", call_sid=self.call_sid, error_type=type(e).__name__
            )

    async def _write_caller_when_ticket(self) -> None:
        if self.ticket_id is None and self._ticket_create_task is not None:
            await asyncio.gather(self._ticket_create_task, return_exceptions=True)
        if self.ticket_id is None:
            return  # finalize() will apply it
        await self._apply_caller(self.ticket_id)

    async def _apply_caller(self, ticket_id: str) -> None:
        if self._caller_service is None:
            return
        await self._caller_service.save(
            ticket_id=ticket_id,
            phone=self._caller_phone,
            source=self._caller_source,
            details=self.caller_details,
            dealer_slug=self._caller_dealer_slug,
            # Pinned: only the number that was confirmed, never a later one.
            contact_writes=(
                self._caller_confirmed
                and self._caller_phone is not None
                and self._caller_phone == self._confirmed_phone
            ),
            # Passed only with the denial flag on so every other save is unchanged.
            **(
                {
                    "write_allowed": lambda: not self._contact_writes_blocked,
                    **(
                        {"identity_denied_name": self._identity_denied_name}
                        if self._identity_denied_name
                        else {}
                    ),
                }
                if self._settings.phone_caller_id_denial_enabled
                else {}
            ),
        )
        # No dealer_<slug> label here, not even on a handoff (controller
        # ruling 9 Nov 2026): reports count that label as "escalated to
        # dealer", and a handoff to customer service is not that. The
        # confirmed dealer stays on the conversation as caller_dealer; the
        # agent's `escalate` label applies dealer_<slug> via
        # /escalation/notify (features/chat/handoff_note.py).
        self._caller_write_pending = False

    async def _prepare_handoff_context(self) -> None:
        """Before ringing an agent: stop waiting for a number, give a
        still-running conversation create a short chance to finish (so the
        ring carries the conversation id)."""
        self._caller_known.set()
        task = self._ticket_create_task
        if self.ticket_id is None and task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=_HANDOFF_TICKET_WAIT_SECONDS)
            except Exception as e:
                _log.warning(
                    "phone_handoff_ticket_not_ready",
                    call_sid=self.call_sid,
                    error_type=type(e).__name__,
                )

    async def _settle_caller_write_task(self) -> None:
        if self._caller_write_task is None:
            return
        try:
            await asyncio.wait_for(self._caller_write_task, timeout=_FLUSH_DRAIN_TIMEOUT_SECONDS)
        except Exception as e:
            _log.error("phone_finalize_caller_write_failed", call_sid=self.call_sid, error=str(e))

    async def handle_twilio(self, msg: dict[str, object]) -> None:
        event = msg.get("event")
        if event == "start":
            start = msg.get("start")
            if isinstance(start, dict):
                sid = start.get("streamSid")
                self.stream_sid = str(sid) if sid is not None else None
                csid = start.get("callSid")
                self.call_sid = str(csid) if csid is not None else None
                if (
                    self.call_sid
                    and self.ticket_id is None
                    and (self._ticket_create_task is None or self._ticket_create_task.done())
                    and self._settings.phone_transcript_live_enabled
                ):
                    # Fire-and-forget: NEVER await this here. This branch also
                    # runs mid-call if Twilio resends "start" on a reconnect,
                    # which is inside from_twilio()'s receive loop feeding
                    # caller audio to Gemini -- an inline await would stall
                    # that audio, not just call setup. ensure_conversation_
                    # ticket can take up to ~30s (several sequential HTTP
                    # calls) on a blackholed Chatwoot; that must never show up
                    # as dead air. The `ticket_id is None` guard alone isn't
                    # enough to stop a second concurrent create on a rapid
                    # reconnect (ticket_id stays None until the task actually
                    # runs), so also check the task itself isn't still
                    # in-flight.
                    create = (
                        self._create_ticket_at_start(self.call_sid)
                        if self._caller_known.is_set()
                        else self._deferred_ticket_create(self.call_sid)
                    )
                    self._ticket_create_task = asyncio.create_task(create)
                if self._announcement_pending and self._announcement_watchdog is None:
                    self._announcement_watchdog = asyncio.create_task(
                        self._run_announcement_watchdog()
                    )
                if (
                    self.call_sid
                    and not self._recording_start_attempted
                    and self._settings.phone_recording_enabled
                    # PDPA: with the notice played over the stream, recording
                    # waits for Twilio's confirmation that it has played.
                    and not self._announcement_pending
                ):
                    # Fire-and-forget, same reasoning as the ticket-create
                    # task just above: the Twilio REST call (via
                    # asyncio.to_thread inside CallControl) must never delay
                    # the greeting or the first bytes of caller audio.
                    self._recording_start_attempted = True
                    self._recording_task = asyncio.create_task(
                        self._maybe_start_recording(self.call_sid)
                    )
                if (
                    self._settings.phone_handoff_enabled
                    or self._settings.phone_agent_softphone_enabled
                ) and (self._handoff_prefetch_task is None or self._handoff_prefetch_task.done()):
                    # Fire-and-forget, same reasoning again: the
                    # business-hours lookup is a real Chatwoot GET, and
                    # doing it here (once, at call setup) instead of
                    # inline in _attempt_transfer is what keeps the
                    # transfer path from stalling the audio pump.
                    self._handoff_prefetch_task = asyncio.create_task(
                        self._handoff_resolver.prefetch()
                    )
        elif event == "media":
            media = msg.get("media")
            if isinstance(media, dict):
                payload = media.get("payload")
                if payload and not self._announcement_pending:
                    # R40 (PDPA-conservative): nothing the caller says over
                    # the notice reaches Gemini, so none of it is answered or
                    # transcribed before the notice has played.
                    pcm = mulaw8k_to_pcm16k(base64.b64decode(str(payload)))
                    await self._live.send_audio(pcm)
        elif event == "mark":
            mark = msg.get("mark")
            name = mark.get("name") if isinstance(mark, dict) else None
            if self._announcement_pending and name == self._announcement_mark:
                await self._announcement_played()
        # "stop"/"connected" need no action here; finalize() runs on socket close.

    # --- turn-taking (2026-11-09) ---------------------------------------------

    async def _announcement_played(self) -> None:
        """Twilio confirmed the PDPA notice has played: release the held
        model audio and only now start the recording."""
        self._announcement_pending = False
        if self._announcement_watchdog is not None and not self._announcement_watchdog.done():
            self._announcement_watchdog.cancel()
        await self._release_held_audio()
        # Only now may a waiting handoff redirect: the held line is sent.
        self._announcement_done.set()
        await self._greet_if_deferred()
        if (
            self.call_sid
            and not self._recording_start_attempted
            and self._settings.phone_recording_enabled
        ):
            self._recording_start_attempted = True
            self._recording_task = asyncio.create_task(self._maybe_start_recording(self.call_sid))

    def _announcement_wait_left(self) -> float:
        total = self._announcement_seconds + _ANNOUNCEMENT_GRACE_SECONDS
        if self._announcement_sent_at is None:
            return total
        return max(0.0, self._announcement_sent_at + total - time.monotonic())

    async def _run_announcement_watchdog(self) -> None:
        await asyncio.sleep(self._announcement_wait_left())
        await self.announcement_watchdog_expired()

    async def announcement_watchdog_expired(self) -> None:
        """No confirmation the notice played: stop holding the model's audio
        (the caller must not sit in silence) but fail CLOSED on recording --
        nothing proves the notice was heard."""
        if not self._announcement_pending:
            return
        self._announcement_pending = False
        # Never record this call: the notice is unproven.
        self._recording_start_attempted = True
        _log.warning("phone_announcement_unconfirmed_no_recording", call_sid=self.call_sid)
        await self._release_held_audio()
        self._announcement_done.set()
        await self._greet_if_deferred()

    async def greet_when_ready(self) -> None:
        """Greet (``greeting_prompt``) now, or -- while the notice is still
        playing -- right after it (mark echo / watchdog). Once per call."""
        if self._greeting_prompt is None:
            return
        if self._announcement_pending:
            self._greet_after_notice = True
            return
        await self.greet_if_caller_silent(self._greeting_prompt)

    async def _greet_if_deferred(self) -> None:
        if self._greet_after_notice and self._greeting_prompt is not None:
            self._greet_after_notice = False
            await self.greet_if_caller_silent(self._greeting_prompt)

    async def _release_held_audio(self) -> None:
        held, self._held_audio = self._held_audio, []
        for frame in held:
            await self._send_twilio(frame)

    async def greet_if_caller_silent(self, prompt: str) -> bool:
        """Ask the model to greet, once, and only if the caller has not
        spoken yet -- a caller who already said "Hello" is answered by the
        model's normal turn, and a second, injected greeting is exactly the
        double "Hello! How can I help you today?" heard live."""
        if self._greeted or self._caller_spoke:
            return False
        send = getattr(self._live, "send_greeting", None)
        if send is None:
            return False
        self._greeted = True
        try:
            await send(prompt)
        except Exception as e:
            _log.warning("phone_greeting_prompt_failed", call_sid=self.call_sid, error=str(e))
            return False
        return True

    def _in_drop_window(self) -> bool:
        if self._drop_until is None:
            return False
        if self._now() >= self._drop_until:
            self._drop_until = None
            return False
        return True

    def _log_timing(self, first_audio_ms: int | None) -> None:
        if self._timing is None or self._timing_logged:
            return
        self._timing_logged = True
        _log.info(
            "phone_call_timing",
            call_sid=self.call_sid,
            first_model_audio_ms=first_audio_ms,
            **self._timing,
        )

    async def _forward_model_audio(self, event: AudioOut) -> None:
        if self._in_drop_window():
            return  # the cancelled answer's tail
        if not self.stream_sid:
            return
        if not self._timing_logged and self._stream_started_at is not None:
            self._log_timing(round((self._now() - self._stream_started_at) * 1000))
        if self._last_caller_at is not None:
            self._turn_no += 1
            _log.info(
                "phone_turn_timing",
                call_sid=self.call_sid,
                turn=self._turn_no,
                gap_ms=round((self._now() - self._last_caller_at) * 1000),
            )
            self._last_caller_at = None
        self._assistant_speaking = True
        if self._outbound_ambience is not None:
            pcm8k = pcm24k_to_pcm8k(event.pcm)
            mulaw = pcm8k_to_mulaw8k(self._outbound_ambience.process_pcm16(pcm8k))
        else:
            mulaw = pcm24k_to_mulaw8k(event.pcm)
        frame: dict[str, object] = {
            "event": "media",
            "streamSid": self.stream_sid,
            "media": {"payload": base64.b64encode(mulaw).decode()},
        }
        if self._announcement_pending:
            self._held_audio.append(frame)
            return
        await self._send_twilio(frame)

    def _stamp_caller_fragment(self) -> None:
        """Start (or extend) the turn gap at a caller fragment -- unless the
        assistant is mid-answer, where a fragment is a late transcription or
        noise, not a new turn."""
        if not self._assistant_speaking:
            self._last_caller_at = self._now()

    async def _on_interrupted(self) -> None:
        """Caller barge-in: the model's answer is cancelled. Stop it on the
        line (Twilio "clear") and drop what is still in flight of it. During
        the PDPA notice nothing is cleared -- only the held model audio is
        dropped, the notice keeps playing."""
        if self._outbound_ambience is not None:
            self._outbound_ambience.reset()
        self._drop_until = self._now() + self._interrupt_drop_seconds
        self._assistant_turn_ended = True
        if self._announcement_pending:
            self._held_audio = []
            return
        if self.stream_sid:
            await self._send_twilio({"event": "clear", "streamSid": self.stream_sid})

    def _add_user_fragment(self, text: str) -> None:
        """Caller transcript fragments build one row; whether it is speech is
        decided on the row so far (for the greeting) and finally when it
        closes (R41: a stray first fragment never marks real speech)."""
        if self._user_row is None:
            # A plain append, never the merging _append_transcript: the
            # assistant output that closed the previous caller row may have
            # been dropped (interrupt tail), leaving transcript[-1] a USER
            # row this one must not be written over.
            self.transcript.append(("USER", text))
            self._user_row = (len(self.transcript) - 1, text)
            self._user_row_streaming = False
        else:
            idx, so_far = self._user_row
            so_far += text
            self.transcript[idx] = ("USER", so_far)
            self._user_row = (idx, so_far)
        live = self._settings.phone_transcript_live_enabled
        if self._user_row_streaming:
            if live:
                self._sink.add("USER", text)
        elif not is_unclear_transcript(self._user_row[1]):
            # Speech after all: the live transcript gets the row so far and
            # from here on every fragment as it comes (a long turn still
            # shows up during the call).
            self._caller_spoke = True
            self._user_row_streaming = True
            if live:
                self._sink.add("USER", self._user_row[1])

    def _close_user_row(self) -> None:
        """Judge the finished caller row: noise is kept, marked "(unclear)".
        A row that never became speech reaches the live transcript only now,
        with that mark."""
        if self._user_row is None:
            return
        idx, text = self._user_row
        self._user_row = None
        if self._user_row_streaming:
            return  # speech, already streamed
        text = f"(unclear) {text}"
        self.transcript[idx] = ("USER", text)
        if self._settings.phone_transcript_live_enabled:
            self._sink.add("USER", text)

    async def _create_ticket_at_start(self, call_sid: str) -> None:
        """Create the conversation's ticket as soon as the call starts.

        Runs as a detached background task (see handle_twilio) so a slow or
        blackholed Chatwoot never delays the greeting or caller audio.
        ``ensure_conversation_ticket`` is keyed on session_id (find-or-
        create), so a retried/duplicated "start" event, or finalize()'s own
        fallback create, safely resolves to the SAME ticket -- never a
        second one for the same call.

        Fail-open covers more than exceptions: ``ConversationLogPort``
        implementations are not required to raise on failure.
        ``ChatwootAdapter`` in particular fails open by returning
        ``session_id`` itself (its own find-or-create sentinel for "the
        create didn't get an id back") rather than raising, and deliberately
        does NOT cache that outcome, so a later call retries instead of
        repeating the failure forever. Treating that truthy-but-fake id as a
        real ticket would silently stream every live block at a conversation
        that doesn't exist, so it's treated identically to an exception.

        (This sentinel check is inherently adapter-specific -- a different
        ``ConversationLogPort`` implementation that fails open to some other
        fixed placeholder id, rather than echoing ``session_id``, wouldn't be
        caught by an ``== session_id`` comparison. Known and accepted for
        now: the port protocol doesn't standardize a failure sentinel, and
        ``ChatwootAdapter`` is the only implementation this ships against.)

        Deliberately excluded from that error path: Chatwoot being
        DELIBERATELY disabled (``chatwoot_enabled=False``, e.g. a
        phone-only tenant with no Chatwoot integration at all) also returns
        this sentinel, but is expected, quiet behaviour, not a failure --
        logging it at ERROR would fire on every single call for such a
        tenant and look like a standing outage.
        """
        session_id = f"phone-{call_sid}"
        customer_name, customer_phone = self._ticket_customer()
        try:
            ticket_id = await self._log_port.ensure_conversation_ticket(
                session_id=session_id,
                subject=f"[phone] Conversation {session_id}",
                customer_name=customer_name,
                customer_phone=customer_phone,
                **self._attach_kw(customer_phone),
            )
        except Exception as e:
            _log.error("phone_ticket_create_failed", session_id=session_id, error=str(e))
            return
        if ticket_id == session_id:
            if self._settings.chatwoot_enabled:
                _log.error(
                    "phone_ticket_create_failed",
                    session_id=session_id,
                    error="log port returned the session_id sentinel (create failed, fail-open)",
                )
            else:
                _log.info("phone_ticket_create_skipped_chatwoot_disabled", session_id=session_id)
            return
        self.ticket_id = ticket_id
        await sync_call_to_chatwoot(
            self._log_port,
            call_sid=call_sid,
            ticket_id=ticket_id,
            direction="incoming",
            status="in_progress",
            started_at=int(time.time()),
            meta={
                "to_number": self._settings.twilio_phone_number,
                "handled_by": "ai",
            },
        )

    def _recording_status_callback_url(self) -> str:
        base = self._settings.twilio_webhook_base_url
        if not base:
            return ""
        return f"{base.rstrip('/')}/webhooks/phone/recording-status"

    def _dial_status_action_url(self, final: bool = False) -> str:
        base = self._settings.twilio_webhook_base_url
        if not base:
            return ""
        # Stage 1 hands its outcome to the stage-2 handler; without the
        # softphone there is no stage 2 and the outcome is final. `final=True`
        # (an immediate fan-out, which IS stage 2) also uses the plain route.
        suffix = "/fanout" if self._settings.phone_agent_softphone_enabled and not final else ""
        return f"{base.rstrip('/')}/webhooks/phone/dial-status{suffix}"

    async def _maybe_start_recording(self, call_sid: str) -> None:
        """Start Twilio call recording once, fire-and-forget from
        handle_twilio's "start" branch -- same shape as
        _create_ticket_at_start, for the same reason: a slow or blackholed
        Twilio REST call must never delay the greeting or caller audio.

        Fails CLOSED on two things, deliberately unlike every other path in
        this package (see config.py's phone_recording_announcement
        docstring) -- both are "voice data would be captured with no
        guarantee of notice, or no way to ever find it again", which is the
        exact class of harm Step 4's fail-closed rule exists for, not the
        general fail-open rule the rest of this package follows:

        1. Malaysia's PDPA requires the caller hear a recorded-line notice
           BEFORE recording starts. If phone_recording_enabled is on but no
           announcement is configured, this refuses to start recording at
           all (logged at WARNING), rather than recording without notice.
           The gate stays here, on the same setting `router.py`'s TwiML
           `<Say>` is built from, so "recording on, announcement empty" can
           never become "recorded but not disclosed" -- whichever of the
           two paths is examined.
        2. If no status-callback URL can be built (twilio_webhook_base_url
           unset), a recording started anyway would capture the customer's
           voice with nothing that can ever attach it to a ticket or apply
           the retention policy -- an untracked, orphaned recording.

        WHO ACTUALLY SPEAKS THE NOTICE: `router.py`'s `phone_incoming`
        emits it as a `<Say>` in the same `<Response>` immediately before
        `<Connect><Stream>` (see `twiml.connect_stream_twiml`'s
        `announcement` parameter). TwiML verbs run in document order, so
        that notice provably precedes the Media Stream -- whose "start"
        event is the only thing that triggers this method, and therefore
        the only thing that can trigger recording. The disclosure is
        sequenced by construction.

        FAST START (phone_fast_start_enabled, 2026-11-09): when the notice
        audio is cached, the TwiML carries no `<Say>`; router.py's
        phone_stream plays the notice as media frames on the stream and ends
        it with a Twilio mark. This method is then NOT triggered by "start":
        it runs only from `_announcement_played`, i.e. once Twilio echoes
        that mark -- Twilio's own confirmation the notice has PLAYED. If the
        echo never comes (`announcement_watchdog_expired`) or the audio was
        missing, the call is never recorded. While the notice plays, the
        caller's audio is not sent to Gemini at all (R40), so nothing is
        answered or transcribed before the disclosure either.

        Whole-branch review fix (Important 4): this method used to ALSO
        queue a text hint asking the Gemini model to speak the same notice
        "verbatim, before anything else". Once Task 6 made the `<Say>`
        deterministic, that hint stopped being reinforcement and became a
        SECOND reading of the notice -- in a different voice, seconds after
        the first, on every recorded call. It is gone; the `<Say>` is the
        single disclosure.
        """
        announcement = self._settings.phone_recording_announcement
        if not announcement:
            _log.warning("phone_recording_no_announcement_configured", call_sid=call_sid)
            return
        callback = self._recording_status_callback_url()
        if not callback:
            _log.warning("phone_recording_no_callback_base_configured", call_sid=call_sid)
            return
        sid = await self._call_control.start_recording(call_sid, callback)
        if sid:
            _log.info("phone_recording_started", call_sid=call_sid, recording_sid=sid)
        # A falsy sid means CallControl.start_recording already logged the
        # failure itself (bad credentials, Twilio API error, construction
        # failure, ...) -- fail-open, the call simply continues unrecorded.

    def _poll_transcript_flush(self) -> None:
        """Check whether the sink has a block due to post, and if so queue
        it for the detached flush worker.

        Called on EVERY pump() loop tick -- not only right after a
        transcript fragment is added -- because ``TranscriptSink`` has no
        clock of its own: its flush-interval timer only advances when
        something calls ``take_if_due()``. Restricting this call to the
        InputTranscript/OutputTranscript branches would mean a long
        assistant reply (all AudioOut/OutputTranscript, no new caller
        speech) never gets polled between transcript fragments, so a
        completed caller turn could sit unposted until finalize()'s forced
        flush at call end -- silently defeating "live" streaming.
        """
        if self.ticket_id is None:
            return
        block = self._sink.take_if_due()
        if block is None:
            return
        self._flush_queue.put_nowait(block)
        if self._flush_worker is None or self._flush_worker.done():
            self._flush_worker = asyncio.create_task(self._run_flush_worker())

    async def _run_flush_worker(self) -> None:
        """Drain the flush queue, posting one block at a time.

        Runs as a task detached from pump()'s event loop so a slow or
        failing Chatwoot call never stalls the audio pump; posting blocks
        one-at-a-time (rather than one task per block) is what keeps them
        landing in the ticket in the order they were spoken -- concurrent
        HTTP calls could otherwise complete out of order. A failed post is
        logged and skipped, not retried, so one bad block can't wedge every
        block queued after it.
        """
        while True:
            try:
                block = self._flush_queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            ticket_id = self.ticket_id
            if ticket_id is None:
                # Not reachable via the current call sites (both only queue
                # once self.ticket_id is set) but drain rather than abandon:
                # returning here would leave this and every later queued
                # block stuck behind a worker that's already exited.
                _log.error(
                    "phone_transcript_flush_no_ticket",
                    call_sid=self.call_sid,
                    block=_log_transcript(block),
                )
                self._live_blocks_failed = True
                continue
            try:
                result = await self._log_port.append_conversation_comment(ticket_id, block)
            except Exception as e:
                _log.error("phone_transcript_flush_failed", call_sid=self.call_sid, error=str(e))
                self._live_blocks_failed = True
                continue
            if result != ConversationLogResult.OK:
                _log.error(
                    "phone_transcript_flush_failed", call_sid=self.call_sid, result=str(result)
                )
                self._live_blocks_failed = True
                continue
            self._live_blocks_posted = True

    def _append_transcript(self, role: str, text: str) -> None:
        # Gemini Live streams transcription as incremental deltas; concatenate
        # consecutive same-role fragments into one coherent turn rather than many
        # short rows. (If a live smoke test ever shows CUMULATIVE transcripts
        # instead of deltas, switch this to replace-last instead of concatenate.)
        if self.transcript and self.transcript[-1][0] == role:
            prev_role, prev_text = self.transcript[-1]
            self.transcript[-1] = (prev_role, prev_text + text)
        else:
            self.transcript.append((role, text))

    async def _handle_tool_call(self, event: ToolCall) -> None:
        """Answer one tool call, timed (phone_tool_timing: name, ms, outcome;
        never the arguments). A tool that raises is still answered with an
        error -- an unanswered tool call leaves the model, and the caller, in
        silence for the rest of the call."""
        started = self._now()
        outcome = "ok"
        try:
            outcome = await self._dispatch_tool_call(event)
        except Exception as exc:
            outcome = "error"
            _log.warning(
                "phone_tool_failed", name=event.name, call_id=event.id, error_type=type(exc).__name__
            )
            await self._live.send_tool_response(
                event.id, event.name, {"error": f"tool failed: {event.name}"}
            )
        finally:
            _log.info(
                "phone_tool_timing",
                call_sid=self.call_sid,
                name=event.name,
                ms=round((self._now() - started) * 1000),
                outcome=outcome,
            )

    def _kb_query_with_car_model(self, query: str) -> str:
        """PHONE_KB_SINGLE_CAR_MODEL_ENABLED: prefix the caller's only car's
        model onto a kb_search query so a bare "warranty" retrieves that car's.

        Left alone (the query is returned unchanged) when:
        * the flag is off;
        * the caller is not CONFIRMED -- a caller-ID match cannot be cleared
          mid-call, so "this is not Ahmad" is only honoured for told numbers
          (`_unconfirm_spoken`); skipping whenever the identity is unconfirmed
          is the safe reading of that;
        * the caller does not have exactly one known car;
        * the query already names ANY Proton model ("S70 price" from an X50
          owner must stay about the S70), or that car's own model.
        """
        if not self._settings.phone_kb_single_car_model_enabled or not self._caller_confirmed:
            return query
        single = self._single_candidate()
        if single is None:
            return query
        known = [v for v in single.vehicles if v.model or v.plate]
        if len(known) != 1:
            return query
        model = (known[0].model or "").strip()
        if not model or not query or model.casefold() in query.casefold():
            return query
        if _names_a_proton_model(query):
            return query
        return f"{model} {query}"

    async def _dispatch_tool_call(self, event: ToolCall) -> str:
        """Run the tool and answer it; returns the phone_tool_timing outcome
        ("ok", or kb_search's "timeout"/"error" status)."""
        if event.name == "kb_search":
            args = event.args
            query = str(args.get("query") or "").strip()
            prefixed = self._kb_query_with_car_model(query)
            if prefixed != query:
                args = {**args, "query": prefixed}
            result = await dispatch_kb_search(
                args,
                self._knowledge,
                timeout_seconds=self._settings.phone_kb_search_timeout_seconds,
            )
            await self._live.send_tool_response(event.id, event.name, result)
            return str(result.get("status") or "ok")
        if event.name == "request_human_handoff":
            self.handoff = {
                "reason": str(event.args.get("reason") or ""),
                "summary": str(event.args.get("summary") or ""),
            }
            if self._caller_service is not None:
                await self._prepare_handoff_context()
            # Detached: the note waits for the conversation, never the ring.
            self._schedule_handoff_note()
            status = await self._attempt_transfer()
            await self._live.send_tool_response(event.id, event.name, {"status": status})
        elif event.name == "save_caller_details" and self._caller_service is not None:
            await self._live.send_tool_response(
                event.id, event.name, self._handle_save_caller_details(event.args)
            )
        elif event.name == "deny_caller_identity" and self._caller_service is not None:
            await self._live.send_tool_response(
                event.id, event.name, await self._handle_deny_caller_identity()
            )
        elif event.name == "lookup_caller" and self._caller_service is not None:
            result = await self._handle_lookup_caller(event.args)
            await self._live.send_tool_response(event.id, event.name, result)
        elif event.name == "submit_csat":
            score = parse_csat_score(event.args)
            if score is not None:
                self.csat_score = score
            await self._live.send_tool_response(
                event.id,
                event.name,
                {"status": "recorded" if score is not None else "ignored"},
            )
        elif event.name == "submit_nps":
            nps_score = parse_nps_score(event.args)
            if nps_score is not None:
                self.nps_score = nps_score
            await self._live.send_tool_response(
                event.id,
                event.name,
                {"status": "recorded" if nps_score is not None else "ignored"},
            )
        else:
            _log.warning("phone_unknown_tool", name=event.name, call_id=event.id)
            await self._live.send_tool_response(
                event.id, event.name, {"error": f"unknown tool: {event.name}"}
            )
        return "ok"

    async def _attempt_transfer(self) -> str:  # noqa: PLR0911 -- each early return is a distinct, documented fallback reason
        """Package C Task 6: try to redirect the live call into a real
        human transfer. Returns the status the `request_human_handoff` tool
        response carries -- "transferring" only when Twilio has genuinely
        accepted the redirect; "ticket_created" (today's exact behaviour)
        for every other outcome: already dialled once, the feature is off,
        unconfigured, no caller id configured, out of business hours, no
        callback base is configured, a resolve()/redirect() timeout, or the
        Twilio API call itself failed. All of those collapse to the SAME
        fallback on purpose -- self.handoff is already set by the caller,
        so finalize() still opens the ticket with a handoff note regardless
        of which branch below returns "ticket_created"; the caller is
        never silently dropped, and this method itself never raises (a
        resolver or CallControl failure must not break the live tool-call
        turn).

        Review fix (Important 4): this status string is best-effort
        bookkeeping for the AI-actions log, NOT a reliable cue the model
        can react to out loud -- `redirect()` below tears down the Media
        Stream (hence this WebSocket) as soon as Twilio accepts it, which
        can race the tool response actually reaching the live session, so
        a spoken "you're being transferred" line queued AFTER this returns
        may never reach the caller. The system prompt (see `router.py`'s
        `phone_stream`) instead tells the model to say that line BEFORE
        calling this tool, not after.

        Deliberately distinct from `/webhooks/phone/dial-status`'s
        unanswered-call fallback (apology TwiML + `open` + an
        `unanswered_handoff` tag): that only applies once a dial has
        ACTUALLY been placed and Twilio reports nobody picked up.

        Review fix (Important 3, round 2): this is true whenever `redirect()`
        returns normally, but NOT airtight against the bounded
        `asyncio.wait_for` above -- `CallControl.redirect`'s Twilio SDK call
        runs in a thread (`asyncio.to_thread`); `wait_for`'s timeout cancels
        our AWAIT of that thread, not the thread itself, so a redirect that
        actually lands on Twilio's side just after the bound expires would
        leave `_transfer_dialed` False (and this returning "ticket_created")
        even though a `<Dial>` may be in flight. `CallControl`'s own
        SDK-level HTTP timeout (see `call_control.py`) is what actually
        prevents that in practice by making a slow call FAIL well before
        this bound, rather than merely abandoning an in-flight one -- this
        bound exists as the audio-pump guarantee, the SDK timeout as the
        "don't leave state inconsistent" guarantee. The two together make
        that race exceptional, not eliminate it outright.
        """
        # Review fix (Important 2): a transfer already in flight must not
        # be re-dialled by a second request_human_handoff call arriving
        # before the websocket tears down -- see _transfer_dialed's
        # docstring in __init__.
        if self._transfer_dialed:
            return "transferring"
        if self.call_sid is None:
            return "ticket_created"
        if not self._announcement_done.is_set():
            # R5: a redirect tears the stream down -- the caller must hear the
            # whole notice (and the AI's handoff line queued behind it) first.
            # Bounded by the watchdog's own deadline.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._announcement_done.wait(),
                    # + 1 s: the watchdog itself fires at the deadline and
                    # then still sends the held audio.
                    timeout=self._announcement_wait_left() + 1.0,
                )
        # Review fix (Important 1): both awaits below are bounded -- see
        # _HANDOFF_RESOLVE_TIMEOUT_SECONDS/_HANDOFF_REDIRECT_TIMEOUT_SECONDS'
        # module-level docstring. This method runs INLINE inside pump(),
        # unlike the detached ticket-create/recording-start tasks.
        try:
            target = await asyncio.wait_for(
                self._handoff_resolver.resolve(), timeout=_HANDOFF_RESOLVE_TIMEOUT_SECONDS
            )
        except Exception as e:
            _log.error("phone_handoff_resolve_failed", call_sid=self.call_sid, error=str(e))
            return "ticket_created"
        if target is None:
            return await self._redirect_into_queue()
        # An immediate fan-out IS stage 2: its outcome must be final (apology +
        # unanswered tag), not handed to the stage-2 handler, which would ring
        # the same agents a second time.
        action_url = self._dial_status_action_url(final=target.kind == "clients")
        if not action_url:
            _log.warning("phone_handoff_no_action_url_configured", call_sid=self.call_sid)
            return "ticket_created"
        if target.kind == "client":
            timeout = self._settings.phone_agent_ring_timeout_seconds
        elif target.kind == "clients":
            # Immediate fan-out: give it the fan-out budget, not the shorter
            # single-agent one -- several people need a chance to reach for it.
            timeout = self._settings.phone_fanout_ring_timeout_seconds
        else:
            timeout = self._settings.phone_handoff_timeout_seconds
        twiml = dial_twiml(
            target,
            action_url,
            timeout,
            self._settings.phone_handoff_caller_id,
            self._handoff_parameters(),
        )
        try:
            ok = await asyncio.wait_for(
                self._call_control.redirect(self.call_sid, twiml),
                timeout=_HANDOFF_REDIRECT_TIMEOUT_SECONDS,
            )
        except Exception as e:
            _log.error("phone_handoff_redirect_failed", call_sid=self.call_sid, error=str(e))
            return "ticket_created"
        if not ok:
            return "ticket_created"
        self._transfer_dialed = True
        if self._queue_active():
            # Final review C1: the handoff's FIRST ring starts now, so the
            # queue visit opens now (entered_at = ring start) -- a call
            # answered on this ring is then offered + answered with its real
            # wait. Only after the redirect succeeded (M1).
            await self._open_queue_visit_after_redirect(self.call_sid, self._handoff_urgent())
        return "transferring"

    def _queue_active(self) -> bool:
        """The call queue is on and usable from here (flag, store, handoff
        route for its rings to report to, and a callback base)."""
        settings = self._settings
        return bool(
            settings.phone_queue_enabled
            and settings.phone_handoff_enabled
            and self._call_queue is not None
            and settings.twilio_webhook_base_url
        )

    def _handoff_urgent(self) -> bool:
        """Breakdown/safety handoff (`handoff_priority`, the same rule the
        handoff note uses to raise the conversation's priority)."""
        handoff = self.handoff or {}
        return handoff_priority(texts=[handoff.get("reason"), handoff.get("summary")]) == "urgent"

    async def _open_queue_visit_after_redirect(self, call_sid: str, urgent: bool) -> None:
        """Open the visit and point the caller leg's status callback at
        `/webhooks/phone/queue/status`, in their own task. Callers run this
        only after `redirect()` succeeded (M1: a failed redirect leaves no
        visit and no callback behind). The redirect tears the media stream
        down, which cancels pump() -- the task is shielded, so it still
        completes, and finalize() settles it. Never raises (beyond the
        caller's own cancellation)."""
        self._queue_visit_task = asyncio.create_task(self._open_queue_visit(call_sid, urgent))
        await asyncio.shield(self._queue_visit_task)

    async def _open_queue_visit(self, call_sid: str, urgent: bool) -> None:
        root = self._settings.twilio_webhook_base_url.rstrip("/")
        try:
            # Task 30: working hours at entry, the same check the handoff
            # resolver and the router's queue entry use (fail-open = in hours).
            # `is_rsa` is stamped later from the dial-status `To` (the bridge
            # does not know the called number).
            try:
                in_hours = await asyncio.wait_for(
                    within_business_hours(self._settings, self._log_port),
                    timeout=_HANDOFF_RESOLVE_TIMEOUT_SECONDS,
                )
            except Exception:
                in_hours = True
            await asyncio.wait_for(
                asyncio.gather(
                    self._call_queue.enter(  # type: ignore[union-attr]
                        call_sid, urgent=urgent, in_working_hours=bool(in_hours)
                    ),
                    self._call_control.set_status_callback(
                        call_sid, f"{root}/webhooks/phone/queue/status"
                    ),
                ),
                timeout=_HANDOFF_REDIRECT_TIMEOUT_SECONDS,
            )
        except Exception as e:
            # Fail open: the retry route enters a missing visit itself.
            _log.warning("phone_queue_enter_failed", call_sid=call_sid, error=str(e))
            return
        _log.info("phone_queue_visit_opened_from_bridge", call_sid=call_sid, urgent=urgent)

    async def _settle_queue_visit_task(self) -> None:
        """Await the C1 visit-open task (bounded inside by the redirect cap)
        so it is not left detached past teardown."""
        if self._queue_visit_task is None:
            return
        try:
            await asyncio.wait_for(
                self._queue_visit_task, timeout=_HANDOFF_REDIRECT_TIMEOUT_SECONDS + 1.0
            )
        except Exception as e:
            _log.error("phone_finalize_queue_visit_task_failed", call_sid=self.call_sid, error=str(e))

    async def _redirect_into_queue(self) -> str:
        """B-IVR-08 / FIX-60: nobody to dial right now -- with the call queue
        on and within business hours, hold the caller (busy prompt + hold
        media) and let `/webhooks/phone/queue/retry` keep ringing, instead of
        today's "ticket_created". Anything else returns "ticket_created"
        exactly as before: queue off or no store, handoff off (no dial-status
        route for the retry ring to report to), no callback base, out of
        hours, or any failure.

        Task 4: out of hours with the AI-path after-hours flags on
        (`phone_after_hours_enabled` + `phone_voicemail_ingest_enabled`), a
        non-urgent caller (or an urgent one with `phone_rsa_after_hours_bypass`
        off) is redirected to the after-hours message + voicemail instead
        (`_redirect_after_hours`), in the caller's known language; no visit is
        created. An URGENT caller with the bypass on enters the queue as an
        urgent visit exactly as within hours (same status callback, same hold
        redirect), so the queue's max-wait ending dials the RSA line -- the
        same rule as the router's dial-status branch. With those flags off,
        out of hours is "ticket_created" as before. The hours read is the
        same one; it fails open (in hours).

        Runs inline in pump() like the rest of _attempt_transfer, so every
        await is bounded by the same caps (the hours read by the resolve cap,
        the redirect, then -- only once it succeeded, M1 -- the visit +
        status callback by the redirect cap, in a shielded task). The visit
        is urgent when the handoff reads as a breakdown/
        safety call (`handoff_priority`, the same rule the handoff note uses),
        so its timeout dials the RSA line.
        """
        settings = self._settings
        base = settings.twilio_webhook_base_url
        if not self._queue_active() or self.call_sid is None:
            return "ticket_created"
        call_sid = self.call_sid
        try:
            in_hours = await asyncio.wait_for(
                within_business_hours(settings, self._log_port),
                timeout=_HANDOFF_RESOLVE_TIMEOUT_SECONDS,
            )
        except Exception as e:
            # Same fail-open answer within_business_hours gives on its own errors.
            _log.warning("phone_queue_hours_check_failed", call_sid=call_sid, error=str(e))
            in_hours = True
        urgent = self._handoff_urgent()
        if not in_hours:
            after_hours = ai_path_after_hours_twiml(
                settings, ivr_base_url(settings), self._after_hours_language(), urgent
            )
            if after_hours is not None:
                return await self._redirect_after_hours(call_sid, after_hours)
            if not (
                urgent
                and settings.phone_after_hours_enabled
                and settings.phone_voicemail_ingest_enabled
                and settings.phone_rsa_after_hours_bypass
            ):
                # Flags off (or nothing to say): today's out-of-hours answer.
                return "ticket_created"
            # §8.1.6 RSA 24/7: urgent + bypass -> the normal queue below,
            # urgent visit, so its max-wait ending dials the RSA line.
            _log.info("phone_queue_urgent_after_hours_from_bridge", call_sid=call_sid)
        root = base.rstrip("/")
        twiml = queue_hold_twiml(settings, f"{root}/webhooks/phone/queue/retry")
        try:
            ok = await asyncio.wait_for(
                self._call_control.redirect(call_sid, twiml),
                timeout=_HANDOFF_REDIRECT_TIMEOUT_SECONDS,
            )
        except Exception as e:
            _log.error("phone_queue_redirect_failed", call_sid=call_sid, error=str(e))
            return "ticket_created"
        if not ok:
            return "ticket_created"
        _log.info("phone_queue_entered_from_bridge", call_sid=call_sid, urgent=urgent)
        self._transfer_dialed = True
        # Final review M1: the visit and the status callback only once the
        # redirect succeeded -- a failed redirect keeps the caller with the
        # AI, and a callback left pointing at the queue would later close a
        # visit for a call that was never queued.
        await self._open_queue_visit_after_redirect(call_sid, urgent)
        return "transferring"

    def _after_hours_language(self) -> str:
        """"ms" when the caller's known start language (caller context: web
        call-as persona or the contact's stored language) is Bahasa Melayu,
        else "en". In-memory only: no lookup on the live path."""
        known = self._caller_ctx.start_language if self._caller_ctx is not None else ""
        return "ms" if known and language_name(known) == language_name("ms") else "en"

    async def _redirect_after_hours(self, call_sid: str, twiml: str) -> str:
        """Task 4: redirect the caller to the after-hours message + voicemail.
        Only once the redirect has succeeded is a queue visit that already
        exists for the call closed as `voicemail` (no-op without one; a failed
        redirect leaves the caller -- and any visit -- as they were). Never
        creates a visit. Every await is bounded by the redirect cap and fails
        open like the queue path."""
        try:
            ok = await asyncio.wait_for(
                self._call_control.redirect(call_sid, twiml),
                timeout=_HANDOFF_REDIRECT_TIMEOUT_SECONDS,
            )
        except Exception as e:
            _log.error("phone_after_hours_redirect_failed", call_sid=call_sid, error=str(e))
            return "ticket_created"
        if not ok:
            return "ticket_created"
        if self._call_queue is not None:
            try:
                await asyncio.wait_for(
                    self._call_queue.close(call_sid, "voicemail"),
                    timeout=_HANDOFF_REDIRECT_TIMEOUT_SECONDS,
                )
            except Exception as e:
                _log.warning("phone_queue_close_failed", call_sid=call_sid, error=str(e))
        _log.info("phone_after_hours_voicemail_from_bridge", call_sid=call_sid)
        self._transfer_dialed = True
        # Final review I6: a caller who hangs up here without leaving a
        # voicemail must still be owed a callback -- finalize() (which runs
        # as soon as this redirect ends the stream) adds the marker.
        self._after_hours_redirected = True
        return "transferring"

    async def _mark_after_hours_unanswered(self, ticket_id: str) -> None:
        """I6: the same `[Handoff unanswered]` note + `unanswered_handoff` tag
        the router's dial-status branch writes, reason `after_hours`. Gated
        on the tag (already handled -> no second note). Never raises."""
        try:
            already = await self._log_port.has_ticket_tag(ticket_id, "unanswered_handoff")
        except Exception as e:
            _log.error("phone_after_hours_tag_check_failed", call_sid=self.call_sid, error=str(e))
            already = False
        try:
            if not already:
                await self._log_port.append_conversation_comment(
                    ticket_id, "[Handoff unanswered -- after_hours]", status="open"
                )
            await self._log_port.add_ticket_tag(ticket_id, "unanswered_handoff")
        except Exception as e:
            _log.error("phone_after_hours_mark_failed", call_sid=self.call_sid, error=str(e))

    def _on_turn_complete(self) -> None:
        self._assistant_speaking = False
        self._drop_until = None
        self._assistant_turn_ended = True
        if self._outbound_ambience is not None:
            self._outbound_ambience.reset()

    async def pump(self) -> None:
        async for event in self._live.events():
            if isinstance(event, AudioOut):
                await self._forward_model_audio(event)
            elif isinstance(event, Interrupted):
                self._assistant_speaking = False
                await self._on_interrupted()
            elif isinstance(event, TurnComplete):
                self._on_turn_complete()
            elif isinstance(event, InputTranscript):
                # Any caller transcript means the caller's new turn: the
                # cancelled answer's tail is behind us.
                self._drop_until = None
                self._stamp_caller_fragment()
                self._add_user_fragment(event.text)
                # phone_language_nudge_enabled is inert since 2026-11-09: the
                # reminder went out as send_realtime_input(text=...), which the
                # Live API treats as a CALLER turn -- the model answered it
                # ("Ya, tentu!") and spoke twice per caller turn (27 Oct
                # call). The language rule lives in the system instruction.
            elif isinstance(event, OutputTranscript):
                self._close_user_row()
                if self._in_drop_window():
                    continue
                if (
                    self._assistant_turn_ended
                    and self.transcript
                    and (self.transcript[-1][0] == "ASSISTANT")
                ):
                    self.transcript.append(("ASSISTANT", event.text))
                else:
                    self._append_transcript("ASSISTANT", event.text)
                self._assistant_turn_ended = False
                if self._settings.phone_transcript_live_enabled:
                    self._sink.add("ASSISTANT", event.text)
            elif isinstance(event, ToolCall):
                await self._handle_tool_call(event)
            if self._settings.phone_transcript_live_enabled:
                self._poll_transcript_flush()

    async def _settle_ticket_create_task(self) -> None:
        """Await any in-flight call-start ticket-create task (see
        handle_twilio) so self.ticket_id reflects its outcome before
        finalize() decides whether to reuse it or fall back to creating one
        itself. _create_ticket_at_start never raises out of itself, but
        this is still wrapped defensively -- finalize() is the last-resort
        path that must reach the summary/status update below no matter
        what. Bounded the same way as the flush-worker drain: an unbounded
        wait here could hold the websocket teardown path (and the Gemini
        Live session under it) open for however long a blackholed Chatwoot
        takes on a call that hung up before its own call-start create
        finished -- worst case the ~30s several-sequential-HTTP-call path
        described in _create_ticket_at_start's docstring.
        """
        if self._ticket_create_task is None:
            return
        try:
            await asyncio.wait_for(self._ticket_create_task, timeout=_FLUSH_DRAIN_TIMEOUT_SECONDS)
        except Exception as e:
            _log.error("phone_finalize_ticket_task_failed", call_sid=self.call_sid, error=str(e))

    async def _settle_recording_task(self) -> None:
        """Await any in-flight recording-start task (see
        _maybe_start_recording) so it can't be silently destroyed mid-flight
        by a fast hangup right after "start". Nothing downstream depends on
        its result -- this exists purely so a slow/blackholed Twilio call
        doesn't leak an unawaited task -- so it is bounded the same way as
        the ticket-create settle just above, for the same reason.

        NOTE this bound is best-effort, not a hard cancel: on timeout,
        ``wait_for`` cancels our AWAIT of the task, but ``CallControl.
        start_recording`` runs the actual Twilio call via ``asyncio.
        to_thread`` -- a thread already submitted to the executor keeps
        running to completion regardless of the asyncio-level cancellation.
        So a very slow Twilio call can still result in a recording actually
        being created after this method has already given up waiting for
        it; that recording is simply one this process never logged a sid
        for (the callback, once it fires, still finds/updates the ticket
        correctly via find_conversation_ticket).
        """
        if self._recording_task is None:
            return
        try:
            await asyncio.wait_for(self._recording_task, timeout=_FLUSH_DRAIN_TIMEOUT_SECONDS)
        except Exception as e:
            _log.error("phone_finalize_recording_task_failed", call_sid=self.call_sid, error=str(e))

    async def _settle_handoff_prefetch_task(self) -> None:
        """Await any in-flight business-hours prefetch task (see
        ``_handoff_prefetch_task`` / ``HandoffTargetResolver.prefetch``) so
        it isn't left detached past teardown -- the same convention this
        file states explicitly for ``_ticket_create_task`` and
        ``_recording_task`` just above: every task created fire-and-forget
        at call setup gets settled here.

        Benign either way -- ``prefetch()`` never raises (fails open to a
        cold cache, which just means ``resolve()`` does the lookup inline
        next time) and completes inside its own bounded HTTP call -- but an
        un-awaited task is still a lingering task, so it gets the same
        bounded settle as the other two for consistency, not because a
        failure here has any observable effect.
        """
        if self._handoff_prefetch_task is None:
            return
        try:
            await asyncio.wait_for(
                self._handoff_prefetch_task, timeout=_FLUSH_DRAIN_TIMEOUT_SECONDS
            )
        except Exception as e:
            _log.error(
                "phone_finalize_handoff_prefetch_task_failed", call_sid=self.call_sid, error=str(e)
            )

    async def _drain_flush_queue(self) -> None:
        """Force out whatever's left in the live-transcript sink (a partial
        turn, or something that hadn't hit the flush interval yet) BEFORE
        the closing comment below, so streamed blocks and the closing
        comment land in speaking order. The sink itself is idempotent --
        take_if_due() empties what it returns -- so nothing posted live
        gets posted again here. A call that ends before anyone spoke leaves
        the sink empty, so this is a no-op (no blank post).

        Never let a slow drain or a worker failure skip the summary/status
        update in finalize() -- that's the last-resort guarantee that the
        call gets recorded at all. Bounded wait: each queued block is one
        HTTP call at the adapter's own 10s timeout, so an unbounded await
        here could hold the websocket teardown path open for 10s per
        queued block.

        Whole-branch review fix (Important 1, DATA LOSS): the timeout below
        CANCELS the flush worker, so whatever block it was posting -- and
        every block still queued behind it -- never lands. If at least one
        earlier block had already posted, `_live_blocks_posted` would be
        True and `_live_blocks_failed` still False, and finalize() would
        take the short "[Call ended]" branch: the caller's last turn would
        be permanently missing from the ticket, with no full-body fallback.
        That directly contradicts the invariant this package states three
        times ("a duplicated transcript on a degraded call is far better
        than a permanently missing turn"). Abandoning the drain IS a live
        block failing, so it is recorded as one.
        """
        final_block = self._sink.take_if_due(force=True)
        if final_block is not None and self.ticket_id is not None:
            self._flush_queue.put_nowait(final_block)
        if not self._flush_queue.empty() and (
            self._flush_worker is None or self._flush_worker.done()
        ):
            self._flush_worker = asyncio.create_task(self._run_flush_worker())
        if self._flush_worker is None:
            return
        try:
            await asyncio.wait_for(self._flush_worker, timeout=_FLUSH_DRAIN_TIMEOUT_SECONDS)
        except Exception as e:
            self._live_blocks_failed = True
            _log.error("phone_finalize_flush_drain_failed", call_sid=self.call_sid, error=str(e))

    async def _resolve_finalize_ticket_id(self, session_id: str, body: str) -> str | None:
        """Return the ticket id finalize() should post the closing
        comment(s) to, or ``None`` if it should give up (already logged).

        Reuses ``self.ticket_id`` when the call-start create already
        succeeded; ``ensure_conversation_ticket`` is keyed on session_id
        anyway, so calling it again here would be safe too -- this just
        skips a redundant lookup on the common path. Otherwise falls back
        to creating one now, with the SAME sentinel check as
        ``_create_ticket_at_start`` (Critical 1): a failed create here also
        fails open to ``session_id`` itself rather than raising, and that
        truthy-but-fake id must not be adopted as real -- every subsequent
        call would then silently 404 against a conversation that doesn't
        exist, discarding the whole transcript with nothing left to look
        at but a log line. When that happens, the full transcript is
        logged alongside it so the call is at least recoverable from logs.

        Whole-branch review minor: this used to emit ``phone_finalize_
        failed``, the SAME event name finalize()'s own catch-all uses for a
        structurally different failure (an exception thrown by one of the
        closing writes). Event-name-keyed alerting could not tell "the
        ticket could never be created" from "a closing write blew up", so
        they now have distinct names.
        """
        if self.ticket_id is not None:
            return self.ticket_id
        customer_name, customer_phone = self._ticket_customer()
        ticket_id = await self._log_port.ensure_conversation_ticket(
            session_id=session_id,
            subject=f"[phone] Conversation {session_id}",
            customer_name=customer_name,
            customer_phone=customer_phone,
            **self._attach_kw(customer_phone),
        )
        if ticket_id == session_id:
            _log.error(
                "phone_finalize_ticket_create_failed",
                session_id=session_id,
                error="log port returned the session_id sentinel (create failed, fail-open)",
                transcript=_log_transcript(body),
            )
            return None
        self.ticket_id = ticket_id
        return ticket_id

    def _genai(self) -> Any | None:
        """Lazily build (and cache) a google-genai client for post-call
        transcript classification. Mirrors ``CallControl._twilio()``:
        construction is fail-open and never raises. A construction failure is
        deliberately not cached, so a later call retries rather than repeating
        the failure forever.

        P8: the client comes from ``build_metered_genai_client`` rather than
        from ``google.genai.Client`` directly, so this call site's tokens are
        counted by construction. With ``token_metering_enabled`` off (the
        default) that returns the raw SDK client unwrapped -- byte-identical
        to the previous code, no proxy on the classification path."""
        if self._genai_client is not None:
            return self._genai_client
        try:
            from chatbot.platform.metered_genai import (  # noqa: PLC0415 -- lazy: fail-open without the SDK
                SURFACE_PHONE_CLASSIFY,
                build_metered_genai_client,
            )

            self._genai_client = build_metered_genai_client(
                self._settings, surface=SURFACE_PHONE_CLASSIFY
            )
        except Exception as e:
            _log.error("phone_transcript_classify_client_init_failed", error=str(e))
            return None
        return self._genai_client

    async def _classify_transcript(self, body: str) -> dict[str, str]:
        """Best-effort post-call classification (Task 4). Only ever called
        from finalize() -- never from pump() -- so it cannot delay the live
        audio path. Bounded by _CLASSIFY_TIMEOUT_SECONDS so a slow/hanging
        Gemini call cannot hold the websocket teardown path open
        indefinitely either. Any failure -- no client, a timeout, a
        malformed response -- returns {} so finalize() falls back to
        today's exact binary status rule."""
        client = self._genai()
        if client is None:
            return {}
        try:
            return await asyncio.wait_for(
                classify(body, client, self._settings.gemini_model),
                timeout=_CLASSIFY_TIMEOUT_SECONDS,
            )
        except Exception as e:
            _log.error(
                "phone_transcript_classify_bounded_call_failed",
                call_sid=self.call_sid,
                error=str(e),
            )
            return {}

    async def _classify_and_apply(self, ticket_id: str, body: str, status: str) -> str:
        """Run post-call classification and apply its results: write case_
        type/division/concern as custom attributes, and return the status
        finalize() should actually use for the closing comment.

        `status` (today's exact binary default, already computed by the
        caller) is returned UNCHANGED whenever classification has nothing
        useful to say -- it failed, returned {}, or returned a status this
        function doesn't recognise -- which is exactly "fall back to
        today's exact binary rule". An explicit human handoff outranks any
        inference: the caller only reaches the classifier's own status
        decision when self.handoff is None, so a handoff-derived "open"
        can never be overwritten here.
        """
        classification = await self._classify_transcript(body)
        if classification:
            _log.info(
                "phone_transcript_classified",
                call_sid=self.call_sid,
                keys=sorted(classification.keys()),
            )
        # `status` above is already "solved" whenever we reach here (handoff
        # is None) -- so a classified "resolved" reading has nothing to
        # change TO, that's already where it starts. Only a classifier
        # reading the call as still needing action ("open"/"pending") has
        # any actual effect: it flips the default back to "open". There is
        # deliberately no branch for "resolved" -- one live transition, not
        # three.
        if self.handoff is None and classification.get("status") in ("open", "pending"):
            status = "open"
        if (
            classification.get("case_type")
            or classification.get("division")
            or classification.get("concern")
        ):
            try:
                await self._log_port.set_ticket_classification(
                    ticket_id,
                    case_type=classification.get("case_type"),
                    division=classification.get("division"),
                    concern=classification.get("concern"),
                )
            except Exception as e:
                _log.error(
                    "phone_transcript_classify_write_failed", call_sid=self.call_sid, error=str(e)
                )
        return status

    async def _close_abandoned_call(self, session_id: str) -> None:
        """Whole-branch review fix (Important 3): self-clean a ticket that
        was created at call start for a call nobody ever spoke on.

        With ``phone_transcript_live_enabled`` on, the conversation is
        created at the Twilio "start" event -- before a single word is
        said. A caller who hangs up during the greeting (wrong numbers,
        spam scans, our own smoke tests) used to leave finalize() at its
        ``not self.transcript`` guard, stranding a contact plus an open,
        empty, unlabelled, ``external_id``-less conversation in the agent
        queue forever. Before this package such a call created nothing at
        all, so this is a leak the package introduced.

        Post a short marker comment, resolve it, and stamp the
        ``external_id`` so the recording-status/dial-status callbacks can
        still find it by session id. Deliberately a no-op when
        ``self.ticket_id`` is None -- which is exactly the flags-off case
        (nothing was created, so there is nothing to clean up), keeping
        flags-off behaviour byte-identical.
        """
        ticket_id = self.ticket_id
        if ticket_id is None:
            return
        await self._log_port.append_conversation_comment(
            ticket_id, "[Call ended — no conversation]", status="solved"
        )
        await self._log_port.set_ticket_external_id(ticket_id, session_id)
        if self.call_sid:
            await sync_call_to_chatwoot(
                self._log_port,
                call_sid=self.call_sid,
                ticket_id=ticket_id,
                direction="incoming",
                status="no_answer",
                end_reason="abandoned",
                meta={
                    "to_number": self._settings.twilio_phone_number,
                    "handled_by": "ai",
                },
            )

    def _closing_marker(self) -> str:
        """FIX-78: the short closing comment. `_transfer_dialed` = we moved
        the caller to a human (dial or queue): the call is still live, and
        its real end gets its own "[Call ended]" later. The after-hours
        voicemail redirect keeps today's marker -- nothing writes a later
        one on that path."""
        if self._transfer_dialed and not self._after_hours_redirected:
            return HANDED_OVER_NOTE
        return CALL_ENDED_NOTE

    async def finalize(self) -> None:
        """Teardown: settle the detached call-start tasks, drain whatever
        live transcript is still queued, then do the closing CRM writes.

        Whole-branch review fix (Important 7): the four awaits above are
        individually bounded, but the closing writes were not bounded at
        ALL -- see ``_FINALIZE_TAIL_TIMEOUT_SECONDS``. They now run under
        one ceiling, and a timeout logs the (truncated) transcript so the
        call stays recoverable from logs, exactly like every other
        finalize failure path here.
        """
        # Caller context: a call still waiting for the caller's number gets
        # its conversation created now (no-op when already set / flag off).
        self._caller_known.set()
        if self._announcement_watchdog is not None and not self._announcement_watchdog.done():
            self._announcement_watchdog.cancel()
        self._close_user_row()  # a row still open at hangup is judged too
        self._log_timing(None)
        await self._settle_ticket_create_task()
        await self._settle_recording_task()
        await self._settle_queue_visit_task()
        await self._settle_handoff_prefetch_task()
        await self._settle_caller_write_task()
        await self._settle_handoff_note_task()
        await self._drain_flush_queue()

        if not self.call_sid:
            return
        session_id = f"phone-{self.call_sid}"
        body = "\n".join(f"{role}: {text}" for role, text in self.transcript)
        try:
            await asyncio.wait_for(
                self._write_finalize_result(session_id, body),
                timeout=_FINALIZE_TAIL_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            _log.error(
                "phone_finalize_timed_out",
                session_id=session_id,
                error=f"closing writes exceeded {_FINALIZE_TAIL_TIMEOUT_SECONDS}s",
                transcript=_log_transcript(body),
            )

    async def _write_finalize_result(self, session_id: str, body: str) -> None:  # noqa: PLR0912 -- one branch per closing write
        # 2026-11-09: the assistant now greets first, so "nobody spoke" means
        # no CALLER turn -- a greeting into a hung-up line is still abandoned.
        if not any(role == "USER" for role, _ in self.transcript) and self.handoff is None:
            # Nobody spoke and nothing was escalated. Nothing to summarise
            # -- but a ticket may already exist from the call-start create,
            # and an empty open conversation must not be left behind.
            #
            # Closing fix: a recorded handoff must NEVER take this branch,
            # even with an empty transcript -- e.g. a request_human_handoff
            # tool call that arrives before the first transcript event. The
            # abandoned-call path resolves the ticket and drops the
            # "[Handoff to human agent]" note entirely, silently closing an
            # escalation nobody handled. self.handoff not None routes into
            # the normal path below instead, which posts the note and keeps
            # status "open".
            try:
                await self._close_abandoned_call(session_id)
            except Exception as e:
                _log.error("phone_finalize_failed", session_id=session_id, error=str(e))
            return
        status = "open" if self.handoff is not None else "solved"
        try:
            ticket_id = await self._resolve_finalize_ticket_id(session_id, body)
            if ticket_id is None:
                return

            if (
                self.handoff is not None
                and self._settings.phone_human_survey_enabled
                and (self.nps_score is not None or self.csat_score is not None)
            ):
                # Task 31: the AI took a rating and THEN handed off. The score
                # stays unrecorded (as before), but the caller was asked: the
                # survey after the human leg must not ask them again. Written
                # FIRST (fix 1) -- the human leg is already ringing while this
                # finalize runs, so every write ahead of it widens the window
                # for a second survey. Its own failure stops nothing else.
                try:
                    await self._log_port.add_ticket_tag(ticket_id, AI_SURVEYED_TAG)
                except Exception as e:
                    _log.error("phone_ai_surveyed_marker_failed", ticket_id=ticket_id, error=str(e))

            if self._settings.phone_transcript_classification_enabled:
                status = await self._classify_and_apply(ticket_id, body, status)

            if self._caller_service is not None and self._caller_write_pending:
                # What the caller said, if the mid-call write never landed
                # (no ticket yet, Chatwoot slow). Inside the bounded tail
                # like every closing write.
                try:
                    await self._apply_caller(ticket_id)
                except Exception as e:
                    _log.error("phone_finalize_caller_write_failed", error=str(e))

            if self.handoff is not None and self._settings.handoff_note_enabled:
                # The structured note, unless the handoff already posted it.
                await self._post_handoff_note(ticket_id)
            elif self.handoff is not None:
                note = (
                    "[Handoff to human agent]\n"
                    f"{self.handoff.get('reason', '')}\n{self.handoff.get('summary', '')}"
                )
                if self._caller_service is not None:
                    who, vehicle, dealer = self._caller_summary()
                    if self._identity_denied_name:
                        note += f"\nCaller said they are not {self._identity_denied_name}."
                    note += (
                        f"\nCaller: {who or 'not identified'}"
                        f"\nVehicle: {vehicle or 'not given'}"
                        f"\nDealer: {dealer or 'not given'}"
                    )
                await self._log_port.append_conversation_comment(ticket_id, note, status="open")
            if self._after_hours_redirected:
                await self._mark_after_hours_unanswered(ticket_id)
            # With live streaming on, at least one block already
            # successfully posted (during pump() or the forced flush just
            # above), AND none of them failed, the ticket already holds the
            # COMPLETE transcript turn-by-turn -- posting the whole joined
            # transcript again here would show the agent the call twice.
            # Post a short closing comment that still carries the status
            # flip instead. Otherwise -- nothing posted live at all (flag
            # off, ticket creation failed, Chatwoot down throughout, a very
            # short call that never hit a flush point), OR some blocks
            # posted but at least one did NOT -- fall back to today's
            # behaviour and post the whole transcript in full. A duplicated
            # transcript on a degraded call is a far better outcome than a
            # permanently missing turn on the customer's record.
            if (
                self._settings.phone_transcript_live_enabled
                and self._live_blocks_posted
                and not self._live_blocks_failed
            ):
                await self._log_port.append_conversation_comment(
                    ticket_id, self._closing_marker(), status=status
                )
            else:
                await self._log_port.append_conversation_comment(ticket_id, body, status=status)
            await self._log_port.set_ticket_external_id(ticket_id, session_id)
            if self.call_sid:
                transferred_live = self._transfer_dialed and not self._after_hours_redirected
                await sync_call_to_chatwoot(
                    self._log_port,
                    call_sid=self.call_sid,
                    ticket_id=ticket_id,
                    direction="incoming",
                    status="in_progress" if transferred_live else "completed",
                    transcript=body or None,
                    meta={
                        "to_number": self._settings.twilio_phone_number,
                        "handled_by": "human" if self._transfer_dialed else "ai",
                    },
                )
            if self.handoff is None and self.nps_score is not None:
                # P8 task 5: attribute to whoever is assigned AT THIS MOMENT
                # (call finalize is the survey-answer instant for phone --
                # there is no later reply to wait for, unlike WhatsApp/email).
                # Best-effort and independent of the tag write itself: a
                # failed assignee lookup must not stop the score recording.
                await record_nps_on_ticket(self._log_port, ticket_id, self.nps_score, "phone")
                agent_id = await self._log_port.get_conversation_assignee(ticket_id)
                if agent_id is not None:
                    await record_nps_agent_attribution(self._log_port, ticket_id, agent_id)
            elif self.handoff is None and self.csat_score is not None:
                await record_csat_on_ticket(self._log_port, ticket_id, self.csat_score, "phone")
        except Exception as e:
            _log.error(
                "phone_finalize_failed",
                session_id=session_id,
                error=str(e),
                transcript=_log_transcript(body),
            )

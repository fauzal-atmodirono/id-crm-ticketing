"""FIX-15 (RFP 2026_028 4.6): hold (with recorded media), resume, and transfer
for a call an agent has answered on the in-CRM softphone.

WHY A CONFERENCE, AND WHY ONLY ON DEMAND
----------------------------------------
Today's handoff bridges caller and agent with a plain `<Dial><Client>` on the
CALLER's leg (handoff_target.dial_twiml / fanout_twiml). A `<Dial>` bridge can
neither hold nor add a third party: redirecting the caller's leg hangs the
agent up, and there is no "hold" on a bridged pair. Twilio's tool for both is a
Conference. Moving every handoff into a conference from the start would mean
rebuilding ringing, stage-1/stage-2 fan-out and the dial-status callbacks that
abandon recording (Task 18) and ACW hang off. So the ringing path is left
exactly as it is, and the call is moved into a conference only when an agent
first presses Hold or Transfer:

1. The AGENT's leg is redirected into room `proton-<caller CallSid>`. That
   ends the caller's `<Dial>` (the child left the bridge), and Twilio posts
   the parent's `<Dial action>` -- our existing dial-status handler, with
   `DialCallStatus=completed`.
2. The dial-status handler asks `caller_twiml_after_dial()` first. For a call
   with a session here it returns hold TwiML (one play of
   PHONE_HOLD_MEDIA_URL, then a redirect to the next segment; see "No caller
   is stranded" below) instead of hanging up. Abandon recording has already
   been queued by then with `completed` = answered, which is correct: the call
   was answered. ACW is NOT entered there; it moves to the conference leave
   event, when the agent really leaves.
3. Resume redirects the caller into the room. A later hold redirects the
   caller out to the hold TwiML again. The caller is never put into the room
   in a held state, so no Participant API (and no ConferenceSid lookup) is
   needed -- only `calls().update`, already used by this package.

Transfer rings the target agent with a REST call to `client:agent_N?...`
(query parameters arrive as `call.customParameters` in their browser, the
same channel the original `<Parameter>`s use, so the target's panel opens the
same conversation and its transcript). The caller waits on hold. When the
target answers, Twilio fetches `/webhooks/phone/transfer/answer`, which brings
the caller into the room and returns the room TwiML for the target. Cold (the
default) hangs the transferring agent up at that point; warm leaves them in
for a three-way. The transferring agent stays on the line until the target
answers in BOTH modes, so a no-answer never strands the caller: the owner can
Resume, and if they already hung up, the transfer status callback apologises
to the caller and ends the call.

L2 TEAM TRANSFER (PHONE_TEAM_TRANSFER_ENABLED). With a TeamDirectory wired,
a transfer may target a Chatwoot team instead of one agent: every member who
is ringable right now (registered softphone AND Chatwoot `online`, re-checked
at transfer time, minus the asker) is rung at once, each leg with the same
answer/status URLs. The session's `transfer` then holds every ringing leg
(`targets`: leg CallSid -> agent id); `transfer_legs()` reads both that shape
and the single-target shape older code wrote, so a session written before a
deploy still answers. FIRST ANSWER WINS through the same compare-and-set:
each answer re-reads the session and only one can write `transfer = None`
with its own leg; every other answer re-reads, finds its leg gone, and gets
`<Hangup/>`. Only after the winning write are the other ringing legs
cancelled, so a cancel can never race the winner's own leg. The answer also
yields a `CallbackJob` that reassigns the Chatwoot conversation to whoever
answered (and the team, for a team ring); the webhook runs it as a
background task after the TwiML response, best-effort. With no directory
wired (flag off) the job is never made and every response is today's.

NOBODY ANSWERED (flag on). A leg's `no-answer`/`busy`/`failed` status removes
only that leg from `targets` (and notes that a real no-answer happened);
while others ring nothing else changes. The status that empties `targets`
clears the transfer and records `last_transfer`; if L1 is still on, the
caller is moved back into the room with them (if that redirect fails, the
next hold segment's `hold/next` sees `conference` and brings them in), else
today's apology + hang-up. Only then -- and only if at least one leg really
went unanswered -- a callback `CallbackJob` is made (team: the team, assignee
cleared; agent: that agent and their first team), run in the background. A
callback needs a team: an agent target in no team is not L2, so its no-answer
makes no job (the case stays where it is). The agent's first team is looked
up by `transfer()` -- an agent request -- and kept in the transfer record as
`callback_team_id`, so no Twilio webhook ever waits on Chatwoot for it.
`last_transfer.callback` (flag on) says whether a job was really made.
Any other end of a listed leg (`completed`: e.g. an answer that gave up and
hung up; `canceled`, unexpected since our own cancels clear `targets` first)
ends that leg the same way but is not a no-answer: if no leg really went
unanswered the caller is freed with no job. Statuses for legs no longer
listed (cancelled losers, a Resume) are ignored. With the flag off, the
caller stays on hold with L1 (who can Resume), exactly as before.

Every leg shares one ring timeout, so N statuses -- and maybe an answer --
land together. With the flag on, webhook (and Resume) compare-and-set loops
therefore retry until a time deadline (`_CAS_DEADLINE_SECONDS`, jittered
backoff) rather than a count: N writers can need N rounds, and an answer
must outlast the timeouts, not lose to them. If an update is still lost, a
WATCHDOG recovers it: the ring is stamped `rung_at`, and once ring timeout +
`_WATCHDOG_GRACE_SECONDS` have passed with legs still listed, the next hold
segment (`hold/next`) or L1's panel poll (`call_state`) cancels the rest and
finishes the transfer as unanswered -- CAS-guarded, so exactly once. Callback
names are looked up by `run_job` in the background, never inside a Twilio
webhook.

Resume is L1 cancelling the transfer: every leg is cancelled and no job is
made. "Escalate for callback" makes the same kind of job without ringing,
redirecting or saving anything.

All participants join with `endConferenceOnExit=false` because we move the
caller in and out deliberately. Ending the call is done from the conference
`leave` callback instead: the caller leaving while in the room = they hung up
(end the agent legs); the last agent leaving with no transfer ringing = end
the caller's call, the same outcome as an agent hanging up a `<Dial>` today.

NO CALLER IS STRANDED (review fix). Hold is a bounded segment loop: each
hold TwiML plays the recording ONCE (or pauses up to 60 s when no URL is
set) and then `<Redirect>`s to `/webhooks/phone/hold/next`, which plays the
next segment or, once PHONE_HOLD_MAX_SECONDS have passed since the caller was
put on hold, ends the agent legs and says the bilingual apology + `<Hangup/>`.
A fixed `<Play loop=N>` cannot be capped by time without knowing the track's
length (Proton's recording is not supplied yet), and if the redirect webhook
cannot be reached Twilio ends the call itself, so the cap never depends on a
webhook arriving. A caller who hangs up while on hold (outside the room, so
no conference event) is caught by a `statusCallback` set on the caller leg
when the call is first moved, which releases the agents.

A caller `leave` from the room tears the call down only when Twilio says the
caller leg really ended (`fetch_call`) and the event is not older than our
last move of the caller: a late leave from a Hold move must not end a call
that was resumed in the meantime.

Concurrent writers (agent Resume vs. a target answering, two webhooks) are
serialised with a compare-and-set on a `version` field (a Firestore
transaction in production): agent actions get 409 on a conflict (with the
team flag on, Resume first re-reads and retries), webhooks re-read and retry.

State is Firestore-backed (multi-worker backend, same as SoftphoneRegistry):
one doc per caller CallSid plus one alias doc per agent leg, so an agent's
request (which only knows its own leg's CallSid) finds the session. Every
store read fails to "no session", which falls back to today's behaviour.

Default OFF (PHONE_HOLD_TRANSFER_ENABLED): with it off nothing is wired, the
dial-status handler has no hook, and the agent routes 404.
"""

from __future__ import annotations

import asyncio
import math
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlencode
from xml.sax.saxutils import escape, quoteattr

import structlog
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response

from chatbot.features.chat.phone.agent_token import agent_identity
from chatbot.features.chat.phone.caller_context import usable_caller_id
from chatbot.features.chat.phone.twiml import (
    GOOGLE_VOICE_EN_US,
    GOOGLE_VOICE_MS_MY,
    fallback_twiml,
)
from chatbot.features.chat.twilio_signature import verify_twilio_signature

if TYPE_CHECKING:
    from chatbot.features.chat.phone.call_control import CallControl
    from chatbot.features.chat.phone.team_directory import TeamDirectory
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

_SESSIONS = "phone_call_sessions"
_LEGS = "phone_call_legs"
_XML = '<?xml version="1.0" encoding="UTF-8"?>'
_HANGUP = f"{_XML}<Response><Hangup/></Response>"
_TRANSFER_FAILED_EN = (
    "Sorry, we could not connect you to another agent. "
    "We have noted your call and will get back to you."
)
_TRANSFER_FAILED_MS = (
    "Maaf, kami tidak dapat menyambungkan anda kepada ejen lain. "
    "Panggilan anda telah direkodkan dan kami akan menghubungi anda semula."
)
_UNANSWERED = frozenset({"no-answer", "busy", "failed", "canceled"})
# What "nobody answered" means: `canceled` is left out (see on_transfer_status).
_NO_ANSWER = frozenset({"no-answer", "busy", "failed"})
_ENDED = frozenset({"completed", "canceled", "failed", "busy", "no-answer"})
_SILENT_SEGMENT_SECONDS = 60
_WEBHOOK_RETRIES = 3
# Flag on: CAS loops retry until this much time has passed, not a count (see
# the module docstring). Flag off keeps _WEBHOOK_RETRIES exactly. 3 s keeps
# the answer webhook's worst case (this deadline, plus the winner's Twilio
# round -- end_call/redirect, up to ~5 s -- plus Firestore time) well under
# Twilio's 15 s.
_CAS_DEADLINE_SECONDS = 3.0
_CAS_BACKOFF_SECONDS = (0.01, 0.05)  # jittered pause between attempts
# A ring still listed this long after its timeout lost a status: recover it.
_WATCHDOG_GRACE_SECONDS = 15
# Agent/team names for the callback note (background job / agent request).
_LOOKUP_TIMEOUT_SECONDS = 3.0
_REASON_MAX_CHARS = 200


# --- TwiML ------------------------------------------------------------------


# Task 30: cap on every call-queue store write made from a webhook (the same
# 2 s the router uses for `_QUEUE_CLOSE_TIMEOUT_SECONDS`).
_TALK_TIMEOUT_SECONDS = 2.0


def room_name(caller_sid: str) -> str:
    return f"proton-{caller_sid}"


def conference_twiml(room: str, status_callback: str, *, join_events: bool = False) -> str:
    """Join `room`. Every participant starts the room (no wait music) and none
    ends it on exit -- see the module docstring for who ends the call.
    `join_events` (Task 30, call queue store on only) also subscribes to
    participant joins, for talk time; off, the TwiML is byte-identical to
    before."""
    return (
        f"{_XML}<Response><Dial><Conference"
        ' startConferenceOnEnter="true" endConferenceOnExit="false" beep="false"'
        f" statusCallback={quoteattr(status_callback)}"
        f' statusCallbackEvent="{"join leave" if join_events else "leave"}"'
        ' statusCallbackMethod="POST">'
        f"{escape(room)}</Conference></Dial></Response>"
    )


def hold_twiml(media_url: str, next_url: str, remaining_seconds: float) -> str:
    """ONE hold segment, then back to `next_url` (which enforces the cap).
    Blank URL = a silent pause, capped at what is left of the hold window."""
    if media_url.strip():
        body = f'<Play loop="1">{escape(media_url.strip())}</Play>'
    else:
        pause = max(1, min(_SILENT_SEGMENT_SECONDS, math.ceil(remaining_seconds)))
        body = f'<Pause length="{pause}"/>'
    return f'{_XML}<Response>{body}<Redirect method="POST">{escape(next_url)}</Redirect></Response>'


def hold_expired_twiml() -> str:
    """Bilingual apology + `<Hangup/>` (fallback_twiml always ends the call)."""
    return fallback_twiml(
        [
            (_TRANSFER_FAILED_EN, "en-US", GOOGLE_VOICE_EN_US),
            (_TRANSFER_FAILED_MS, "ms-MY", GOOGLE_VOICE_MS_MY),
        ]
    )


_transfer_failed_twiml = hold_expired_twiml


# --- state ------------------------------------------------------------------


@dataclass
class CallSession:
    caller_sid: str
    room: str
    owner_agent_id: int
    # agent leg CallSid -> Chatwoot user id, for every agent currently on it
    legs: dict[str, int] = field(default_factory=dict)
    caller_state: str = "held"  # held | conference
    conversation_id: str = ""
    caller_from: str = ""
    # While ringing: {"kind": "agent"|"team", "targets": {leg_sid: agent_id},
    # "team_id", "mode", "from_agent_id", "no_answer"?: True once a leg ended
    # no-answer/busy/failed, "rung_at"?: epoch, flag on only (the watchdog's
    # clock), "callback_team_id"?: an agent ring's first team or None, flag on
    # only} -- an agent ring also keeps the legacy
    # {target_agent_id, target_leg_sid} so a rollback to the previous code can
    # still finish it. Read it through `transfer_legs()`.
    transfer: dict[str, Any] | None = None
    # {"outcome": "answered"|"unanswered"|"canceled", "agent_id": int|None,
    #  "at": epoch, "callback"?: bool (flag on: a callback job was made)}
    last_transfer: dict[str, Any] | None = None
    held_since: float = 0.0  # epoch seconds the caller was last put on hold
    caller_moved_at: float = 0.0  # epoch seconds of our last caller redirect
    version: int = 0  # compare-and-set; 0 = never written

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> CallSession | None:
        try:
            return cls(
                caller_sid=str(d["caller_sid"]),
                room=str(d["room"]),
                owner_agent_id=int(d["owner_agent_id"]),
                legs={str(k): int(v) for k, v in (d.get("legs") or {}).items()},
                caller_state=str(d.get("caller_state") or "held"),
                conversation_id=str(d.get("conversation_id") or ""),
                caller_from=str(d.get("caller_from") or ""),
                transfer=d.get("transfer") or None,
                last_transfer=d.get("last_transfer") or None,
                held_since=float(d.get("held_since") or 0.0),
                caller_moved_at=float(d.get("caller_moved_at") or 0.0),
                version=int(d.get("version") or 0),
            )
        except (KeyError, TypeError, ValueError):
            return None


def transfer_legs(t: dict[str, Any] | None) -> dict[str, int]:
    """Ringing transfer legs (leg CallSid -> agent id) for either session
    shape: `targets` (team-aware code) or the single `target_leg_sid` /
    `target_agent_id` pair written by the code before it. `{}` = none."""
    if not t:
        return {}
    targets = t.get("targets")
    if isinstance(targets, dict):
        return {str(leg): int(a) for leg, a in targets.items()}
    leg = str(t.get("target_leg_sid") or "")
    if not leg or t.get("target_agent_id") is None:
        return {}
    return {leg: int(t["target_agent_id"])}


def _without_leg(t: dict[str, Any], rest: dict[str, int], no_answer: bool) -> dict[str, Any]:
    """`t` with only the `rest` legs (never empty) still ringing. Only a team
    ring can have legs left after one ends, and a team ring never carries the
    legacy single-target keys (an agent ring, the only shape with them, has
    exactly one leg), so there are none to keep in step here."""
    out = {**t, "targets": dict(rest)}
    if no_answer:
        out["no_answer"] = True
    return out


@dataclass(frozen=True)
class CallbackJob:
    """Chatwoot writes to make after a transfer outcome. Run by `run_job`
    as a background task, after the TwiML response: never in the call path."""

    conversation_id: str
    assignee_id: int | None
    team_id: int | None
    label: str | None
    note: str | None
    # Set = still to resolve (a no-answer job made inside a Twilio webhook,
    # which must not wait on Chatwoot): `run_job` looks up the names -- and,
    # for an agent target with no team_id, their first team -- then writes
    # "L2 callback requested by <from> for <target><note_tail>".
    from_agent_id: int | None = None
    note_tail: str = ""
    # FIX-78: set on an ANSWERED transfer's job (the agent who handed the
    # call over): `run_job` looks up names and writes "[Call transferred]
    # from <from> to <who answered> (team <team>)", so the case says where
    # the live call went.
    transferred_by: int | None = None


def _resolve_job(job: CallbackJob, names: dict[int, str], teams: list[Any]) -> CallbackJob:
    """`job` with its team and note filled in from looked-up names, falling
    back to "Agent #<id>" / "Team #<id>". A team target: the team, assignee
    cleared. An agent target: that agent and their first team (None if in
    none). Names go to Chatwoot only, never to the log."""
    team_id = job.team_id
    if job.assignee_id is not None:
        agent = job.assignee_id
        if team_id is None:
            team_id = next((int(t.id) for t in teams if agent in t.member_ids), None)
        target = names.get(agent) or f"Agent #{agent}"
    else:
        target = next((t.name for t in teams if t.id == team_id), "") or f"Team #{team_id}"
    from_id = job.from_agent_id
    from_name = (names.get(from_id) if from_id is not None else None) or f"Agent #{from_id}"
    return replace(
        job,
        team_id=team_id,
        note=f"L2 callback requested by {from_name} for {target}{job.note_tail}",
        from_agent_id=None,
        note_tail="",
    )


def _transfer_note_job(job: CallbackJob, names: dict[int, str], teams: list[Any]) -> CallbackJob:
    """`job` (an answered transfer's) with its "[Call transferred]" note,
    names falling back to "Agent #<id>" / "Team #<id>". Names go to Chatwoot
    only, never to the log."""
    from_id = job.transferred_by
    from_name = (names.get(from_id) if from_id is not None else None) or f"Agent #{from_id}"
    to = job.assignee_id
    to_name = (names.get(to) if to is not None else None) or f"Agent #{to}"
    note = f"[Call transferred] from {from_name} to {to_name}"
    if job.team_id is not None:
        team = next((t.name for t in teams if t.id == job.team_id), "") or f"#{job.team_id}"
        note += f" (team {team})"
    return replace(job, note=note, transferred_by=None)


class _FirestoreCollection:
    def __init__(self, client: Any, ref: Any) -> None:
        self._client = client
        self._ref = ref

    def get(self, doc_id: str) -> dict[str, Any] | None:
        snap = self._ref.document(doc_id).get()
        return snap.to_dict() if snap.exists else None

    def set(self, doc_id: str, data: dict[str, Any]) -> None:
        self._ref.document(doc_id).set(data)

    def delete(self, doc_id: str) -> None:
        self._ref.document(doc_id).delete()

    def cas(self, doc_id: str, expected_version: int, data: dict[str, Any]) -> bool:
        """Write `data` only if the stored `version` is still `expected_version`
        (absent doc = 0), inside a Firestore transaction."""
        from google.cloud import firestore  # noqa: PLC0415

        ref = self._ref.document(doc_id)

        @firestore.transactional
        def _run(tx: Any) -> bool:
            snap = ref.get(transaction=tx)
            current = int((snap.to_dict() or {}).get("version") or 0) if snap.exists else 0
            if current != expected_version:
                return False
            tx.set(ref, data)
            return True

        return bool(_run(self._client.transaction()))


class CallSessionStore:
    """`_sessions` / `_legs` are plain, lazily built attributes so tests can
    swap in a dict-backed get/set/delete/cas stand-in (SoftphoneRegistry's
    pattern). Reads fail to None, writes log and return False."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._sessions: Any = None
        self._legs: Any = None

    def _coll(self, name: str) -> Any:
        attr = "_sessions" if name == _SESSIONS else "_legs"
        if getattr(self, attr) is None:
            from google.cloud import firestore  # noqa: PLC0415

            client = firestore.Client(
                project=self._settings.firestore_project_id,
                database=self._settings.firestore_database_id,
            )
            setattr(self, attr, _FirestoreCollection(client, client.collection(name)))
        return getattr(self, attr)

    async def get(self, caller_sid: str) -> CallSession | None:
        try:
            d = await asyncio.to_thread(self._coll(_SESSIONS).get, caller_sid)
        except Exception as e:
            _log.error("call_session_read_failed", caller_sid=caller_sid, error=str(e))
            return None
        return CallSession.from_dict(d) if d else None

    async def caller_for_leg(self, leg_sid: str) -> str | None:
        try:
            d = await asyncio.to_thread(self._coll(_LEGS).get, leg_sid)
        except Exception as e:
            _log.error("call_leg_alias_read_failed", leg_sid=leg_sid, error=str(e))
            return None
        return str(d["caller_sid"]) if d and d.get("caller_sid") else None

    async def save(self, s: CallSession, dropped_legs: tuple[str, ...] = ()) -> bool:
        """Compare-and-set on `s.version`. False = someone else wrote first
        (re-read and decide again) or the store is down. On success
        `s.version` is the new stored version."""
        data = asdict(s)
        data["version"] = s.version + 1
        try:
            ok = await asyncio.to_thread(self._coll(_SESSIONS).cas, s.caller_sid, s.version, data)
            if not ok:
                _log.info("call_session_write_conflict", caller_sid=s.caller_sid)
                return False
            s.version += 1
            for leg in s.legs:
                await asyncio.to_thread(self._coll(_LEGS).set, leg, {"caller_sid": s.caller_sid})
            for leg in dropped_legs:
                await asyncio.to_thread(self._coll(_LEGS).delete, leg)
            return True
        except Exception as e:
            _log.error("call_session_write_failed", caller_sid=s.caller_sid, error=str(e))
            return False

    async def delete(self, s: CallSession, extra_legs: tuple[str, ...] = ()) -> None:
        try:
            await asyncio.to_thread(self._coll(_SESSIONS).delete, s.caller_sid)
            for leg in (*s.legs, *extra_legs):
                await asyncio.to_thread(self._coll(_LEGS).delete, leg)
        except Exception as e:
            _log.error("call_session_delete_failed", caller_sid=s.caller_sid, error=str(e))


# --- controller -------------------------------------------------------------


class HoldTransferHook(Protocol):
    """What the dial-status handler needs (ChatRouter's `hold_transfer`)."""

    async def caller_twiml_after_dial(self, caller_sid: str) -> str | None: ...


class HoldTransferError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


_RETRY = object()  # webhook sentinel: CAS conflict, re-read and re-decide


def _conflict() -> HoldTransferError:
    return HoldTransferError(409, "The call changed meanwhile; try again")


def _event_epoch(timestamp: str) -> float | None:
    """Twilio's RFC 2822 `Timestamp` as epoch seconds, or None."""
    if not timestamp:
        return None
    try:
        return parsedate_to_datetime(timestamp).timestamp()
    except (TypeError, ValueError, IndexError):
        return None


class HoldTransferController:
    def __init__(
        self,
        settings: Settings,
        *,
        call_control: CallControl,
        store: CallSessionStore,
        registry: Any,
        presence: Any,
        find_ticket: Callable[[str], Awaitable[str | None]],
        on_agent_leave: Callable[[int], Awaitable[None]] | None = None,
        on_call_ended: Callable[[str], Awaitable[None]] | None = None,
        clock: Callable[[], float] = time.time,
        teams: TeamDirectory | None = None,
        crm: Any | None = None,
        call_queue: Any | None = None,
    ) -> None:
        self._settings = settings
        # Task 30: the shared call queue store (talk time of held calls).
        self._call_queue = call_queue
        # Task 30: talk-time writes owed after a webhook's response, by caller
        # sid; the route drains them into a background task (`take_talk_job`).
        self._talk_pending: dict[str, list[tuple[list[str], float | None]]] = {}
        self._teams = teams
        self._crm = crm
        self._cc = call_control
        self._store = store
        self._registry = registry
        self._presence = presence
        self._find_ticket = find_ticket
        self._on_agent_leave = on_agent_leave
        self._on_call_ended = on_call_ended
        self._clock = clock
        # FIX-78: caller SIDs whose call this process just ended (a teardown),
        # waiting for the webhook that caused it to write "[Call ended]".
        # Only the request that tore the session down finds its SID here, so
        # the note is written exactly once, whichever signal came first.
        self._ended: set[str] = set()

    # --- helpers --------------------------------------------------------

    def _url(self, path: str, caller_sid: str) -> str:
        base = self._settings.twilio_webhook_base_url.rstrip("/")
        return f"{base}{path}?{urlencode({'caller_sid': caller_sid})}"

    def _room_twiml(self, s: CallSession) -> str:
        return conference_twiml(
            s.room,
            self._url("/webhooks/phone/conference-status", s.caller_sid),
            join_events=self._call_queue is not None,
        )

    def _remaining_hold(self, s: CallSession) -> float:
        return self._settings.phone_hold_max_seconds - (self._clock() - s.held_since)

    def _hold_twiml(self, s: CallSession) -> str:
        return hold_twiml(
            self._settings.phone_hold_media_url,
            self._url("/webhooks/phone/hold/next", s.caller_sid),
            self._remaining_hold(s),
        )

    def _mark_held(self, s: CallSession) -> None:
        now = self._clock()
        s.caller_state = "held"
        s.held_since = now
        s.caller_moved_at = now

    def _mark_in_room(self, s: CallSession) -> None:
        s.caller_state = "conference"
        s.caller_moved_at = self._clock()

    async def notify_agent_left(self, agent_id: int) -> None:
        """ACW hook; run as a background task, never raises."""
        if self._on_agent_leave is None:
            return
        try:
            await self._on_agent_leave(agent_id)
        except Exception as e:
            _log.error("hold_transfer_agent_leave_hook_failed", agent_id=agent_id, error=str(e))

    def take_call_ended(self, caller_sid: str) -> bool:
        """True once if this process just ended `caller_sid`'s call (FIX-78).
        The webhook route that caused the teardown asks right after it; a
        redelivery, or a later signal for the same call, gets False."""
        if caller_sid in self._ended:
            self._ended.discard(caller_sid)
            return True
        return False

    async def notify_call_ended(self, caller_sid: str) -> None:
        """FIX-78: the caller's call really ended (its status callback, set
        at conversion, said so -- however it ended). "[Call ended]" hook;
        run as a background task, never raises."""
        if self._on_call_ended is None:
            return
        try:
            await self._on_call_ended(caller_sid)
        except Exception as e:
            _log.error("hold_transfer_call_ended_hook_failed", caller_sid=caller_sid, error=str(e))

    async def on_conference_join(self, caller_sid: str, leg_sid: str, timestamp: str = "") -> None:
        """Task 30: an agent leg entered the room -- start its talk clock.
        Fail-open and bounded (this runs inside a Twilio webhook); the
        caller's own join is not talk time."""
        if self._call_queue is None or not leg_sid or leg_sid == caller_sid:
            return
        try:
            at = _event_epoch(timestamp)
            await asyncio.wait_for(
                self._call_queue.note_conference_join(
                    caller_sid,
                    leg_sid,
                    datetime.fromtimestamp(at if at is not None else self._clock(), UTC),
                ),
                timeout=_TALK_TIMEOUT_SECONDS,
            )
        except Exception as e:
            _log.warning("hold_transfer_talk_join_failed", caller_sid=caller_sid, error=str(e))

    def _queue_talk(self, caller_sid: str, legs: Any, epoch: float | None = None) -> None:
        """Task 30: note that these legs' time in the room is owed to the
        visit. Synchronous and store-free: nothing slow runs in front of the
        webhook's response. `epoch` is the leave event's time (default now)."""
        if self._call_queue is None or not legs:
            return
        at = epoch if epoch is not None else self._clock()
        self._talk_pending.setdefault(caller_sid, []).append((list(legs), at))

    def take_talk_job(self, caller_sid: str) -> Callable[[], Awaitable[None]] | None:
        """The owed talk writes for `caller_sid` as one background job, or
        None. The webhook route hands it to `background_tasks`."""
        entries = self._talk_pending.pop(caller_sid, None)
        if not entries:
            return None

        async def job() -> None:
            await self._flush_talk(caller_sid, entries)

        return job

    async def _flush_talk(
        self, caller_sid: str, entries: list[tuple[list[str], float | None]]
    ) -> None:
        """Fold each leg's time in the room into the visit's talk time. Legs
        run concurrently under one cap; fail-open, never raises."""
        if self._call_queue is None:
            return
        try:
            await asyncio.wait_for(
                asyncio.gather(
                    *(
                        self._call_queue.add_conference_talk(
                            caller_sid, leg, datetime.fromtimestamp(at or 0.0, UTC)
                        )
                        for legs, at in entries
                        for leg in legs
                    )
                ),
                timeout=_TALK_TIMEOUT_SECONDS,
            )
        except Exception as e:
            _log.warning("hold_transfer_talk_close_failed", caller_sid=caller_sid, error=str(e))

    async def _teardown(self, s: CallSession, *, end_caller: bool) -> list[int]:
        """End every agent leg and a ringing transfer, optionally the caller,
        drop the session. Returns the agents released (for ACW)."""
        # Task 30: the call is over for every leg still in the room (their own
        # leave events find no session after the delete below).
        self._queue_talk(s.caller_sid, list(s.legs))
        # One concurrent round: this runs inline on Twilio webhooks (hold/next,
        # caller-status, conference leave), so the wait must not grow with the
        # number of agent legs or ringing team legs.
        await asyncio.gather(
            *(self._cc.end_call(leg) for leg in s.legs),
            *(self._cc.end_call(leg, ringing=True) for leg in transfer_legs(s.transfer)),
        )
        if end_caller:
            await self._cc.end_call(s.caller_sid)
        await self._store.delete(s)
        # Every teardown is a call that is over: the caller hung up (confirmed),
        # the hold cap ran out, or the caller leg's own status said so.
        self._ended.add(s.caller_sid)
        return sorted(set(s.legs.values()))

    async def _authorise(self, agent_id: int, call_sid: str) -> tuple[CallSession, bool]:
        """The session for `call_sid` if `agent_id` owns it. Returns
        (session, is_new). Ownership is proven server-side only: either our
        own session record says this leg is this agent's and they own the call,
        or Twilio says the leg was dialled to `client:agent_<id>` and is live.
        """
        if not self._settings.twilio_webhook_base_url:
            raise HoldTransferError(503, "TWILIO_WEBHOOK_BASE_URL not configured")
        caller_sid = await self._store.caller_for_leg(call_sid)
        if caller_sid:
            s = await self._store.get(caller_sid)
            if s and s.legs.get(call_sid) == agent_id and s.owner_agent_id == agent_id:
                return s, False
            raise HoldTransferError(403, "Not your call")
        leg = await self._cc.fetch_call(call_sid)
        to = (leg or {}).get("to", "")
        identity = to[len("client:") :].split("?", 1)[0] if to.startswith("client:") else ""
        if leg is None or identity != agent_identity(agent_id):
            raise HoldTransferError(403, "Not your call")
        if leg.get("status") != "in-progress":
            raise HoldTransferError(409, "Call is not in progress")
        parent = leg.get("parent_call_sid")
        if not parent:
            raise HoldTransferError(403, "Not a transferred customer call")
        if await self._store.get(parent) is not None:
            raise HoldTransferError(403, "Not your call")
        try:
            conversation_id = await self._find_ticket(f"phone-{parent}") or ""
        except Exception as e:
            _log.warning("hold_transfer_ticket_lookup_failed", caller_sid=parent, error=str(e))
            conversation_id = ""
        s = CallSession(
            caller_sid=parent,
            room=room_name(parent),
            owner_agent_id=agent_id,
            legs={call_sid: agent_id},
            caller_state="held",
            conversation_id=str(conversation_id),
            # E.164 or "" (unknown caller, no `caller` parameter for L2), as
            # the first handoff reads it: over SIP `From` is a SIP URI, which
            # L2's pop-up card cannot look up.
            caller_from=usable_caller_id(leg.get("from")) or "",
        )
        return s, True

    async def _convert(self, s: CallSession, agent_leg: str) -> None:
        """Move a `<Dial>`-bridged call into the room, caller on hold. The
        session is written BEFORE the redirect: the redirect makes Twilio
        post dial-status, which must find it."""
        self._mark_held(s)
        if not await self._store.save(s):
            raise HoldTransferError(409, "Call state unavailable or changed; try again")
        if not await self._cc.redirect(agent_leg, self._room_twiml(s)):
            await self._store.delete(s)
            raise HoldTransferError(502, "Could not move the call to hold")
        # Caller hang-up while held happens outside the room, so no conference
        # event reports it: watch the caller leg itself. Fail-open (the hold
        # cap still ends the call).
        if not await self._cc.set_status_callback(
            s.caller_sid, self._url("/webhooks/phone/caller-status", s.caller_sid)
        ):
            _log.warning("hold_transfer_caller_status_callback_not_set", caller_sid=s.caller_sid)

    async def _caller_to_hold(self, s: CallSession) -> None:
        prev = (s.caller_state, s.held_since, s.caller_moved_at)
        self._mark_held(s)  # set first: our redirect fires a leave event
        if not await self._store.save(s):
            raise _conflict()
        if not await self._cc.redirect(s.caller_sid, self._hold_twiml(s)):
            s.caller_state, s.held_since, s.caller_moved_at = prev
            await self._store.save(s)
            raise HoldTransferError(502, "Could not put the caller on hold")

    # --- agent actions --------------------------------------------------

    async def hold(self, agent_id: int, call_sid: str) -> dict[str, Any]:
        s, new = await self._authorise(agent_id, call_sid)
        if new:
            await self._convert(s, call_sid)
        elif s.caller_state == "held":
            raise HoldTransferError(409, "Caller is already on hold")
        else:
            await self._caller_to_hold(s)
        _log.info("phone_call_held", caller_sid=s.caller_sid, agent_id=agent_id)
        return {"state": "held"}

    async def resume(self, agent_id: int, call_sid: str) -> dict[str, Any]:
        """Back with the caller. While a transfer rings this is L1 cancelling
        it: every leg is cancelled and NO callback job is made (L1 can still
        escalate for callback). The legs' later `canceled` statuses find
        `transfer` cleared and are ignored."""
        if self._teams is None:
            # Flag off: one try, a conflict is 409 -- today's behaviour.
            done: dict[str, Any] = await self._resume_once(agent_id, call_sid, retry=False)
            return done
        # Flag on: a ringing team's statuses write often, so re-read and
        # re-decide. A status that freed the caller meanwhile makes this 409
        # "not on hold"; one that only shrank the ring does not.
        result = await self._retry(
            lambda: self._resume_once(agent_id, call_sid, retry=True),
            None,
            action="resume",
            agent_id=agent_id,
        )
        if result is None:
            raise _conflict()
        return dict(result)

    async def _resume_once(self, agent_id: int, call_sid: str, *, retry: bool) -> Any:
        s, new = await self._authorise(agent_id, call_sid)
        if new or s.caller_state != "held":
            raise HoldTransferError(409, "Caller is not on hold")
        ringing = list(transfer_legs(s.transfer))
        s.transfer = None
        self._mark_in_room(s)
        # CAS first: if the target answered meanwhile, their answer wrote first
        # and this resume must not also act on the call.
        if not await self._store.save(s):
            if retry:
                return _RETRY
            raise _conflict()
        # Concurrently: a team ring may have many legs.
        await asyncio.gather(*(self._cc.end_call(leg, ringing=True) for leg in ringing))
        if not await self._cc.redirect(s.caller_sid, self._room_twiml(s)):
            s.caller_state = "held"
            await self._store.save(s)
            raise HoldTransferError(502, "Could not bring the caller back")
        _log.info("phone_call_resumed", caller_sid=s.caller_sid, agent_id=agent_id)
        return {"state": "connected"}

    async def _ringable(self, agent_id: int) -> tuple[list[dict[str, Any]], dict[int, str]]:
        """(ringable agents sorted by name, every known agent's name). Ringable
        = registered softphone AND Chatwoot `online`, minus the asker -- the
        same eligibility rule as the stage-2 fan-out. Fails to ([], {})."""
        try:
            registered = await self._registry.registered_ids()
            agents = await self._presence.fetch_agents()
        except Exception as e:
            _log.error("hold_transfer_targets_lookup_failed", error=str(e))
            return [], {}
        ringable = sorted(
            (
                {"id": a.id, "name": a.name}
                for a in agents
                if a.id in registered and a.availability_status == "online" and a.id != agent_id
            ),
            key=lambda a: (a["name"].lower(), a["id"]),
        )
        return ringable, {a.id: a.name for a in agents}

    async def transfer_targets(self, agent_id: int) -> list[dict[str, Any]] | dict[str, Any]:
        """Without a team directory: today's list of ringable agents. With one:
        `{"teams": [...], "agents": [...]}` -- each team lists its members as
        `ringable` or `callback_only` (in the team's member order), and
        `agents` keeps only ringable agents in none of the listed teams. The
        asker is left out everywhere; a team with nobody but the asker is
        left out too."""
        ringable, names = await self._ringable(agent_id)
        if self._teams is None:
            return ringable
        ringable_ids = {a["id"] for a in ringable}
        teams_out: list[dict[str, Any]] = []
        in_a_team: set[int] = set()
        for team in await self._teams.teams():
            members = [
                {
                    "id": m,
                    "name": names.get(m) or f"Agent #{m}",
                    "status": "ringable" if m in ringable_ids else "callback_only",
                }
                for m in team.member_ids
                if m != agent_id
            ]
            if not members:
                continue
            in_a_team.update(team.member_ids)
            teams_out.append(
                {
                    "id": team.id,
                    "name": team.name,
                    "ringable_count": sum(1 for m in members if m["status"] == "ringable"),
                    "members": members,
                }
            )
        return {
            "teams": teams_out,
            "agents": [a for a in ringable if a["id"] not in in_a_team],
        }

    async def transfer(
        self,
        agent_id: int,
        call_sid: str,
        target_agent_id: int | None = None,
        mode: str = "cold",
        *,
        target_team_id: int | None = None,
    ) -> dict[str, Any]:
        self._check_transfer_request(agent_id, target_agent_id, mode, target_team_id)
        s, new = await self._authorise(agent_id, call_sid)
        if s.transfer:
            raise HoldTransferError(409, "A transfer is already ringing")
        to_ring = await self._who_to_ring(
            agent_id, target_agent_id, target_team_id, on_call=set(s.legs.values())
        )
        from_ = (
            self._settings.phone_handoff_caller_id.strip()
            or self._settings.twilio_phone_number.strip()
        )
        if not from_:
            raise HoldTransferError(503, "No caller id configured for transfers")
        # Flag on, agent ring: their first team, read now (an agent request)
        # so the no-answer webhook never waits on Chatwoot. None = no team =
        # no callback if nobody answers.
        callback_team: int | None = None
        if self._teams is not None and target_agent_id is not None:
            callback_team = await self._first_team_of(target_agent_id)

        # Whether THIS transfer put the caller on hold (vs. L1's own Hold).
        put_on_hold = new or s.caller_state == "conference"
        if new:
            await self._convert(s, call_sid)
        elif s.caller_state == "conference":
            await self._caller_to_hold(s)

        try:
            targets = await self._ring(s, agent_id, to_ring, target_team_id, from_)
        except HoldTransferError:
            if put_on_hold:
                await self._back_in_room_after_refusal(s.caller_sid)
            raise
        s.transfer = self._transfer_record(targets, target_team_id, mode, agent_id, callback_team)
        if not await self._store.save(s):
            # Concurrently: a team ring may have many legs.
            await asyncio.gather(*(self._cc.end_call(leg, ringing=True) for leg in targets))
            if put_on_hold:
                await self._back_in_room_after_refusal(s.caller_sid)
            raise _conflict()
        _log.info(
            "phone_call_transfer_ringing",
            caller_sid=s.caller_sid,
            from_agent=agent_id,
            to_agent=target_agent_id,
            to_team=target_team_id,
            ringing=len(targets),
            mode=mode,
        )
        if self._teams is None:
            # Flag off: today's response, byte for byte.
            return {"state": "transferring", "target_agent_id": target_agent_id, "mode": mode}
        out: dict[str, Any] = {
            "state": "transferring",
            "mode": mode,
            "target_agent_ids": sorted(targets.values()),
            "team_id": target_team_id,
        }
        if target_agent_id is not None:
            out["target_agent_id"] = target_agent_id
        return out

    def _transfer_record(
        self,
        targets: dict[str, int],
        target_team_id: int | None,
        mode: str,
        agent_id: int,
        callback_team: int | None,
    ) -> dict[str, Any]:
        """The session's `transfer` while the legs ring (see CallSession)."""
        transfer: dict[str, Any] = {
            "kind": "team" if target_team_id is not None else "agent",
            "targets": targets,
            "team_id": target_team_id,
            "mode": mode,
            "from_agent_id": agent_id,
        }
        if target_team_id is None:
            # Rollback safety: the pre-team code reads only these two keys.
            ((leg, target),) = targets.items()
            transfer["target_agent_id"] = target
            transfer["target_leg_sid"] = leg
        if self._teams is not None:
            transfer["rung_at"] = self._clock()  # the watchdog's clock (flag on)
            if target_team_id is None:
                transfer["callback_team_id"] = callback_team
        return transfer

    async def _back_in_room_after_refusal(self, caller_sid: str) -> None:
        """Flag on: a transfer refused after it put the caller on hold (no
        ring accepted, or a 409 on the final write) puts them back with L1,
        as Resume does -- otherwise L1's panel shows "Hold" with no Resume.
        Re-reads, so a 409's newer state is respected: nothing happens if the
        caller is no longer held, a transfer rings, or nobody is left in the
        room. Best-effort: on any miss the caller stays on hold (the hold
        loop and Resume still work). Flag off: today's behaviour, untouched."""
        if self._teams is None:
            return
        s = await self._store.get(caller_sid)
        if s is None or s.transfer or s.caller_state != "held" or not s.legs:
            return
        self._mark_in_room(s)
        if not await self._store.save(s):
            _log.info("phone_transfer_refusal_unhold_conflict", caller_sid=caller_sid)
            return
        if not await self._cc.redirect(s.caller_sid, self._room_twiml(s)):
            s.caller_state = "held"
            await self._store.save(s)
            _log.error("phone_transfer_refusal_unhold_failed", caller_sid=caller_sid)

    def _check_transfer_request(
        self, agent_id: int, target_agent_id: int | None, mode: str, target_team_id: int | None
    ) -> None:
        """Request checks that need no I/O, before anything is read or moved."""
        if mode not in ("cold", "warm"):
            raise HoldTransferError(422, "mode must be cold or warm")
        if (target_agent_id is None) == (target_team_id is None):
            raise HoldTransferError(422, "Choose one agent or one team")
        if target_team_id is not None and self._teams is None:
            raise HoldTransferError(404, "Team transfer is disabled")
        if target_agent_id == agent_id:
            raise HoldTransferError(422, "Cannot transfer to yourself")

    async def _first_team_of(self, agent_id: int) -> int | None:
        """The first team (directory order, as `_resolve_job` picks it) that
        `agent_id` belongs to, or None. Bounded; any failure is None."""
        if self._teams is None:
            return None
        try:
            teams = await asyncio.wait_for(self._teams.teams(), timeout=_LOOKUP_TIMEOUT_SECONDS)
        except Exception as e:  # fail-open: the transfer still rings
            _log.warning("phone_transfer_team_lookup_failed", error_type=type(e).__name__)
            return None
        return next((int(t.id) for t in teams if agent_id in t.member_ids), None)

    async def _who_to_ring(
        self,
        agent_id: int,
        target_agent_id: int | None,
        target_team_id: int | None,
        *,
        on_call: set[int],
    ) -> list[int]:
        """Eligibility re-checked now (fresh presence + registry), before the
        call is touched: a refusal here leaves the bridge exactly as it was.
        A team ring skips members already on this call (e.g. the L1 who
        stayed on after a warm transfer)."""
        ringable_ids = [a["id"] for a in (await self._ringable(agent_id))[0]]
        if target_agent_id is not None:
            if target_agent_id not in ringable_ids:
                raise HoldTransferError(409, "That agent is not available")
            return [target_agent_id]
        teams = await self._teams.teams() if self._teams is not None else []
        team = next((t for t in teams if t.id == target_team_id), None)
        if team is None:
            raise HoldTransferError(409, "That team is not available")
        to_ring = [m for m in team.member_ids if m in ringable_ids and m not in on_call]
        if not to_ring:
            raise HoldTransferError(409, "Nobody on that team is available")
        return to_ring

    async def _ring(
        self,
        s: CallSession,
        agent_id: int,
        to_ring: list[int],
        target_team_id: int | None,
        from_: str,
    ) -> dict[str, int]:
        """Ring every agent in `to_ring` at once; returns leg CallSid -> agent
        for the rings Twilio accepted. None accepted = 502, with the caller
        still on hold and the owner still on the line (Resume works)."""
        params = {
            "conversation_id": s.conversation_id,
            "transcript_path": (
                f"/app/accounts/{self._settings.chatwoot_account_id}"
                f"/conversations/{s.conversation_id}"
                if s.conversation_id
                else ""
            ),
            "caller": s.caller_from,
            "transferred_by": str(agent_id),
            "reason": "Transferred call",
            "team_id": str(target_team_id) if target_team_id is not None else "",
        }
        query = urlencode({k: v for k, v in params.items() if v})

        async def _ring_one(target: int) -> str | None:
            return await self._cc.create_client_call(
                to=f"client:{agent_identity(target)}?{query}",
                from_=from_,
                url=self._url("/webhooks/phone/transfer/answer", s.caller_sid),
                status_callback=self._url("/webhooks/phone/transfer/status", s.caller_sid),
                ring_timeout=self._settings.phone_agent_ring_timeout_seconds,
            )

        # All at once: N members cost one Twilio round trip, not N.
        sids = await asyncio.gather(*(_ring_one(m) for m in to_ring), return_exceptions=True)
        for m, sid in zip(to_ring, sids, strict=True):
            if isinstance(sid, BaseException):
                # Type only: the message may carry the dialled URL (caller number).
                _log.error(
                    "phone_transfer_ring_failed",
                    caller_sid=s.caller_sid,
                    agent_id=m,
                    error_type=type(sid).__name__,
                )
        targets = {
            sid: m for m, sid in zip(to_ring, sids, strict=True) if isinstance(sid, str) and sid
        }
        if not targets:
            raise HoldTransferError(
                502,
                "Could not ring that team"
                if target_team_id is not None
                else "Could not ring that agent",
            )
        return targets

    async def escalate_callback(
        self,
        agent_id: int,
        call_sid: str,
        *,
        target_agent_id: int | None = None,
        target_team_id: int | None = None,
        reason: str = "",
    ) -> tuple[dict[str, Any], CallbackJob]:
        """L1's "Escalate for callback": the job a no-answer would make,
        without ringing anyone. The call is untouched -- nothing rung, redirected or
        saved (a not-yet-converted call stays a plain `<Dial>` bridge). The
        target must be a known team, team member or presence agent (422
        "Unknown agent or team"; 503 if neither lookup answered). The caller
        schedules `run_job` with the returned job."""
        if (target_agent_id is None) == (target_team_id is None):
            raise HoldTransferError(422, "Choose one agent or one team")
        if self._crm is None:
            raise HoldTransferError(404, "Team transfer is disabled")
        s, _new = await self._authorise(agent_id, call_sid)
        if not s.conversation_id:
            raise HoldTransferError(409, "No conversation is linked to this call")
        reason = reason.strip()[:_REASON_MAX_CHARS]
        # An agent request, not a Twilio webhook: resolve the names now so the
        # response can say which team gets the callback, and refuse an id
        # that is no team, team member or known agent.
        names, teams = await self._lookup()
        if not names and not teams:
            raise HoldTransferError(503, "Could not check the agent or team; try again")
        known = (
            any(t.id == target_team_id for t in teams)
            if target_team_id is not None
            else target_agent_id in names or any(target_agent_id in t.member_ids for t in teams)
        )
        if not known:
            raise HoldTransferError(422, "Unknown agent or team")
        job = CallbackJob(
            s.conversation_id,
            assignee_id=target_agent_id,
            team_id=target_team_id,
            label=self._settings.phone_l2_callback_label,
            note=None,
            from_agent_id=agent_id,
            note_tail="." + (f" Reason: {reason}" if reason else ""),
        )
        job = _resolve_job(job, names, teams)
        # The reason is free text typed by L1: it goes to Chatwoot only.
        _log.info(
            "phone_call_escalated_for_callback",
            caller_sid=s.caller_sid,
            agent_id=agent_id,
            assignee_id=job.assignee_id,
            team_id=job.team_id,
        )
        return {"state": "escalated", "assignee_id": job.assignee_id, "team_id": job.team_id}, job

    async def call_state(
        self, agent_id: int, call_sid: str
    ) -> tuple[dict[str, Any], CallbackJob | None]:
        """What L1's panel polls (every 2 s while a transfer rings). `none` =
        no live session holds this leg (never converted, already ended, or
        handed off cold). Otherwise read only, except that the poll also runs
        the watchdog; its callback job (rare) is returned for the caller to
        schedule after responding."""
        caller_sid = await self._store.caller_for_leg(call_sid)
        s = await self._store.get(caller_sid) if caller_sid else None
        if s is None or call_sid not in s.legs:
            return {"state": "none"}, None
        if s.legs[call_sid] != agent_id:
            raise HoldTransferError(403, "Not your call")
        s, job = await self._expire_transfer_if_overdue(s, move_caller=True)
        if s is None or call_sid not in s.legs:
            return {"state": "none"}, job
        held = s.caller_state == "held"
        return {
            "state": "transferring" if s.transfer else ("held" if held else "in_room"),
            "ringing_agent_ids": sorted(transfer_legs(s.transfer).values()),
            "team_id": s.transfer.get("team_id") if s.transfer else None,
            "last_transfer": s.last_transfer,
        }, job

    async def _lookup(self) -> tuple[dict[int, str], list[Any]]:
        """(agent id -> name, teams) for a callback note, both at once and
        bounded. Any failure degrades to what was read ("Agent #N" names)."""

        async def _agents() -> dict[int, str]:
            return {a.id: a.name for a in await self._presence.fetch_agents()}

        async def _teams() -> list[Any]:
            return list(await self._teams.teams()) if self._teams is not None else []

        try:
            agents, teams = await asyncio.wait_for(
                asyncio.gather(_agents(), _teams(), return_exceptions=True),
                timeout=_LOOKUP_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            _log.warning("phone_callback_names_lookup_timed_out")
            return {}, []
        if isinstance(agents, BaseException):
            _log.warning("phone_callback_agents_lookup_failed", error_type=type(agents).__name__)
            agents = {}
        if isinstance(teams, BaseException):
            _log.warning("phone_callback_teams_lookup_failed", error_type=type(teams).__name__)
            teams = []
        return agents, teams

    async def run_job(self, job: CallbackJob | None) -> None:
        """Chatwoot writes after a transfer outcome. Background task: each step
        is best-effort, logged and skipped on failure, and nothing raises."""
        if job is None or self._crm is None:
            return
        if job.from_agent_id is not None:
            try:
                job = _resolve_job(job, *await self._lookup())
            except Exception as e:
                _log.warning("phone_callback_resolve_failed", error_type=type(e).__name__)
                job = _resolve_job(job, {}, [])
        if job.transferred_by is not None:
            try:
                job = _transfer_note_job(job, *await self._lookup())
            except Exception as e:
                _log.warning("phone_transfer_note_resolve_failed", error_type=type(e).__name__)
                job = _transfer_note_job(job, {}, [])
        try:
            ok = await self._crm.assign_conversation(
                job.conversation_id, assignee_id=job.assignee_id, team_id=job.team_id
            )
            if not ok:
                _log.warning(
                    "phone_transfer_assign_incomplete", conversation_id=job.conversation_id
                )
        except Exception as e:
            _log.warning(
                "phone_transfer_assign_failed", conversation_id=job.conversation_id, error=str(e)
            )
        if job.label:
            try:
                await self._crm.add_labels(job.conversation_id, [job.label])
            except Exception as e:
                _log.warning(
                    "phone_transfer_label_failed", conversation_id=job.conversation_id, error=str(e)
                )
        if job.note:
            try:
                await self._crm.add_private_note(job.conversation_id, job.note)
            except Exception as e:
                _log.warning(
                    "phone_transfer_note_failed", conversation_id=job.conversation_id, error=str(e)
                )

    # --- Twilio callbacks -----------------------------------------------

    async def has_session(self, caller_sid: str) -> bool:
        """Whether this caller leg has a live hold/transfer session (so it
        already carries this module's caller-status callback). Same store read
        as `caller_twiml_after_dial`; an unreadable store answers False."""
        return await self._store.get(caller_sid) is not None

    async def caller_twiml_after_dial(self, caller_sid: str) -> str | None:
        """Called by the dial-status handler before its own logic. None = not
        ours, carry on exactly as today."""
        s = await self._store.get(caller_sid)
        if s is None:
            return None
        return self._hold_twiml(s) if s.caller_state == "held" else self._room_twiml(s)

    async def on_hold_next(self, caller_sid: str) -> tuple[str, list[int], CallbackJob | None]:
        """End of one hold segment: the next one, or -- past
        PHONE_HOLD_MAX_SECONDS -- release the agents and apologise + hang up.
        No session (agents gone, or the store unreadable) also ends the call:
        bounded, never an endless loop. Also the watchdog's tick (flag on): an
        overdue ring is finished here and this response moves the caller.
        Returns (TwiML, agents released for ACW, callback job to run after)."""
        s = await self._store.get(caller_sid)
        job = None
        if s is not None:
            s, job = await self._expire_transfer_if_overdue(s, move_caller=False)
        if s is None:
            return hold_expired_twiml(), [], job
        if s.caller_state != "held":
            return self._room_twiml(s), [], job
        if self._remaining_hold(s) > 0:
            return self._hold_twiml(s), [], job
        _log.warning("phone_hold_max_reached", caller_sid=caller_sid)
        released = await self._teardown(s, end_caller=False)
        return hold_expired_twiml(), released, job

    async def on_caller_status(self, caller_sid: str, status: str) -> list[int]:
        """The caller leg ended (status callback set at conversion): release
        whoever is left. Covers a hang-up while on hold, outside the room."""
        if status not in _ENDED:
            return []
        s = await self._store.get(caller_sid)
        if s is None:
            return []
        _log.info("phone_held_call_caller_ended", caller_sid=caller_sid, status=status)
        return await self._teardown(s, end_caller=False)

    async def _retry(
        self, fn: Callable[[], Awaitable[Any]], default: Any, *, action: str, **ctx: Any
    ) -> Any:
        """Re-read and re-decide on a CAS conflict. Flag off: today's
        _WEBHOOK_RETRIES tries. Flag on: until _CAS_DEADLINE_SECONDS have
        passed, with a short jittered pause between tries (a count is no bound
        when N ring legs end together). `ctx` (ids only) goes to the give-up
        log; the watchdog recovers a lost transfer update."""
        if self._teams is None:
            for _ in range(_WEBHOOK_RETRIES):
                result = await fn()
                if result is not _RETRY:
                    return result
        else:
            deadline = time.monotonic() + _CAS_DEADLINE_SECONDS
            while True:
                result = await fn()
                if result is not _RETRY:
                    return result
                if time.monotonic() >= deadline:
                    break
                # Jitter, not security: spreads writers that collided.
                await asyncio.sleep(random.uniform(*_CAS_BACKOFF_SECONDS))  # noqa: S311
        _log.error("hold_transfer_webhook_gave_up_after_conflicts", action=action, **ctx)
        return default

    async def on_transfer_answer(
        self, caller_sid: str, leg_sid: str
    ) -> tuple[str, list[int], CallbackJob | None]:
        """A ringing target answered. Returns (TwiML for that leg, agent ids who
        left and should enter ACW, the Chatwoot job to run after responding).
        First answer wins: see the module docstring."""
        # Flag on, an answer for a listed leg keeps re-trying until it wins or
        # a re-read shows its leg gone (another answer won, or a Resume).
        return await self._retry(
            lambda: self._transfer_answer_once(caller_sid, leg_sid),
            (_HANGUP, [], None),
            action="transfer_answer",
            caller_sid=caller_sid,
            leg_sid=leg_sid,
        )

    async def _transfer_answer_once(self, caller_sid: str, leg_sid: str) -> Any:
        s = await self._store.get(caller_sid)
        t = s.transfer if s else None
        ringing = transfer_legs(t)
        if s is None or t is None or leg_sid not in ringing:
            # Stale: cancelled by Resume, or another member answered first.
            _log.info("phone_transfer_answer_stale", caller_sid=caller_sid, leg_sid=leg_sid)
            return _HANGUP, [], None
        target = ringing[leg_sid]
        from_agent = int(t["from_agent_id"])
        team_id = t.get("team_id") if t.get("kind") == "team" else None
        losers = [leg for leg in ringing if leg != leg_sid]
        s.legs[leg_sid] = target
        s.owner_agent_id = target
        s.transfer = None
        s.last_transfer = {"outcome": "answered", "agent_id": target, "at": self._clock()}
        if self._teams is not None:
            s.last_transfer["callback"] = False
        self._mark_in_room(s)
        dropped: tuple[str, ...] = ()
        if t.get("mode") == "cold":
            dropped = tuple(leg for leg, a in s.legs.items() if a == from_agent)
            for leg in dropped:
                del s.legs[leg]
        if not await self._store.save(s, dropped_legs=dropped):
            # Another answer (or the owner's Resume) wrote first: re-read; this
            # leg is then no longer ringing and gets <Hangup/>.
            return _RETRY
        # Only the winner gets here. Stop the other rings and (cold) take the
        # old agent off -- before the caller rejoins, so they do not overhear
        # the hand-over -- all at once, so the webhook's wait does not grow
        # with the team's size.
        await asyncio.gather(
            *(self._cc.end_call(leg, ringing=True) for leg in losers),
            *(self._cc.end_call(leg) for leg in dropped),
        )
        if not await self._cc.redirect(s.caller_sid, self._room_twiml(s)):
            _log.error("phone_transfer_caller_rejoin_failed", caller_sid=caller_sid)
        _log.info(
            "phone_call_transferred",
            caller_sid=caller_sid,
            to_agent=target,
            team_id=team_id,
            cancelled=len(losers),
        )
        job = None
        if self._crm is not None:
            if s.conversation_id:
                job = CallbackJob(
                    s.conversation_id,
                    assignee_id=target,
                    team_id=team_id,
                    label=None,
                    note=None,
                    transferred_by=from_agent,
                )
            else:
                _log.info("phone_transfer_no_conversation_to_assign", caller_sid=caller_sid)
        return self._room_twiml(s), ([from_agent] if dropped else []), job

    async def on_transfer_status(
        self, caller_sid: str, leg_sid: str, status: str
    ) -> CallbackJob | None:
        """A ringing leg ended. Returns the callback job to run after
        responding (None if there is none). See "NOBODY ANSWERED" in the module
        docstring. Flag off: only today's unanswered statuses are acted on."""
        if status not in (_UNANSWERED if self._teams is None else _ENDED):
            return None
        result: CallbackJob | None = await self._retry(
            lambda: self._transfer_status_once(caller_sid, leg_sid, status),
            None,
            action="transfer_status",
            caller_sid=caller_sid,
            leg_sid=leg_sid,
        )
        return result

    async def _transfer_status_once(self, caller_sid: str, leg_sid: str, status: str) -> Any:
        s = await self._store.get(caller_sid)
        t = s.transfer if s else None
        ringing = transfer_legs(t)
        if s is None or t is None or leg_sid not in ringing:
            # Stale: our own cancel (a losing leg, a Resume) or already counted.
            return None
        no_answer = bool(t.get("no_answer")) or status in _NO_ANSWER
        rest = {leg: a for leg, a in ringing.items() if leg != leg_sid}
        if rest:
            # Others still ring: forget this leg, nothing else happens.
            s.transfer = _without_leg(t, rest, no_answer)
            _log.info(
                "phone_transfer_leg_unanswered",
                caller_sid=caller_sid,
                status=status,
                still_ringing=len(rest),
            )
            return None if await self._store.save(s) else _RETRY
        outcome = "unanswered" if no_answer else "canceled"
        _log.info(
            "phone_transfer_unanswered", caller_sid=caller_sid, status=status, outcome=outcome
        )
        return await self._finish_transfer(s, t, outcome, cancel=[], move_caller=True)

    async def _finish_transfer(
        self,
        s: CallSession,
        t: dict[str, Any],
        outcome: str,
        *,
        cancel: list[str],
        move_caller: bool,
    ) -> Any:
        """Nobody is left ringing. The CAS write comes FIRST, so exactly one
        writer goes on to act: stop the `cancel` legs, return the caller to L1
        (flag on; flag off they stay on hold, as today) or, with L1 gone,
        apologise and end, then make the callback job. `move_caller` False =
        the caller's own webhook (hold/next) returns the TwiML instead of a
        REST redirect. Returns the job, None, or _RETRY."""
        s.transfer = None
        job = self._callback_job(s, t, outcome)
        s.last_transfer = {"outcome": outcome, "agent_id": None, "at": self._clock()}
        if self._teams is not None:
            # What L1's panel says: "assigned to L2" only if a job was made.
            s.last_transfer["callback"] = job is not None
        back = bool(s.legs) and self._teams is not None and s.caller_state == "held"
        if back:
            self._mark_in_room(s)
        if not await self._store.save(s):
            return _RETRY
        moves: list[Awaitable[Any]] = []
        if move_caller and back:
            moves.append(self._return_caller(s))
        elif move_caller and not s.legs:
            moves.append(self._cc.redirect(s.caller_sid, _transfer_failed_twiml()))
        await asyncio.gather(*(self._cc.end_call(leg, ringing=True) for leg in cancel), *moves)
        if not s.legs:
            await self._store.delete(s)
        return job

    async def _return_caller(self, s: CallSession) -> None:
        if not await self._cc.redirect(s.caller_sid, self._room_twiml(s)):
            # Not stranded: the current hold segment ends in hold/next, which
            # sees `conference` and returns the room TwiML.
            _log.error("phone_transfer_caller_return_failed", caller_sid=s.caller_sid)

    def _callback_job(self, s: CallSession, t: dict[str, Any], outcome: str) -> CallbackJob | None:
        """The no-answer callback, still to resolve (names are looked up by
        `run_job`, off the webhook). Team ring: the team, assignee cleared.
        Agent ring: that agent and the first team `transfer()` recorded for
        them. No team (an agent in none, a failed lookup, or a session from
        before `callback_team_id`) = not L2 = no job."""
        if outcome != "unanswered" or self._crm is None:
            return None
        if not s.conversation_id:
            _log.info("phone_transfer_no_conversation_for_callback", caller_sid=s.caller_sid)
            return None
        if t.get("kind") == "team":
            team, agent = t.get("team_id"), None
        else:
            team = t.get("callback_team_id")
            agent = next(iter(transfer_legs(t).values()), None)
        if team is None:
            _log.info("phone_transfer_no_team_for_callback", caller_sid=s.caller_sid)
            return None
        return CallbackJob(
            s.conversation_id,
            assignee_id=agent,
            team_id=int(team),
            label=self._settings.phone_l2_callback_label,
            note=None,
            from_agent_id=int(t["from_agent_id"]),
            note_tail=" (transfer not answered).",
        )

    async def _expire_transfer_if_overdue(
        self, s: CallSession, *, move_caller: bool
    ) -> tuple[CallSession | None, CallbackJob | None]:
        """WATCHDOG (flag on, rings stamped `rung_at`): legs still listed past
        ring timeout + grace = a lost status/answer update. Cancel them and
        finish as unanswered. CAS-guarded, so it fires exactly once; on a
        conflict the other writer's state stands and the next tick re-checks.
        Returns the session as it now stands (None = call ended) and the job."""
        t = s.transfer
        if self._teams is None or not t or t.get("rung_at") is None:
            return s, None
        due = (
            float(t["rung_at"])
            + self._settings.phone_agent_ring_timeout_seconds
            + _WATCHDOG_GRACE_SECONDS
        )
        if self._clock() <= due:
            return s, None
        legs = list(transfer_legs(t))
        result = await self._finish_transfer(
            s, t, "unanswered", cancel=legs, move_caller=move_caller
        )
        if result is _RETRY:
            return await self._store.get(s.caller_sid), None
        _log.warning(
            "phone_transfer_watchdog_expired", caller_sid=s.caller_sid, cancelled=len(legs)
        )
        return (s if s.legs else None), result

    async def on_conference_leave(
        self, caller_sid: str, leaver_sid: str, event_timestamp: str = ""
    ) -> list[int]:
        """Returns agent ids who left (for ACW)."""
        return await self._retry(
            lambda: self._leave_once(caller_sid, leaver_sid, event_timestamp),
            [],
            action="conference_leave",
            caller_sid=caller_sid,
            leg_sid=leaver_sid,
        )

    async def _leave_once(self, caller_sid: str, leaver_sid: str, event_timestamp: str) -> Any:
        s = await self._store.get(caller_sid)
        if s is None:
            return []
        if leaver_sid == s.caller_sid:
            return await self._caller_left(s, event_timestamp)
        if leaver_sid not in s.legs:
            return []
        agent = s.legs.pop(leaver_sid)
        self._queue_talk(s.caller_sid, [leaver_sid], _event_epoch(event_timestamp))
        if s.legs or s.transfer:
            # Others still on, or the caller waits for a ringing target.
            if s.legs and s.owner_agent_id == agent:
                s.owner_agent_id = next(iter(s.legs.values()))
            if not await self._store.save(s, dropped_legs=(leaver_sid,)):
                return _RETRY
        else:
            await self._cc.end_call(s.caller_sid)
            await self._store.delete(s, extra_legs=(leaver_sid,))
            self._ended.add(s.caller_sid)  # last agent out ends the call
        return [agent]

    async def _caller_left(self, s: CallSession, event_timestamp: str) -> list[int]:
        """Tear down only for a REAL caller hang-up. Our own moves of the caller
        also produce leave events, and one can arrive late (after a fast
        Resume put the caller back): trusting state at arrival would end a
        live call and leave the caller alone in a silent room."""
        if s.caller_state == "held":
            return []  # our own redirect to hold
        at = _event_epoch(event_timestamp)
        if at is not None and at < math.floor(s.caller_moved_at):
            _log.info("phone_conference_leave_stale", caller_sid=s.caller_sid)
            return []
        leg = await self._cc.fetch_call(s.caller_sid)
        if leg is None or leg.get("status") not in _ENDED:
            # Still live (or unknown): the caller-status callback and the hold
            # cap cover a real hang-up we cannot confirm here.
            _log.info("phone_conference_leave_caller_still_live", caller_sid=s.caller_sid)
            return []
        return await self._teardown(s, end_caller=False)


# --- Twilio webhooks --------------------------------------------------------


def build_hold_transfer_webhooks_router(  # noqa: PLR0915 -- route factory, one nested handler per route
    settings: Settings, controller: HoldTransferController
) -> APIRouter:
    """Twilio-signed callbacks. Mounted only when PHONE_HOLD_TRANSFER_ENABLED
    is on. The signature covers the query string, which is where we put
    `caller_sid` ourselves, so it cannot be forged."""
    router = APIRouter(tags=["voice-hold-transfer"])

    async def _verified(request: Request) -> tuple[dict[str, str], str]:
        token = settings.twilio_auth_token
        if not token:
            raise HTTPException(status_code=401, detail="Webhook not configured")
        form = await request.form()
        params = {k: str(v) for k, v in form.items()}
        base = settings.twilio_webhook_base_url
        query = f"?{request.url.query}" if request.url.query else ""
        url = f"{base.rstrip('/')}{request.url.path}{query}" if base else str(request.url)
        if not verify_twilio_signature(
            token, url, params, request.headers.get("X-Twilio-Signature")
        ):
            _log.warning("hold_transfer_webhook_signature_invalid", path=request.url.path)
            raise HTTPException(status_code=401, detail="Invalid signature")
        return params, request.query_params.get("caller_sid", "")

    def _acw(background_tasks: BackgroundTasks, agents: list[int]) -> None:
        for a in agents:
            background_tasks.add_task(controller.notify_agent_left, a)

    def _call_ended(background_tasks: BackgroundTasks, caller_sid: str) -> None:
        # FIX-78: "[Call ended]" from whichever signal ended the call. Twilio
        # does not reliably post the caller leg's status callback after a
        # hold/transfer (proton, 10 Dec), so the conference leave and hold/next
        # paths write it too; take_call_ended keeps it to one note per call.
        # Task 30: the talk-time writes this webhook owes, after its response.
        talk_job = controller.take_talk_job(caller_sid) if caller_sid else None
        if talk_job is not None:
            background_tasks.add_task(talk_job)
        if caller_sid and controller.take_call_ended(caller_sid):
            background_tasks.add_task(controller.notify_call_ended, caller_sid)

    @router.post("/webhooks/phone/conference-status")
    async def conference_status(request: Request, background_tasks: BackgroundTasks) -> dict:
        params, caller_sid = await _verified(request)
        if params.get("StatusCallbackEvent") == "participant-join" and caller_sid:
            await controller.on_conference_join(
                caller_sid, params.get("CallSid", ""), params.get("Timestamp", "")
            )
        if params.get("StatusCallbackEvent") == "participant-leave" and caller_sid:
            _acw(
                background_tasks,
                await controller.on_conference_leave(
                    caller_sid, params.get("CallSid", ""), params.get("Timestamp", "")
                ),
            )
            _call_ended(background_tasks, caller_sid)
        return {"status": "ok"}

    @router.post("/webhooks/phone/caller-status")
    async def caller_status(request: Request, background_tasks: BackgroundTasks) -> dict:
        params, caller_sid = await _verified(request)
        if caller_sid:
            status = params.get("CallStatus", "")
            _acw(background_tasks, await controller.on_caller_status(caller_sid, status))
            # FIX-78: only if THIS callback ended the session (a hang-up while
            # held); a call another signal already ended was noted there.
            _call_ended(background_tasks, caller_sid)
        return {"status": "ok"}

    @router.post("/webhooks/phone/hold/next")
    async def hold_next(request: Request, background_tasks: BackgroundTasks) -> Response:
        _params, caller_sid = await _verified(request)
        twiml, released, job = await controller.on_hold_next(caller_sid)
        _acw(background_tasks, released)
        _call_ended(background_tasks, caller_sid)  # the hold cap ended it
        if job is not None:
            background_tasks.add_task(controller.run_job, job)
        return Response(content=twiml, media_type="application/xml")

    @router.post("/webhooks/phone/transfer/answer")
    async def transfer_answer(request: Request, background_tasks: BackgroundTasks) -> Response:
        params, caller_sid = await _verified(request)
        twiml, left, job = await controller.on_transfer_answer(
            caller_sid, params.get("CallSid", "")
        )
        _acw(background_tasks, left)
        if job is not None:
            background_tasks.add_task(controller.run_job, job)
        return Response(content=twiml, media_type="application/xml")

    @router.post("/webhooks/phone/transfer/status")
    async def transfer_status(request: Request, background_tasks: BackgroundTasks) -> dict:
        params, caller_sid = await _verified(request)
        job = await controller.on_transfer_status(
            caller_sid, params.get("CallSid", ""), params.get("CallStatus", "")
        )
        if job is not None:
            # Chatwoot writes after the response: never in the webhook's wait.
            background_tasks.add_task(controller.run_job, job)
        return {"status": "ok"}

    return router

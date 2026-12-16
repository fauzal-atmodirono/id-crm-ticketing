"""Twilio REST call control for the phone channel.

The Twilio SDK is synchronous, so every call runs through asyncio.to_thread —
blocking the event loop here would stall the Media Stream audio pump.

Every method is fail-open by design: this code sits in the path of a live
conversation, and a Twilio API failure must degrade the feature rather than
drop the caller. "Fail-open" covers client *construction* as well as the API
call itself — ``_twilio()`` swallows any error building the ``twilio.rest.Client``
(bad credentials, a missing/broken SDK install, a future constructor that adds
validation) and returns ``None`` rather than letting the exception propagate,
so both public methods can stay simple ``if client is None: return <falsy>``
guards without needing their own try/except around client acquisition. Any
future call-control method added here (Tasks 4, 6) should follow the same
shape: acquire the client via ``self._twilio()``, treat ``None`` as "already
handled, return falsy", and wrap only the actual SDK call in try/except.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import TYPE_CHECKING, Any

import structlog

if TYPE_CHECKING:
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

# Review fix (Important 3, Task 6 round 2): the Twilio SDK's own httpx-less
# HTTP client has no timeout by default, so a blackholed Twilio API call
# would previously hang the underlying thread indefinitely. bridge.py's
# `asyncio.wait_for` bound around `redirect()` only cancels OUR await of
# that thread (`asyncio.to_thread`), not the thread itself -- a redirect
# that eventually lands on Twilio's side just past that bound would leave
# `PhoneBridge._transfer_dialed` False even though a `<Dial>` may actually
# be in flight, after which a second `request_human_handoff` would no
# longer be suppressed and could replace a live call. Set here, shorter
# than bridge.py's `_HANDOFF_REDIRECT_TIMEOUT_SECONDS`, so a slow call
# FAILS on the SDK side well before that bound fires -- turning an
# abandoned thread into an exceptional case, not the routine one the bound
# alone would otherwise make it.
#
# Whole-branch review fix (Important 6): lowered 4.0 -> 2.5 alongside
# dropping that bound 5.0 -> 3.0. `redirect()` is the one Twilio call made
# INLINE in the audio pump, so its worst case is dead air the caller
# actually hears; a real Twilio REST call from the VM is sub-second, so
# 2.5s is still ~10x headroom, and the ordering invariant above (SDK
# timeout strictly shorter than the asyncio bound) is preserved.
_TWILIO_HTTP_TIMEOUT_SECONDS = 2.5

# A recording Twilio no longer has: already deleted (a redelivered callback, a
# re-run backfill), which is the outcome delete_recording was asked for.
_HTTP_NOT_FOUND = 404

# Twilio's documented maximum is 1000 per page, and each page must arrive
# within _TWILIO_HTTP_TIMEOUT_SECONDS; twilio-python otherwise sends
# PageSize=limit. Smaller pages just mean more round trips.
_RECORDING_PAGE_SIZE = 200


class CallControl:
    def __init__(self, settings: Settings, client: Any | None = None) -> None:
        self._settings = settings
        self._client = client

    def _twilio(self) -> Any | None:
        """Return a Twilio client, constructing one lazily if needed. Never
        raises: construction failure (bad credentials, a broken SDK install,
        anything) is fail-open, same as the API calls made with the client."""
        if self._client is not None:
            return self._client
        sid = self._settings.twilio_account_sid
        token = self._settings.twilio_auth_token
        if not sid or not token:
            return None
        try:
            from twilio.http.http_client import TwilioHttpClient  # noqa: PLC0415
            from twilio.rest import Client  # noqa: PLC0415

            http_client = TwilioHttpClient(timeout=_TWILIO_HTTP_TIMEOUT_SECONDS)
            self._client = Client(sid, token, http_client=http_client)
        except Exception as e:
            _log.error("call_control_client_init_failed", error=str(e))
            return None
        return self._client

    async def redirect(self, call_sid: str, twiml: str) -> bool:
        """Replace the in-progress call's TwiML. Ends the current <Connect><Stream>
        and runs the new verbs on the same call."""
        client = self._twilio()
        if client is None:
            _log.warning("call_control_unconfigured", call_sid=call_sid)
            return False
        try:
            await asyncio.to_thread(lambda: client.calls(call_sid).update(twiml=twiml))
            return True
        except Exception as e:
            _log.error("call_redirect_failed", call_sid=call_sid, error=str(e))
            return False

    async def fetch_call_to(self, call_sid: str) -> str | None:
        """The `to` of a call leg -- e.g. `client:agent_17` or `+60388889999`.

        Used to learn WHICH agent answered a fan-out `<Dial>`: Twilio's action
        callback carries `DialCallSid` (the child leg) but not the endpoint it
        reached, so this is the one way to map the winning leg back to a
        Chatwoot user.

        A Twilio round trip, so neither caller puts it in front of TwiML:
        - `_enter_acw_best_effort`, which Starlette runs as a background task
          AFTER the TwiML response has been sent;
        - (Task 31) `ChatRouter._survey_answering_agent`, during the survey
          after a human-handled call. It runs concurrently with the survey
          question, capped at `_HUMAN_SURVEY_LOOKUP_TIMEOUT_SECONDS`, and is
          only awaited after the survey stream has closed -- so a slow Twilio
          never delays what the caller hears; it only makes the score
          unattributed.
        Unlike `redirect()` above, neither is on the live call's critical path.
        """
        client = self._twilio()
        if client is None:
            return None
        try:
            call = await asyncio.to_thread(lambda: client.calls(call_sid).fetch())
            return str(call.to) if call.to else None
        except Exception as e:
            _log.error("call_fetch_to_failed", call_sid=call_sid, error=str(e))
            return None

    async def start_recording(self, call_sid: str, status_callback: str) -> str | None:
        """Start a dual-channel recording on a live call. Returns the recording SID."""
        client = self._twilio()
        if client is None:
            return None
        try:
            rec = await asyncio.to_thread(
                lambda: client.calls(call_sid).recordings.create(
                    recording_channels="dual",
                    recording_status_callback=status_callback,
                )
            )
            return str(rec.sid)
        except Exception as e:
            _log.error("call_recording_start_failed", call_sid=call_sid, error=str(e))
            return None

    # --- Task 17: Twilio's copy of a recording, once it is archived ---------
    # Post-call only (recording-status background task, or the operator's
    # backfill), never in the audio pump. The decision to delete lives in
    # twilio_recording_cleanup.py; these are just the two REST calls.

    async def delete_recording(self, recording_sid: str) -> bool:
        """Delete one recording from Twilio. True when it is gone -- deleted
        now, or already gone (404), which is what a redelivered callback or a
        re-run backfill meets. False on any other failure. Never raises."""
        client = self._twilio()
        if client is None:
            return False
        try:
            await asyncio.to_thread(lambda: client.recordings(recording_sid).delete())
            return True
        except Exception as e:
            if getattr(e, "status", None) == _HTTP_NOT_FOUND:
                _log.info("twilio_recording_already_gone", recording_sid=recording_sid)
                return True
            _log.error("twilio_recording_delete_failed", recording_sid=recording_sid, error=str(e))
            return False

    async def list_recordings(
        self, created_before: datetime, limit: int
    ) -> list[dict[str, str]] | None:
        """Recordings created before `created_before`, as `{sid, call_sid,
        date_created}` with the date in ISO 8601. None on failure, so a
        caller can tell "Twilio has none" from "could not ask"."""
        client = self._twilio()
        if client is None:
            return None
        try:
            items = await asyncio.to_thread(
                lambda: client.recordings.list(
                    date_created_before=created_before,
                    limit=limit,
                    page_size=min(limit, _RECORDING_PAGE_SIZE),
                )
            )
        except Exception as e:
            _log.error("twilio_recording_list_failed", error=str(e))
            return None
        out: list[dict[str, str]] = []
        for rec in items:
            created = getattr(rec, "date_created", None)
            out.append(
                {
                    "sid": str(rec.sid),
                    "call_sid": str(getattr(rec, "call_sid", "") or ""),
                    "date_created": created.isoformat() if created else "",
                }
            )
        return out

    async def count_call_recordings(self, call_sid: str) -> int | None:
        """How many recordings Twilio has for one call, soft-deleted ones
        included (they existed, so they are not proof of "only one"). None on
        failure. Capped at 20 -- callers only ask "exactly one?"."""
        client = self._twilio()
        if client is None:
            return None
        try:
            items = await asyncio.to_thread(
                lambda: client.recordings.list(
                    call_sid=call_sid, include_soft_deleted=True, limit=20, page_size=20
                )
            )
            return len(items)
        except Exception as e:
            _log.error("twilio_recording_count_failed", call_sid=call_sid, error=str(e))
            return None

    # --- FIX-15: hold and transfer (see hold_transfer.py) -------------------
    # Same fail-open shape as above. None of these sit in the audio pump: they
    # run from an agent's button press or a Twilio webhook.

    async def fetch_call(self, call_sid: str) -> dict[str, Any] | None:
        """`to`, `from`, `parent_call_sid` and `status` of one call leg, or
        None. Used to prove an agent owns the leg they are acting on."""
        client = self._twilio()
        if client is None:
            return None
        try:
            call = await asyncio.to_thread(lambda: client.calls(call_sid).fetch())
        except Exception as e:
            _log.warning("call_fetch_failed", call_sid=call_sid, error=str(e))
            return None
        return {
            "to": str(getattr(call, "to", "") or ""),
            "from": str(getattr(call, "from_", "") or ""),
            "parent_call_sid": str(getattr(call, "parent_call_sid", "") or "") or None,
            "status": str(getattr(call, "status", "") or ""),
        }

    async def end_call(self, call_sid: str, *, ringing: bool = False) -> bool:
        """Hang up a leg. Twilio wants `canceled` for a leg still ringing and
        `completed` for one in progress."""
        client = self._twilio()
        if client is None:
            return False
        status = "canceled" if ringing else "completed"
        try:
            await asyncio.to_thread(lambda: client.calls(call_sid).update(status=status))
            return True
        except Exception as e:
            _log.warning("call_end_failed", call_sid=call_sid, error=str(e))
            return False

    async def create_client_call(
        self, *, to: str, from_: str, url: str, status_callback: str, ring_timeout: int
    ) -> str | None:
        """Ring a softphone identity (`client:agent_N?k=v`). Twilio fetches
        `url` for TwiML only once the agent answers, and posts the final
        status (no-answer/busy/...) to `status_callback`. Returns the new SID."""
        client = self._twilio()
        if client is None:
            return None
        try:
            call = await asyncio.to_thread(
                lambda: client.calls.create(
                    to=to,
                    from_=from_,
                    url=url,
                    status_callback=status_callback,
                    timeout=int(ring_timeout),
                )
            )
            return str(call.sid)
        except Exception as e:
            _log.error("call_create_client_failed", error=str(e))
            return None

    async def set_status_callback(self, call_sid: str, url: str) -> bool:
        """Have Twilio POST this leg's final status to `url` (FIX-15: catch a
        caller hanging up while held, outside the conference)."""
        client = self._twilio()
        if client is None:
            return False
        try:
            await asyncio.to_thread(
                lambda: client.calls(call_sid).update(
                    status_callback=url, status_callback_method="POST"
                )
            )
            return True
        except Exception as e:
            _log.warning("call_status_callback_set_failed", call_sid=call_sid, error=str(e))
            return False

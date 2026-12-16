"""Delete Twilio's copy of a call recording once Cloud Storage holds it.

**Why.** Twilio records every call (and every voicemail `<Record>`), and
`recording_transcriber.process_recording` copies the audio to the tenant's
bucket -- the 7-year record the CRM player reads. Nothing ever deleted the
Twilio copy, so Twilio billed monthly storage on a duplicate, for every call,
forever. This module removes that duplicate. Twilio's one-time per-minute
recording charge is unaffected: the human half of a call happens in a
Twilio-side bridge our media stream never sees, so Twilio still records it.

**Every doubt keeps the Twilio copy.** Deleting is irreversible, and the
Twilio copy is the only other one. So a recording is deleted only when ALL of
these hold:

* the tenant turned on `phone_recording_twilio_delete_enabled`;
* the SID really is a recording SID (`RE` + 32 hex);
* the archived object, read back from GCS now -- not trusted from the upload's
  return value -- exists with exactly the size of the bytes we downloaded;
* the object's `recording_sid` metadata names THIS recording. Two recordings on
  one call (the call recording plus a voicemail) share `<CallSid>.mp3`, so the
  second overwrites the first; without this check the first recording's
  Twilio copy -- by then the only copy -- would be deleted.

Anything else is logged as `twilio_recording_delete_skipped` with a reason and
the Twilio copy stays.

**Backfill.** Recordings made before this shipped are cleared by an explicit
operator command, dry run by default:

    python -m chatbot.features.chat.phone.twilio_recording_cleanup [--apply]

Objects archived before this shipped have no `recording_sid` metadata; such an
object counts as proof only when its call has exactly one Twilio recording and
exactly one non-empty archived audio object. The backfill does not need the
flag: `--apply` is its gate. Only recordings older than `--older-than-hours`
(default 24) are considered, so it never races the live callback path.

**Not retention.** `retention.py` is about deleting the customer's recording
when its retention period ends. This removes only a duplicate; the archive and
its lifecycle are untouched.

Fail-open like the rest of this package: nothing here raises.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import structlog

from chatbot.features.chat.phone.call_control import CallControl
from chatbot.features.chat.phone.recording_archive import read_archived_object

if TYPE_CHECKING:
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

_RECORDING_SID = re.compile(r"^RE[0-9a-fA-F]{32}$")
_SID_IN_URL = re.compile(r"/Recordings/(RE[0-9a-fA-F]{32})(?:\.\w+)?(?:$|[/?#])")

_COUNT_KEYS = ("listed", "deleted", "would_delete", "not_archived", "ambiguous", "failed")


def recording_sid_from_url(url: str) -> str:
    """The `RE…` SID inside a Twilio RecordingUrl, or "" when there is none."""
    m = _SID_IN_URL.search(url or "")
    return m.group(1) if m else ""


async def _skip_reason(
    settings: Settings, recording_sid: str, audio_object: str, expected_size: int
) -> str | None:
    """Why Twilio's copy must stay, or None when the archive provably holds it."""
    if not settings.phone_recording_twilio_delete_enabled:
        return "flag_off"
    if not _RECORDING_SID.match(recording_sid or ""):
        return "bad_sid"
    info = await read_archived_object(settings, audio_object)
    if info is None:
        return "object_missing"
    size, metadata = info
    if expected_size <= 0 or size != expected_size:
        return "size_mismatch"
    if metadata.get("recording_sid") != recording_sid:
        return "sid_mismatch"
    return None


async def remove_twilio_copy(
    settings: Settings,
    recording_sid: str,
    audio_object: str,
    expected_size: int,
    control: CallControl | None = None,
) -> bool:
    """Delete Twilio's copy of `recording_sid` once `audio_object` in the
    archive bucket is proven to hold it (see the module docstring). True only
    when Twilio's copy is gone. Never raises."""
    try:
        reason = await _skip_reason(settings, recording_sid, audio_object, expected_size)
        if reason is None and not await (control or CallControl(settings)).delete_recording(
            recording_sid
        ):
            reason = "delete_failed"
    except Exception as e:
        _log.error("twilio_recording_cleanup_failed", recording_sid=recording_sid, error=str(e))
        return False
    if reason is not None:
        _log.info("twilio_recording_delete_skipped", reason=reason, recording_sid=recording_sid)
        return False
    _log.info("twilio_recording_deleted", recording_sid=recording_sid)
    return True


def _list_archived_audio_sync(settings: Settings) -> dict[str, list[dict[str, Any]]]:
    """Every archived audio object, grouped by the CallSid in its file name:
    `{call_sid: [{name, size, recording_sid}]}`. Blocking; run via
    asyncio.to_thread. Raises on a GCS failure -- the backfill must not read
    "could not list" as "nothing is archived"."""
    from google.cloud import storage  # noqa: PLC0415

    prefix = settings.phone_recording_archive_prefix.strip("/") + "/"
    suffix = "." + settings.phone_recording_archive_format
    client = storage.Client(project=settings.firestore_project_id or None)
    out: dict[str, list[dict[str, Any]]] = {}
    for blob in client.list_blobs(settings.phone_recording_archive_bucket, prefix=prefix):
        name = str(blob.name)
        if not name.endswith(suffix):
            continue
        # `<CallSid>` or, for a later recording of the same call,
        # `<CallSid>-<RecordingSid>` (recording_archive._archive_audio).
        call_sid = name.rsplit("/", 1)[-1][: -len(suffix)].split("-", 1)[0]
        out.setdefault(call_sid, []).append(
            {
                "name": name,
                "size": int(blob.size or 0),
                "recording_sid": str((blob.metadata or {}).get("recording_sid", "")),
            }
        )
    return out


async def _proven(
    rec: dict[str, str],
    objects: list[dict[str, Any]],
    listed_for_call: int,
    control: CallControl,
) -> bool:
    """Is this Twilio recording provably held by one of the call's objects?

    Tagged proof: an object whose `recording_sid` metadata names it. Legacy
    proof (objects archived before the tag existed): the call's only object,
    and the call's only recording -- counted by TWILIO for the whole call
    (review fix), not from the listed page, which is cut by age and limit and
    misses soft-deleted recordings."""
    if any(o["size"] > 0 and o["recording_sid"] == rec["sid"] for o in objects):
        return True
    legacy_candidate = (
        listed_for_call == 1
        and len(objects) == 1
        and not objects[0]["recording_sid"]
        and objects[0]["size"] > 0
    )
    return legacy_candidate and await control.count_call_recordings(rec["call_sid"]) == 1


async def backfill(
    settings: Settings,
    *,
    apply: bool,
    older_than_hours: int = 24,
    limit: int = 5000,
    control: CallControl | None = None,
    archived: dict[str, list[dict[str, Any]]] | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Clear recordings already on Twilio whose audio the archive provably
    holds. Dry run unless `apply`. Returns the counts in `_COUNT_KEYS`."""
    counts = dict.fromkeys(_COUNT_KEYS, 0)
    control = control or CallControl(settings)
    cutoff = (now or datetime.now(UTC)) - timedelta(hours=older_than_hours)
    recordings = await control.list_recordings(cutoff, limit)
    if recordings is None:
        counts["failed"] += 1
        return counts
    if archived is None:
        try:
            archived = await asyncio.to_thread(_list_archived_audio_sync, settings)
        except Exception as e:
            _log.error("twilio_recording_backfill_archive_list_failed", error=str(e))
            counts["failed"] += 1
            return counts

    per_call: dict[str, int] = {}
    for rec in recordings:
        per_call[rec["call_sid"]] = per_call.get(rec["call_sid"], 0) + 1

    for rec in recordings:
        counts["listed"] += 1
        objects = archived.get(rec["call_sid"], []) if rec["call_sid"] else []
        if not any(o["size"] > 0 for o in objects):
            counts["not_archived"] += 1
            continue
        if not _RECORDING_SID.match(rec["sid"]) or not await _proven(
            rec, objects, per_call[rec["call_sid"]], control
        ):
            counts["ambiguous"] += 1
            continue
        if not apply:
            counts["would_delete"] += 1
            continue
        if await control.delete_recording(rec["sid"]):
            counts["deleted"] += 1
        else:
            counts["failed"] += 1

    _log.info("twilio_recording_backfill_done", apply=apply, **counts)
    return counts


def main(argv: list[str] | None = None) -> int:
    """CLI for the backfill. Prints the counts as one JSON line; exits 1 when
    anything failed, so an operator script can stop on it."""
    parser = argparse.ArgumentParser(
        description="Delete Twilio's copy of recordings already archived to Cloud Storage. "
        "Dry run unless --apply."
    )
    parser.add_argument("--apply", action="store_true", help="actually delete (default: dry run)")
    parser.add_argument("--older-than-hours", type=int, default=24)
    parser.add_argument("--limit", type=int, default=5000)
    args = parser.parse_args(argv)

    from chatbot.platform.config import get_settings  # noqa: PLC0415

    counts = asyncio.run(
        backfill(
            get_settings(),
            apply=args.apply,
            older_than_hours=args.older_than_hours,
            limit=args.limit,
        )
    )
    print(json.dumps(counts, sort_keys=True))
    return 1 if counts.get("failed") else 0


if __name__ == "__main__":
    raise SystemExit(main())

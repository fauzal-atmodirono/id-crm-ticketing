"""Deleting Twilio's copy of a recording once Cloud Storage holds it (Task 17).

Deleting is irreversible, so most of these tests are about the cases that must
KEEP the Twilio copy: the flag off, a bad SID, an object that is missing,
truncated, or holds a different recording. The archived GCS object is the
7-year record; Twilio's copy is only a duplicate that bills storage monthly.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from chatbot.features.chat.phone import twilio_recording_cleanup as cleanup
from chatbot.features.chat.phone.twilio_recording_cleanup import (
    backfill,
    recording_sid_from_url,
    remove_twilio_copy,
)

_RE = "RE" + "a" * 32
_RE2 = "RE" + "b" * 32
_OBJ = "proton-crm/call-recording/2026-12-01/CA1.mp3"
_READ = "chatbot.features.chat.phone.twilio_recording_cleanup.read_archived_object"


@pytest.fixture
def settings():
    from chatbot.platform.config import get_settings

    return get_settings().model_copy(
        update={
            "phone_recording_archive_enabled": True,
            "phone_recording_archive_bucket": "bucket-x",
            "phone_recording_archive_prefix": "proton-crm/call-recording",
            "phone_recording_archive_format": "mp3",
            "phone_recording_twilio_delete_enabled": True,
            "twilio_account_sid": "AC" + "0" * 32,
            "twilio_auth_token": "tok",
        }
    )


def _control(
    deleted: bool = True, listed: list | None = None, per_call: int | None = 1
) -> AsyncMock:
    control = AsyncMock()
    control.delete_recording = AsyncMock(return_value=deleted)
    control.list_recordings = AsyncMock(return_value=listed if listed is not None else [])
    control.count_call_recordings = AsyncMock(return_value=per_call)
    return control


# --- remove_twilio_copy: the live, per-call path -----------------------------


async def test_flag_off_never_deletes(settings):
    off = settings.model_copy(update={"phone_recording_twilio_delete_enabled": False})
    control = _control()
    with patch(_READ, new=AsyncMock(return_value=(10, {"recording_sid": _RE}))) as read:
        assert await remove_twilio_copy(off, _RE, _OBJ, 10, control=control) is False
    control.delete_recording.assert_not_awaited()
    read.assert_not_awaited()


async def test_deletes_after_size_and_sid_match(settings):
    control = _control()
    with patch(_READ, new=AsyncMock(return_value=(1234, {"recording_sid": _RE}))) as read:
        assert await remove_twilio_copy(settings, _RE, _OBJ, 1234, control=control) is True
    read.assert_awaited_once_with(settings, _OBJ)
    control.delete_recording.assert_awaited_once_with(_RE)


async def test_size_mismatch_keeps_twilio_copy(settings):
    control = _control()
    with patch(_READ, new=AsyncMock(return_value=(1000, {"recording_sid": _RE}))):
        assert await remove_twilio_copy(settings, _RE, _OBJ, 1234, control=control) is False
    control.delete_recording.assert_not_awaited()


async def test_missing_object_keeps_twilio_copy(settings):
    control = _control()
    with patch(_READ, new=AsyncMock(return_value=None)):
        assert await remove_twilio_copy(settings, _RE, _OBJ, 1234, control=control) is False
    control.delete_recording.assert_not_awaited()


async def test_metadata_sid_mismatch_keeps_twilio_copy(settings):
    """A second recording on the same call overwrote `<CallSid>.mp3`: the
    object now holds _RE2's audio, so _RE's Twilio copy is the only one left."""
    control = _control()
    with patch(_READ, new=AsyncMock(return_value=(1234, {"recording_sid": _RE2}))):
        assert await remove_twilio_copy(settings, _RE, _OBJ, 1234, control=control) is False
    control.delete_recording.assert_not_awaited()


async def test_object_without_recording_sid_metadata_keeps_twilio_copy(settings):
    control = _control()
    with patch(_READ, new=AsyncMock(return_value=(1234, {"call_sid": "CA1"}))):
        assert await remove_twilio_copy(settings, _RE, _OBJ, 1234, control=control) is False
    control.delete_recording.assert_not_awaited()


@pytest.mark.parametrize("sid", ["", "CA" + "a" * 32, "RE123", "RE" + "z" * 32])
async def test_bad_sid_keeps_twilio_copy(settings, sid):
    control = _control()
    with patch(_READ, new=AsyncMock(return_value=(1234, {"recording_sid": sid}))) as read:
        assert await remove_twilio_copy(settings, sid, _OBJ, 1234, control=control) is False
    control.delete_recording.assert_not_awaited()
    read.assert_not_awaited()


async def test_zero_expected_size_keeps_twilio_copy(settings):
    control = _control()
    with patch(_READ, new=AsyncMock(return_value=(0, {"recording_sid": _RE}))):
        assert await remove_twilio_copy(settings, _RE, _OBJ, 0, control=control) is False
    control.delete_recording.assert_not_awaited()


async def test_failed_delete_returns_false_without_raising(settings):
    control = _control(deleted=False)
    with patch(_READ, new=AsyncMock(return_value=(1234, {"recording_sid": _RE}))):
        assert await remove_twilio_copy(settings, _RE, _OBJ, 1234, control=control) is False


def test_recording_sid_from_url():
    url = f"https://api.twilio.com/2010-04-01/Accounts/AC1/Recordings/{_RE}"
    assert recording_sid_from_url(url) == _RE
    assert recording_sid_from_url(url + ".mp3") == _RE
    assert recording_sid_from_url("") == ""
    assert recording_sid_from_url("https://api.twilio.com/x/Calls/CA1") == ""


# --- backfill: the one-off clear-out of recordings already on Twilio ----------

_NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


def _rec(sid: str, call_sid: str) -> dict[str, str]:
    return {"sid": sid, "call_sid": call_sid, "date_created": "2026-11-20T00:00:00+00:00"}


def _obj(call_sid: str, size: int = 100, recording_sid: str = "") -> dict:
    return {
        "name": f"proton-crm/call-recording/2026-11-20/{call_sid}.mp3",
        "size": size,
        "recording_sid": recording_sid,
    }


async def test_backfill_dry_run_deletes_nothing(settings):
    control = _control(listed=[_rec(_RE, "CA1")])
    out = await backfill(
        settings,
        apply=False,
        control=control,
        archived={"CA1": [_obj("CA1", recording_sid=_RE)]},
        now=_NOW,
    )
    assert out["listed"] == 1
    assert out["would_delete"] == 1
    assert out["deleted"] == 0
    control.delete_recording.assert_not_awaited()


async def test_backfill_apply_deletes_matches_only(settings):
    control = _control(listed=[_rec(_RE, "CA1"), _rec(_RE2, "CA2")])
    archived = {"CA1": [_obj("CA1", recording_sid=_RE)], "CA2": [_obj("CA2", recording_sid=_RE)]}
    out = await backfill(settings, apply=True, control=control, archived=archived, now=_NOW)
    control.delete_recording.assert_awaited_once_with(_RE)
    assert out["deleted"] == 1
    assert out["ambiguous"] == 1


async def test_backfill_skips_unarchived(settings):
    control = _control(listed=[_rec(_RE, "CA1")])
    out = await backfill(settings, apply=True, control=control, archived={}, now=_NOW)
    assert out["not_archived"] == 1
    assert out["deleted"] == 0
    control.delete_recording.assert_not_awaited()


async def test_backfill_skips_empty_archived_object(settings):
    control = _control(listed=[_rec(_RE, "CA1")])
    out = await backfill(
        settings, apply=True, control=control, archived={"CA1": [_obj("CA1", size=0)]}, now=_NOW
    )
    assert out["deleted"] == 0
    control.delete_recording.assert_not_awaited()


async def test_backfill_legacy_single_recording_is_deleted(settings):
    """Objects archived before Task 17 carry no `recording_sid`. One Twilio
    recording and one non-empty object for the call is unambiguous."""
    control = _control(listed=[_rec(_RE, "CA1")])
    out = await backfill(
        settings, apply=True, control=control, archived={"CA1": [_obj("CA1")]}, now=_NOW
    )
    control.delete_recording.assert_awaited_once_with(_RE)
    assert out["deleted"] == 1


async def test_backfill_legacy_call_with_two_recordings_is_ambiguous(settings):
    """Two Twilio recordings for one call, one legacy object: the object holds
    whichever was archived last, and nothing says which. Keep both."""
    control = _control(listed=[_rec(_RE, "CA1"), _rec(_RE2, "CA1")])
    out = await backfill(
        settings, apply=True, control=control, archived={"CA1": [_obj("CA1")]}, now=_NOW
    )
    assert out["ambiguous"] == 2
    assert out["deleted"] == 0
    control.delete_recording.assert_not_awaited()


async def test_backfill_only_lists_older_than_cutoff(settings):
    control = _control(listed=[])
    await backfill(settings, apply=False, control=control, archived={}, now=_NOW, limit=7)
    control.list_recordings.assert_awaited_once_with(_NOW - timedelta(hours=24), 7)


async def test_backfill_counts_failed_deletes(settings):
    control = _control(deleted=False, listed=[_rec(_RE, "CA1")])
    out = await backfill(
        settings,
        apply=True,
        control=control,
        archived={"CA1": [_obj("CA1", recording_sid=_RE)]},
        now=_NOW,
    )
    assert out["failed"] == 1
    assert out["deleted"] == 0


async def test_backfill_twilio_list_failure_counts_as_failed(settings):
    control = _control()
    control.list_recordings = AsyncMock(return_value=None)
    out = await backfill(settings, apply=True, control=control, archived={}, now=_NOW)
    assert out["failed"] == 1
    assert out["listed"] == 0


def test_list_archived_audio_groups_by_call_sid(settings):
    class _Blob:
        def __init__(self, name, size, metadata):
            self.name, self.size, self.metadata = name, size, metadata

    blobs = [
        _Blob("proton-crm/call-recording/2026-11-20/CA1.mp3", 10, {"recording_sid": _RE}),
        _Blob("proton-crm/call-recording/2026-11-20/CA1.txt", 3, {}),
        _Blob("proton-crm/call-recording/2026-11-21/CA2.mp3", 0, None),
    ]

    class _Client:
        def __init__(self, project=None):
            pass

        def list_blobs(self, bucket, prefix):
            assert (bucket, prefix) == ("bucket-x", "proton-crm/call-recording/")
            return blobs

    with patch("google.cloud.storage.Client", _Client):
        out = cleanup._list_archived_audio_sync(settings)

    assert out == {
        "CA1": [{"name": blobs[0].name, "size": 10, "recording_sid": _RE}],
        "CA2": [{"name": blobs[2].name, "size": 0, "recording_sid": ""}],
    }


def test_backfill_main_exit_code_on_failure(capsys):
    counts = {
        "listed": 1,
        "deleted": 0,
        "would_delete": 0,
        "not_archived": 0,
        "ambiguous": 0,
        "failed": 1,
    }
    with patch.object(cleanup, "backfill", new=AsyncMock(return_value=counts)) as run:
        assert cleanup.main(["--apply", "--older-than-hours", "48", "--limit", "10"]) == 1
    kwargs = run.await_args.kwargs
    assert (kwargs["apply"], kwargs["older_than_hours"], kwargs["limit"]) == (True, 48, 10)
    assert '"failed": 1' in capsys.readouterr().out


def test_backfill_main_defaults_to_dry_run(capsys):
    counts = dict.fromkeys(
        ("listed", "deleted", "would_delete", "not_archived", "ambiguous", "failed"), 0
    )
    with patch.object(cleanup, "backfill", new=AsyncMock(return_value=counts)) as run:
        assert cleanup.main([]) == 0
    kwargs = run.await_args.kwargs
    assert (kwargs["apply"], kwargs["older_than_hours"], kwargs["limit"]) == (False, 24, 5000)


# --- Review fix (Critical 1): two recordings on one call, processed in turn ----
# The metadata check alone protects only "second upload, then first check".
# In the normal order -- A archived + verified + deleted, THEN B arrives -- B
# overwrote `<CallSid>.mp3` and A existed nowhere. The archive must never
# overwrite an object that holds a different recording.


class _GcsStore:
    """In-memory GCS: names -> (bytes, metadata), honouring if_generation_match=0."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, dict[str, str]]] = {}

    def client_class(self):
        store = self

        class _Blob:
            def __init__(self, name: str) -> None:
                self.name, self.metadata, self.size = name, None, None

            def upload_from_string(self, data, content_type, if_generation_match=None):
                from google.api_core.exceptions import PreconditionFailed

                if if_generation_match == 0 and self.name in store.objects:
                    raise PreconditionFailed("exists")
                store.objects[self.name] = (bytes(data), dict(self.metadata or {}))

            def reload(self):
                from google.api_core.exceptions import NotFound

                if self.name not in store.objects:
                    raise NotFound(self.name)
                data, meta = store.objects[self.name]
                self.size, self.metadata = len(data), dict(meta)

        class _Bucket:
            def blob(self, name):
                return _Blob(name)

        class _Client:
            def __init__(self, project=None):
                pass

            def bucket(self, name):
                return _Bucket()

        return _Client


async def test_two_recordings_on_one_call_processed_in_turn_both_survive(settings):
    from chatbot.features.chat.phone.recording_transcriber import process_recording

    store = _GcsStore()
    twilio = {_RE: b"first-recording-audio", _RE2: b"second-recording!"}
    deleted: list[str] = []

    class _Twilio:
        def __init__(self, *_a, **_k) -> None:
            pass

        async def delete_recording(self, sid: str) -> bool:
            deleted.append(sid)
            twilio.pop(sid, None)
            return True

    async def _fetch(_settings, url):
        return twilio.get(recording_sid_from_url(url))

    s = settings.model_copy(update={"phone_recording_transcription_enabled": False})
    base = "https://api.twilio.com/2010-04-01/Accounts/AC1/Recordings/"
    originals = dict(twilio)
    with (
        patch("google.cloud.storage.Client", store.client_class()),
        patch("chatbot.features.chat.phone.recording_transcriber.fetch_recording", new=_fetch),
        patch.object(cleanup, "CallControl", _Twilio),
    ):
        await process_recording(s, AsyncMock(), "42", base + _RE, "CA1", recording_sid=_RE)
        await process_recording(s, AsyncMock(), "42", base + _RE2, "CA1", recording_sid=_RE2)

    for sid, audio in originals.items():
        in_gcs = any(
            meta.get("recording_sid") == sid and data == audio
            for data, meta in store.objects.values()
        )
        assert sid in twilio or in_gcs, f"{sid} exists nowhere"
    assert set(deleted) == {_RE, _RE2}  # both were provably archived, so both went


async def test_redelivered_recording_is_not_archived_twice(settings):
    """The same recording redelivered (before Twilio's copy went) finds its
    own object and does not write a second one."""
    from chatbot.features.chat.phone.recording_transcriber import process_recording

    store = _GcsStore()
    s = settings.model_copy(
        update={
            "phone_recording_transcription_enabled": False,
            "phone_recording_twilio_delete_enabled": False,
        }
    )
    url = f"https://api.twilio.com/2010-04-01/Accounts/AC1/Recordings/{_RE}"
    with (
        patch("google.cloud.storage.Client", store.client_class()),
        patch(
            "chatbot.features.chat.phone.recording_transcriber.fetch_recording",
            new=AsyncMock(return_value=b"audio"),
        ),
    ):
        await process_recording(s, AsyncMock(), "42", url, "CA1", recording_sid=_RE)
        await process_recording(s, AsyncMock(), "42", url, "CA1", recording_sid=_RE)
    assert [n for n in store.objects if n.endswith(".mp3")] == [
        n for n in store.objects if n.endswith("/CA1.mp3")
    ]
    assert len(store.objects) == 1


def test_list_archived_audio_reads_call_sid_from_suffixed_name(settings):
    """A second recording on a call is archived as `<CallSid>-<RecordingSid>`."""

    class _Blob:
        def __init__(self, name, size, metadata):
            self.name, self.size, self.metadata = name, size, metadata

    blobs = [
        _Blob(f"proton-crm/call-recording/2026-11-20/CA1-{_RE2}.mp3", 5, {"recording_sid": _RE2})
    ]

    class _Client:
        def __init__(self, project=None):
            pass

        def list_blobs(self, bucket, prefix):
            return blobs

    with patch("google.cloud.storage.Client", _Client):
        out = cleanup._list_archived_audio_sync(settings)
    assert out == {"CA1": [{"name": blobs[0].name, "size": 5, "recording_sid": _RE2}]}


async def test_backfill_legacy_proof_checks_the_calls_full_recording_count(settings):
    """Review fix: the listed recordings are cut by age and limit, so a call
    whose other recording is newer than the cutoff (or already soft-deleted)
    looks like a one-recording call. Twilio's own count for the call decides."""
    control = _control(listed=[_rec(_RE, "CA1")], per_call=2)
    out = await backfill(
        settings, apply=True, control=control, archived={"CA1": [_obj("CA1")]}, now=_NOW
    )
    control.count_call_recordings.assert_awaited_once_with("CA1")
    assert out["ambiguous"] == 1
    control.delete_recording.assert_not_awaited()


async def test_backfill_legacy_proof_keeps_when_count_unknown(settings):
    control = _control(listed=[_rec(_RE, "CA1")], per_call=None)
    out = await backfill(
        settings, apply=True, control=control, archived={"CA1": [_obj("CA1")]}, now=_NOW
    )
    assert out["ambiguous"] == 1
    control.delete_recording.assert_not_awaited()


async def test_backfill_tagged_proof_needs_no_count(settings):
    control = _control(listed=[_rec(_RE, "CA1")], per_call=5)
    await backfill(
        settings,
        apply=False,
        control=control,
        archived={"CA1": [_obj("CA1", recording_sid=_RE)]},
        now=_NOW,
    )
    control.count_call_recordings.assert_not_awaited()

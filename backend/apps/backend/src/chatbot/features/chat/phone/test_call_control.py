"""Twilio call control. Every method is fail-open: a Twilio outage must degrade
the feature, never drop the live call it is attached to."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from chatbot.features.chat.phone.call_control import CallControl
from chatbot.platform.config import Settings, get_settings


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None, twilio_account_sid="AC1", twilio_auth_token="tok")


class _FakeCalls:
    def __init__(self, raises: Exception | None = None) -> None:
        self.raises = raises
        self.updated: list[tuple[str, str]] = []
        self.recorded: list[str] = []

    def __call__(self, call_sid: str):
        self.sid = call_sid
        return self

    def update(self, twiml: str):
        if self.raises:
            raise self.raises
        self.updated.append((self.sid, twiml))
        return object()

    @property
    def recordings(self):
        return self

    def create(self, **kwargs):
        if self.raises:
            raise self.raises
        self.recorded.append(self.sid)
        return type("R", (), {"sid": "RE123"})()


class _FakeTwilio:
    def __init__(self, raises: Exception | None = None) -> None:
        self.calls = _FakeCalls(raises)


async def test_redirect_updates_the_call_with_twiml(settings):
    fake = _FakeTwilio()
    cc = CallControl(settings, client=fake)
    ok = await cc.redirect("CA123", "<Response/>")
    assert ok is True
    assert fake.calls.updated == [("CA123", "<Response/>")]


async def test_redirect_returns_false_on_twilio_error(settings):
    cc = CallControl(settings, client=_FakeTwilio(raises=RuntimeError("boom")))
    assert await cc.redirect("CA123", "<Response/>") is False


async def test_start_recording_returns_sid(settings):
    fake = _FakeTwilio()
    cc = CallControl(settings, client=fake)
    assert await cc.start_recording("CA123", "https://x/cb") == "RE123"
    assert fake.calls.recorded == ["CA123"]


async def test_start_recording_returns_none_on_error(settings):
    cc = CallControl(settings, client=_FakeTwilio(raises=RuntimeError("boom")))
    assert await cc.start_recording("CA123", "https://x/cb") is None


async def test_client_construction_failure_is_fail_open(monkeypatch, settings):
    """If Client(sid, token) itself raises — bad creds, a broken SDK install,
    a future constructor that validates — that must not propagate out of
    redirect/start_recording and drop the live call."""

    class _RaisingClient:
        def __init__(self, *args, **kwargs) -> None:
            raise RuntimeError("boom")

    monkeypatch.setattr("twilio.rest.Client", _RaisingClient)
    cc = CallControl(settings)  # no injected client -> forces lazy construction
    assert await cc.redirect("CA123", "<Response/>") is False
    assert await cc.start_recording("CA123", "https://x/cb") is None


async def test_lazily_constructed_client_gets_a_bounded_http_timeout(monkeypatch, settings):
    """Review fix (Important 3, round 2): without an SDK-level timeout, a
    blackholed Twilio API call hangs the underlying to_thread worker
    indefinitely -- bridge.py's asyncio.wait_for only cancels our AWAIT of
    that thread, not the thread itself. Pin that the lazily-constructed
    real client is built with a TwilioHttpClient carrying a timeout."""
    captured: dict[str, object] = {}

    class _FakeHttpClient:
        def __init__(self, *, timeout=None) -> None:
            captured["timeout"] = timeout

    class _FakeClient:
        def __init__(self, sid, token, http_client=None) -> None:
            captured["sid"] = sid
            captured["token"] = token
            captured["http_client"] = http_client

    monkeypatch.setattr("twilio.http.http_client.TwilioHttpClient", _FakeHttpClient)
    monkeypatch.setattr("twilio.rest.Client", _FakeClient)
    cc = CallControl(settings)  # no injected client -> forces lazy construction

    client = cc._twilio()

    assert isinstance(client, _FakeClient)
    assert isinstance(captured["http_client"], _FakeHttpClient)
    timeout = captured["timeout"]
    assert isinstance(timeout, (int, float))
    assert timeout <= 5.0  # shorter than bridge.py's own bound


# --- Task 10: mapping a winning <Dial> leg back to whoever answered --------


async def test_fetch_call_to_returns_the_dialed_endpoint() -> None:
    client = MagicMock()
    client.calls.return_value.fetch.return_value = MagicMock(to="client:agent_17")

    cc = CallControl(get_settings(), client=client)
    assert await cc.fetch_call_to("CA-child") == "client:agent_17"


async def test_fetch_call_to_is_fail_open() -> None:
    """Same invariant as every other method here: a Twilio blip degrades the
    feature (ACW falls back to the assignee), it never raises."""
    client = MagicMock()
    client.calls.return_value.fetch.side_effect = RuntimeError("twilio down")

    assert await CallControl(get_settings(), client=client).fetch_call_to("CA-child") is None


async def test_fetch_call_to_unconfigured_returns_none() -> None:
    unconfigured = get_settings().model_copy(
        update={"twilio_account_sid": "", "twilio_auth_token": ""}
    )
    assert await CallControl(unconfigured).fetch_call_to("CA-child") is None


# --- Task 17: delete Twilio's copy of a recording once it is archived --------

_RE = "RE" + "a" * 32


class _FakeRecordings:
    """`client.recordings(sid).delete()` and `client.recordings.list(...)`."""

    def __init__(self, raises: Exception | None = None, items: list | None = None) -> None:
        self.raises = raises
        self.items = items or []
        self.deleted: list[str] = []
        self.list_kwargs: dict | None = None

    def __call__(self, sid: str):
        self.sid = sid
        return self

    def delete(self) -> bool:
        if self.raises:
            raise self.raises
        self.deleted.append(self.sid)
        return True

    def list(self, **kwargs):
        if self.raises:
            raise self.raises
        self.list_kwargs = kwargs
        return self.items


class _FakeTwilioRecordings:
    def __init__(self, recordings: _FakeRecordings) -> None:
        self.recordings = recordings


async def test_delete_recording_returns_true_on_success(settings):
    recs = _FakeRecordings()
    cc = CallControl(settings, client=_FakeTwilioRecordings(recs))
    assert await cc.delete_recording(_RE) is True
    assert recs.deleted == [_RE]


async def test_delete_recording_treats_404_as_already_gone(settings):
    from twilio.base.exceptions import TwilioRestException

    gone = TwilioRestException(404, "https://api.twilio.com/x", "not found")
    cc = CallControl(settings, client=_FakeTwilioRecordings(_FakeRecordings(raises=gone)))
    assert await cc.delete_recording(_RE) is True


async def test_delete_recording_returns_false_on_error_never_raises(settings):
    from twilio.base.exceptions import TwilioRestException

    for err in (RuntimeError("boom"), TwilioRestException(500, "https://api.twilio.com/x")):
        cc = CallControl(settings, client=_FakeTwilioRecordings(_FakeRecordings(raises=err)))
        assert await cc.delete_recording(_RE) is False


async def test_list_recordings_maps_sid_call_sid_and_date(settings):
    from datetime import UTC, datetime

    created = datetime(2026, 11, 20, 3, 4, 5, tzinfo=UTC)
    item = type("R", (), {"sid": _RE, "call_sid": "CA1", "date_created": created})()
    recs = _FakeRecordings(items=[item])
    cc = CallControl(settings, client=_FakeTwilioRecordings(recs))
    cutoff = datetime(2026, 12, 5, tzinfo=UTC)

    out = await cc.list_recordings(cutoff, 50)

    assert out == [{"sid": _RE, "call_sid": "CA1", "date_created": "2026-11-20T03:04:05+00:00"}]
    assert recs.list_kwargs["date_created_before"] == cutoff
    assert recs.list_kwargs["limit"] == 50


async def test_list_recordings_returns_none_on_error(settings):
    from datetime import UTC, datetime

    cc = CallControl(settings, client=_FakeTwilioRecordings(_FakeRecordings(raises=RuntimeError("x"))))
    assert await cc.list_recordings(datetime(2026, 12, 5, tzinfo=UTC), 50) is None


async def test_count_call_recordings_includes_soft_deleted(settings):
    items = [type("R", (), {"sid": _RE, "call_sid": "CA1", "date_created": None})()] * 2
    recs = _FakeRecordings(items=items)
    cc = CallControl(settings, client=_FakeTwilioRecordings(recs))
    assert await cc.count_call_recordings("CA1") == 2
    assert recs.list_kwargs["call_sid"] == "CA1"
    assert recs.list_kwargs["include_soft_deleted"] is True


async def test_count_call_recordings_returns_none_on_error(settings):
    cc = CallControl(settings, client=_FakeTwilioRecordings(_FakeRecordings(raises=RuntimeError("x"))))
    assert await cc.count_call_recordings("CA1") is None


async def test_list_recordings_pages_within_twilio_maximum(settings):
    """Review fix: twilio-python sends PageSize=limit when only limit is
    given; Twilio's documented page maximum is 1000."""
    from datetime import UTC, datetime

    recs = _FakeRecordings(items=[])
    cc = CallControl(settings, client=_FakeTwilioRecordings(recs))
    await cc.list_recordings(datetime(2026, 12, 5, tzinfo=UTC), 5000)
    assert recs.list_kwargs["page_size"] <= 1000

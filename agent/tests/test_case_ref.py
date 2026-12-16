"""Tests for the Proton case reference generator (`services/case_ref.py`)."""

import asyncio
import json
from datetime import datetime, timezone

import httpx
import pytest
import respx

from sqlalchemy import text

from app.config import get_settings
from app.db.session import async_session_maker
from app.services import case_ref
from app.services.case_ref import assign_case_ref, format_case_ref

CHATWOOT = "http://chatwoot-rails:3000"
PATTERN = "PRT-{yy}{mm}-{seq:5}"
# 2026-12-11 in unix seconds (UTC)
CREATED = int(datetime(2026, 12, 11, 3, 0, tzinfo=timezone.utc).timestamp())


def _conv_url(cid):
    return f"{CHATWOOT}/api/v1/accounts/1/conversations/{cid}"


def _mock_conversation(cid, attrs):
    respx.get(_conv_url(cid)).mock(
        return_value=httpx.Response(200, json={"id": cid, "custom_attributes": attrs})
    )
    return respx.post(f"{_conv_url(cid)}/custom_attributes").mock(
        return_value=httpx.Response(200, json={})
    )


def _payload(cid):
    return {"event": "conversation_created", "id": cid, "created_at": CREATED}


def test_format_case_ref():
    now = datetime(2026, 12, 11, tzinfo=timezone.utc)
    assert format_case_ref(PATTERN, 42, now) == "PRT-2612-00042"
    assert format_case_ref("C-{yyyy}-{seq:3}", 7, now) == "C-2026-007"


@respx.mock
async def test_empty_pattern_assigns_nothing(monkeypatch):
    monkeypatch.setattr(get_settings(), "case_ref_pattern", "")
    get = respx.get(_conv_url(1))
    await assign_case_ref(_payload(1))
    assert not get.called


@respx.mock
async def test_a_pattern_without_seq_assigns_nothing(monkeypatch, caplog):
    monkeypatch.setattr(get_settings(), "case_ref_pattern", "PRT-{yy}{mm}")
    monkeypatch.setattr(case_ref, "_warned_patterns", set())
    get = respx.get(_conv_url(1))
    await assign_case_ref(_payload(1))
    await assign_case_ref(_payload(1))
    assert not get.called
    assert sum("case_ref_pattern" in r.message for r in caplog.records) == 1


@respx.mock
async def test_unknown_token_assigns_nothing(monkeypatch):
    monkeypatch.setattr(get_settings(), "case_ref_pattern", "PRT-{foo}-{seq:5}")
    monkeypatch.setattr(case_ref, "_warned_patterns", set())
    get = respx.get(_conv_url(1))
    await assign_case_ref(_payload(1))
    assert not get.called


@respx.mock
async def test_assigns_and_merges_existing_attributes(monkeypatch):
    monkeypatch.setattr(get_settings(), "case_ref_pattern", PATTERN)
    post = _mock_conversation(5, {"vehicle_model": "X50"})
    await assign_case_ref(_payload(5))
    sent = json.loads(post.calls[0].request.content)["custom_attributes"]
    assert sent == {"vehicle_model": "X50", "case_ref": "PRT-2612-00001"}


@respx.mock
async def test_never_overwrites_an_existing_case_ref(monkeypatch):
    monkeypatch.setattr(get_settings(), "case_ref_pattern", PATTERN)
    post = _mock_conversation(6, {"case_ref": "PRT-2601-00009"})
    await assign_case_ref(_payload(6))
    assert not post.called


@respx.mock
async def test_concurrent_refs_are_unique(monkeypatch):
    monkeypatch.setattr(get_settings(), "case_ref_pattern", PATTERN)
    posts = [_mock_conversation(c, {}) for c in range(10, 18)]
    await asyncio.gather(*(assign_case_ref(_payload(c)) for c in range(10, 18)))
    refs = [
        json.loads(p.calls[0].request.content)["custom_attributes"]["case_ref"]
        for p in posts
    ]
    assert len(set(refs)) == 8
    assert sorted(refs) == [f"PRT-2612-{n:05d}" for n in range(1, 9)]


def _sent_ref(post):
    return json.loads(post.calls[0].request.content)["custom_attributes"]["case_ref"]


@respx.mock
async def test_a_case_at_0200_myt_on_1_jan_gets_the_january_period(monkeypatch):
    monkeypatch.setattr(get_settings(), "case_ref_pattern", PATTERN)
    # 2026-12-31 18:00 UTC == 2027-01-01 02:00 MYT
    created = int(datetime(2026, 12, 31, 18, 0, tzinfo=timezone.utc).timestamp())
    post = _mock_conversation(30, {})
    await assign_case_ref({"id": 30, "created_at": created})
    assert _sent_ref(post) == "PRT-2701-00001"
    async with async_session_maker() as s:
        rows = (await s.execute(text("SELECT period, last FROM case_ref_counters"))).all()
    assert [tuple(r) for r in rows] == [("202701", 1)]


@respx.mock
async def test_case_ref_timezone_utc_keeps_utc(monkeypatch):
    monkeypatch.setattr(get_settings(), "case_ref_pattern", PATTERN)
    monkeypatch.setattr(get_settings(), "case_ref_timezone", "UTC")
    created = int(datetime(2026, 12, 31, 18, 0, tzinfo=timezone.utc).timestamp())
    post = _mock_conversation(31, {})
    await assign_case_ref({"id": 31, "created_at": created})
    assert _sent_ref(post) == "PRT-2612-00001"


@respx.mock
async def test_iso_created_at_is_honoured(monkeypatch):
    monkeypatch.setattr(get_settings(), "case_ref_pattern", PATTERN)
    post = _mock_conversation(32, {})
    await assign_case_ref({"id": 32, "created_at": "2026-03-15T07:42:22.004Z"})
    assert _sent_ref(post) == "PRT-2603-00001"


async def _counter_rows():
    async with async_session_maker() as s:
        rows = (await s.execute(text("SELECT period, last FROM case_ref_counters"))).all()
    return [tuple(r) for r in rows]


@respx.mock
async def test_two_concurrent_deliveries_for_one_conversation_store_one_ref(monkeypatch):
    monkeypatch.setattr(get_settings(), "case_ref_pattern", PATTERN)
    post = _mock_conversation(40, {})
    await asyncio.gather(assign_case_ref(_payload(40)), assign_case_ref(_payload(40)))
    refs = {
        json.loads(c.request.content)["custom_attributes"]["case_ref"] for c in post.calls
    }
    assert refs == {"PRT-2612-00001"}
    assert await _counter_rows() == [("202612", 1)]


@respx.mock
async def test_a_redelivery_re_uses_the_stored_ref(monkeypatch):
    monkeypatch.setattr(get_settings(), "case_ref_pattern", PATTERN)
    post = _mock_conversation(41, {})
    await assign_case_ref(_payload(41))
    await assign_case_ref(_payload(41))  # Chatwoot write "lost": still no case_ref
    assert [
        json.loads(c.request.content)["custom_attributes"]["case_ref"] for c in post.calls
    ] == ["PRT-2612-00001", "PRT-2612-00001"]
    assert await _counter_rows() == [("202612", 1)]


async def test_an_invalid_case_ref_timezone_falls_back_to_utc_and_logs_once(
    monkeypatch, caplog
):
    monkeypatch.setattr(get_settings(), "case_ref_timezone", "Mars/Olympus")
    monkeypatch.setattr(case_ref, "_warned_zones", set(), raising=False)
    assert case_ref._zone() is timezone.utc
    assert case_ref._zone() is timezone.utc
    assert sum("case_ref_timezone" in r.message for r in caplog.records) == 1


@respx.mock
async def test_a_failed_write_is_retried_and_then_succeeds(monkeypatch):
    monkeypatch.setattr(get_settings(), "case_ref_pattern", PATTERN)
    sleeps = []

    async def _sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(case_ref, "_sleep", _sleep)
    respx.get(_conv_url(50)).mock(
        return_value=httpx.Response(200, json={"id": 50, "custom_attributes": {}})
    )
    post = respx.post(f"{_conv_url(50)}/custom_attributes").mock(
        side_effect=[httpx.Response(500), httpx.Response(200, json={})]
    )
    await assign_case_ref(_payload(50))
    assert post.call_count == 2
    assert sleeps == [1]


@respx.mock
async def test_three_failed_writes_log_case_ref_write_failed_and_do_not_raise(
    monkeypatch, caplog
):
    monkeypatch.setattr(get_settings(), "case_ref_pattern", PATTERN)
    sleeps = []

    async def _sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(case_ref, "_sleep", _sleep)
    respx.get(_conv_url(51)).mock(
        return_value=httpx.Response(200, json={"id": 51, "custom_attributes": {}})
    )
    post = respx.post(f"{_conv_url(51)}/custom_attributes").mock(
        return_value=httpx.Response(500)
    )
    await assign_case_ref(_payload(51))
    assert post.call_count == 3
    assert sleeps == [1, 2]
    records = _write_failed_records(caplog)
    assert len(records) == 1
    assert "51" in records[0].getMessage() and "PRT-2612-00001" in records[0].getMessage()
    # structured fields, not only text in the message
    assert records[0].conversation_id == 51
    assert records[0].ref == "PRT-2612-00001"
    assert records[0].status == 500
    assert records[0].attempts == 3


def _fake_sleep(monkeypatch):
    sleeps = []

    async def _sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(case_ref, "_sleep", _sleep)
    return sleeps


def _write_failed_records(caplog):
    return [r for r in caplog.records if "case_ref_write_failed" in r.getMessage()]


@respx.mock
async def test_a_404_on_the_write_makes_one_call_and_logs_case_ref_write_failed(
    monkeypatch, caplog
):
    monkeypatch.setattr(get_settings(), "case_ref_pattern", PATTERN)
    sleeps = _fake_sleep(monkeypatch)
    respx.get(_conv_url(52)).mock(
        return_value=httpx.Response(200, json={"id": 52, "custom_attributes": {}})
    )
    post = respx.post(f"{_conv_url(52)}/custom_attributes").mock(
        return_value=httpx.Response(404)
    )
    await assign_case_ref(_payload(52))  # never raises
    assert post.call_count == 1
    assert sleeps == []
    records = _write_failed_records(caplog)
    assert len(records) == 1
    assert records[0].conversation_id == 52
    assert records[0].ref == "PRT-2612-00001"
    assert records[0].status == 404
    assert records[0].attempts == 1
    assert not any("assign_case_ref: failed" in r.getMessage() for r in caplog.records)


@respx.mock
async def test_a_404_on_the_re_read_before_the_write_stops_at_once(monkeypatch, caplog):
    monkeypatch.setattr(get_settings(), "case_ref_pattern", PATTERN)
    sleeps = _fake_sleep(monkeypatch)
    get = respx.get(_conv_url(53)).mock(
        side_effect=[
            httpx.Response(200, json={"id": 53, "custom_attributes": {}}),
            httpx.Response(404),
            httpx.Response(404),
            httpx.Response(404),
        ]
    )
    post = respx.post(f"{_conv_url(53)}/custom_attributes").mock(
        return_value=httpx.Response(200, json={})
    )
    await assign_case_ref(_payload(53))
    assert get.call_count == 2  # the first read, then one re-read
    assert not post.called
    assert sleeps == []
    records = _write_failed_records(caplog)
    assert len(records) == 1
    assert records[0].status == 404


@pytest.mark.parametrize("status", [429, 408])
@respx.mock
async def test_a_429_is_retried(monkeypatch, status):
    monkeypatch.setattr(get_settings(), "case_ref_pattern", PATTERN)
    sleeps = _fake_sleep(monkeypatch)
    respx.get(_conv_url(54)).mock(
        return_value=httpx.Response(200, json={"id": 54, "custom_attributes": {}})
    )
    post = respx.post(f"{_conv_url(54)}/custom_attributes").mock(
        side_effect=[httpx.Response(status), httpx.Response(200, json={})]
    )
    await assign_case_ref(_payload(54))
    assert post.call_count == 2
    assert sleeps == [1]
    assert _sent_ref(post) == "PRT-2612-00001"


@respx.mock
async def test_a_ref_that_appears_between_draw_and_write_is_not_overwritten(monkeypatch):
    monkeypatch.setattr(get_settings(), "case_ref_pattern", PATTERN)
    respx.get(_conv_url(33)).mock(
        side_effect=[
            httpx.Response(200, json={"id": 33, "custom_attributes": {}}),
            httpx.Response(
                200, json={"id": 33, "custom_attributes": {"case_ref": "PRT-2612-00099"}}
            ),
        ]
    )
    post = respx.post(f"{_conv_url(33)}/custom_attributes").mock(
        return_value=httpx.Response(200, json={})
    )
    await assign_case_ref(_payload(33))
    assert not post.called


@respx.mock
async def test_pronet_ddmmyy_pattern_with_all_time_sequence_scope(monkeypatch):
    monkeypatch.setattr(get_settings(), "case_ref_pattern", "{dd}{mm}{yy}-PROEV-{seq:5}")
    monkeypatch.setattr(get_settings(), "case_ref_sequence_scope", "all")

    for cid, created_at, expected in (
        (61, "2026-06-03T16:44:04+08:00", "030626-PROEV-00001"),
        (62, "2026-07-15T09:00:00+08:00", "150726-PROEV-00002"),
        (63, "2027-01-02T01:00:00+08:00", "020127-PROEV-00003"),
    ):
        respx.get(_conv_url(cid)).mock(
            return_value=httpx.Response(200, json={"id": cid, "custom_attributes": {}})
        )
        post = respx.post(f"{_conv_url(cid)}/custom_attributes").mock(
            return_value=httpx.Response(200, json={})
        )
        await assign_case_ref({"id": cid, "created_at": created_at})
        assert _sent_ref(post) == expected


@respx.mock
async def test_case_ref_sequence_start_resumes_after_migrated_cases(monkeypatch):
    monkeypatch.setattr(get_settings(), "case_ref_pattern", "{dd}{mm}{yy}-PROEV-{seq:5}")
    monkeypatch.setattr(get_settings(), "case_ref_sequence_scope", "all")
    monkeypatch.setattr(get_settings(), "case_ref_sequence_start", 31728)

    for cid, expected in ((71, "151226-PROEV-31729"), (72, "151226-PROEV-31730")):
        respx.get(_conv_url(cid)).mock(
            return_value=httpx.Response(200, json={"id": cid, "custom_attributes": {}})
        )
        post = respx.post(f"{_conv_url(cid)}/custom_attributes").mock(
            return_value=httpx.Response(200, json={})
        )
        await assign_case_ref({"id": cid, "created_at": "2026-12-15T10:00:00+08:00"})
        assert _sent_ref(post) == expected

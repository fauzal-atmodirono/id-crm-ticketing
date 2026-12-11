"""Tests for the Proton case reference generator (`services/case_ref.py`)."""

import asyncio
import json
from datetime import datetime, timezone

import httpx
import respx

from app.config import get_settings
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
    monkeypatch.setattr(get_settings(), "case_ref_pattern", "PRT-{dd}-{seq:5}")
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

"""Tests for Proton -> Chatwoot native /calls sync (`call_sync.py` & ChatwootAdapter)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from chatbot.features.chat.adapters.chatwoot import ChatwootAdapter
from chatbot.features.chat.phone.call_sync import parse_duration_seconds, sync_call_to_chatwoot
from chatbot.platform.config import Settings


class _PortWithSync:
    def __init__(self, *, raise_err: bool = False) -> None:
        self.calls: list[dict] = []
        self._raise = raise_err

    async def upsert_call_record(self, **kwargs):
        if self._raise:
            raise RuntimeError("boom")
        self.calls.append(kwargs)
        return True


class _LegacyPortWithoutSync:
    pass


def test_parse_duration_seconds():
    assert parse_duration_seconds("42") == 42
    assert parse_duration_seconds("42.8") == 42
    assert parse_duration_seconds(0) == 0
    assert parse_duration_seconds("-5") is None
    assert parse_duration_seconds("") is None
    assert parse_duration_seconds(None) is None
    assert parse_duration_seconds("not-a-num") is None


@pytest.mark.asyncio
async def test_sync_call_to_chatwoot_forwards_and_cleans_payload():
    port = _PortWithSync()
    ok = await sync_call_to_chatwoot(
        port,
        call_sid=" CA123 ",
        ticket_id="410",
        status="completed",
        duration_seconds=65,
        transcript="USER: hello\nASSISTANT: hi",
        meta={"recording_sid": "RE999", "empty": "", "none": None},
    )
    assert ok is True
    assert len(port.calls) == 1
    sent = port.calls[0]
    assert sent["call_sid"] == "CA123"
    assert sent["conversation_display_id"] == "410"
    assert sent["duration_seconds"] == 65
    assert sent["meta"] == {"recording_sid": "RE999"}


@pytest.mark.asyncio
async def test_sync_call_to_chatwoot_is_fail_open_and_duck_typed():
    # Legacy port without upsert_call_record returns False quietly
    assert await sync_call_to_chatwoot(_LegacyPortWithoutSync(), call_sid="CA1", ticket_id="10") is False
    # Missing call_sid or ticket_id returns False quietly
    port = _PortWithSync()
    assert await sync_call_to_chatwoot(port, call_sid="", ticket_id="10") is False
    assert await sync_call_to_chatwoot(port, call_sid="CA1", ticket_id=None) is False
    assert port.calls == []
    # Raising port is caught and returns False (never breaks a call)
    bad_port = _PortWithSync(raise_err=True)
    assert await sync_call_to_chatwoot(bad_port, call_sid="CA1", ticket_id="10") is False


@pytest.mark.asyncio
async def test_chatwoot_adapter_upsert_call_record_posts_to_calls_sync():
    settings = Settings(
        chatwoot_enabled=True,
        chatwoot_base_url="http://chatwoot.local",
        chatwoot_api_token="tok",
        chatwoot_account_id=1,
    )
    adapter = ChatwootAdapter(settings)
    adapter._request = AsyncMock(return_value={"id": 99, "call_id": "CA555", "status": "completed"})

    ok = await adapter.upsert_call_record(
        call_sid="CA555",
        conversation_display_id="371",
        direction="incoming",
        status="completed",
        duration_seconds=164,
        meta={"handled_by": "human"},
    )
    assert ok is True
    adapter._request.assert_awaited_once_with(
        "POST",
        "/calls/sync",
        {
            "call_sid": "CA555",
            "conversation_display_id": "371",
            "direction": "incoming",
            "status": "completed",
            "duration_seconds": 164,
            "meta": {"handled_by": "human"},
        },
    )

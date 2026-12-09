"""Agent survey on Messenger/Instagram only inside Meta's reply window."""

import logging
import time
from unittest.mock import AsyncMock

import pytest

from app.services import lifecycle, lifecycle_store


@pytest.fixture
def chatwoot(monkeypatch):
    client = AsyncMock()
    client.get_inbox.return_value = {"channel_type": "Channel::FacebookPage"}
    monkeypatch.setattr(lifecycle, "get_chatwoot_client", lambda: client)
    monkeypatch.setattr(lifecycle, "get_proton_config_client", lambda: None)
    return client


@pytest.fixture(autouse=True)
def _enable(monkeypatch):
    from app.config import get_settings

    s = get_settings()
    monkeypatch.setattr(s, "lifecycle_survey_enabled", True, raising=False)
    monkeypatch.setattr(s, "lifecycle_social_window_hours", 23, raising=False)


def _ago(hours: float) -> int:
    return int(time.time() - hours * 3600)


def _payload(cid, **extra):
    return {"id": cid, "inbox_id": 1, "status": "resolved", **extra}


async def test_facebook_resolve_inside_window_posts_survey(chatwoot):
    await lifecycle_store.seed_active(901, channel="Channel::FacebookPage")
    await lifecycle.on_human_resolved(
        _payload(901, messages=[{"message_type": 0, "created_at": _ago(2)}])
    )
    chatwoot.create_message.assert_awaited_once()
    assert await lifecycle_store.get_state(901) == lifecycle.AWAITING_SURVEY


async def test_instagram_resolve_outside_window_skips_and_closes(chatwoot, caplog):
    chatwoot.get_inbox.return_value = {"channel_type": "Channel::Instagram"}
    await lifecycle_store.seed_active(902, channel="Channel::Instagram")
    with caplog.at_level(logging.INFO):
        await lifecycle.on_human_resolved(
            _payload(902, messages=[{"message_type": 0, "created_at": _ago(30), "content": "SECRET"}])
        )
    chatwoot.create_message.assert_not_awaited()
    assert await lifecycle_store.get_state(902) == lifecycle.CLOSED
    assert "lifecycle_survey_skipped_outside_social_window" in caplog.text
    assert "SECRET" not in caplog.text


async def test_whatsapp_unchanged_by_window(chatwoot):
    chatwoot.get_inbox.return_value = {"channel_type": "Channel::Whatsapp"}
    await lifecycle_store.seed_active(903, channel="Channel::Whatsapp")
    await lifecycle.on_human_resolved(
        _payload(903, messages=[{"message_type": 0, "created_at": _ago(100)}])
    )
    chatwoot.create_message.assert_awaited_once()


async def test_no_time_available_skips(chatwoot, caplog):
    await lifecycle_store.seed_active(904, channel="Channel::FacebookPage")
    with caplog.at_level(logging.INFO):
        await lifecycle.on_human_resolved(_payload(904))
    chatwoot.create_message.assert_not_awaited()
    assert await lifecycle_store.get_state(904) == lifecycle.CLOSED
    assert "lifecycle_survey_skipped_outside_social_window" in caplog.text
    assert "no_incoming_time" in caplog.text


async def test_outgoing_only_messages_fall_back_to_last_activity(chatwoot):
    await lifecycle_store.seed_active(905, channel="Channel::FacebookPage")
    await lifecycle.on_human_resolved(
        _payload(
            905,
            messages=[{"message_type": 1, "created_at": _ago(200)}],
            last_activity_at=_ago(1),
        )
    )
    chatwoot.create_message.assert_awaited_once()


async def test_last_activity_fallback_outside_window_skips(chatwoot):
    await lifecycle_store.seed_active(906, channel="Channel::FacebookPage")
    await lifecycle.on_human_resolved(_payload(906, last_activity_at=_ago(25)))
    chatwoot.create_message.assert_not_awaited()
    assert await lifecycle_store.get_state(906) == lifecycle.CLOSED


async def test_newest_incoming_wins_over_old_one(chatwoot):
    await lifecycle_store.seed_active(907, channel="Channel::FacebookPage")
    await lifecycle.on_human_resolved(
        _payload(
            907,
            messages=[
                {"message_type": 0, "created_at": _ago(50)},
                {"message_type": 0, "created_at": _ago(1)},
            ],
        )
    )
    chatwoot.create_message.assert_awaited_once()


async def test_payload_last_message_outgoing_fetches_incoming_time(chatwoot):
    chatwoot.get_messages.return_value = {
        "payload": [
            {"message_type": 0, "created_at": _ago(30)},
            {"message_type": 1, "created_at": _ago(0.1)},
        ]
    }
    await lifecycle_store.seed_active(908, channel="Channel::FacebookPage")
    await lifecycle.on_human_resolved(
        _payload(
            908,
            messages=[{"message_type": 1, "created_at": _ago(0.1)}],
            last_activity_at=_ago(0.1),
        )
    )
    chatwoot.get_messages.assert_awaited_once_with(908)
    chatwoot.create_message.assert_not_awaited()
    assert await lifecycle_store.get_state(908) == lifecycle.CLOSED


async def test_fetch_failure_falls_back_to_last_activity(chatwoot, caplog):
    chatwoot.get_messages.side_effect = RuntimeError("boom")
    await lifecycle_store.seed_active(909, channel="Channel::FacebookPage")
    with caplog.at_level(logging.INFO):
        await lifecycle.on_human_resolved(
            _payload(
                909,
                messages=[{"message_type": 1, "created_at": _ago(0.1)}],
                last_activity_at=_ago(1),
            )
        )
    assert "reason=fetch_failed" in caplog.text
    chatwoot.create_message.assert_awaited_once()


async def test_whatsapp_makes_no_message_fetch(chatwoot):
    chatwoot.get_inbox.return_value = {"channel_type": "Channel::Whatsapp"}
    await lifecycle_store.seed_active(910, channel="Channel::Whatsapp")
    await lifecycle.on_human_resolved(_payload(910, messages=[{"message_type": 1}]))
    chatwoot.get_messages.assert_not_awaited()


async def test_incoming_string_message_type(chatwoot):
    await lifecycle_store.seed_active(911, channel="Channel::FacebookPage")
    await lifecycle.on_human_resolved(
        _payload(911, messages=[{"message_type": "incoming", "created_at": _ago(30)}])
    )
    chatwoot.create_message.assert_not_awaited()


async def test_iso_timestamp(chatwoot):
    from datetime import datetime, timedelta, timezone

    old = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat().replace("+00:00", "Z")
    await lifecycle_store.seed_active(912, channel="Channel::FacebookPage")
    await lifecycle.on_human_resolved(
        _payload(912, messages=[{"message_type": 0, "created_at": old}])
    )
    chatwoot.create_message.assert_not_awaited()

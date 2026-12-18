from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from app.services import lifecycle, lifecycle_scanner, lifecycle_store


def test_decide_idle_action_transitions():
    d = lifecycle_scanner.decide_idle_action
    assert d("active", 12, 0, 10, 15, 10) == "warn"
    assert d("active", 3, 0, 10, 15, 10) is None
    assert d("idle_warned", 16, 6, 10, 15, 10) == "close"
    assert d("idle_warned", 12, 2, 10, 15, 10) is None
    assert d("awaiting_resolution", 0, 11, 10, 15, 10) == "resolve_timeout"
    assert d("awaiting_survey", 0, 11, 10, 15, 10) == "resolve_timeout"
    assert d("closed", 999, 999, 10, 15, 10) is None


@pytest.fixture
def wired(monkeypatch):
    client = AsyncMock()
    # One WhatsApp conversation, no assignee, idle 12 minutes.
    now = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)
    last_activity = int((now.timestamp())) - 12 * 60
    client.list_conversations.side_effect = lambda status=None, assignee_type=None, page=1: {"data": {"payload": []}} if page > 1 else (
        {"data": {"payload": [
            {"id": 70, "inbox_id": 4, "last_activity_at": last_activity,
             "meta": {"assignee": None}},
        ]}} if status == "pending" else {"data": {"payload": []}}
    )
    client.get_inbox.return_value = {
        "channel_type": "Channel::Whatsapp", "working_hours_enabled": False,
    }
    monkeypatch.setattr(lifecycle_scanner, "get_chatwoot_client", lambda: client)
    monkeypatch.setattr(lifecycle, "get_chatwoot_client", lambda: client)
    monkeypatch.setattr(lifecycle_scanner, "_now", lambda: now)
    return client


async def test_scan_warns_idle_conversation(wired):
    await lifecycle_store.seed_active(70, channel="Channel::Whatsapp")
    await lifecycle_scanner.scan_once()
    assert await lifecycle_store.get_state(70) == "idle_warned"
    wired.create_message.assert_awaited()  # warning posted


async def test_scan_skips_email_channel(wired, monkeypatch):
    wired.get_inbox.return_value = {
        "channel_type": "Channel::Email", "working_hours_enabled": False,
    }
    await lifecycle_store.seed_active(70, channel="Channel::Email")
    await lifecycle_scanner.scan_once()
    assert await lifecycle_store.get_state(70) == "active"  # untouched


def _assigned_conv_client(idle_minutes: int, now: datetime):
    """A chatwoot client returning one open, ASSIGNED conversation idle
    `idle_minutes` minutes (in inbox 4, WhatsApp)."""
    client = AsyncMock()
    last_activity = int(now.timestamp()) - idle_minutes * 60
    client.list_conversations.side_effect = lambda status=None, assignee_type=None, page=1: {"data": {"payload": []}} if page > 1 else (
        {"data": {"payload": [
            {"id": 71, "inbox_id": 4, "last_activity_at": last_activity,
             "meta": {"assignee": {"id": 1}}},
        ]}} if status == "open" else {"data": {"payload": []}}
    )
    client.get_inbox.return_value = {
        "channel_type": "Channel::Whatsapp", "working_hours_enabled": False,
    }
    return client


@pytest.fixture
def assigned_wired(monkeypatch):
    now = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)
    client = _assigned_conv_client(idle_minutes=40, now=now)
    monkeypatch.setattr(lifecycle_scanner, "get_chatwoot_client", lambda: client)
    monkeypatch.setattr(lifecycle, "get_chatwoot_client", lambda: client)
    monkeypatch.setattr(lifecycle_scanner, "_now", lambda: now)
    return client


async def test_scan_auto_resolves_stale_assigned_handoff(assigned_wired, monkeypatch):
    # An assigned (handed-off) conversation idle past the SLA is silently
    # auto-resolved so the abandoned handoff can't swallow future messages.
    from app.config import get_settings

    monkeypatch.setattr(
        get_settings(), "lifecycle_assigned_idle_resolve_minutes", 30, raising=False
    )
    await lifecycle_scanner.scan_once()
    assert await lifecycle_store.get_state(71) == "closed"
    assigned_wired.toggle_status.assert_awaited_with(71, "resolved")


async def test_scan_leaves_assigned_untouched_when_disabled(assigned_wired, monkeypatch):
    # Default (0) disables the feature: an assigned conversation is left entirely
    # to the human — never seeded, never resolved.
    from app.config import get_settings

    monkeypatch.setattr(
        get_settings(), "lifecycle_assigned_idle_resolve_minutes", 0, raising=False
    )
    await lifecycle_scanner.scan_once()
    assert await lifecycle_store.get_state(71) is None
    assigned_wired.toggle_status.assert_not_awaited()


async def test_scan_leaves_assigned_untouched_when_not_idle_enough(monkeypatch):
    # Assigned but only idle 5 min < 30 min SLA → left alone (human may still be
    # mid-conversation).
    from app.config import get_settings

    now = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)
    client = _assigned_conv_client(idle_minutes=5, now=now)
    monkeypatch.setattr(lifecycle_scanner, "get_chatwoot_client", lambda: client)
    monkeypatch.setattr(lifecycle, "get_chatwoot_client", lambda: client)
    monkeypatch.setattr(lifecycle_scanner, "_now", lambda: now)
    monkeypatch.setattr(
        get_settings(), "lifecycle_assigned_idle_resolve_minutes", 30, raising=False
    )
    await lifecycle_scanner.scan_once()
    assert await lifecycle_store.get_state(71) is None
    client.toggle_status.assert_not_awaited()


async def test_scan_uses_per_inbox_warn_override(wired, monkeypatch):
    # Env default warn=10; conversation is idle 12 min. Override warn to 20 min
    # (via per-inbox timing) so the conversation is NOT yet warned.
    from app.services import lifecycle

    async def _timing(inbox_id):
        return {"idle_warn_minutes": 20, "idle_close_grace_minutes": None,
                "idle_close_out_of_hours_grace_minutes": None, "confirm_grace_minutes": None}

    monkeypatch.setattr(lifecycle, "_fetch_lifecycle_timing", _timing)
    await lifecycle_store.seed_active(70, channel="Channel::Whatsapp")
    await lifecycle_scanner.scan_once()
    assert await lifecycle_store.get_state(70) == "active"  # 12 < 20 -> no warn
    wired.create_message.assert_not_awaited()


async def test_scan_falls_back_to_env_default_when_no_timing(wired, monkeypatch):
    # No per-inbox timing -> env default warn=10; idle 12 -> warned (today's behavior).
    from app.services import lifecycle

    async def _timing(inbox_id):
        return None

    monkeypatch.setattr(lifecycle, "_fetch_lifecycle_timing", _timing)
    await lifecycle_store.seed_active(70, channel="Channel::Whatsapp")
    await lifecycle_scanner.scan_once()
    assert await lifecycle_store.get_state(70) == "idle_warned"


async def test_warn_message_uses_per_inbox_grace(wired, monkeypatch):
    # Per-inbox close grace = 7 -> the warning must say "7 minutes".
    from app.services import lifecycle

    async def _timing(inbox_id):
        return {"idle_warn_minutes": None, "idle_close_grace_minutes": 7,
                "idle_close_out_of_hours_grace_minutes": None, "confirm_grace_minutes": None}

    monkeypatch.setattr(lifecycle, "_fetch_lifecycle_timing", _timing)
    await lifecycle_store.seed_active(70, channel="Channel::Whatsapp")
    await lifecycle_scanner.scan_once()
    # The warning is the first create_message call in the warn action.
    posted = [c.args[1] for c in wired.create_message.await_args_list]
    assert any("7 minutes" in str(m) for m in posted), posted


async def test_scan_skips_disabled_inbox(wired, monkeypatch):
    from app.services import lifecycle

    async def _timing(inbox_id):
        return {"inactivity_enabled": False}

    monkeypatch.setattr(lifecycle, "_fetch_lifecycle_timing", _timing)
    await lifecycle_store.seed_active(70, channel="Channel::Whatsapp")
    await lifecycle_scanner.scan_once()
    assert await lifecycle_store.get_state(70) == "active"  # disabled -> no warn
    wired.create_message.assert_not_awaited()


async def test_scan_uses_per_inbox_warning_message(wired, monkeypatch):
    from app.services import lifecycle

    async def _timing(inbox_id):
        return {"idle_close_grace_minutes": 4,
                "idle_warning_message": "Auto-close in {{minutes}}m."}

    monkeypatch.setattr(lifecycle, "_fetch_lifecycle_timing", _timing)
    await lifecycle_store.seed_active(70, channel="Channel::Whatsapp")
    await lifecycle_scanner.scan_once()
    posted = [c.args[1] for c in wired.create_message.await_args_list]
    assert any("Auto-close in 4m." in str(m) for m in posted), posted


async def test_close_uses_per_inbox_messages(wired, monkeypatch):
    from datetime import datetime, timezone
    from app.services import lifecycle, lifecycle_store

    async def _timing(inbox_id):
        # grace=2 -> close_after=10+2=12 <= idle=12, so "close" fires.
        return {
            "idle_close_grace_minutes": 2,
            "idle_close_message": "BYE",
            "resolution_prompt_message": "OK? Y/N",
        }

    monkeypatch.setattr(lifecycle, "_fetch_lifecycle_timing", _timing)
    # Seed IDLE_WARNED so decide_idle_action evaluates the close branch.
    await lifecycle_store.seed_active(70, channel="Channel::Whatsapp")
    await lifecycle_store.transition(
        70, lifecycle.IDLE_WARNED, warned_at=datetime(2026, 7, 20, 11, 40, tzinfo=timezone.utc)
    )
    await lifecycle_scanner.scan_once()
    posted = [c.args[1] for c in wired.create_message.await_args_list]
    assert any("BYE" in str(m) for m in posted), posted
    assert any("OK? Y/N" in str(m) for m in posted), posted


async def test_scan_leaves_bot_owned_pending_conversations_alone(wired, monkeypatch):
    """`lifecycle_skip_pending` keeps us off conversations a bot still owns.

    On a tenant whose inbox is driven by a third-party agent bot (aeon360),
    `pending` means *that* bot is mid-conversation. Our idle warning posts as
    an outgoing message from a user, which its decision table reads as a human
    taking over: it cancels the in-flight generation and flips the
    conversation to `open`. Observed live on 2026-08-21 — every one of our
    lifecycle posts matched one of their `toggle_status` calls to the second.
    """
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "lifecycle_skip_pending", True, raising=False)
    await lifecycle_store.seed_active(70, channel="Channel::Whatsapp")

    await lifecycle_scanner.scan_once()

    # Never even listed: the conversation is not ours to sweep.
    for call in wired.list_conversations.await_args_list:
        assert call.kwargs.get("status") != "pending"
    assert await lifecycle_store.get_state(70) == "active"
    wired.create_message.assert_not_awaited()


async def test_scan_still_sweeps_pending_by_default(wired):
    """Default is off, so every existing tenant behaves exactly as before."""
    from app.config import get_settings

    assert get_settings().lifecycle_skip_pending is False
    await lifecycle_store.seed_active(70, channel="Channel::Whatsapp")

    await lifecycle_scanner.scan_once()

    assert await lifecycle_store.get_state(70) == "idle_warned"
    wired.create_message.assert_awaited()


def test_decide_idle_action_closes_grace_after_the_warning_not_after_the_idle_reset():
    """FIX-52: the warning is itself a message, so Chatwoot's last_activity_at
    resets when it is posted and the old `idle >= warn+grace` check needed
    warn+grace MORE minutes (~16 live instead of 5). The close is measured from
    the warning (state age) against the grace the customer was promised."""
    d = lifecycle_scanner.decide_idle_action
    # warned 5.2 min ago, idle clock reset by the warning to 5.2 min (< 15)
    assert d("idle_warned", 5.2, 5.2, 10, 15, 10, grace_after=5) == "close"
    assert d("idle_warned", 4.0, 4.0, 10, 15, 10, grace_after=5) is None
    # no grace given -> legacy behaviour
    assert d("idle_warned", 5.2, 5.2, 10, 15, 10) is None


async def _warned_conv_wired(monkeypatch, minutes_since_warning: float):
    from datetime import timedelta

    client = AsyncMock()
    base = datetime.now(timezone.utc)
    now = base + timedelta(minutes=minutes_since_warning)
    # last_activity_at == the warning message, so idle == minutes_since_warning
    client.list_conversations.side_effect = lambda status=None, assignee_type=None, page=1: {"data": {"payload": []}} if page > 1 else (
        {"data": {"payload": [
            {"id": 71, "inbox_id": 4, "last_activity_at": int(base.timestamp()),
             "meta": {"assignee": None}},
        ]}} if status == "pending" else {"data": {"payload": []}}
    )
    client.get_inbox.return_value = {
        "channel_type": "Channel::Whatsapp", "working_hours_enabled": False,
    }
    monkeypatch.setattr(lifecycle_scanner, "get_chatwoot_client", lambda: client)
    monkeypatch.setattr(lifecycle, "get_chatwoot_client", lambda: client)
    monkeypatch.setattr(lifecycle_scanner, "_now", lambda: now)
    await lifecycle_store.seed_active(71, channel="Channel::Whatsapp")
    await lifecycle_store.transition(71, lifecycle.IDLE_WARNED, warned_at=base)
    return client


async def test_scan_closes_within_one_sweep_of_warn_plus_grace(monkeypatch):
    # default grace is 5 min; 5.5 min after the warning (one 60 s sweep later)
    client = await _warned_conv_wired(monkeypatch, 5.5)
    await lifecycle_scanner.scan_once()
    assert await lifecycle_store.get_state(71) == "awaiting_resolution"
    assert client.create_message.await_count == 2  # close text + resolution prompt


async def test_scan_does_not_close_before_grace_elapses(monkeypatch):
    client = await _warned_conv_wired(monkeypatch, 3.0)
    await lifecycle_scanner.scan_once()
    assert await lifecycle_store.get_state(71) == "idle_warned"
    client.create_message.assert_not_awaited()


def test_decide_idle_action_does_not_close_a_customer_who_replied():
    d = lifecycle_scanner.decide_idle_action
    assert d("idle_warned", 1, 6, 10, 15, 10, grace_after=5, replied_since_warning=True) is None


async def test_scan_does_not_close_when_customer_replied_after_warning(monkeypatch):
    """FIX-52 review: the state was NOT reset to ACTIVE (bot webhook missed) but
    last_activity_at moved past warned_at -> a reply, so never close."""
    from datetime import timedelta

    client = AsyncMock()
    base = datetime.now(timezone.utc)
    now = base + timedelta(minutes=6)
    reply_at = base + timedelta(minutes=3)
    client.list_conversations.side_effect = lambda status=None, assignee_type=None, page=1: {"data": {"payload": []}} if page > 1 else (
        {"data": {"payload": [
            {"id": 72, "inbox_id": 4, "last_activity_at": int(reply_at.timestamp()),
             "meta": {"assignee": None}},
        ]}} if status == "pending" else {"data": {"payload": []}}
    )
    client.get_inbox.return_value = {
        "channel_type": "Channel::Whatsapp", "working_hours_enabled": False,
    }
    monkeypatch.setattr(lifecycle_scanner, "get_chatwoot_client", lambda: client)
    monkeypatch.setattr(lifecycle, "get_chatwoot_client", lambda: client)
    monkeypatch.setattr(lifecycle_scanner, "_now", lambda: now)
    await lifecycle_store.seed_active(72, channel="Channel::Whatsapp")
    await lifecycle_store.transition(72, lifecycle.IDLE_WARNED, warned_at=base)
    await lifecycle_scanner.scan_once()
    assert await lifecycle_store.get_state(72) == "idle_warned"
    client.create_message.assert_not_awaited()


def test_idle_warning_with_zero_grace_does_not_say_zero_minutes():
    text = lifecycle.render_idle_warning(lifecycle.IDLE_WARNING_DEFAULT, 0)
    assert "0 minutes" not in text and "shortly" in text
    assert lifecycle.render_idle_warning("Closing in {{minutes}} minutes.", 5) == "Closing in 5 minutes."


class _Row:
    def __init__(self, warned_at):
        self.warned_at = warned_at
        self.state_changed_at = warned_at


def test_replied_since_warning_tolerance_boundaries():
    warned = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)
    ts = warned.timestamp()
    f = lifecycle_scanner._replied_since_warning
    assert f(_Row(warned), {"last_activity_at": ts}) is False  # the warning's own bump
    assert f(_Row(warned), {"last_activity_at": ts + 29}) is False
    assert f(_Row(warned), {"last_activity_at": ts + 31}) is True  # a real reply


async def test_slow_sweep_warning_post_is_not_mistaken_for_a_reply(monkeypatch):
    """FIX-52 hardening: the warning post lands 31 s after the sweep started
    (slow sweep). warned_at must be stamped after the post, so the post's own
    last_activity_at bump is not read as a customer reply and the grace close
    still fires."""
    from datetime import timedelta

    client = AsyncMock()
    t0 = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)
    post_time = t0 + timedelta(seconds=31)
    activity = {"ts": int((t0 - timedelta(minutes=12)).timestamp())}
    client.list_conversations.side_effect = lambda status=None, assignee_type=None, page=1: {"data": {"payload": []}} if page > 1 else (
        {"data": {"payload": [
            {"id": 73, "inbox_id": 4, "last_activity_at": activity["ts"],
             "meta": {"assignee": None}},
        ]}} if status == "pending" else {"data": {"payload": []}}
    )
    client.get_inbox.return_value = {
        "channel_type": "Channel::Whatsapp", "working_hours_enabled": False,
    }
    monkeypatch.setattr(lifecycle_scanner, "get_chatwoot_client", lambda: client)
    monkeypatch.setattr(lifecycle, "get_chatwoot_client", lambda: client)

    clock = iter([t0, post_time])  # sweep start, then right after the post
    monkeypatch.setattr(lifecycle_scanner, "_now", lambda: next(clock))
    await lifecycle_scanner.scan_once()
    assert await lifecycle_store.get_state(73) == "idle_warned"
    row = await lifecycle_store.get_row(73)
    warned = row.warned_at if row.warned_at.tzinfo else row.warned_at.replace(tzinfo=timezone.utc)
    assert warned == post_time

    # The post bumped last_activity_at to post_time; next sweep is past grace.
    activity["ts"] = int(post_time.timestamp())
    # state age uses the real clock stamp from transition(); make it old enough
    later = datetime.now(timezone.utc) + timedelta(minutes=6)
    monkeypatch.setattr(lifecycle_scanner, "_now", lambda: later)
    await lifecycle_scanner.scan_once()
    assert await lifecycle_store.get_state(73) == "awaiting_resolution"


async def test_outgoing_agent_message_after_warning_blocks_the_grace_close(monkeypatch):
    """Intended: last_activity_at moves on ANY message, so an agent/staff note
    sent after the warning means someone engaged and the idle close must not
    fire on the customer's behalf."""
    from datetime import timedelta

    client = AsyncMock()
    base = datetime.now(timezone.utc)
    agent_msg_at = base + timedelta(minutes=2)
    client.list_conversations.side_effect = lambda status=None, assignee_type=None, page=1: {"data": {"payload": []}} if page > 1 else (
        {"data": {"payload": [
            {"id": 74, "inbox_id": 4, "last_activity_at": int(agent_msg_at.timestamp()),
             "meta": {"assignee": None}},
        ]}} if status == "pending" else {"data": {"payload": []}}
    )
    client.get_inbox.return_value = {
        "channel_type": "Channel::Whatsapp", "working_hours_enabled": False,
    }
    monkeypatch.setattr(lifecycle_scanner, "get_chatwoot_client", lambda: client)
    monkeypatch.setattr(lifecycle, "get_chatwoot_client", lambda: client)
    monkeypatch.setattr(lifecycle_scanner, "_now", lambda: base + timedelta(minutes=6))
    await lifecycle_store.seed_active(74, channel="Channel::Whatsapp")
    await lifecycle_store.transition(74, lifecycle.IDLE_WARNED, warned_at=base)
    await lifecycle_scanner.scan_once()
    assert await lifecycle_store.get_state(74) == "idle_warned"
    client.create_message.assert_not_awaited()


# ── 8 Dec 2026: a CLOSED lifecycle row must not exclude a conversation forever ──
# WhatsApp reuses ONE Chatwoot conversation per contact, so a conversation whose
# lifecycle once reached CLOSED comes back (resolved -> pending on the customer's
# next message, or reopened by an agent). Live case: proton conv 108, CLOSED
# since 13 Aug, reopened + assigned 26 Nov, never auto-resolved, AI silent.


async def _close_row_at(conversation_id: int, when: datetime) -> None:
    """Put the lifecycle row in CLOSED with state_changed_at = `when`."""
    from sqlalchemy import update

    from app.db.models import ConversationLifecycle

    await lifecycle_store.transition(conversation_id, lifecycle.CLOSED)
    async with lifecycle_store.async_session_maker() as session:
        await session.execute(
            update(ConversationLifecycle)
            .where(ConversationLifecycle.conversation_id == conversation_id)
            .values(state_changed_at=when)
        )
        await session.commit()


def _one_conv_client(conv: dict, status: str):
    client = AsyncMock()
    wanted = status

    def _list(status=None, assignee_type=None, page=1):
        if page > 1 or status != wanted:
            return {"data": {"payload": []}}
        return {"data": {"payload": [conv]}}

    client.list_conversations.side_effect = _list
    client.get_inbox.return_value = {
        "channel_type": "Channel::TwilioSms", "working_hours_enabled": False,
    }
    return client


def _wire(monkeypatch, client, now):
    monkeypatch.setattr(lifecycle_scanner, "get_chatwoot_client", lambda: client)
    monkeypatch.setattr(lifecycle, "get_chatwoot_client", lambda: client)
    monkeypatch.setattr(lifecycle_scanner, "_now", lambda: now)


def _set_assigned_sla(monkeypatch, minutes: int) -> None:
    from app.config import get_settings

    monkeypatch.setattr(
        get_settings(), "lifecycle_assigned_idle_resolve_minutes", minutes, raising=False
    )


async def test_stale_handoff_resolves_even_when_the_lifecycle_row_is_closed(monkeypatch):
    # Conv 108's shape: CLOSED months ago, then reopened and assigned to an
    # agent, idle 40 min past a 30 min SLA -> must be resolved (hand back to AI).
    now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    conv = {"id": 108, "inbox_id": 3, "last_activity_at": int(now.timestamp()) - 40 * 60,
            "meta": {"assignee": {"id": 10}}}
    client = _one_conv_client(conv, "open")
    _wire(monkeypatch, client, now)
    _set_assigned_sla(monkeypatch, 30)
    await _close_row_at(108, datetime(2026, 8, 13, 3, 24, tzinfo=timezone.utc))
    await lifecycle_scanner.scan_once()
    client.toggle_status.assert_awaited_with(108, "resolved")


async def test_returning_customer_on_a_closed_pending_conversation_gets_the_idle_flow(
    monkeypatch,
):
    # Resolved long ago (CLOSED), the customer wrote again so Chatwoot moved it
    # to `pending` (the bot owns it). Idle 12 min > warn 10 -> warned again.
    now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    conv = {"id": 120, "inbox_id": 3, "last_activity_at": int(now.timestamp()) - 12 * 60,
            "meta": {"assignee": None}}
    client = _one_conv_client(conv, "pending")
    _wire(monkeypatch, client, now)
    await _close_row_at(120, datetime(2026, 8, 13, 3, 24, tzinfo=timezone.utc))
    await lifecycle_scanner.scan_once()
    assert await lifecycle_store.get_state(120) == "idle_warned"
    client.create_message.assert_awaited()


async def test_closed_pending_conversation_without_new_activity_stays_closed(monkeypatch):
    # We closed it but the resolve call failed, so it is still `pending` with
    # nothing new since -> must not restart the warn/close cycle.
    now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    closed_at = datetime(2026, 12, 7, 11, 0, tzinfo=timezone.utc)
    conv = {"id": 121, "inbox_id": 3, "last_activity_at": int(closed_at.timestamp()) - 5,
            "meta": {"assignee": None}}
    client = _one_conv_client(conv, "pending")
    _wire(monkeypatch, client, now)
    await _close_row_at(121, closed_at)
    await lifecycle_scanner.scan_once()
    assert await lifecycle_store.get_state(121) == "closed"
    client.create_message.assert_not_awaited()


async def test_closed_open_unassigned_conversation_stays_closed(monkeypatch):
    # The customer answered NO to "is your case resolved?": we reopened it for
    # an agent (open, CLOSED) and they wrote again while waiting. They must not
    # be idle-warned and auto-closed while queued for a human.
    now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    closed_at = datetime(2026, 12, 7, 11, 0, tzinfo=timezone.utc)
    conv = {"id": 122, "inbox_id": 3, "last_activity_at": int(now.timestamp()) - 15 * 60,
            "meta": {"assignee": None}}
    client = _one_conv_client(conv, "open")
    _wire(monkeypatch, client, now)
    await _close_row_at(122, closed_at)
    await lifecycle_scanner.scan_once()
    assert await lifecycle_store.get_state(122) == "closed"
    client.create_message.assert_not_awaited()


async def test_scan_reads_every_page_of_conversations(monkeypatch):
    # Chatwoot returns 25 conversations per page, newest activity first, so the
    # stalest (exactly the ones to resolve) sit on later pages.
    now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    fresh = int(now.timestamp()) - 60
    page1 = [{"id": 200 + i, "inbox_id": 5, "last_activity_at": fresh,
              "meta": {"assignee": {"id": 1}}} for i in range(25)]
    page2 = [{"id": 300, "inbox_id": 3, "last_activity_at": int(now.timestamp()) - 40 * 60,
              "meta": {"assignee": {"id": 10}}}]
    pages = {1: page1, 2: page2}
    client = AsyncMock()
    client.list_conversations.side_effect = lambda status=None, assignee_type=None, page=1: (
        {"data": {"payload": pages.get(page, [])}} if status == "open"
        else {"data": {"payload": []}}
    )
    client.get_inbox.return_value = {
        "channel_type": "Channel::TwilioSms", "working_hours_enabled": False,
    }
    _wire(monkeypatch, client, now)
    _set_assigned_sla(monkeypatch, 30)
    await lifecycle_scanner.scan_once()
    client.toggle_status.assert_awaited_once_with(300, "resolved")


@pytest.mark.parametrize(
    ("env_minutes", "inbox_minutes", "resolved"),
    [
        (30, 60, False),   # inbox asks for longer: idle 40 < 60
        (30, 0, False),    # inbox opts out (0 = never)
        (0, 20, True),     # env off, inbox opts in: idle 40 >= 20
        (30, None, True),  # inbox unset: inherit env 30
    ],
)
async def test_per_inbox_assigned_idle_resolve_minutes_overrides_env(
    monkeypatch, env_minutes, inbox_minutes, resolved
):
    now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    conv = {"id": 130, "inbox_id": 3, "last_activity_at": int(now.timestamp()) - 40 * 60,
            "meta": {"assignee": {"id": 10}}}
    client = _one_conv_client(conv, "open")
    _wire(monkeypatch, client, now)
    _set_assigned_sla(monkeypatch, env_minutes)

    async def _timing(inbox_id):
        return {"assigned_idle_resolve_minutes": inbox_minutes}

    monkeypatch.setattr(lifecycle, "_fetch_lifecycle_timing", _timing)
    await lifecycle_scanner.scan_once()
    if resolved:
        client.toggle_status.assert_awaited_with(130, "resolved")
    else:
        client.toggle_status.assert_not_awaited()


async def test_stale_handoff_never_resolves_an_assigned_phone_call(monkeypatch):
    # Every call gets its own conversation, so resolving one hands nothing back
    # to the AI -- and an assigned call conversation can be an L2 callback task
    # (rc26) that must stay in the agent's queue until someone calls back.
    now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    conv = {"id": 275, "inbox_id": 1, "last_activity_at": int(now.timestamp()) - 600 * 60,
            "meta": {"assignee": {"id": 10}},
            "additional_attributes": {"session_id": "phone-CAc9a62d8f866d4e35"}}
    client = _one_conv_client(conv, "open")
    client.get_inbox.return_value = {"channel_type": "Channel::Api", "working_hours_enabled": False}
    _wire(monkeypatch, client, now)
    _set_assigned_sla(monkeypatch, 30)
    await _close_row_at(275, datetime(2026, 11, 15, 23, 45, tzinfo=timezone.utc))
    await lifecycle_scanner.scan_once()
    client.toggle_status.assert_not_awaited()
    assert await lifecycle_store.get_state(275) == "closed"


async def test_scan_never_warns_or_closes_open_unassigned_human_queue_conversation(monkeypatch):
    # Case #555 regression (Jinny UAT 18 Dec): a handed-off conversation sitting
    # in the human queue (status='open', assignee=None because no agent is Online)
    # must NEVER receive customer inactivity warnings or auto-close before an
    # agent attends to it.
    now = datetime(2026, 12, 18, 2, 48, tzinfo=timezone.utc)
    conv = {
        "id": 555,
        "inbox_id": 3,
        "status": "open",
        "last_activity_at": int(now.timestamp()) - 15 * 60,
        "meta": {"assignee": None},
    }
    client = _one_conv_client(conv, "open")
    _wire(monkeypatch, client, now)
    await lifecycle_store.seed_active(555, channel="Channel::TwilioSms")

    await lifecycle_scanner.scan_once()

    assert await lifecycle_store.get_state(555) == "active"
    client.create_message.assert_not_awaited()
    client.toggle_status.assert_not_awaited()

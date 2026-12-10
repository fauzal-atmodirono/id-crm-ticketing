"""The per-conversation round lock both escalation paths share (ruling R21).

The unit tests pin the lock itself: rounds on one conversation run one at a
time, other conversations never wait, and nothing is left behind. The router
test proves the Escalate dialog takes THIS lock rather than a private one: a
round held from outside the router must hold the dialog's round back.
"""

from __future__ import annotations

import asyncio

import httpx

from chatbot.features.chat import escalation_round_lock as mod
from chatbot.features.chat.escalation_round_lock import round_lock, rounds_in_flight
from chatbot.features.chat.test_escalate_dialog_router import (
    _AUTH,
    _URL,
    FakeChatwoot,
    FakeNotifier,
    _app,
    _conv,
)


async def test_rounds_on_one_conversation_run_one_at_a_time() -> None:
    order: list[str] = []

    async def _round(name: str) -> None:
        async with round_lock("335"):
            order.append(f"{name} in")
            await asyncio.sleep(0.05)
            order.append(f"{name} out")

    await asyncio.gather(_round("a"), _round("b"))

    assert order == ["a in", "a out", "b in", "b out"]


async def test_other_conversations_do_not_wait() -> None:
    entered = asyncio.Event()

    async def _other() -> None:
        async with round_lock("336"):
            entered.set()

    async with round_lock("335"):
        await asyncio.wait_for(_other(), timeout=1)

    assert entered.is_set()


async def test_nothing_is_left_behind_after_the_last_round() -> None:
    async def _round() -> None:
        async with round_lock("335"):
            await asyncio.sleep(0.01)

    await asyncio.gather(_round(), _round(), _round())

    assert rounds_in_flight() == 0
    assert mod._locks == {}


async def test_lock_is_released_when_the_round_raises() -> None:
    try:
        async with round_lock("335"):
            raise RuntimeError("send blew up")
    except RuntimeError:
        pass

    assert rounds_in_flight() == 0
    async with asyncio.timeout(1), round_lock("335"):
        pass


async def test_dialog_round_waits_for_a_round_held_elsewhere() -> None:
    """The dialog must take the shared lock: while another path holds the
    conversation's round, the dialog sends nothing."""
    cw = FakeChatwoot(_conv())
    notifier = FakeNotifier()
    transport = httpx.ASGITransport(app=_app(cw, notifier))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        async with round_lock("335"):
            post = asyncio.ensure_future(
                client.post(_URL, json={"departments": ["aftersales"]}, headers=_AUTH)
            )
            await asyncio.sleep(0.2)
            assert notifier.calls == []
            assert not post.done()
        response = await post

    assert response.status_code == 200
    assert len(notifier.calls) == 1
    assert rounds_in_flight() == 0

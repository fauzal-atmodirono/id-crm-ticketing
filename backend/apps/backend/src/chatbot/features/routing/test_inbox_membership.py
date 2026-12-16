"""Inbox-membership filter: only agents who can open a conversation are picked.

Covers `PresenceFetcher.fetch_inbox_member_ids` (cache, fail-open),
`RoutingService.pick_agent(inbox_id=...)`, and the phone fan-out, which must
apply the same rule via the same `filter_agents_for_inbox`.
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
import respx

from chatbot.features.chat.router import ChatRouter
from chatbot.features.routing.presence import AgentRecord, PresenceFetcher
from chatbot.features.routing.service import RoutingService
from chatbot.features.routing.store import ChannelPriorityStore
from chatbot.platform.config import Settings


def _agent(agent_id: int, status: str = "online", role: str = "agent") -> AgentRecord:
    return AgentRecord(id=agent_id, name=f"A{agent_id}", availability_status=status, role=role)


def _fetcher(
    agents: list[AgentRecord], members: set[int] | None, *, enabled: bool = True
) -> PresenceFetcher:
    fetcher = PresenceFetcher(Settings(routing_inbox_membership_enabled=enabled))

    async def _agents() -> list[AgentRecord]:
        return agents

    async def _members(_inbox_id: int) -> set[int] | None:
        return members

    async def _counts() -> dict[int, int]:
        return {}

    fetcher.fetch_agents = _agents  # type: ignore[method-assign]
    fetcher.fetch_inbox_member_ids = _members  # type: ignore[method-assign]
    fetcher.fetch_agent_open_counts = _counts  # type: ignore[method-assign]
    return fetcher


def _svc(fetcher: PresenceFetcher) -> RoutingService:
    store = ChannelPriorityStore(Settings())

    async def _list_all() -> list:
        return []

    store.list_all = _list_all  # type: ignore[method-assign]
    return RoutingService(presence=fetcher, store=store, settings=fetcher._settings)


@pytest.mark.asyncio
async def test_skips_online_agent_not_in_inbox() -> None:
    svc = _svc(_fetcher([_agent(1), _agent(2)], {2}))
    assert await svc.pick_agent("web", inbox_id=1) == 2


@pytest.mark.asyncio
async def test_administrator_counts_without_membership() -> None:
    svc = _svc(_fetcher([_agent(7, role="administrator")], set()))
    assert await svc.pick_agent("web", inbox_id=1) == 7


@pytest.mark.asyncio
async def test_no_member_online_returns_none() -> None:
    svc = _svc(_fetcher([_agent(1)], {9}))
    assert await svc.pick_agent("web", inbox_id=1) is None


@pytest.mark.asyncio
async def test_member_fetch_failure_fails_open() -> None:
    svc = _svc(_fetcher([_agent(1)], None))
    assert await svc.pick_agent("web", inbox_id=1) == 1


@pytest.mark.asyncio
async def test_flag_off_or_no_inbox_id_is_unchanged() -> None:
    off = _svc(_fetcher([_agent(1)], {9}, enabled=False))
    assert await off.pick_agent("web", inbox_id=1) == 1
    on = _svc(_fetcher([_agent(1)], {9}))
    assert await on.pick_agent("web", inbox_id=None) == 1


@pytest.mark.asyncio
async def test_fanout_identities_exclude_non_members() -> None:
    fetcher = _fetcher([_agent(1), _agent(2)], {2})

    async def _inbox(conversation_id: str) -> int:
        assert conversation_id == "55"
        return 3

    fetcher.fetch_conversation_inbox_id = _inbox  # type: ignore[method-assign]

    class _Registry:
        async def registered_ids(self) -> set[int]:
            return {1, 2}

    router = ChatRouter.__new__(ChatRouter)
    router.orchestrator = SimpleNamespace(_settings=fetcher._settings)
    router._softphone_registry = _Registry()
    router._presence_fetcher = fetcher

    assert await router._fanout_identities(ticket_id="55") == ["agent_2"]
    # No conversation context (IVR path): no inbox rule, both ring.
    assert await router._fanout_identities() == ["agent_1", "agent_2"]


@pytest.mark.asyncio
async def test_member_ids_cached_within_ttl() -> None:
    settings = Settings(routing_inbox_membership_enabled=True)
    fetcher = PresenceFetcher(settings)
    url = f"{settings.chatwoot_api_url.rstrip('/')}/api/v1/accounts/{settings.chatwoot_account_id}/inbox_members/3"
    with respx.mock:
        route = respx.get(url).mock(
            return_value=httpx.Response(200, json={"payload": [{"id": 2}, {"id": 5}]})
        )
        assert await fetcher.fetch_inbox_member_ids(3) == {2, 5}
        assert await fetcher.fetch_inbox_member_ids(3) == {2, 5}
        assert route.call_count == 1

from __future__ import annotations

import pytest

from chatbot.features.chat.phone.team_directory import Team, TeamDirectory


class _Crm:
    def __init__(self, teams, members, fail=False):
        self._teams, self._members, self.fail = teams, members, fail
        self.list_teams_calls = 0

    async def list_teams(self):
        self.list_teams_calls += 1
        if self.fail:
            raise RuntimeError("boom")
        return self._teams

    async def list_team_member_ids(self, team_id):
        return self._members.get(team_id, [])


@pytest.mark.asyncio
async def test_empty_teams_are_hidden_and_sorted() -> None:
    crm = _Crm(
        [{"id": 1, "name": "zeta"}, {"id": 2, "name": "Empty"}, {"id": 3, "name": "Alpha"}],
        {1: [10], 3: [11, 12]},
    )
    assert await TeamDirectory(crm).teams() == [
        Team(3, "Alpha", (11, 12)),
        Team(1, "zeta", (10,)),
    ]


@pytest.mark.asyncio
async def test_cache_reused_within_ttl() -> None:
    now = [0.0]
    crm = _Crm([{"id": 1, "name": "L2"}], {1: [5]})
    d = TeamDirectory(crm, ttl_seconds=60, clock=lambda: now[0])
    await d.teams()
    now[0] = 30.0
    await d.teams()
    assert crm.list_teams_calls == 1
    now[0] = 61.0
    await d.teams()
    assert crm.list_teams_calls == 2


@pytest.mark.asyncio
async def test_team_directory_fail_open_returns_empty() -> None:
    crm = _Crm([], {}, fail=True)
    d = TeamDirectory(crm)
    assert await d.teams() == []
    crm.fail = False
    crm._teams, crm._members = [{"id": 1, "name": "L2"}], {1: [5]}
    assert await d.teams() == [Team(1, "L2", (5,))]  # failure was not cached


class _NoneCrm(_Crm):
    """Mimics the real adapter: failures come back as None, never raise."""

    def __init__(self, teams, members, teams_none=False, none_for=()):
        super().__init__(teams, members)
        self.teams_none, self.none_for = teams_none, set(none_for)

    async def list_teams(self):
        self.list_teams_calls += 1
        return None if self.teams_none else self._teams

    async def list_team_member_ids(self, team_id):
        return None if team_id in self.none_for else self._members.get(team_id, [])


@pytest.mark.asyncio
async def test_none_from_list_teams_returns_empty_and_is_not_cached() -> None:
    crm = _NoneCrm([{"id": 1, "name": "L2"}], {1: [5]}, teams_none=True)
    d = TeamDirectory(crm)
    assert await d.teams() == []
    crm.teams_none = False
    assert await d.teams() == [Team(1, "L2", (5,))]
    assert crm.list_teams_calls == 2


@pytest.mark.asyncio
async def test_none_member_lookup_returns_empty_and_is_not_cached() -> None:
    crm = _NoneCrm([{"id": 1, "name": "A"}, {"id": 2, "name": "B"}], {1: [5], 2: [6]}, none_for=[2])
    d = TeamDirectory(crm)
    assert await d.teams() == []
    crm.none_for = set()
    assert len(await d.teams()) == 2

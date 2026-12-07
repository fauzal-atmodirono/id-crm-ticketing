"""Cached directory of Chatwoot teams that have members, for L1 -> L2 transfer.

Why a cache: the softphone's transfer picker asks for the team list while a
caller is on hold, so it must be fast; teams change rarely, so a short TTL
(60 s) is plenty. Only successes are cached: a Chatwoot blip returns ``[]``
(fail-open: the picker just shows no teams). The adapter signals failure
with ``None`` (not ``[]``), and a single failed member lookup voids the whole
read so a partial list is never cached and the next read retries instead
of pinning an empty list for a minute. Teams with no members are hidden since
ringing them can never connect. The member lookups run concurrently, so a
read costs two Chatwoot round trips however many teams there are.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import structlog

_log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class Team:
    id: int
    name: str
    member_ids: tuple[int, ...]


class TeamDirectory:
    def __init__(
        self, crm: Any, *, ttl_seconds: float = 60.0, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._crm = crm
        self._ttl = ttl_seconds
        self._clock = clock
        self._cached: list[Team] | None = None
        self._cached_at = 0.0

    async def teams(self) -> list[Team]:
        now = self._clock()
        if self._cached is not None and now - self._cached_at < self._ttl:
            return list(self._cached)
        try:
            out: list[Team] = []
            listed = await self._crm.list_teams()
            if listed is None:
                _log.warning("team_directory_teams_lookup_failed")
                return []
            all_members = await asyncio.gather(
                *(self._crm.list_team_member_ids(t["id"]) for t in listed)
            )
            for t, members in zip(listed, all_members, strict=True):
                if members is None:
                    # A partial list would be cached as if complete; skip caching.
                    _log.warning("team_directory_member_lookup_failed", team_id=t["id"])
                    return []
                if members:
                    out.append(Team(id=t["id"], name=t["name"], member_ids=tuple(members)))
            out.sort(key=lambda t: t.name.lower())
        except Exception as e:  # noqa: BLE001 - fail-open: never break a live call
            _log.warning("team_directory_failed", error=str(e))
            return []
        self._cached = out
        self._cached_at = now
        return list(out)

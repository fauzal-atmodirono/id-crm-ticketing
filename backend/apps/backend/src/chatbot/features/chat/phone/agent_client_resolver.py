"""Stage 1 of the handoff: the conversation's ASSIGNED agent, in their browser.

The second implementation of the `resolve() -> HandoffTarget | None` interface
that `handoff_target.py`'s module docstring anticipated. `None` from `resolve()`
means "not this resolver" and is the normal, expected answer -- `ChainedResolver`
then falls through to the PSTN hunt group, so a tenant that never enables the
softphone is unaffected and a tenant that does still has the old behaviour as a
floor.

Deliberately NOT copied from `HandoffTargetResolver`: its caller-id guard
(Twilio error 13214) is a `<Number>` restriction and would wrongly disable this
resolver for any tenant without a PSTN caller id configured.

Takes a `ticket_id_provider` callable rather than a `PhoneBridge` so the phone
package has no import cycle, and so the resolver reads the bridge's CURRENT
ticket id at resolve time -- the ticket is created by a detached task at call
start and may not exist yet when the resolver is constructed.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Protocol

import structlog

from chatbot.features.chat.phone.agent_token import agent_identity
from chatbot.features.chat.phone.handoff_target import HandoffTarget

if TYPE_CHECKING:
    from chatbot.features.chat.phone.softphone_registry import SoftphoneRegistry
    from chatbot.features.chat.ports import ConversationLogPort
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

# Whole-branch review fix (Important 8): `bridge.py`'s `_attempt_transfer`
# wraps the WHOLE chain in one 5s `asyncio.wait_for` -- fine when there was
# one resolver to prefetch, but this chain can now be
# [AgentClientResolver (up to 2 network lookups cold), HandoffTargetResolver
# (up to 1 more)]. Without a per-resolver bound, a slow-but-not-FAILING
# registry or Chatwoot call can consume that whole outer budget by itself;
# `wait_for` then fires, `_attempt_transfer` returns "ticket_created" with
# NO dial at all, and the PSTN fallback -- configured, available, and next
# in the chain -- never gets tried. This bound caps what any ONE resolver
# can cost, so a slow resolver costs a ring STAGE, not the whole fallback.
# Deliberately shorter than the outer bound so two resolvers still fit
# inside it with room to spare, not because either number is precisely
# tuned -- a real Chatwoot/Firestore call is typically sub-second, so this
# is generous, not tight.
_RESOLVER_TIMEOUT_SECONDS = 2.5


class _Resolver(Protocol):
    async def resolve(self) -> HandoffTarget | None: ...


class AgentClientResolver:
    def __init__(
        self,
        settings: Settings,
        log_port: ConversationLogPort,
        registry: SoftphoneRegistry,
        ticket_id_provider: Callable[[], str | None],
        presence_fetcher: Any | None = None,
    ) -> None:
        self._settings = settings
        self._log_port = log_port
        self._registry = registry
        self._ticket_id_provider = ticket_id_provider
        # Needed to fan out when stage 1 has nobody specific to ring. Optional
        # so every existing construction site (and test) keeps working; with
        # None, an unassigned conversation falls through to the PSTN chain as
        # it did before.
        self._presence_fetcher = presence_fetcher
        # Warmed by prefetch(); None = cold, in which case resolve() does the
        # lookups inline (bounded by the caller's asyncio.wait_for).
        self._target: HandoffTarget | None = None
        self._warm = False
        # (assignee id | None, registered ids) kept from prefetch: they rarely
        # change mid-call, so resolve() re-reads ONLY presence.
        self._ident: tuple[int | None, set[int]] | None = None

    async def prefetch(self) -> None:
        """Warm the answer off the audio path. Fire-and-forget from call
        start; never raises.

        A failed lookup (Chatwoot/registry error) is deliberately NOT cached:
        `_warm` stays False so `resolve()` retries live instead of being
        stuck replaying a transient failure for the rest of the call.

        CRITICAL fix (whole-branch review): "no ticket yet" is ALSO not
        cached, and for the same reason -- it is not an answer, it is "not
        knowable yet". `handle_twilio`'s "start" branch creates the ticket-
        create task and this prefetch task back to back with no intervening
        await; the ticket-create task always runs first and immediately
        suspends on a real Chatwoot HTTP call, so this prefetch task runs
        `_lookup()` to its `ticket_id` read -- which happens with no await
        before it -- while `self.ticket_id` is STILL None. Caching that
        `None` as `_warm=True` here used to mean stage 1 could never
        resolve a `<Client>` target for the rest of the call, no matter
        that the ticket was created a few hundred milliseconds later: every
        handoff silently fell through to the PSTN hunt group, which is
        exactly what this feature exists to replace. Skipping the cache
        here leaves `resolve()`'s cold path (one Chatwoot GET plus one
        registry read, inside the existing bounded wait_for) as the live
        cost for a handoff that arrives before the ticket exists -- which
        the spec already sanctions ("a cold cache falls back to the inline
        lookup, within the existing bound").
        """
        if not self._ticket_id_provider():
            return
        try:
            ident = await self._identify()
            self._target = await self._decide(ident)
            self._ident = ident
            self._warm = True
        except Exception as e:
            _log.error("agent_client_prefetch_failed", error=str(e))

    async def resolve(self) -> HandoffTarget | None:
        if not self._settings.phone_agent_softphone_enabled:
            return None
        # With a presence source the cached DECISION is not trusted: who is
        # Busy/Offline changes between call start (prefetch) and the handoff
        # minutes later. Assignee + registered set stay cached; only presence
        # is re-read, once. The live lookup is bounded by the caller's wait_for.
        if self._warm and self._presence_fetcher is None:
            return self._target
        if self._warm and self._ident is not None:
            try:
                return await self._decide(self._ident)
            except Exception as e:
                # A warm target beats None when the live read fails.
                _log.error("agent_client_live_presence_failed_using_warm", error=str(e))
                return self._target
        try:
            return await self._lookup()
        except Exception as e:  # never raise into the audio pump
            _log.error("agent_client_lookup_failed", error=str(e))
            return None

    async def _lookup(self) -> HandoffTarget | None:
        """Returns None for every legitimate "not this resolver" outcome
        (no ticket yet, no assignee, non-numeric assignee, assignee not
        registered, nobody online). RAISES for actual I/O failures
        (Chatwoot/registry errors) so callers can tell "no answer" from
        "couldn't find out" -- the former is cacheable by `prefetch()`, the
        latter is not.
        """
        ident = await self._identify()
        if ident is None:
            return None
        return await self._decide(ident)

    async def _identify(self) -> tuple[int | None, set[int]] | None:
        """Assignee id (None = nobody specific) and the registered softphone
        ids. None = no ticket yet / flag off (zero round trips)."""
        if not self._settings.phone_agent_softphone_enabled:
            return None
        ticket_id = self._ticket_id_provider()
        if not ticket_id:
            # The call-start create failed, or chatwoot_enabled is False.
            return None
        try:
            assignee = await self._log_port.get_conversation_assignee(ticket_id)
        except Exception as e:
            _log.error("agent_client_assignee_lookup_failed", ticket_id=ticket_id, error=str(e))
            raise
        agent_id: int | None = None
        if not assignee:
            # Chatwoot phone conversations are created unassigned -- the most
            # common inbound case. Fan out immediately (a silent None here
            # once meant NOBODY rang; the log line makes it visible).
            _log.info("agent_client_no_assignee_fanning_out", ticket_id=ticket_id)
        else:
            agent_id = assignee_to_agent_id(assignee)
            if agent_id is None:
                _log.warning("agent_client_assignee_not_numeric", assignee=str(assignee))
        if agent_id is None and self._presence_fetcher is None:
            return agent_id, set()  # nothing to fan out with; skip the registry read
        try:
            registered = await self._registry.registered_ids()
        except Exception as e:
            _log.error("agent_client_registry_failed", error=str(e))
            raise
        return agent_id, set(registered)

    async def _decide(self, ident: tuple[int | None, set[int]]) -> HandoffTarget | None:
        agent_id, registered = ident
        agents = await self._read_presence()
        agents = await self._filter_for_inbox(agents)
        if agent_id is not None:
            if agent_id not in registered:
                _log.info("agent_client_assignee_not_registered", agent_id=agent_id)
            elif agents is None:
                # Presence unknown (no fetcher, a raise, or the real fetcher's
                # [] on a Chatwoot error): fail open, ring the assignee.
                return HandoffTarget(kind="client", value=agent_identity(agent_id))
            elif any(a.id == agent_id and a.availability_status == "online" for a in agents):
                return HandoffTarget(kind="client", value=agent_identity(agent_id))
            else:
                # Busy/Offline/not in Chatwoot's list: ringing them for the
                # whole stage-1 timeout interrupts them (or nobody). The
                # fan-out filters to `online`, so it excludes them.
                _log.info("agent_client_assignee_not_online_fanning_out", agent_id=agent_id)
        return self._fanout_target(registered, agents)

    async def _filter_for_inbox(self, agents: list[Any] | None) -> list[Any] | None:
        """Drop agents who cannot open this call's conversation (flag-gated,
        fail-open). Same rule as the router's `_fanout_identities`, via the one
        `PresenceFetcher.filter_agents_for_inbox`."""
        ticket_id = self._ticket_id_provider()
        if (
            not agents
            or not ticket_id
            or not self._settings.routing_inbox_membership_enabled
            or self._presence_fetcher is None
        ):
            return agents
        try:
            inbox_id = await self._presence_fetcher.fetch_conversation_inbox_id(ticket_id)
            return await self._presence_fetcher.filter_agents_for_inbox(agents, inbox_id)
        except Exception as e:
            _log.warning("agent_client_inbox_filter_failed", error=str(e))
            return agents

    async def _read_presence(self) -> list[Any] | None:
        """Agents, or None when presence is unknown. The real
        `PresenceFetcher.fetch_agents` NEVER raises: on any error it returns
        [], so an empty list means "unknown", not "nobody exists"."""
        if self._presence_fetcher is None:
            return None
        try:
            agents = await self._presence_fetcher.fetch_agents()
        except Exception as e:
            _log.warning("agent_client_presence_failed", error=str(e))
            return None
        if not agents:
            _log.warning("agent_client_presence_unknown_ringing_assignee")
            return None
        return list(agents)

    def _fanout_target(
        self, registered: set[int], agents: list[Any] | None
    ) -> HandoffTarget | None:
        """Every agent who is BOTH registered on a softphone and `online` in
        Chatwoot, as a single multi-noun `<Dial>` target.

        `busy`/`offline` are excluded deliberately -- `busy` means already on
        something, and ringing them would interrupt one customer to serve
        another. `agents=None` means presence is UNKNOWN (Chatwoot error); an
        empty answer there must not drop the dial, so every registered agent
        is rung instead (logged).

        Returns None (chain continues to the PSTN fallback, then the apology)
        when nobody is eligible.
        """
        if self._presence_fetcher is None:
            return None
        if agents is None:
            _log.warning("agent_client_fanout_presence_unknown_ringing_registered")
            eligible = sorted(registered)
        else:
            eligible = sorted(
                a.id for a in agents if a.id in registered and a.availability_status == "online"
            )
        cap = self._settings.phone_fanout_max_agents
        if len(eligible) > cap:
            # Twilio rejects a <Dial> with more than 10 nouns, which DROPS a
            # live call. Logged because silent truncation reads as "we rang
            # everyone" when we did not.
            _log.warning(
                "agent_client_fanout_capped", eligible=len(eligible), cap=cap, dropped=eligible[cap:]
            )
            eligible = eligible[:cap]
        if not eligible:
            _log.info("agent_client_fanout_nobody_available")
            return None
        _log.info("agent_client_fanout", agents=len(eligible))
        return HandoffTarget(
            kind="clients", value=",".join(agent_identity(i) for i in eligible)
        )


def assignee_to_agent_id(assignee: Any) -> int | None:
    """Parse a Chatwoot conversation assignee value into a numeric agent id.

    Public (not module-private) because the whole-branch review's fan-out
    exclusion fix (`router.py`'s `_fanout_identities`) needs the exact same
    parsing to find the stage-1 assignee it must not re-ring in stage 2 --
    one parser for "what agent id does this assignee value mean", not two
    that could silently drift apart.
    """
    try:
        return int(str(assignee).strip())
    except (TypeError, ValueError):
        return None


class ChainedResolver:
    """Try each resolver in order; first non-None wins.

    A raising resolver is skipped rather than allowed to propagate: one broken
    resolver must not deny the caller the fallback sitting behind it. This runs
    inline in the audio pump.
    """

    def __init__(self, resolvers: list[_Resolver]) -> None:
        self._resolvers = resolvers

    async def prefetch(self) -> None:
        for resolver in self._resolvers:
            prefetch = getattr(resolver, "prefetch", None)
            if prefetch is None:
                continue
            try:
                await prefetch()
            except Exception as e:  # pragma: no cover -- prefetches never raise
                _log.error("chained_resolver_prefetch_failed", error=str(e))

    async def resolve(self) -> HandoffTarget | None:
        for resolver in self._resolvers:
            try:
                target = await asyncio.wait_for(
                    resolver.resolve(), timeout=_RESOLVER_TIMEOUT_SECONDS
                )
            except Exception as e:
                # Whole-branch review fix (Important 8): a per-resolver
                # TimeoutError lands here too (asyncio.TimeoutError is an
                # Exception) and is treated exactly like a raising resolver
                # -- skipped, not fatal to the chain -- so a slow resolver
                # costs its own ring stage, never the fallback behind it.
                _log.error("chained_resolver_failed", error=str(e))
                continue
            if target is not None:
                return target
        return None

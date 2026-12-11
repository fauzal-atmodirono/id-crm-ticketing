"""GET /metrics/{departments,callcenter,lifecycle,dealer-escalation,sla-buckets,
case-aging,volume-by-type,ai-cost,csat-by-agent,ai-escalation-reasons,
ai-draft-accuracy,ai-kb-gaps} — gated report reads.

Agent/PIC-level aggregates, so x-api-key gated (unlike /metrics/dashboard).

`from`/`to`/`granularity` query params add period filtering on top of Task 2's
range-aware query adapter. The params, the 400 mapping, and the wrapped
envelope all live in `period_query.py` -- shared with `dashboard_router.py`
rather than duplicated (see that module's docstring for why):

- No period given -> today's bare shape, byte-identical (the SPA reads these
  payloads on a schedule we don't control; every existing consumer must keep
  working unchanged). Every handler below returns the plain `asdict(...)`
  verbatim on the `period is None` branch, rather than routing through
  `wrap_period_response`, which is only reached once a period is supplied.
- A period given on an endpoint whose `MetricsQueryPort` method accepts one
  (`fetch_lifecycle`, `fetch_volume_by_type_division`) wraps the response as
  `{"current", "previous", "deltas", "scopes"}`. `previous` is fetched via
  `previous_period()` (concurrently with `current` -- they're independent
  reads) so every consumer's "vs last week" reads the same window; `deltas`
  is computed once here (not left to each frontend component) so every
  consumer shows an identical percentage; `scopes` surfaces *both* legs'
  `BlockScope` (Task 2) per block -- see `wrap_period_response` -- so a
  genuinely quiet period is distinguishable from a block that could not be
  filtered at all, on *either* side of the comparison, not just the current
  one.
- Both legs of `/metrics/lifecycle` come back with an EMPTY `cases` list
  scoped `unsupported_granularity`, by design: `v_case_lifecycle` cannot be
  period-filtered, and this route's two-leg fan-out would otherwise
  full-scan it twice and serialise the entire all-time case list into a
  week-scoped payload the page never reads from (finding I5, see
  `query_adapter._lifecycle_cases_block`). The no-period branch above is
  unaffected -- that is the one the Case Lifecycle report reads.
- A delta is only ever emitted when both the current and previous leg's
  scope for that block is "ok" (`block_delta`). A percentage computed
  against a degraded leg (`unavailable`, `unsupported_granularity`) is
  worse than an absent one -- it looks trustworthy while silently comparing
  against wrong or missing data -- so it comes back `null` instead, the same
  suppression `delta_pct` already applies to a zero-previous denominator.
- P4: departments, callcenter, dealer-escalation, sla-buckets and case-aging
  now HONOUR a period. They used to 400 (`reject_period`, since deleted)
  because their views had no date dimension, so a period could only have been
  ignored -- and an all-time answer under a caller-supplied week header is a
  lie with a header on it, which made a loud rejection the honest option. P4
  added the `day` columns, so the real answer is now available and the
  rejection is gone. Blocks that STILL have no date dimension
  (`category_by_vehicle_model`, dealer `slowest_cases`) stay unfiltered and
  say so via their `BlockScope` rather than being quietly served inside a
  period-labelled response.
- Any `ValueError` out of `parse_period` (inverted range, unknown
  granularity, a partial from/to/granularity set) becomes a 400 naming what
  was wrong -- never a 500, never a fallback to unfiltered data.
"""

from __future__ import annotations

import asyncio
import hmac
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Header, HTTPException

from chatbot.features.authz.data_scope import (
    build_report_scope_dependency,
    build_unscoped_only_dependency,
)
from chatbot.features.metrics.ai_cost import (
    AI_COST_VIEW,
    AiCostUsagePort,
    PriceLookup,
    build_ai_cost_report,
    build_ai_cost_usage_port,
)
from chatbot.features.metrics.bigquery_schema import (
    AI_DRAFT_ACCURACY_VIEW,
    AI_HANDOFF_REASONS_VIEW,
)
from chatbot.features.metrics.filter_query import MetricFiltersQuery
from chatbot.features.metrics.freshness import batch_freshness, stamp_freshness
from chatbot.features.metrics.kb_search_log import KB_SEARCH_GAPS_VIEW
from chatbot.features.metrics.period import previous_period
from chatbot.features.metrics.period_query import (
    PeriodQuery,
    block_delta,
    parse_period_or_400,
    wrap_period_response,
)
from chatbot.features.metrics.price_table import build_price_table

if TYPE_CHECKING:
    from chatbot.features.chat.phone.abandon_store import AbandonReader
    from chatbot.features.chat.phone.call_queue import CallQueueStore
    from chatbot.features.metrics.query_port import MetricsQueryPort
    from chatbot.platform.config import Settings

# Task 31: the view /metrics/csat-by-agent reads (its filters are validated
# against it even when the port is a canned one).
CSAT_BY_AGENT_VIEW = "v_csat_by_agent"
# Task 32: the views /metrics/complaint-ranking and /metrics/response-attainment
# read (both complaint views carry the same filter columns).
COMPLAINT_RANKING_VIEW = "v_complaint_ranking"
RESPONSE_ATTAINMENT_VIEW = "v_response_attainment"


async def _ai_cost_payload(
    settings: Settings,
    cache: dict[str, Any],
    ai_cost_port: AiCostUsagePort | None,
    price_table: PriceLookup | None,
    period: Any,
) -> dict[str, Any]:
    """Read the cost inputs and build the report.

    Module-level rather than a closure so the router factory stays readable,
    and so the lazy dependency construction has exactly one home. The
    real readers are built on FIRST REQUEST and cached, not at boot: a tenant
    that never opens the cost report never constructs a BigQuery client or a
    Firestore client for it, and the existing `main.py` call site needs no
    change to get them.
    """
    if "deps" not in cache:
        cache["deps"] = (
            ai_cost_port or build_ai_cost_usage_port(settings),
            price_table or build_price_table(settings),
        )
    usage_port, prices = cache["deps"]
    rows, ok = await usage_port.fetch_token_usage(period)
    conversations = await usage_port.fetch_conversation_count(period)
    return await build_ai_cost_report(
        rows, prices, ok=ok, conversations=conversations, period=period
    )


def _with_scopes(payload: dict[str, Any], metrics: Any) -> dict[str, Any]:
    """Add a flat top-level `scopes` ({block: BlockScope}) next to the blocks.

    `_ScopedMetrics._scopes` is deliberately not a dataclass field, so a bare
    `asdict()` drops it and a failed read (`unavailable`) reached the page as
    an empty block under an ok badge. Existing keys are untouched; the key is
    only added when the adapter attached scopes.
    """
    scopes = getattr(metrics, "scopes", None)
    if scopes:
        payload["scopes"] = {name: asdict(scope) for name, scope in scopes.items()}
    return payload


def _stamp_batch_freshness(payload: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """P9 task 5: every response here says what it is as-of and where it is from.

    All ten of this router's endpoints read BigQuery views, so all ten are
    `batch_6h` -- these are the §4.81 reporting surfaces the client's decks get
    reconciled against, and a reconciliation that starts from "expected to differ
    by up to one sync interval" is a different conversation from one that starts
    from "the dashboard is wrong".

    Off by default (`DASHBOARD_FRESHNESS_ENABLED`), and off returns the very same
    dict object: these payloads are parsed by the deployed SPA on a schedule
    nobody here controls, so "flag off is byte-identical to today" has to hold
    literally, not approximately.

    `getattr`, not attribute access, for the same reason
    `ai_cost_reporting_enabled` uses it below: several of this router's own tests
    pass a minimal settings stub rather than a real `Settings`, and a response
    wrapper that raised `AttributeError` on those would turn a reporting stamp
    into a 500 across nine endpoints. `test_freshness_contract.py` asserts the
    keys ARE present against a real `Settings`, so a misspelt field name still
    fails somewhere.

    Module-level rather than a closure, like `_ai_cost_payload` above: the router
    factory is already at ruff's statement limit.
    """
    return stamp_freshness(
        payload,
        batch_freshness(settings),
        enabled=bool(getattr(settings, "dashboard_freshness_enabled", False)),
    )


def _report_tz(settings: Any) -> ZoneInfo:
    try:
        return ZoneInfo(settings.reporting_timezone or "UTC")
    except Exception:
        return ZoneInfo("UTC")


def build_metrics_insights_router(
    port: MetricsQueryPort,
    settings: Settings,
    *,
    ai_cost_port: AiCostUsagePort | None = None,
    price_table: PriceLookup | None = None,
    abandon_reader: AbandonReader | None = None,
    queue_reader: CallQueueStore | None = None,
) -> APIRouter:
    """The two AI-cost dependencies are keyword-only with `None` defaults so
    `main.py`'s existing call site needs no change and the real deployment
    still gets the real readers -- see `_ai_cost_payload`, which builds them
    lazily off the same `metrics_provider` switch every other metrics adapter
    reads."""
    router = APIRouter(tags=["metrics"])
    _cost_cache: dict[str, Any] = {}
    # Wave 2 Task 28 (data_scope.py). `scoped` is ONLY for routes whose every
    # read goes through the adapter's scope-aware `_query_block` /
    # `_day_grain_block_for_period` on views listed in SCOPABLE_VIEW_COLUMNS:
    # /metrics/dealer-escalation (v_dealer_escalation[_slowest_cases]) and
    # /metrics/case-aging (v_case_aging) and (Task 24b) /metrics/concern-pivot
    # (v_concern_model_pivot, a single block) and (Task 28)
    # /metrics/escalation-response (v_escalation_response, a single block)
    # and (Task 32) /metrics/complaint-ranking (v_complaint_ranking,
    # v_complaint_peak_hours) and /metrics/response-attainment
    # (v_response_attainment). Everything else is `unscoped_only`:
    # departments/callcenter/sla-buckets each read at least one view with no
    # dealer/department column (and callcenter adds a Firestore abandon-rate
    # block), and ai-cost reads token-usage tables through its own raw
    # queries that never see the scope. Flag off, both are no-ops that never
    # read the session.
    scoped = [Depends(build_report_scope_dependency(settings, port))]
    unscoped_only = [Depends(build_unscoped_only_dependency(settings, "This report"))]
    # (Task 31 /metrics/csat-by-agent is `unscoped_only` too: v_csat_by_agent
    # has no dealer/department column.)

    def _require_key(x_api_key: str | None) -> None:
        key = settings.metrics_api_key
        if (
            not key
            or x_api_key is None
            or not hmac.compare_digest(x_api_key.encode(), key.encode())
        ):
            raise HTTPException(status_code=401, detail="Unauthorized")

    @router.get("/metrics/departments", dependencies=unscoped_only)
    async def departments(
        period_query: PeriodQuery,
        filters: MetricFiltersQuery,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_key(x_api_key)
        period = parse_period_or_400(period_query)
        # Task 35 C: `_with_scopes`, so a failed view reaches the page as
        # `unavailable` instead of an empty block nobody warned about.
        metrics = await port.fetch_departments(period, filters)
        return _with_scopes(_stamp_batch_freshness(asdict(metrics), settings), metrics)

    @router.get("/metrics/callcenter", dependencies=unscoped_only)
    async def callcenter(
        period_query: PeriodQuery,
        filters: MetricFiltersQuery,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_key(x_api_key)
        period = parse_period_or_400(period_query)
        metrics = await port.fetch_callcenter(period, filters)
        payload = _with_scopes(_stamp_batch_freshness(asdict(metrics), settings), metrics)
        if abandon_reader is not None:
            # FIX-16: abandoned-call rate per day. Fail-open: a store problem
            # must not take the rest of the call-centre report down.
            today = datetime.now(_report_tz(settings)).date()
            start = period.start if period else today - timedelta(days=30)
            end = period.end if period else today
            try:
                payload["abandoned_calls"] = {
                    "daily": await abandon_reader.daily_rates(start, end),
                    "ok": True,
                }
            except Exception:
                payload["abandoned_calls"] = {"daily": [], "ok": False}
        if queue_reader is not None:
            # Call queue KPIs (RFP 4.63/4.66, B-IVR-09). Same fail-open shape.
            today = datetime.now(_report_tz(settings)).date()
            start = period.start if period else today - timedelta(days=30)
            end = period.end if period else today
            try:
                payload["queue"] = {
                    "daily": await queue_reader.daily_stats(start, end),
                    "ok": True,
                }
            except Exception:
                payload["queue"] = {"daily": [], "ok": False}
        return payload

    @router.get("/metrics/lifecycle", dependencies=unscoped_only)
    async def lifecycle(
        period_query: PeriodQuery,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_key(x_api_key)
        period = parse_period_or_400(period_query)
        if period is None:
            return _stamp_batch_freshness(asdict(await port.fetch_lifecycle()), settings)
        current, previous = await asyncio.gather(
            port.fetch_lifecycle(period), port.fetch_lifecycle(previous_period(period))
        )
        deltas = {"state_trend": block_delta(current, previous, "state_trend", "cases")}
        return _stamp_batch_freshness(wrap_period_response(current, previous, deltas), settings)

    @router.get("/metrics/dealer-escalation", dependencies=scoped)
    async def dealer_escalation(
        period_query: PeriodQuery,
        filters: MetricFiltersQuery,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_key(x_api_key)
        period = parse_period_or_400(period_query)
        metrics = await port.fetch_dealer_escalation(period, filters)
        return _with_scopes(_stamp_batch_freshness(asdict(metrics), settings), metrics)

    @router.get("/metrics/concern-pivot", dependencies=scoped)
    async def concern_pivot(
        period_query: PeriodQuery,
        filters: MetricFiltersQuery,
        case_type: str | None = None,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_key(x_api_key)
        period = parse_period_or_400(period_query)
        metrics = await port.fetch_concern_pivot(period, filters, case_type)
        return _with_scopes(_stamp_batch_freshness(asdict(metrics), settings), metrics)

    @router.get("/metrics/case-state-trend", dependencies=scoped)
    async def case_state_trend(
        period_query: PeriodQuery,
        filters: MetricFiltersQuery,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_key(x_api_key)
        period = parse_period_or_400(period_query)
        metrics = await port.fetch_case_state_trend(period, filters)
        return _with_scopes(_stamp_batch_freshness(asdict(metrics), settings), metrics)

    @router.get("/metrics/escalation-response", dependencies=scoped)
    async def escalation_response(
        period_query: PeriodQuery,
        filters: MetricFiltersQuery,
        case_type: str | None = None,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_key(x_api_key)
        period = parse_period_or_400(period_query)
        metrics = await port.fetch_escalation_response(period, filters, case_type)
        return _with_scopes(_stamp_batch_freshness(asdict(metrics), settings), metrics)

    @router.get("/metrics/complaint-ranking", dependencies=scoped)
    async def complaint_ranking(
        period_query: PeriodQuery,
        filters: MetricFiltersQuery,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Task 32 (RFP 4.70): complaint cases only, ranked by concern
        (`ranking`: rank, division, category, subcategory, cases, share_pct),
        and complaint volume by Kuala Lumpur day of week and hour
        (`peak_hours`, busiest first). `complaints` is the ranking's total,
        null when it could not be read.

        `scoped`: both views carry `dealer` and are read through the
        scope-aware helpers (a department-scoped caller gets a 403).
        Filterable by `channel` and `dealer`; any other filter is a 400. A
        failed block is `unavailable`. 404 without `complaint_ranking_enabled`
        (the views do not exist)."""
        _require_key(x_api_key)
        if not getattr(settings, "complaint_ranking_enabled", False):
            raise HTTPException(
                status_code=404, detail="The complaint ranking report is not enabled"
            )
        period = parse_period_or_400(period_query)
        filters.predicates_for(COMPLAINT_RANKING_VIEW)
        metrics = await port.fetch_complaint_ranking(period, filters)
        return _with_scopes(_stamp_batch_freshness(asdict(metrics), settings), metrics)

    @router.get("/metrics/response-attainment", dependencies=scoped)
    async def response_attainment(
        period_query: PeriodQuery,
        filters: MetricFiltersQuery,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Task 32 (RFP 4.65, C1-S8): per channel, `met / (responded +
        overdue)` -- of the cases whose first response is due, the share
        answered within the channel's target (SLA engine's
        SLA_ACK_MINUTES_BY_CHANNEL_JSON). An unanswered case older than the
        target (open, or closed without a reply) is `overdue`, a miss; one
        still open inside it is `in_flight`; one closed with no reply inside
        it is `closed_unanswered`, never judged and outside the denominator.
        A channel with no target has null `target_minutes`, `met`,
        `overdue`, `in_flight`, `closed_unanswered` and `attainment` --
        never 0.

        `scoped` (the view carries `dealer`); filterable by `channel` and
        `dealer`, any other filter is a 400. A failed read is `unavailable`.
        404 without `response_attainment_enabled`."""
        _require_key(x_api_key)
        if not getattr(settings, "response_attainment_enabled", False):
            raise HTTPException(
                status_code=404, detail="The response attainment report is not enabled"
            )
        period = parse_period_or_400(period_query)
        filters.predicates_for(RESPONSE_ATTAINMENT_VIEW)
        metrics = await port.fetch_response_attainment(period, filters)
        return _with_scopes(_stamp_batch_freshness(asdict(metrics), settings), metrics)

    @router.get("/metrics/csat-by-agent", dependencies=unscoped_only)
    async def csat_by_agent(
        period_query: PeriodQuery,
        filters: MetricFiltersQuery,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Task 31 (RFP 4.63/4.72): CSAT per agent per channel, from
        `v_csat_by_agent` -- which now includes the survey taken after a
        human-handled phone call, attributed to the agent who answered.

        `unscoped_only`: the view has no dealer or department column, so a
        scoped caller cannot be narrowed and is refused (403), like every other
        unscopable report. Filterable by `agent_id` and `channel`; any other
        supplied filter is a 400. Every row carries `responses` next to its
        average, and below `ranking_min_samples` it is listed but not ranked.
        A failed read is `scopes.rows.status == "unavailable"`, never an empty
        `ok`. The view only exists with `csat_by_agent_enabled`, so the route
        is a 404 without it."""
        _require_key(x_api_key)
        if not getattr(settings, "csat_by_agent_enabled", False):
            raise HTTPException(status_code=404, detail="Per-agent CSAT is not enabled")
        period = parse_period_or_400(period_query)
        # A 400 for an unsupported filter whatever the port (a canned port
        # would otherwise accept and ignore it).
        filters.predicates_for(CSAT_BY_AGENT_VIEW)
        metrics = await port.fetch_csat_by_agent(period, filters)
        return _with_scopes(_stamp_batch_freshness(asdict(metrics), settings), metrics)

    @router.get("/metrics/sla-buckets", dependencies=unscoped_only)
    async def sla_buckets(
        period_query: PeriodQuery,
        filters: MetricFiltersQuery,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_key(x_api_key)
        period = parse_period_or_400(period_query)
        metrics = await port.fetch_sla_buckets(period, filters)  # Task 35 C: scopes carried
        return _with_scopes(_stamp_batch_freshness(asdict(metrics), settings), metrics)

    @router.get("/metrics/case-aging", dependencies=scoped)
    async def case_aging(
        period_query: PeriodQuery,
        filters: MetricFiltersQuery,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_key(x_api_key)
        period = parse_period_or_400(period_query)
        return _stamp_batch_freshness(
            asdict(await port.fetch_case_aging(period, filters)), settings
        )

    @router.get("/metrics/after-hours", dependencies=unscoped_only)
    async def after_hours(
        period_query: PeriodQuery,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """P1: how much volume arrives outside business hours, and how first
        response compares across that split.

        Period-capable: `v_volume_after_hours` is day-grain. The first-response
        block is month-grain and says so via its own scope rather than being
        silently served all-time under a period header.
        """
        _require_key(x_api_key)
        period = parse_period_or_400(period_query)
        return _stamp_batch_freshness(asdict(await port.fetch_after_hours(period)), settings)

    @router.get("/metrics/by-tag", dependencies=unscoped_only)
    async def by_tag(
        period_query: PeriodQuery,
        tag: str | None = None,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """4.80: volume per label.

        The `note` is part of the payload, not a caption someone might forget:
        a case with three labels is counted three times, so these figures
        overlap and must not be summed into a total.

        Task 35 C: `scopes.by_tag` rides along, so a failed read is
        `unavailable` rather than an empty list the page reads as "no tags".
        """
        _require_key(x_api_key)
        period = parse_period_or_400(period_query)
        metrics = await port.fetch_by_tag(period, tag)
        return _with_scopes(
            _stamp_batch_freshness({**asdict(metrics), "note": metrics.note}, settings), metrics
        )

    @router.get("/metrics/ai-performance", dependencies=unscoped_only)
    async def ai_performance(
        period_query: PeriodQuery,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Wave 2 task 27 (FIX-47): the eight AI performance reports of RFP
        2026_028 4.56 -- resolution, AI vs human, CSAT on AI, escalation
        reasons, accuracy, deflection, root cause, KB improvement.

        Each block keeps the definition/basis column of its view, which says
        what the figure does and does not measure. `scopes` is per block, so a
        failed view reads `unavailable` rather than as zero AI activity.
        """
        _require_key(x_api_key)
        period = parse_period_or_400(period_query)
        metrics = await port.fetch_ai_performance(period)
        payload = {
            "blocks": metrics.blocks,
            "scopes": {k: asdict(v) for k, v in metrics.scopes.items()},
        }
        return _stamp_batch_freshness(payload, settings)

    @router.get("/metrics/ai-escalation-reasons", dependencies=unscoped_only)
    async def ai_escalation_reasons(
        period_query: PeriodQuery,
        filters: MetricFiltersQuery,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Task 33 (RFP 4.56-4): AI handoffs by the AI's OWN reason, stamped on
        the case by the agent service, from `v_ai_handoff_reasons`. Rows are
        summed over the window, largest first, each with its share of every AI
        handoff; `handoffs` is the denominator. A human escalation is never
        counted.

        `unscoped_only` (the view has no dealer or department column);
        filterable by `channel` only, any other filter is a 400. A failed read
        is `scopes.rows.status == "unavailable"`, never an empty `ok`. 404
        without `ai_handoff_reason_report_enabled` (the view does not exist)."""
        _require_key(x_api_key)
        if not getattr(settings, "ai_handoff_reason_report_enabled", False):
            raise HTTPException(
                status_code=404, detail="The AI escalation reasons report is not enabled"
            )
        period = parse_period_or_400(period_query)
        filters.predicates_for(AI_HANDOFF_REASONS_VIEW)
        metrics = await port.fetch_ai_escalation_reasons(period, filters)
        return _with_scopes(_stamp_batch_freshness(asdict(metrics), settings), metrics)

    @router.get("/metrics/ai-draft-accuracy", dependencies=unscoped_only)
    async def ai_draft_accuracy(
        period_query: PeriodQuery,
        filters: MetricFiltersQuery,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Task 33 (RFP 4.56-5): what happened to suggest-mode AI drafts, from
        `v_ai_draft_accuracy` -- one row per outcome (as_is / edited /
        discarded) with its share of all drafts, how many of those cases were
        not reopened, and the average similarity. `drafts` is the denominator.

        `unscoped_only`; filterable by `agent_id` and `channel`, any other
        filter is a 400. A failed read is `unavailable`. 404 without
        `ai_draft_accuracy_report_enabled`."""
        _require_key(x_api_key)
        if not getattr(settings, "ai_draft_accuracy_report_enabled", False):
            raise HTTPException(
                status_code=404, detail="The AI draft accuracy report is not enabled"
            )
        period = parse_period_or_400(period_query)
        filters.predicates_for(AI_DRAFT_ACCURACY_VIEW)
        metrics = await port.fetch_ai_draft_accuracy(period, filters)
        return _with_scopes(_stamp_batch_freshness(asdict(metrics), settings), metrics)

    @router.get("/metrics/ai-kb-gaps", dependencies=unscoped_only)
    async def ai_kb_gaps(
        period_query: PeriodQuery,
        filters: MetricFiltersQuery,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Task 33 (RFP 4.56-8): agent KB searches no FAQ answers, from the
        agent search log (`v_kb_search_gaps`): each masked, normalised query
        searched by at least `min_agents` different agents in the window with
        no live FAQ above the score floor -- a candidate for a new FAQ.

        `unscoped_only`; takes no filter (any is a 400). A failed read is
        `unavailable`. 404 without `kb_search_log_enabled`."""
        _require_key(x_api_key)
        if not getattr(settings, "kb_search_log_enabled", False):
            raise HTTPException(status_code=404, detail="The KB search log is not enabled")
        period = parse_period_or_400(period_query)
        filters.predicates_for(KB_SEARCH_GAPS_VIEW)
        metrics = await port.fetch_ai_kb_gaps(period, filters)
        return _with_scopes(_stamp_batch_freshness(asdict(metrics), settings), metrics)

    @router.get("/metrics/ai-cost", dependencies=unscoped_only)
    async def ai_cost(
        period_query: PeriodQuery,
        filters: MetricFiltersQuery,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """4.28.2: what the AI costs, and everything that figure cannot see.

        The payload has **no total** -- `priced_subtotal_usd` plus a
        `completeness` block naming every unmetered and unpriceable surface.
        See `ai_cost.py`; the incompleteness is structural on purpose, because
        the largest single line item (`chat.turn`) produces no usage row at
        all and a total would silently omit it.

        `conversations` ships in the same response as the subtotal so
        cost-per-conversation is answerable from ONE response rather than by
        joining two -- and it ships with `cost_per_conversation_basis`, which
        says the numerator is partial.

        The five standard dimension filters are declared (an undeclared param
        is invisible to the handler, so "ignore" and "reject" become
        indistinguishable) and any of them that is actually supplied is a 400:
        a Gemini call knows its product surface, not the agent or dealer of
        the conversation that triggered it, so filtering by one could only be
        ignored. Off by default -- `ai_cost_reporting_enabled`.
        """
        _require_key(x_api_key)
        if not getattr(settings, "ai_cost_reporting_enabled", False):
            raise HTTPException(status_code=404, detail="AI cost reporting is not enabled")
        period = parse_period_or_400(period_query)
        # Raises UnsupportedFilter (400) for any supplied filter; a no-op when
        # none was.
        filters.predicates_for(AI_COST_VIEW)
        return _stamp_batch_freshness(
            await _ai_cost_payload(settings, _cost_cache, ai_cost_port, price_table, period),
            settings,
        )

    @router.get("/metrics/volume-by-type", dependencies=unscoped_only)
    async def volume_by_type(
        period_query: PeriodQuery,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_key(x_api_key)
        period = parse_period_or_400(period_query)
        if period is None:
            return _stamp_batch_freshness(
                asdict(await port.fetch_volume_by_type_division()), settings
            )
        current, previous = await asyncio.gather(
            port.fetch_volume_by_type_division(period),
            port.fetch_volume_by_type_division(previous_period(period)),
        )
        deltas = {"volume": block_delta(current, previous, "volume", "volume")}
        return _stamp_batch_freshness(wrap_period_response(current, previous, deltas), settings)

    return router

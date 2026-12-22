"""Read-side adapter: SELECTs the 8 Bot-Metrics views into DashboardMetrics.

Range-aware queries (Package E / Task 2, reopened after Task 4's review).
Three methods take an optional `PeriodRange`: `fetch_dashboard` (its
`volume` block only), `fetch_lifecycle` (its `state_trend` block only), and
`fetch_volume_by_type_division`. Every other block/method has no date
column to filter on at all -- there is nothing yet for a period to filter
(see the Package E spec's G2/G3/G6 gaps) -- so they don't take a `period`
argument and are always "unfiltered".

`period=None` is byte-identical to today: the exact same unfiltered
`SELECT * FROM <view>` this adapter has always run. That's a deliberate
regression guard on the whole existing dashboard, not an oversight.

Every block a fetch_* method returns carries a `BlockScope` (see
query_port.py) recording whether its rows are genuinely period-scoped
("ok"), came from a failed/not-yet-recreated view ("unavailable"), couldn't
honour the requested period shape at all ("unsupported_granularity"), or
were never filtered to begin with ("unfiltered"). This exists because rows
alone can't tell those four states apart, and `fetch_dashboard` in
particular returns a *mixed-scope* payload: only `volume` can ever be
period-scoped, so a client rendering all eight dashboard blocks under one
"17-23 July" header needs the per-block marker to avoid presenting an
all-time CSAT or bot-resolution split as if it were that week's.

All three period-aware blocks now use the same mechanism, and since the
`bucket` field landed on all three row types (finding M6) literally the
same method: each reads a day-grained sibling view (`v_volume_daily`,
`v_state_trend_daily`, `v_volume_by_type_division_daily` -- see
`_day_grain_block_for_period`) rather than filtering their month-grain
originals (`v_volume_by_month_channel`, `v_state_trend`,
`v_volume_by_type_division`), which stay completely untouched and keep
serving the unfiltered path exactly as before. This was NOT the original
design: Task 2's first pass additively widened the two month-grain views
with a `month_start` DATE column and filtered `WHERE month_start BETWEEN
@start AND @end`, gated by a "is this exactly N whole calendar months"
check (`_whole_calendar_months`, since removed) to avoid over-counting a
window that straddled a month boundary. That worked for month-granularity
periods but made every week-granularity request against `state_trend`/
`volume_by_type_division` structurally `"unsupported_granularity"` --
which is exactly the two sections the Weekly Report page (Task 4) is
organised around. The plan's Task 2 Step 3 instruction to "widen the
month-keyed views... prefer widening over a parallel set of weekly views"
turned out to be infeasible for these: they're grouped at month grain, and
exposing week data means changing that grain, which changes the row shape
under `0020-reports-native-merge.patch`'s live consumers (see each day-grain
view's comment in `bigquery_schema.py` for the exact overwriting-assignment
risk). A day-grain sibling avoids the grain change entirely, same
precedent as `v_volume_daily` alongside `v_volume_by_month_channel` from
the original pass -- this is the documented exception to the plan's
prefer-widening rule, not a reversion of the earlier judgment call. The
`month_start` column stays on the month-grain views (harmless, additive,
still exported) even though nothing in this adapter filters on it anymore.

`unsupported_granularity` is consequently no longer reachable for any of
the three period-aware *value* blocks: `_day_grain_block_for_period` reads
a day-grain source, so every granularity (day/week/month) and every date
range is a valid predicate -- there's no shape a day-grain `WHERE day
BETWEEN @start AND @end` can get structurally wrong the way `month_start
BETWEEN` could. It is still reachable, and is the honest answer, for
`fetch_lifecycle`'s `cases` block: `v_case_lifecycle` is row-per-case with
no aggregate grain and no day-grain sibling to route through, so a period
request skips it entirely rather than full-scanning it (see
`_lifecycle_cases_block`, Package E final fix / finding I5). Task 3/4's UI
must keep its code path for this status; it is not hypothetical.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, TypeVar

import structlog
from fastapi import HTTPException
from google.cloud import bigquery

from chatbot.features.authz.data_scope import (
    current_scope,
    require_unrestricted,
    scope_predicates,
)
from chatbot.features.metrics.bigquery_schema import (
    AI_DRAFT_ACCURACY_BASIS,
    AI_DRAFT_ACCURACY_VIEW,
    AI_DRAFT_OUTCOMES,
    AI_HANDOFF_REASON_STAMPED_BASIS,
    AI_HANDOFF_REASONS_VIEW,
    COMPLAINT_PEAK_HOURS_VIEW,
    COMPLAINT_RANKING_VIEW,
    COMPLAINT_ROOT_CAUSE_VIEW,
    CSAT_BY_AGENT_VIEW,
    DATED_AGGREGATE_VIEWS,
    KL_TIMEZONE,
    RESPONSE_ATTAINMENT_BASIS,
    RESPONSE_ATTAINMENT_VIEW,
    EXTRA_DIMENSION_VIEWS,
    EXTRA_FILTER_DIMENSIONS,
    view_ddls_for_settings,
    windowed_aggregate_sql,
)
from chatbot.features.metrics.filter_query import FILTER_COLUMNS
from chatbot.features.metrics.kb_search_log import (
    KB_SEARCH_GAPS_BASIS_TEMPLATE,
    KB_SEARCH_GAPS_VIEW,
)
from chatbot.features.metrics.query_port import (
    AI_PERFORMANCE_VIEWS,
    AfterHoursFirstResponseRow,
    AfterHoursMetrics,
    AfterHoursVolumeRow,
    AiDraftAccuracyBucket,
    AiDraftAccuracyMetrics,
    AiDraftAccuracyRow,
    AiEscalationReasonBucket,
    AiEscalationReasonRow,
    AiEscalationReasonsMetrics,
    AiPerformanceMetrics,
    AnomalyRow,
    BlockScope,
    BounceRow,
    CallCentreMetrics,
    CallQaMetrics,
    CallQaRow,
    CaseAgingMetrics,
    CaseAgingRow,
    CaseLifecycleRow,
    CaseStateTrendMetrics,
    CaseStateTrendRow,
    CategoryByVehicleModelRow,
    ComplaintPeakHourBucket,
    ComplaintPeakHourRow,
    ComplaintRankingBucket,
    ComplaintRankingMetrics,
    ComplaintRankingRow,
    ConcernModelRow,
    ConcernPivotMetrics,
    ConcernPivotRow,
    EscalationResponseBucket,
    EscalationResponseMetrics,
    EscalationResponseRow,
    ComplaintTypeRow,
    CsatByAgentBucket,
    CsatByAgentMetrics,
    CsatByAgentRow,
    CsatRow,
    DashboardMetrics,
    DealerEscalationMetrics,
    DealerEscalationRow,
    DealerSlowCaseRow,
    DepartmentsMetrics,
    DeptPicRow,
    EmptyMetricsQuery,
    FallbackRow,
    FirstResponseRow,
    HourlyAnomalyRow,
    KbGapBucket,
    KbGapRow,
    KbGapsMetrics,
    LifecycleMetrics,
    MockMetricsQuery,
    NpsByAgentRow,
    NpsRow,
    PeakHourRow,
    QualityRow,
    ReopenRow,
    ResolutionRow,
    ResolutionTimeRow,
    ResponseAttainmentBucket,
    ResponseAttainmentMetrics,
    ResponseAttainmentRow,
    SlaAchievementRow,
    SlaBucketMetrics,
    SlaBucketRow,
    SpeedRow,
    StateTrendRow,
    TagVolumeMetrics,
    TagVolumeRow,
    TasksPerAgentRow,
    VolumeByTypeDivisionMetrics,
    VolumeByTypeDivisionRow,
    VolumeRow,
)

if TYPE_CHECKING:
    from chatbot.features.metrics.period import PeriodRange
    from chatbot.features.metrics.query_port import MetricsQueryPort
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

_T = TypeVar("_T")


# BigQuery FORMAT_DATE elements, keyed by PeriodRange.granularity. Not a
# query parameter -- these are a fixed, code-controlled allowlist (falls
# back to "%Y-%m" for anything unrecognised), never interpolated user input;
# only the range bounds themselves go in as named parameters.
def _case_type_prefixes(case_type: str | None) -> tuple[str, ...] | str | None:
    """Lower-cased `startswith` prefix(es) for a `case_type` filter, or None."""
    if case_type is None or not case_type.strip():
        return None
    value = case_type.strip().lower()
    if value.startswith(("inquir", "enquir")):
        return ("inquir", "enquir")
    if value.startswith("complain"):
        return "complain"
    return value


_BUCKET_FORMAT = {
    "day": "%Y-%m-%d",
    "week": "%G-W%V",  # ISO year + ISO week, matches period.bucket_key
    "month": "%Y-%m",
}


def _in_period(day: Any, period: PeriodRange) -> bool:
    """Is a row's `day` inside the requested window?

    Applied in Python for `v_case_aging` alone: it is row-per-case with no
    aggregate to re-bucket, so there is nothing for the day-grain SQL path to
    group. A row with no day is kept -- dropping it would silently shrink the
    aging list, and an aging report that hides cases is worse than one showing
    a few extra.
    """
    if day is None:
        return True
    try:
        return period.start <= day <= period.end
    except TypeError:
        return True


_UNFILTERED_SCOPE = BlockScope(status="unfiltered", period=None, supported_granularity=None)
# Task 35 C: an all-time (no-period) read that FAILED. `unfiltered` says "these
# rows are all-time figures", which over an empty list from a BigQuery error is
# a false statement; the period path already said `unavailable` here.
_UNAVAILABLE_ALL_TIME_SCOPE = BlockScope(
    status="unavailable", period=None, supported_granularity=None
)


def _all_time_scope(ok: bool) -> BlockScope:
    return _UNFILTERED_SCOPE if ok else _UNAVAILABLE_ALL_TIME_SCOPE


# BigQuery's DAYOFWEEK: 1 = Sunday ... 7 = Saturday.
_DAY_NAMES = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")


def _ranked_complaints(
    buckets: list[ComplaintRankingBucket],
) -> tuple[list[ComplaintRankingRow], int]:
    """Concerns by cases, largest first; a tie shares its rank (1, 2, 2, 4)
    and names break the order so it is stable. Returns (rows, total)."""
    total = sum(int(b.cases or 0) for b in buckets)
    ordered = sorted(
        buckets,
        key=lambda b: (
            -int(b.cases or 0),
            str(b.division or ""),
            str(b.category or ""),
            str(b.subcategory or ""),
        ),
    )
    rows: list[ComplaintRankingRow] = []
    for position, b in enumerate(ordered, start=1):
        cases = int(b.cases or 0)
        rank = rows[-1].rank if rows and rows[-1].cases == cases else position
        rows.append(
            ComplaintRankingRow(
                rank=rank,
                division=b.division,
                category=b.category,
                subcategory=b.subcategory,
                cases=cases,
                share_pct=cases / total if total else None,
            )
        )
    return rows, total


def _peak_hour_rows(buckets: list[ComplaintPeakHourBucket]) -> list[ComplaintPeakHourRow]:
    """The busiest KL hour first, then by day of week and hour."""
    rows = [
        ComplaintPeakHourRow(
            day_of_week=int(b.day_of_week),
            day_name=_DAY_NAMES[(int(b.day_of_week) - 1) % 7],
            hour_of_day=int(b.hour_of_day),
            volume=int(b.volume or 0),
        )
        for b in buckets
    ]
    return sorted(rows, key=lambda r: (-r.volume, r.day_of_week, r.hour_of_day))


def _attainment_row(b: ResponseAttainmentBucket) -> ResponseAttainmentRow:
    """`met / (responded + overdue)` where the channel has a target and
    something is due; otherwise None, never 0. An overdue case (no reply,
    older than the target) is a miss; an in-flight one (open, inside it) is
    not judged yet; a closed-unanswered one (closed with no reply inside it)
    is never judged. The three splits come from the view, which tells open
    from closed -- `unanswered - overdue` would count a closed case as in
    flight. Without a target every target-derived count is None whatever the
    row carries, so a stray 0 can never print as 0%."""
    cases, responded = int(b.cases or 0), int(b.responded or 0)
    targeted = b.target_minutes is not None

    def _target_count(value: int | None) -> int | None:
        return int(value) if targeted and value is not None else None

    met = _target_count(b.met)
    overdue = _target_count(b.overdue)
    due = responded + overdue if overdue is not None else 0
    return ResponseAttainmentRow(
        channel=b.channel,
        target_minutes=float(b.target_minutes) if b.target_minutes is not None else None,
        cases=cases,
        responded=responded,
        unanswered=cases - responded,
        overdue=overdue,
        in_flight=_target_count(b.in_flight),
        closed_unanswered=_target_count(b.closed_unanswered),
        met=met,
        attainment=met / due if met is not None and due else None,
    )


def _jsonable_row(row: dict[str, Any]) -> dict[str, Any]:
    """Dates to ISO strings so the row survives `json.dumps` without a custom
    encoder (BigQuery returns `datetime.date` for DATE columns)."""
    return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in row.items()}


class BigQueryMetricsQuery:
    """Reads the 8 dashboard views. Each SELECT is wrapped in asyncio.to_thread
    so it never blocks the event loop. A missing/empty view yields an empty
    block rather than raising — the dashboard degrades gracefully.

    Data scope (Wave 2 Task 28): every view read goes through `_query_block`
    or `_day_grain_block_for_period`, which AND the request's scope
    (`current_scope()`, set by the router) onto the WHERE clause as bound
    parameters. A view that cannot be narrowed to the scope raises
    `ScopeNotApplicable` (403) -- it is never served unfiltered. The one raw
    path (`_fetch_ai_performance_sync`) refuses any restricted scope.
    """

    supports_data_scope = True

    def __init__(self, settings: Settings, *, client: Any | None = None) -> None:
        self._prefix = f"{settings.bigquery_project_id}.{settings.bigquery_dataset}"
        self._client = client or bigquery.Client(project=settings.bigquery_project_id)
        self._settings = settings
        self._ddls: dict[str, str] | None = None

    def _view_ddl(self, view: str) -> str:
        # Built on first use, from the same settings `ensure_views` builds the
        # live views from, so a derived query is always the live view's own.
        if self._ddls is None:
            self._ddls = view_ddls_for_settings(self._settings)
        return self._ddls[view]

    def _range_job_config(self, period: PeriodRange) -> bigquery.QueryJobConfig:
        return bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("start", "DATE", period.start),
                bigquery.ScalarQueryParameter("end", "DATE", period.end),
            ]
        )

    def _query_block(
        self,
        view: str,
        row_type: Callable[..., _T],
        filters: Any | None = None,
        *,
        source: str | None = None,
        bound: Sequence[bigquery.ScalarQueryParameter] = (),
        rollup: str | None = None,
        exclude: Sequence[str] = (),
    ) -> tuple[list[_T], bool]:
        """SELECT a view into `row_type` rows, unfiltered. Returns `(rows, ok)`.

        `source` replaces the view as the relation read (a derived query with
        the view's columns, see `_dated_aggregate_block`); `bound` carries the
        parameters such a source already references (its `@start`/`@end`) --
        this method never adds a date predicate of its own (finding M1);
        `rollup` is a
        template whose `{inner}` receives the filtered SELECT, for a block that
        re-aggregates the view (`_monthly_rollup_block`). Filters and data scope
        always apply to the view-shaped relation, before any rollup, because
        their columns are the view's columns. With none of the three given the
        SQL is exactly what it always was.

        `exclude` names columns the relation carries only so a filter has
        something to narrow on (Task 24b: `channel`, `agent_id`); they are
        dropped from each row before `row_type` sees it, so a block's payload
        is the same with and without them.

        `ok=False` only on a genuine query failure (drifted view, a column
        the live view doesn't have yet, a BigQuery outage) -- `rows == []`
        with `ok=True` is a legitimate empty result, not a failure. Callers
        that don't need the distinction use `_block`, which discards it.

        This emits the exact same `SELECT * FROM <view>` the adapter has
        always run -- byte-identical SQL, so today's callers see no change
        at all.

        It takes **no** `period`/`date_column` and emits no `WHERE`
        predicate, deliberately (Package E final fix, finding M1). It used
        to carry both, plus a `WHERE <date_column> BETWEEN @start AND @end`
        branch, from the abandoned month-grain filtering design. Once the
        period path moved to the day-grain siblings
        (`_day_grain_block_for_period`) the branch lost every caller, and
        the `_whole_calendar_months` guard that stopped it over-counting a
        month-grain view was deleted along with the rest of that design.
        Left in place it was a loaded gun: pointing it at a month-grain
        view (`v_state_trend`, `v_volume_by_type_division`) reintroduces
        the round-2 4x over-count -- a window containing any 1st of a month
        returns that whole month -- with no test failing. Any future
        period-aware block reads a day-grain source through
        `_day_grain_block_for_period`; there is no supported way to filter
        a month-grain view by date, which is the point.
        """
        try:
            relation = source if source is not None else f"`{self._prefix}.{view}`"
            sql = f"SELECT * FROM {relation}"  # noqa: S608
            job_config = None
            fragments: list[str] = []
            params: dict[str, str] = {}
            if filters is not None:
                # `fragment` contains placeholders only; the values are bound.
                # An UnsupportedFilter raised here is a 400 and propagates --
                # a filter the view cannot honour must not degrade to an
                # unfiltered answer under a filtered header.
                fragment, filter_params = filters.predicates_for(view)
                if fragment:
                    fragments.append(fragment)
                    params.update(filter_params)
            # Data scope: ANDed on, regardless of whether the caller passed
            # filters -- a block read without filters is still scoped.
            scope_fragment, scope_params = scope_predicates(view, current_scope())
            if scope_fragment:
                fragments.append(scope_fragment)
                params.update(scope_params)
            if fragments:
                sql = f"{sql} WHERE {' AND '.join(fragments)}"
            if rollup is not None:
                sql = rollup.format(inner=sql)
            if fragments or bound:
                job_config = bigquery.QueryJobConfig(
                    query_parameters=list(bound)
                    + [
                        bigquery.ScalarQueryParameter(name, "STRING", value)
                        for name, value in params.items()
                    ]
                )
            job = self._client.query(sql, job_config=job_config)
            skip = frozenset(exclude)
            return [
                row_type(**{k: v for k, v in dict(r).items() if k not in skip})
                for r in job.result()
            ], True
        except HTTPException:
            raise
        except (
            Exception
        ) as e:  # one bad/drifted view degrades to an empty block, never 500s the page
            _log.error("metrics_view_query_failed", view=view, error=str(e))
            return [], False

    def _block(
        self,
        view: str,
        row_type: Callable[..., _T],
        filters: Any | None = None,
        *,
        exclude: Sequence[str] = (),
    ) -> list[_T]:
        """Rows only, for callers that don't need the ok/failed distinction."""
        rows, _ok = self._query_block(view, row_type, filters, exclude=exclude)
        return rows

    def _day_grain_block_for_period(
        self,
        view: str,
        row_type: Callable[..., _T],
        period: PeriodRange,
        group_columns: tuple[str, ...],
        value_column: str,
        filters: Any | None = None,
        extra_value_columns: tuple[str, ...] = (),
    ) -> tuple[list[_T], bool]:
        """Bucket a day-grain view (columns: `day`, *`group_columns`,
        `value_column`) at `period.granularity`, filtered by named
        parameters. The single mechanism behind all three period-aware
        blocks: `v_volume_daily` (`group_columns=("channel",)`,
        `value_column="volume"`), `v_state_trend_daily`
        (`group_columns=("status", "division")`, `value_column="cases"`)
        and `v_volume_by_type_division_daily`
        (`group_columns=("channel", "case_type", "division")`,
        `value_column="volume"`). Any period shape/granularity is safe
        here -- the source is already day-grain, so there's no whole-month
        alignment requirement the month-grain originals would need.

        Every row gets `bucket` set to the same value as `month` (Package
        E final fix, finding M6). `month` cannot be renamed -- patch
        `0020`'s charts read it as a real "YYYY-MM" on the unfiltered path
        -- so on this path it holds whatever `_BUCKET_FORMAT` produced,
        which for a week period is an ISO key like "2026-W29". `bucket` is
        the granularity-neutral sibling a period-scoped consumer groups by
        without having to know which of those two it is looking at. It was
        previously set only on `VolumeRow`, which is why this method and a
        near-identical `_volume_block_for_period` existed side by side;
        with `bucket` on all three row types the two collapse into one and
        the three blocks are guaranteed to behave identically.
        """
        bucket_format = _BUCKET_FORMAT.get(period.granularity, "%Y-%m")
        group_sql = ", ".join(group_columns)
        # Task 28: a view with several additive measures (the response ranking)
        # sums each one; every existing caller passes none and gets the same SQL.
        value_sql = ", ".join(
            f"SUM({col}) AS {col}" for col in (value_column, *extra_value_columns)
        )
        # Filters narrow the same query the period already scopes -- one pass,
        # not a post-filter, so a filtered week costs no more than a plain one.
        filter_sql = ""
        job_config = self._range_job_config(period)
        if filters is not None:
            fragment, params = filters.predicates_for(view)
            if fragment:
                filter_sql = f" AND {fragment}"
                job_config.query_parameters = list(job_config.query_parameters) + [
                    bigquery.ScalarQueryParameter(name, "STRING", value)
                    for name, value in params.items()
                ]
        # Data scope, as in `_query_block`. Raises (403) before any query runs.
        scope_fragment, scope_params = scope_predicates(view, current_scope())
        if scope_fragment:
            filter_sql = f"{filter_sql} AND {scope_fragment}"
            job_config.query_parameters = list(job_config.query_parameters) + [
                bigquery.ScalarQueryParameter(name, "STRING", value)
                for name, value in scope_params.items()
            ]

        sql = (
            f"SELECT FORMAT_DATE('{bucket_format}', day) AS month, "  # noqa: S608
            f"{group_sql}, {value_sql} "
            f"FROM `{self._prefix}.{view}` "
            f"WHERE day BETWEEN @start AND @end{filter_sql} "
            f"GROUP BY month, {group_sql}"
        )
        try:
            job = self._client.query(sql, job_config=job_config)
            rows: list[_T] = []
            for r in job.result():
                row = dict(r)
                rows.append(row_type(bucket=row["month"], **row))
            return rows, True
        except Exception as e:  # same fail-open contract as _query_block
            _log.error("metrics_view_query_failed", view=view, error=str(e))
            return [], False

    def _dashboard_volume_block(
        self, period: PeriodRange | None
    ) -> tuple[list[VolumeRow], BlockScope]:
        if period is None:
            return self._block("v_volume_by_month_channel", VolumeRow), _UNFILTERED_SCOPE
        rows, ok = self._day_grain_block_for_period(
            "v_volume_daily", VolumeRow, period, ("channel",), "volume"
        )
        status = "ok" if ok else "unavailable"
        # No granularity restriction here (day-grain source), so
        # supported_granularity is never the reason for a non-"ok" status.
        return rows, BlockScope(status=status, period=period, supported_granularity=None)

    def _lifecycle_state_trend_block(
        self, period: PeriodRange | None
    ) -> tuple[list[StateTrendRow], BlockScope]:
        if period is None:
            return self._block("v_state_trend", StateTrendRow), _UNFILTERED_SCOPE
        rows, ok = self._day_grain_block_for_period(
            "v_state_trend_daily", StateTrendRow, period, ("status", "division"), "cases"
        )
        status = "ok" if ok else "unavailable"
        # No granularity restriction here either (day-grain source).
        return rows, BlockScope(status=status, period=period, supported_granularity=None)

    def _volume_by_type_division_block(
        self, period: PeriodRange | None
    ) -> tuple[list[VolumeByTypeDivisionRow], BlockScope]:
        if period is None:
            return (
                self._block("v_volume_by_type_division", VolumeByTypeDivisionRow),
                _UNFILTERED_SCOPE,
            )
        rows, ok = self._day_grain_block_for_period(
            "v_volume_by_type_division_daily",
            VolumeByTypeDivisionRow,
            period,
            ("channel", "case_type", "division"),
            "volume",
        )
        status = "ok" if ok else "unavailable"
        return rows, BlockScope(status=status, period=period, supported_granularity=None)

    def _fetch_sync(self, period: PeriodRange | None = None) -> DashboardMetrics:
        volume_rows, volume_scope = self._dashboard_volume_block(period)
        metrics = DashboardMetrics(
            volume=volume_rows,
            resolution=self._block("v_resolution_split", ResolutionRow),
            csat=self._block("v_csat", CsatRow),
            nps=self._block("v_nps", NpsRow),
            speed=self._block("v_speed_of_response", SpeedRow),
            fallback=self._block("v_fallback_rate", FallbackRow),
            bounce=self._block("v_bounce_rate", BounceRow),
            quality=self._block("v_quality", QualityRow),
        )
        # scopes is deliberately not a constructor kwarg -- see
        # DashboardMetrics.scopes's docstring in query_port.py.
        metrics.attach_scopes(
            {
                "volume": volume_scope,
                "resolution": _UNFILTERED_SCOPE,
                "csat": _UNFILTERED_SCOPE,
                "nps": _UNFILTERED_SCOPE,
                "speed": _UNFILTERED_SCOPE,
                "fallback": _UNFILTERED_SCOPE,
                "bounce": _UNFILTERED_SCOPE,
                "quality": _UNFILTERED_SCOPE,
            }
        )
        return metrics

    async def fetch_dashboard(self, period: PeriodRange | None = None) -> DashboardMetrics:
        return await asyncio.to_thread(self._fetch_sync, period)

    def _fetch_anomalies_sync(self) -> list[AnomalyRow]:
        return self._block("v_channel_anomaly", AnomalyRow)

    async def fetch_anomalies(self) -> list[AnomalyRow]:
        return await asyncio.to_thread(self._fetch_anomalies_sync)

    def _fetch_hourly_anomalies_sync(self) -> tuple[list[HourlyAnomalyRow], bool]:
        # `_query_block`, not `_block`: this view is flag-gated, so "the view is
        # not there yet" is a real and likely state on a tenant that has enabled
        # ANOMALY_HOURLY_ENABLED but not yet re-run `ensure_views`. `_block`
        # would discard the `ok` flag and hand the endpoint an empty list, which
        # renders as "no anomalies" -- a reassurance about an examination that
        # never happened.
        return self._query_block("v_channel_anomaly_hourly", HourlyAnomalyRow)

    async def fetch_hourly_anomalies(self) -> tuple[list[HourlyAnomalyRow], bool]:
        return await asyncio.to_thread(self._fetch_hourly_anomalies_sync)

    def _dated_aggregate_block(self, view, row_type, period, filters=None):
        """A day-keyed aggregate view (`DATED_AGGREGATE_VIEWS`), all-time or
        for one period, one row per group -- the view's own aggregate without
        its day grain (see `windowed_aggregate_sql`).

        A period gives one row per group for the whole window, not one per
        week/month bucket: these measures are rates, averages and quantiles,
        which have no correct sum across buckets, and every consumer (the
        weekly report, the scheduled email, the exports) wants the window's
        figure.
        """
        # Task 24b: the four case-grain aggregates carry `channel`/`agent_id` as
        # extra grouped columns. Keep only the ones this request filters on, so
        # an unfiltered request reads exactly the pre-24b aggregate and a
        # filtered one computes its averages/quantiles over the filtered cases.
        strip: tuple[str, ...] = ()
        kept: tuple[str, ...] = ()
        if view in EXTRA_DIMENSION_VIEWS:
            wanted = {
                FILTER_COLUMNS[name] for name in (filters.active if filters is not None else {})
            }
            strip = tuple(d for d in EXTRA_FILTER_DIMENSIONS if d not in wanted)
            kept = tuple(d for d in EXTRA_FILTER_DIMENSIONS if d in wanted)
        derived = windowed_aggregate_sql(
            self._view_ddl(view), window=period is not None, strip=strip
        )
        bound = self._range_job_config(period).query_parameters if period is not None else ()
        rows, ok = self._query_block(
            view,
            row_type,
            filters,
            source=f"(/* {view} */ {derived})",
            bound=bound,
            exclude=kept,
        )
        if period is None:
            return rows, _all_time_scope(ok)
        return rows, BlockScope(
            status="ok" if ok else "unavailable", period=period, supported_granularity=None
        )

    def _monthly_rollup_block(self, view, row_type, group_columns, value_column, filters=None):
        """An additive day-keyed view summed to months: the all-time read of a
        view whose row type is month-keyed (`month`, groups, a count).

        Returns `(rows, ok)` like `_query_block`, so a caller can tell a
        failed all-time read from an empty one (Task 35 C)."""
        groups = ", ".join(group_columns)
        # Column names are this module's own literals, never request input.
        rollup = (
            f"SELECT FORMAT_DATE('%Y-%m', day) AS month, {groups}, "  # noqa: S608
            f"SUM({value_column}) AS {value_column} "
            f"FROM ({{inner}}) GROUP BY month, {groups}"
        )
        return self._query_block(view, row_type, filters, rollup=rollup)

    def _dated_block(self, view, row_type, period, group_columns, value_column, filters=None):
        """One block of a now-dated view, filtered when a period is given.

        P4: these views gained a `day` column precisely so this is possible.
        Before that they could only answer all-time, which is why the
        endpoints 400'd rather than serve an all-time number under a week
        header. A `SELECT *` of them returns that `day` column (and one row
        per day), which their row types cannot take -- so the aggregate views
        go through `_dated_aggregate_block`, and an additive one is summed to
        months when no period is given.
        """
        if view in DATED_AGGREGATE_VIEWS:
            return self._dated_aggregate_block(view, row_type, period, filters)
        if period is None:
            rows, ok = self._monthly_rollup_block(
                view, row_type, group_columns, value_column, filters
            )
            return rows, _all_time_scope(ok)
        rows, ok = self._day_grain_block_for_period(
            view, row_type, period, group_columns, value_column, filters
        )
        return rows, BlockScope(
            status="ok" if ok else "unavailable",
            period=period,
            supported_granularity=None,
        )

    def _fetch_departments_sync(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> DepartmentsMetrics:
        dept_rows, dept_scope = self._dated_block(
            "v_dept_pic_performance",
            DeptPicRow,
            period,
            ("department", "pic"),
            "cases",
            filters,
        )
        reopen_rows, reopen_scope = self._dated_block(
            "v_reopen_rate",
            ReopenRow,
            period,
            ("dealer", "department", "pic"),
            "reopened",
            filters,
        )
        # v_category_by_vehicle_model has no day column (it is a taxonomy
        # breakdown, not a time series), so it stays unfiltered and SAYS so
        # rather than being quietly served inside a period-labelled response.
        # The view is also split by `case_detail` (P3, for the concern pivot);
        # `cases` is a count, so summing it away is exact.
        category_rows, category_ok = self._query_block(
            "v_category_by_vehicle_model",
            CategoryByVehicleModelRow,
            rollup=(
                "SELECT category, subcategory, vehicle_model, case_type, "
                "SUM(cases) AS cases FROM ({inner}) "
                "GROUP BY category, subcategory, vehicle_model, case_type "
                "ORDER BY cases DESC"
            ),
        )
        metrics = DepartmentsMetrics(
            dept_pic=dept_rows,
            reopen=reopen_rows,
            category_by_vehicle_model=category_rows,
        )
        metrics.attach_scopes(
            {
                "dept_pic": dept_scope,
                "reopen": reopen_scope,
                # Task 35 C: unfiltered when read, unavailable when it failed.
                "category_by_vehicle_model": _all_time_scope(category_ok),
            }
        )
        return metrics

    async def fetch_departments(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> DepartmentsMetrics:
        return await asyncio.to_thread(self._fetch_departments_sync, period, filters)

    def _fetch_callcenter_sync(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> CallCentreMetrics:
        """Every callcenter view but two gained a `day` column in P4, so those
        five blocks are genuinely period-scoped rather than all-time figures
        under a week header. `complaint_types` and `peak_hours` have no date
        and say so (`unfiltered`) -- they used to be left out of the period
        path altogether, which raised building CallCentreMetrics and 500'd
        `/metrics/callcenter?from=...` and the weekly report's call-centre
        section."""
        dated = {
            "sla": ("v_sla_achievement", SlaAchievementRow),
            "tasks_per_agent": ("v_tasks_per_agent", TasksPerAgentRow),
            "first_response": ("v_first_response_by_channel", FirstResponseRow),
            "resolution_time": ("v_resolution_time", ResolutionTimeRow),
            "nps_by_agent": ("v_nps_by_agent", NpsByAgentRow),
        }
        rows: dict[str, Any] = {}
        scopes: dict[str, BlockScope] = {}
        for name, (view, row_type) in dated.items():
            rows[name], scopes[name] = self._dated_aggregate_block(view, row_type, period, filters)
        complaint_types_scope = _UNFILTERED_SCOPE
        if getattr(self._settings, "complaint_ranking_enabled", False):
            # Task 32 (RFP 4.70): complaint cases only, from the day-grain
            # complaint view summed over all time -- the same row shape and
            # the same all-time reading the Departments page labels it with,
            # so the page needs no change. Unfiltered like the block it
            # replaces (this route is `unscoped_only`).
            rows["complaint_types"], ok = self._query_block(
                COMPLAINT_RANKING_VIEW,
                ComplaintTypeRow,
                rollup=(
                    "SELECT category, subcategory, division, SUM(cases) AS cases, "
                    "SAFE_DIVIDE(SUM(cases), SUM(SUM(cases)) OVER ()) AS share_pct "
                    "FROM ({inner}) GROUP BY category, subcategory, division "
                    "ORDER BY cases DESC"
                ),
            )
            if not ok:
                complaint_types_scope = BlockScope(
                    status="unavailable", period=None, supported_granularity=None
                )
        else:
            rows["complaint_types"] = self._block("v_complaint_type_ranking", ComplaintTypeRow)
        rows["peak_hours"] = self._block("v_peak_hours", PeakHourRow)
        metrics = CallCentreMetrics(**rows)
        if period is not None:
            scopes["complaint_types"] = complaint_types_scope
            scopes["peak_hours"] = _UNFILTERED_SCOPE
            metrics.attach_scopes(scopes)
        return metrics

    async def fetch_callcenter(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> CallCentreMetrics:
        return await asyncio.to_thread(self._fetch_callcenter_sync, period, filters)

    def _lifecycle_cases_block(
        self, period: PeriodRange | None
    ) -> tuple[list[CaseLifecycleRow], BlockScope]:
        """`v_case_lifecycle` is a row-per-case view -- an unfiltered
        `SELECT *` over every case the tenant has ever had, with no
        aggregate grain and no period-filterable sibling.

        With a period supplied the query is **skipped entirely** (Package
        E final fix, finding I5): `insights_router.py`'s `/metrics/lifecycle`
        fans out to a current and a previous leg, so every week change on
        the Weekly Report page was triggering two full scans of this view
        and serialising the whole all-time case list into the JSON twice
        -- for a page that reads only `state_trend` from this endpoint and
        gets its per-case detail from live Chatwoot via patch `0044`'s
        `fetchAllCases`. That is exactly the cost the plan's "no
        full-table scan per page load" constraint targets.

        Skipped on **both** legs, not just `previous`: all-time case rows
        under a "17-23 July" header are the mislabelling `BlockScope`
        exists to prevent, and halving a cost that shouldn't be paid at
        all is not a fix. The scope reported is
        `"unsupported_granularity"` -- the accurate one. It is not
        `"unavailable"` (nothing failed) and not `"unfiltered"` (that
        would claim all-time rows are present when the list is empty);
        it says the view cannot be period-filtered, which is the truth,
        and it is the status Task 4's UI already has a code path for.

        The no-period path is untouched: same `SELECT *`, same
        `"unfiltered"` scope, byte-identical payload. That is the path
        patches `0020`/`0034`'s Case Lifecycle report reads, and it is the
        only consumer of this block anywhere in the repo.
        """
        if period is None:
            return self._block("v_case_lifecycle", CaseLifecycleRow), _UNFILTERED_SCOPE
        return [], BlockScope(
            status="unsupported_granularity", period=period, supported_granularity=None
        )

    def _fetch_lifecycle_sync(self, period: PeriodRange | None = None) -> LifecycleMetrics:
        cases_rows, cases_scope = self._lifecycle_cases_block(period)
        state_trend_rows, state_trend_scope = self._lifecycle_state_trend_block(period)
        metrics = LifecycleMetrics(cases=cases_rows, state_trend=state_trend_rows)
        metrics.attach_scopes({"cases": cases_scope, "state_trend": state_trend_scope})
        return metrics

    async def fetch_lifecycle(self, period: PeriodRange | None = None) -> LifecycleMetrics:
        return await asyncio.to_thread(self._fetch_lifecycle_sync, period)

    def _fetch_dealer_escalation_sync(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> DealerEscalationMetrics:
        # NOTE the period here filters on `dealer_escalated_at`, not
        # `created_at` -- see v_dealer_escalation in bigquery_schema.py. A case
        # created in May and escalated in June is a JUNE row.
        by_dealer, dealer_scope = self._dated_block(
            "v_dealer_escalation",
            DealerEscalationRow,
            period,
            ("dealer",),
            "cases_escalated",
            filters,
        )
        metrics = DealerEscalationMetrics(
            by_dealer=by_dealer,
            slowest_cases=self._block("v_dealer_escalation_slowest_cases", DealerSlowCaseRow),
        )
        metrics.attach_scopes(
            {
                "by_dealer": dealer_scope,
                # A worst-offenders list is a ranking, not a time series.
                "slowest_cases": _UNFILTERED_SCOPE,
            }
        )
        return metrics

    async def fetch_dealer_escalation(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> DealerEscalationMetrics:
        return await asyncio.to_thread(self._fetch_dealer_escalation_sync, period, filters)

    def _fetch_concern_pivot_sync(
        self,
        period: PeriodRange | None = None,
        filters: Any | None = None,
        case_type: str | None = None,
    ) -> ConcernPivotMetrics:
        group = ("case_type", "division", "category", "subcategory", "vehicle_model")
        if period is None:
            # All-time: the day-keyed view summed over every day.
            rows, ok = self._query_block(
                "v_concern_model_pivot",
                ConcernModelRow,
                filters,
                rollup=(
                    f"SELECT {', '.join(group)}, SUM(count) AS count "
                    f"FROM ({{inner}}) GROUP BY {', '.join(group)}"
                ),
            )
            scope = (
                _UNFILTERED_SCOPE
                if ok
                else BlockScope(status="unavailable", period=None, supported_granularity=None)
            )
        else:
            rows, ok = self._day_grain_block_for_period(
                "v_concern_model_pivot", ConcernModelRow, period, group, "count", filters
            )
            scope = BlockScope(
                status="ok" if ok else "unavailable", period=period, supported_granularity=None
            )
        # One cell per (division, category, subcategory, vehicle_model): the
        # period read returns one row per bucket (and per case type), so sum.
        wanted = _case_type_prefixes(case_type)
        cells: dict[tuple[Any, ...], int] = {}
        for r in rows:
            if wanted is not None and not (r.case_type or "").lower().startswith(wanted):
                continue
            key = (r.division, r.category, r.subcategory, r.vehicle_model)
            cells[key] = cells.get(key, 0) + int(r.count)
        metrics = ConcernPivotMetrics(rows=[ConcernPivotRow(*k, count=v) for k, v in cells.items()])
        metrics.attach_scopes({"rows": scope})
        return metrics

    async def fetch_concern_pivot(
        self,
        period: PeriodRange | None = None,
        filters: Any | None = None,
        case_type: str | None = None,
    ) -> ConcernPivotMetrics:
        """Case counts by division > category > subcategory x vehicle model.

        `case_type` matches case-insensitively by prefix, because the taxonomy
        emits "Inquiry", "Complaint" and "Compliment & Feedback" and the fork's
        `isInquiryType` is tolerant of spelling: `inquir`/`enquir` is Inquiry,
        `complain` is Complaint. An unrecognised value matches by its own
        lower-cased prefix. `vehicle_model` is the conversation's
        `vehicle_model` custom attribute (mapping.py).
        """
        return await asyncio.to_thread(self._fetch_concern_pivot_sync, period, filters, case_type)

    def _fetch_case_state_trend_sync(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> CaseStateTrendMetrics:
        group = ("case_state", "escalated_to", "division")
        if period is None:
            # All-time: bucketed by calendar month from the day-grain view.
            rows, ok = self._query_block(
                "v_case_state_trend",
                CaseStateTrendRow,
                filters,
                rollup=(
                    f"SELECT FORMAT_DATE('%Y-%m', day) AS month, {', '.join(group)}, "
                    f"SUM(cases) AS cases FROM ({{inner}}) "
                    f"GROUP BY month, {', '.join(group)}"
                ),
            )
            scope = (
                _UNFILTERED_SCOPE
                if ok
                else BlockScope(status="unavailable", period=None, supported_granularity=None)
            )
        else:
            rows, ok = self._day_grain_block_for_period(
                "v_case_state_trend", CaseStateTrendRow, period, group, "cases", filters
            )
            scope = BlockScope(
                status="ok" if ok else "unavailable", period=period, supported_granularity=None
            )
        metrics = CaseStateTrendMetrics(rows=rows)
        metrics.attach_scopes({"rows": scope})
        return metrics

    async def fetch_case_state_trend(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> CaseStateTrendMetrics:
        """Cases per bucket by state (incl. `temp_closed`), escalated_to
        (dealer | hq | none) and division. One row per (bucket, state,
        escalated_to, division): every division is kept."""
        return await asyncio.to_thread(self._fetch_case_state_trend_sync, period, filters)

    def _fetch_escalation_response_sync(
        self,
        period: PeriodRange | None = None,
        filters: Any | None = None,
        case_type: str | None = None,
    ) -> EscalationResponseMetrics:
        group = ("case_type", "target_type", "target")
        measures = (
            "notified",
            "reply_measured",
            "replied_on_time",
            "resolved",
            "resolution_hours_sum",
            "resolution_timed",
        )
        if period is None:
            # All-time: the day-keyed view summed over every day.
            rows, ok = self._query_block(
                "v_escalation_response",
                EscalationResponseBucket,
                filters,
                rollup=(
                    f"SELECT {', '.join(group)}, "  # noqa: S608
                    + ", ".join(f"SUM({m}) AS {m}" for m in measures)
                    + f" FROM ({{inner}}) GROUP BY {', '.join(group)}"
                ),
            )
            scope = (
                _UNFILTERED_SCOPE
                if ok
                else BlockScope(status="unavailable", period=None, supported_granularity=None)
            )
        else:
            rows, ok = self._day_grain_block_for_period(
                "v_escalation_response",
                EscalationResponseBucket,
                period,
                group,
                measures[0],
                filters,
                extra_value_columns=measures[1:],
            )
            scope = BlockScope(
                status="ok" if ok else "unavailable", period=period, supported_granularity=None
            )
        wanted = _case_type_prefixes(case_type)
        sums: dict[tuple[str, str], list[float]] = {}
        for r in rows:
            if wanted is not None and not (r.case_type or "").lower().startswith(wanted):
                continue
            acc = sums.setdefault((r.target_type, r.target), [0, 0, 0, 0, 0.0, 0])
            acc[0] += int(r.notified)
            acc[1] += int(r.reply_measured)
            acc[2] += int(r.replied_on_time)
            acc[3] += int(r.resolved)
            acc[4] += float(r.resolution_hours_sum or 0.0)
            acc[5] += int(r.resolution_timed)

        def _rate(num: float, den: float) -> float | None:
            # Never 0 for "no denominator": 0 would read as "answered nobody".
            return num / den if den else None

        built = [
            (
                ttype,
                target,
                int(n),
                int(on_time),
                # The on-time rate is over the targets whose outcome is known.
                _rate(on_time, measured),
                int(resolved),
                _rate(resolved, n),
                _rate(hours, timed),
                int(measured),
            )
            for (ttype, target), (n, measured, on_time, resolved, hours, timed) in sums.items()
        ]
        # A row measured on fewer replies than the minimum sample is shown but
        # ranked after every qualifying row of its type (a 1-of-1 must not beat
        # a 38-of-40); within each group: rate descending, then volume
        # descending, a null rate last.
        floor = int(self._settings.escalation_ranking_min_measured)
        built.sort(
            key=lambda b: (b[0], b[8] < floor, b[4] is None, -(b[4] or 0.0), -b[2], b[1])
        )
        ranks: dict[str, int] = {}
        out: list[EscalationResponseRow] = []
        for ttype, target, n, on_time, rate, resolved, res_rate, avg_hours, measured in built:
            ranks[ttype] = ranks.get(ttype, 0) + 1
            out.append(
                EscalationResponseRow(
                    ttype,
                    target,
                    n,
                    on_time,
                    rate,
                    resolved,
                    res_rate,
                    avg_hours,
                    ranks[ttype],
                    measured,
                    measured < floor,
                )
            )
        metrics = EscalationResponseMetrics(rows=out)
        metrics.attach_scopes({"rows": scope})
        return metrics

    async def fetch_escalation_response(
        self,
        period: PeriodRange | None = None,
        filters: Any | None = None,
        case_type: str | None = None,
    ) -> EscalationResponseMetrics:
        """Dealers and departments ranked by how often they answered an
        escalation within 2 working hours (RFP 4.59, C1-9/10).

        `on_time_rate` is `replied_on_time / reply_measured`: only targets whose
        outcome is known count (a window still open, a tenant with reply
        tracking off and a label-only target are unmeasured, not misses). The
        reply is attributed per target (`escalation_replied_targets`, stamped by
        the agent when the verified sender belongs to exactly one notified
        target). Re-arming an escalation (the `escalate` label removed) clears
        its notified stamp and targets record, and every sync is a full reload,
        so a re-armed case drops out of past periods on the next sync.

        Known limits, all in the safe direction: a target re-escalated after it
        was notified is not re-measured (its first notified time stands);
        label-only targets (no targets record) count in `notified`, volume and
        resolution, but never in the on-time rate; reply tracking is read from
        today's `ESCALATION_REPLY_LINKING_ENABLED`, not per period: every sync
        re-decides every case by the flag as it is now. Rows measured on fewer than `ESCALATION_RANKING_MIN_MEASURED`
        replies rank after the qualifying rows and carry `low_sample: true`.

        Ranking: `on_time_rate` descending, then `notified` descending, null
        rates last; `rank` is 1-based within each `target_type` and ties are
        broken by target name so the order is stable. `case_type` matches by
        prefix like the concern pivot. The reply stamp is case-level (the first
        real answer from any dealer/PIC), so on a multi-target case it counts
        for every target notified before it.
        """
        return await asyncio.to_thread(
            self._fetch_escalation_response_sync, period, filters, case_type
        )

    def _fetch_csat_by_agent_sync(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> CsatByAgentMetrics:
        view = CSAT_BY_AGENT_VIEW
        # The view is one row per (day, agent, channel). Its additive counts
        # sum across days; its daily average does not, so it is re-weighted by
        # that day's respondents into a score sum. Its own per-day rank is
        # meaningless for a window and is recomputed below.
        rollup = (
            "SELECT agent_id, channel, SUM(cases) AS cases, "
            "SUM(respondents) AS respondents, SUM(satisfied) AS satisfied, "
            "SUM(avg_score * respondents) AS score_sum "
            "FROM ({inner}) GROUP BY agent_id, channel"
        )
        if period is None:
            rows, ok = self._query_block(view, CsatByAgentBucket, filters, rollup=rollup)
            scope = (
                _UNFILTERED_SCOPE
                if ok
                else BlockScope(status="unavailable", period=None, supported_granularity=None)
            )
        else:
            rows, ok = self._query_block(
                view,
                CsatByAgentBucket,
                filters,
                source=(
                    f"(SELECT * FROM `{self._prefix}.{view}` "  # noqa: S608
                    "WHERE day BETWEEN @start AND @end)"
                ),
                bound=self._range_job_config(period).query_parameters,
                rollup=rollup,
            )
            scope = BlockScope(
                status="ok" if ok else "unavailable", period=period, supported_granularity=None
            )
        floor = int(self._settings.csat_ranking_min_samples)

        def _rate(num: float | None, den: int) -> float | None:
            # None, never 0, for "no ratings": 0 would read as the worst score.
            return float(num) / den if den and num is not None else None

        built = [
            CsatByAgentRow(
                agent_id=str(b.agent_id),
                channel=str(b.channel),
                cases=int(b.cases or 0),
                responses=int(b.respondents or 0),
                avg_score=_rate(b.score_sum, int(b.respondents or 0)),
                satisfied=int(b.satisfied or 0),
                satisfied_rate=_rate(b.satisfied, int(b.respondents or 0)),
                is_rankable=int(b.respondents or 0) >= floor and int(b.respondents or 0) > 0,
                rank_in_channel=None,
            )
            for b in rows
        ]
        # Per channel: the rankable rows first, then the unranked ones; within
        # each group by average (best first), then by responses, then agent id.
        # Only rankable rows get a rank, and ties on the average share it
        # (like the view's RANK()).
        built.sort(
            key=lambda r: (
                r.channel,
                not r.is_rankable,
                -(r.avg_score or 0.0),
                -r.responses,
                r.agent_id,
            )
        )
        out: list[CsatByAgentRow] = []
        position: dict[str, int] = {}
        last: dict[str, tuple[float | None, int]] = {}
        for r in built:
            if not r.is_rankable:
                out.append(r)
                continue
            position[r.channel] = position.get(r.channel, 0) + 1
            prev = last.get(r.channel)
            rank = prev[1] if prev is not None and prev[0] == r.avg_score else position[r.channel]
            last[r.channel] = (r.avg_score, rank)
            out.append(dataclasses.replace(r, rank_in_channel=rank))
        metrics = CsatByAgentMetrics(rows=out, ranking_min_samples=floor)
        metrics.attach_scopes({"rows": scope})
        return metrics

    async def fetch_csat_by_agent(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> CsatByAgentMetrics:
        """Per-agent CSAT from `v_csat_by_agent` (flag `csat_by_agent_enabled`).

        Every row carries its responses next to its average, and an agent below
        `csat_ranking_min_samples` is listed but not ranked (`is_rankable`
        false, `rank_in_channel` None) -- the same rule the view applies per
        day, applied here over the whole window. `agent_id` is the agent the
        score is attributed to (mapping.py: the `csat_agent_<id>` tag when the
        survey stamped one, else the assignee). Filterable by agent and channel
        only; the view has no dealer or department, so it cannot be scoped.
        """
        return await asyncio.to_thread(self._fetch_csat_by_agent_sync, period, filters)

    def _fetch_sla_buckets_sync(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> SlaBucketMetrics:
        rows, scope = self._dated_block(
            "v_resolution_sla_buckets",
            SlaBucketRow,
            period,
            ("case_type", "bucket_label"),
            "cases",
            filters,
        )
        metrics = SlaBucketMetrics(buckets=rows)
        metrics.attach_scopes({"buckets": scope})
        return metrics

    async def fetch_sla_buckets(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> SlaBucketMetrics:
        return await asyncio.to_thread(self._fetch_sla_buckets_sync, period, filters)

    def _fetch_case_aging_sync(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> CaseAgingMetrics:
        # Row-per-case, not an aggregate: filtered by date directly rather
        # than re-bucketed, since there is nothing to re-aggregate.
        # `channel`/`agent_id` ride on the view only for the filter bar (Task 24b);
        # the payload keeps its pre-24b shape.
        rows, ok = self._query_block(
            "v_case_aging", CaseAgingRow, filters, exclude=tuple(EXTRA_FILTER_DIMENSIONS)
        )
        scope = _UNFILTERED_SCOPE
        if not ok:
            # A failed read is `unavailable`, not an empty block under an "ok"
            # badge: the scorecard's WIP count must be no_data, never 0.
            scope = BlockScope(status="unavailable", period=period, supported_granularity=None)
        elif period is not None:
            rows = [r for r in rows if _in_period(getattr(r, "day", None), period)]
            scope = BlockScope(status="ok", period=period, supported_granularity=None)
        metrics = CaseAgingMetrics(cases=rows)
        metrics.attach_scopes({"cases": scope})
        return metrics

    async def fetch_case_aging(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> CaseAgingMetrics:
        return await asyncio.to_thread(self._fetch_case_aging_sync, period, filters)

    def _fetch_volume_by_type_division_sync(
        self, period: PeriodRange | None = None
    ) -> VolumeByTypeDivisionMetrics:
        rows, scope = self._volume_by_type_division_block(period)
        metrics = VolumeByTypeDivisionMetrics(volume=rows)
        metrics.attach_scopes({"volume": scope})
        return metrics

    async def fetch_volume_by_type_division(
        self, period: PeriodRange | None = None
    ) -> VolumeByTypeDivisionMetrics:
        return await asyncio.to_thread(self._fetch_volume_by_type_division_sync, period)

    def _fetch_after_hours_sync(self, period: PeriodRange | None = None) -> AfterHoursMetrics:
        """P1: after-hours arrival volume, and first-response speed split by it.

        The two blocks report different scopes on purpose. `v_volume_after_hours`
        carries a `day` column and is period-capable; the first-response split
        is month-grain only, so under a period it reports `unsupported_granularity`
        rather than quietly serving an all-time answer inside a period-labelled
        response -- the failure this module's docstring exists to prevent.
        """
        if period is None:
            volume_rows, ok = self._monthly_rollup_block(
                "v_volume_after_hours",
                AfterHoursVolumeRow,
                ("channel", "arrival_window"),
                "volume",
            )
            volume_scope = _all_time_scope(ok)
        else:
            volume_rows, ok = self._day_grain_block_for_period(
                "v_volume_after_hours",
                AfterHoursVolumeRow,
                period,
                ("channel", "arrival_window"),
                "volume",
            )
            volume_scope = BlockScope(
                status="ok" if ok else "unavailable",
                period=period,
                supported_granularity=None,
            )

        first_response_rows = self._block(
            "v_first_response_by_hours_split", AfterHoursFirstResponseRow
        )
        first_response_scope = (
            _UNFILTERED_SCOPE
            if period is None
            else BlockScope(
                status="unsupported_granularity",
                period=period,
                supported_granularity="month",
            )
        )

        metrics = AfterHoursMetrics(volume=volume_rows, first_response=first_response_rows)
        metrics.attach_scopes({"volume": volume_scope, "first_response": first_response_scope})
        return metrics

    async def fetch_after_hours(self, period: PeriodRange | None = None) -> AfterHoursMetrics:
        return await asyncio.to_thread(self._fetch_after_hours_sync, period)

    def _fetch_by_tag_sync(
        self, period: PeriodRange | None = None, tag: str | None = None
    ) -> TagVolumeMetrics:
        rows, scope = self._dated_block(
            "v_volume_by_tag", TagVolumeRow, period, ("tag", "channel"), "cases"
        )
        if tag is not None:
            # Filtered in Python rather than SQL: the value comes from a query
            # string, and the block helper's parameter list is fixed. An empty
            # result is an empty list, never a 404 -- "no cases carried this
            # tag" is an answer, not a missing resource.
            rows = [r for r in rows if getattr(r, "tag", None) == tag]
        metrics = TagVolumeMetrics(by_tag=rows)
        metrics.attach_scopes({"by_tag": scope})
        return metrics

    async def fetch_by_tag(
        self, period: PeriodRange | None = None, tag: str | None = None
    ) -> TagVolumeMetrics:
        return await asyncio.to_thread(self._fetch_by_tag_sync, period, tag)

    def _fetch_ai_performance_sync(self, period: PeriodRange | None = None) -> AiPerformanceMetrics:
        """Wave 2 task 27: the eight AI performance reports, one block per view.

        Plain dict rows, `SELECT *`, filtered by `day BETWEEN @start AND @end`
        when a period is given (every AI view exposes a `day` column; the root
        cause view's `day` is the Monday of the week, so a week bucket is
        included when its Monday is in range). Not bucketed or summed here:
        unlike the volume blocks, each view carries its own rates and
        denominators, and re-summing a rate would be wrong. A failed view is
        `unavailable` -- distinct from an empty `ok` block -- so a drifted view
        never reads as "no AI activity".
        """
        # Raw SELECTs below bypass `_query_block`, and no AI view carries a
        # dealer/department column: refuse rather than serve unscoped.
        require_unrestricted(current_scope(), "The AI performance report")
        blocks: dict[str, list[dict]] = {}
        scopes: dict[str, BlockScope] = {}
        views = dict(AI_PERFORMANCE_VIEWS)
        if getattr(self._settings, "ai_handoff_reason_report_enabled", False):
            # Task 33: the AI's own stamped reason, same row shape (plus
            # channel and the raw code), replaces the subcategory proxy.
            views["escalation_reasons"] = AI_HANDOFF_REASONS_VIEW
        if getattr(self._settings, "complaint_root_cause_enabled", False):
            # Task 32 (RFP 4.56-7): complaint cases only, same row shape plus
            # the case_detail breakdown; still the week-overlap window below.
            views["root_cause"] = COMPLAINT_ROOT_CAUSE_VIEW
        for key, view in views.items():
            sql = f"SELECT * FROM `{self._prefix}.{view}`"  # noqa: S608
            config = None
            if period is not None:
                if key == "root_cause":
                    # `day` is the week's Monday: keep every week that
                    # OVERLAPS the range (week end >= start), so a mid-week
                    # range still shows its week.
                    sql += " WHERE DATE_ADD(day, INTERVAL 6 DAY) >= @start AND day <= @end"
                else:
                    sql += " WHERE day BETWEEN @start AND @end"
                config = self._range_job_config(period)
            try:
                rows = [
                    _jsonable_row(dict(r))
                    for r in self._client.query(sql, job_config=config).result()
                ]
                scopes[key] = (
                    _UNFILTERED_SCOPE
                    if period is None
                    else BlockScope(status="ok", period=period, supported_granularity=None)
                )
            except Exception as e:  # one drifted view degrades to unavailable, never 500s
                _log.error("metrics_view_query_failed", view=view, error=str(e))
                rows = []
                scopes[key] = BlockScope(
                    status="unavailable", period=period, supported_granularity=None
                )
            if key == "root_cause":
                rows.sort(key=lambda r: r.get("cases") or 0, reverse=True)
            blocks[key] = rows
        metrics = AiPerformanceMetrics(blocks=blocks)
        metrics.attach_scopes(scopes)
        return metrics

    async def fetch_ai_performance(self, period: PeriodRange | None = None) -> AiPerformanceMetrics:
        return await asyncio.to_thread(self._fetch_ai_performance_sync, period)

    def _windowed_block(
        self,
        view: str,
        row_type: Callable[..., _T],
        period: PeriodRange | None,
        filters: Any | None,
        rollup: str,
    ) -> tuple[list[_T], BlockScope]:
        """A day-grain view summed over the window by `rollup` -- the
        csat-by-agent shape: filters and scope on the view's own columns, the
        window as bound `@start`/`@end`, `unavailable` on a failed read."""
        if period is None:
            rows, ok = self._query_block(view, row_type, filters, rollup=rollup)
            return rows, (
                _UNFILTERED_SCOPE
                if ok
                else BlockScope(status="unavailable", period=None, supported_granularity=None)
            )
        rows, ok = self._query_block(
            view,
            row_type,
            filters,
            source=(
                f"(SELECT * FROM `{self._prefix}.{view}` "  # noqa: S608
                "WHERE day BETWEEN @start AND @end)"
            ),
            bound=self._range_job_config(period).query_parameters,
            rollup=rollup,
        )
        return rows, BlockScope(
            status="ok" if ok else "unavailable", period=period, supported_granularity=None
        )

    def _fetch_complaint_ranking_sync(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> ComplaintRankingMetrics:
        ranking, ranking_scope = self._windowed_block(
            COMPLAINT_RANKING_VIEW,
            ComplaintRankingBucket,
            period,
            filters,
            "SELECT division, category, subcategory, SUM(cases) AS cases "
            "FROM ({inner}) GROUP BY division, category, subcategory",
        )
        hours, hours_scope = self._windowed_block(
            COMPLAINT_PEAK_HOURS_VIEW,
            ComplaintPeakHourBucket,
            period,
            filters,
            "SELECT day_of_week, hour_of_day, SUM(cases) AS volume "
            "FROM ({inner}) GROUP BY day_of_week, hour_of_day",
        )
        rows, total = _ranked_complaints(ranking)
        metrics = ComplaintRankingMetrics(
            ranking=rows,
            peak_hours=_peak_hour_rows(hours),
            # A failed read counted nothing: None, never 0.
            complaints=None if ranking_scope.status == "unavailable" else total,
            timezone=KL_TIMEZONE,
        )
        metrics.attach_scopes({"ranking": ranking_scope, "peak_hours": hours_scope})
        return metrics

    async def fetch_complaint_ranking(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> ComplaintRankingMetrics:
        """Task 32 (RFP 4.70): complaint cases only, ranked by concern
        (division > category > subcategory), and complaint volume by Kuala
        Lumpur day of week and hour, busiest first. Both blocks are summed over
        the window from day-grain views (KL days), filterable by channel and
        dealer, and read through the scope-aware helpers. A failed block is
        `unavailable`, never an empty `ok`."""
        return await asyncio.to_thread(self._fetch_complaint_ranking_sync, period, filters)

    def _fetch_response_attainment_sync(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> ResponseAttainmentMetrics:
        buckets, scope = self._windowed_block(
            RESPONSE_ATTAINMENT_VIEW,
            ResponseAttainmentBucket,
            period,
            filters,
            "SELECT channel, MAX(target_minutes) AS target_minutes, "
            "SUM(cases) AS cases, SUM(responded) AS responded, SUM(met) AS met, "
            "SUM(overdue) AS overdue, SUM(in_flight) AS in_flight, "
            "SUM(closed_unanswered) AS closed_unanswered "
            "FROM ({inner}) GROUP BY channel",
        )
        metrics = ResponseAttainmentMetrics(
            rows=sorted((_attainment_row(b) for b in buckets), key=lambda r: str(r.channel)),
            clock=(
                "working"
                if getattr(self._settings, "sla_working_hours_enabled", False)
                else "calendar"
            ),
            timezone=KL_TIMEZONE,
            basis=RESPONSE_ATTAINMENT_BASIS,
        )
        metrics.attach_scopes({"rows": scope})
        return metrics

    async def fetch_response_attainment(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> ResponseAttainmentMetrics:
        """Task 32 (RFP 4.65, C1-S8): per channel, of the cases whose first
        response is due (answered, or unanswered past the target), the share
        answered within the channel's target. The targets are the SLA engine's
        SLA_ACK_MINUTES_BY_CHANNEL_JSON, baked into the view when it is
        created; a channel with none has `target_minutes`, `met`, `overdue`,
        `in_flight`, `closed_unanswered` and `attainment` all None. The
        target-gated sums over a target-less channel stay NULL in BigQuery, so
        "no target" survives the rollup. See RESPONSE_ATTAINMENT_BASIS for the
        wall-clock age."""
        return await asyncio.to_thread(self._fetch_response_attainment_sync, period, filters)

    def _fetch_call_qa_sync(self, period: PeriodRange | None = None) -> CallQaMetrics:
        rows, scope = self._windowed_block(
            "v_call_qa",
            CallQaRow,
            period,
            None,
            "SELECT COALESCE(SUM(calls_reviewed), 0) AS calls_reviewed, "
            "COALESCE(SUM(calls_scored), 0) AS calls_scored, "
            "SAFE_DIVIDE(SUM(avg_call_qa_percentage * calls_scored), SUM(calls_scored)) "
            "AS avg_call_qa_percentage FROM ({inner})",
        )
        metrics = CallQaMetrics(rows=rows)
        metrics.attach_scopes({"rows": scope})
        return metrics

    async def fetch_call_qa(self, period: PeriodRange | None = None) -> CallQaMetrics:
        return await asyncio.to_thread(self._fetch_call_qa_sync, period)

    def _fetch_ai_escalation_reasons_sync(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> AiEscalationReasonsMetrics:
        buckets, scope = self._windowed_block(
            AI_HANDOFF_REASONS_VIEW,
            AiEscalationReasonBucket,
            period,
            filters,
            "SELECT handoff_reason_code, handoff_reason, SUM(cases) AS cases "
            "FROM ({inner}) GROUP BY handoff_reason_code, handoff_reason",
        )
        total = sum(int(b.cases or 0) for b in buckets)
        rows = sorted(
            (
                AiEscalationReasonRow(
                    handoff_reason_code=str(b.handoff_reason_code),
                    handoff_reason=str(b.handoff_reason),
                    cases=int(b.cases or 0),
                    share_of_handoffs=int(b.cases or 0) / total if total else None,
                )
                for b in buckets
            ),
            key=lambda r: (-r.cases, r.handoff_reason_code),
        )
        metrics = AiEscalationReasonsMetrics(
            rows=rows, handoffs=total, basis=AI_HANDOFF_REASON_STAMPED_BASIS
        )
        metrics.attach_scopes({"rows": scope})
        return metrics

    async def fetch_ai_escalation_reasons(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> AiEscalationReasonsMetrics:
        """AI handoffs by the AI's own stamped reason (Task 33, RFP 4.56-4),
        from `v_ai_handoff_reasons` (flag `ai_handoff_reason_report_enabled`).
        Filterable by channel only; the view has no dealer, department or
        agent, so it cannot be scoped."""
        return await asyncio.to_thread(self._fetch_ai_escalation_reasons_sync, period, filters)

    def _fetch_ai_draft_accuracy_sync(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> AiDraftAccuracyMetrics:
        buckets, scope = self._windowed_block(
            AI_DRAFT_ACCURACY_VIEW,
            AiDraftAccuracyBucket,
            period,
            filters,
            "SELECT draft_outcome, SUM(drafts) AS drafts, "
            "SUM(not_reopened) AS not_reopened, SUM(reopened) AS reopened, "
            "SUM(scored) AS scored, SUM(similarity_sum) AS similarity_sum "
            "FROM ({inner}) GROUP BY draft_outcome",
        )
        if scope.status == "unavailable":
            metrics = AiDraftAccuracyMetrics(rows=[], drafts=0, basis=AI_DRAFT_ACCURACY_BASIS)
            metrics.attach_scopes({"rows": scope})
            return metrics
        by_outcome = {str(b.draft_outcome): b for b in buckets}
        total = sum(int(b.drafts or 0) for b in buckets)

        def _rate(num: float | None, den: int) -> float | None:
            return float(num) / den if den and num is not None else None

        rows = []
        for outcome in AI_DRAFT_OUTCOMES:
            b = by_outcome.get(outcome)
            drafts = int(b.drafts or 0) if b else 0
            rows.append(
                AiDraftAccuracyRow(
                    draft_outcome=outcome,
                    drafts=drafts,
                    share_of_drafts=_rate(drafts, total),
                    not_reopened=int(b.not_reopened or 0) if b else 0,
                    reopened=int(b.reopened or 0) if b else 0,
                    not_reopened_rate=_rate(b.not_reopened, drafts) if b else None,
                    avg_similarity=_rate(b.similarity_sum, int(b.scored or 0)) if b else None,
                )
            )
        metrics = AiDraftAccuracyMetrics(rows=rows, drafts=total, basis=AI_DRAFT_ACCURACY_BASIS)
        metrics.attach_scopes({"rows": scope})
        return metrics

    async def fetch_ai_draft_accuracy(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> AiDraftAccuracyMetrics:
        """Suggest-mode draft acceptance (Task 33, RFP 4.56-5) from
        `v_ai_draft_accuracy` (flag `ai_draft_accuracy_report_enabled`): one
        row per outcome (as_is / edited / discarded), each with its share of
        all drafts, how many of those cases were not reopened, and the average
        similarity. Filterable by agent and channel; not scopable."""
        return await asyncio.to_thread(self._fetch_ai_draft_accuracy_sync, period, filters)

    def _fetch_ai_kb_gaps_sync(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> KbGapsMetrics:
        min_agents = max(1, int(getattr(self._settings, "kb_gap_min_agents", 3)))
        # The view is one row per (day, query, agent); DISTINCT agents are only
        # countable over the window, so the gap rule is applied here, once,
        # with the minimum bound -- and re-checked on the rows below so a
        # drifted view can never widen what counts as a gap.
        rollup = (
            "SELECT query, COUNT(DISTINCT agent_id) AS agents, SUM(searches) AS searches, "
            "SUM(faq_hits) AS faq_hits, SUM(faq_checked) AS faq_checked, "
            "MAX(best_score) AS best_score FROM ({inner}) GROUP BY query "
            "HAVING COUNT(DISTINCT agent_id) >= @min_agents AND SUM(faq_hits) = 0 "
            "AND SUM(faq_checked) > 0 "
            "ORDER BY agents DESC, searches DESC, query LIMIT 200"
        )
        floor_param = bigquery.ScalarQueryParameter("min_agents", "INT64", min_agents)
        if period is None:
            buckets, ok = self._query_block(
                KB_SEARCH_GAPS_VIEW, KbGapBucket, filters, bound=[floor_param], rollup=rollup
            )
            scope = (
                _UNFILTERED_SCOPE
                if ok
                else BlockScope(status="unavailable", period=None, supported_granularity=None)
            )
        else:
            buckets, ok = self._query_block(
                KB_SEARCH_GAPS_VIEW,
                KbGapBucket,
                filters,
                source=(
                    f"(SELECT * FROM `{self._prefix}.{KB_SEARCH_GAPS_VIEW}` "  # noqa: S608
                    "WHERE day BETWEEN @start AND @end)"
                ),
                bound=[*self._range_job_config(period).query_parameters, floor_param],
                rollup=rollup,
            )
            scope = BlockScope(
                status="ok" if ok else "unavailable", period=period, supported_granularity=None
            )
        rows = [
            KbGapRow(
                query=str(b.query),
                agents=int(b.agents or 0),
                searches=int(b.searches or 0),
                best_score=float(b.best_score) if b.best_score is not None else None,
            )
            for b in buckets
            if int(b.agents or 0) >= min_agents
            and int(b.faq_hits or 0) == 0
            and int(b.faq_checked or 0) > 0
        ]
        rows.sort(key=lambda r: (-r.agents, -r.searches, r.query))
        metrics = KbGapsMetrics(
            rows=rows,
            min_agents=min_agents,
            basis=KB_SEARCH_GAPS_BASIS_TEMPLATE.format(min_agents=min_agents),
        )
        metrics.attach_scopes({"rows": scope})
        return metrics

    async def fetch_ai_kb_gaps(
        self, period: PeriodRange | None = None, filters: Any | None = None
    ) -> KbGapsMetrics:
        """Agent KB searches no FAQ answers (Task 33, RFP 4.56-8), from
        `v_kb_search_gaps` (flag `kb_search_log_enabled`): queries searched by
        at least `kb_gap_min_agents` distinct agents in the window where no
        search found a live FAQ above the floor. No filter applies (the log
        has no channel, dealer or department) and it cannot be scoped."""
        return await asyncio.to_thread(self._fetch_ai_kb_gaps_sync, period, filters)


def build_metrics_query_port(settings: Settings) -> MetricsQueryPort:
    """Pick the read-side implementation from settings (reuses metrics_provider).

    Three outcomes, and the two non-BigQuery ones are NOT the same thing:

    - `"mock"` -- a deliberate choice of canned data (local dev, a demo).
      The rows are the intended answer and every block reports "unfiltered":
      all-time figures, honestly labelled as such.
    - anything else, i.e. the `"noop"` default -- a tenant with no
      warehouse. Empty blocks (`EmptyMetricsQuery`), because the canned rows
      are one tenant's fixtures ("Dealer KL", "Aftersales"/"Ali", "e.MAS 5")
      and serving them here is what made a freshly provisioned tenant's
      Reports pages show another customer's data as if it were its own.
      Canned rows must now be asked for by name.
    - the `except` branch -- a *failure*: the tenant asked for BigQuery and
      the client could not be built, so canned rows (682 cases, "2026-06")
      would render as a plausible-looking real figure on a client-facing
      page. `degraded=True` makes every block report `"unavailable"`, which
      a period-scoped consumer renders as "temporarily unavailable" rather
      than as data. Still fail-open -- a misconfigured warehouse must not
      raise or 500 the page -- just no longer fail-open into invented
      numbers. Deliberately NOT `EmptyMetricsQuery`: an empty report and a
      broken one look identical to a reader, and only one of them is worth
      paging someone about.
    """
    if settings.metrics_provider == "bigquery":
        try:
            return BigQueryMetricsQuery(settings)
        except Exception as e:  # never let init crash the app
            _log.error("metrics_query_init_failed_falling_back_to_mock", error=str(e))
            return MockMetricsQuery(degraded=True)
    if settings.metrics_provider == "mock":
        return MockMetricsQuery()
    return EmptyMetricsQuery()

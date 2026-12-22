"""Read-side for the in-app metrics dashboard: result shapes, port, and mock.

One dataclass per BigQuery view (columns match the view SELECT exactly).
SAFE_DIVIDE / AVG columns are Optional because BigQuery returns NULL when the
denominator is zero or no rows match."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from chatbot.features.metrics.period import PeriodRange


@dataclass(frozen=True)
class BlockScope:
    """Which period (if any) a block's rows are actually scoped to.

    Rows alone collapse four different states a period-scoped page needs to
    tell apart, all of which look identical as an empty or non-empty list:

    - "ok": a period was applied and the query ran; `rows` may legitimately
      be empty (zero matching cases that week).
    - "unavailable": the query failed (drifted view, a widened column not
      yet rolled out by `ensure_views()` on this deployment, a BigQuery
      outage). `rows` is `[]`, but that's a failure, not a true zero.
    - "unsupported_granularity": the view can't honour the requested period
      at all (e.g. a month-grain view asked for a partial-month or
      sub-month window) -- the query was never run, rather than risk
      either dropping data that doesn't align to the view's grain or, worse,
      silently returning a whole month's total for a partial-month ask.
    - "unfiltered": no period was applied (either none was requested, or
      -- for `fetch_dashboard`'s non-volume blocks -- the block has no
      date column to filter on at all). `rows` are all-time, not scoped to
      any requested period. Without this marker, mixing an unfiltered
      block into a period-scoped page (e.g. "17-23 July") silently
      presents all-time figures as if they belonged to that week.
    """

    status: Literal["ok", "unavailable", "unsupported_granularity", "unfiltered"]
    period: PeriodRange | None  # the period actually applied, if any
    supported_granularity: str | None  # set on "unsupported_granularity"; the grain that would work


class _ScopedMetrics:
    """Per-block `BlockScope`, attached after construction.

    Deliberately NOT a dataclass field. `dataclasses.asdict()` walks only
    *declared* fields, and every `/metrics/*` route serialises its result with
    a bare `asdict(...)` and no response model. A declared `scopes` field would
    therefore add a new top-level key to every response the moment it existed
    -- including on the unfiltered path, breaking "period=None is byte-identical
    to today". Rebinding `_scopes` via `object.__setattr__` keeps that promise
    while still working on a frozen dataclass.

    Routes that must tell a failed read from an empty one add the scopes
    explicitly, as an extra top-level `scopes` key next to the unchanged
    blocks (`insights_router._with_scopes`, used by dealer-escalation and
    callcenter); the rest still serialise a bare `asdict(...)`.

    Extracted in P4 task 2 rather than copied a fifth time: four more metric
    shapes needed exactly this, and the reasoning above is the part worth
    having in one place.
    """

    def __post_init__(self) -> None:
        object.__setattr__(self, "_scopes", {})

    @property
    def scopes(self) -> dict[str, BlockScope]:
        return self._scopes  # type: ignore[attr-defined,no-any-return]

    def attach_scopes(self, scopes: dict[str, BlockScope]) -> None:
        object.__setattr__(self, "_scopes", scopes)


@dataclass(frozen=True)
class VolumeRow:
    # NOT renamed to a granularity-neutral name despite holding a week key
    # like "2026-W29" when period-scoped at week granularity (see
    # query_adapter.py's `_volume_block_for_period`): the fork's Overview
    # chart (patch 0020) reads this exact field as `idx[row.month][...]`
    # for the unfiltered dashboard, where it is always a real "YYYY-MM"
    # month. Renaming it would break that live consumer for the one case
    # that must never change. `bucket` is the granularity-neutral sibling
    # for period-scoped callers (Task 4) to read instead -- same value as
    # `month`, `None` only for unfiltered/mock rows where it's redundant.
    #
    # `metadata={"period_only": True}` marks this field as structurally
    # unpopulatable outside a period-scoped query (see export.py's
    # `_exportable_field_names`, Task 2 review round 3) -- it's a property
    # of the field's *shape*, not of any particular export's data, which
    # is what lets export.py drop it deterministically without also
    # dropping a legitimately-nullable business column (e.g. CsatRow.
    # avg_score) that merely happens to be null on every row of a given
    # week's data.
    month: str
    channel: str
    volume: int
    bucket: str | None = field(default=None, metadata={"period_only": True})


@dataclass(frozen=True)
class ResolutionRow:
    channel: str
    closed_by_bot: int
    transfer_to_agent: int
    total: int
    closed_by_bot_pct: float | None
    transfer_to_agent_pct: float | None


@dataclass(frozen=True)
class CsatRow:
    channel: str
    respondents: int
    avg_score: float | None
    satisfied_rate: float | None


@dataclass(frozen=True)
class NpsRow:
    channel: str
    respondents: int
    promoters: int
    passives: int
    detractors: int
    nps: float | None


@dataclass(frozen=True)
class SpeedRow:
    channel: str
    is_first_turn: bool
    p99_latency_ms: int | None
    avg_latency_ms: float | None
    turns: int


@dataclass(frozen=True)
class FallbackRow:
    channel: str
    fallback_rate: float | None
    turns: int


@dataclass(frozen=True)
class BounceRow:
    channel: str
    bounced: int
    total_sessions: int
    bounce_rate: float | None


@dataclass(frozen=True)
class QualityRow:
    channel: str
    labels: int
    avg_accuracy: float | None
    avg_quality: float | None


@dataclass(frozen=True)
class AnomalyRow:
    channel: str
    current_volume: int
    baseline_mean: float | None
    baseline_stddev: float | None


@dataclass(frozen=True)
class HourlyAnomalyRow:
    """One row of `v_channel_anomaly_hourly` (P9 task 4).

    Columns match that view's SELECT exactly, because `_query_block` does
    `row_type(**dict(r))`.

    The last four carry defaults so a test (or a hand-built fixture) can state
    only the numbers it is about. They are context/echo columns the real view
    always supplies: `day` is which day the reference hour belongs to, and
    `min_baseline`/`zscore_k` are the configured values echoed onto the row so a
    BI tile renders the operator's actual configuration rather than a hardcoded
    guess. `has_sufficient_volume` is the view's own `baseline_mean >=
    min_baseline`; the authoritative verdict is still
    `anomaly.evaluate_hourly_anomalies`, which reads the live `Settings` values
    -- if an operator changes the floor without re-running `ensure_views`, the
    echoed column is the stale one, and that divergence is visible rather than
    silent.
    """

    channel: str
    hour_of_day: int
    current_volume: int
    baseline_mean: float | None
    baseline_stddev: float | None
    baseline_days: int = 0
    day: date | None = None
    min_baseline: int = 0
    has_sufficient_volume: bool | None = None
    zscore_k: float = 0.0


@dataclass(frozen=True)
class DashboardMetrics:
    volume: list[VolumeRow]
    resolution: list[ResolutionRow]
    csat: list[CsatRow]
    nps: list[NpsRow]
    speed: list[SpeedRow]
    fallback: list[FallbackRow]
    bounce: list[BounceRow]
    quality: list[QualityRow]

    def __post_init__(self) -> None:
        object.__setattr__(self, "_scopes", {})

    @property
    def scopes(self) -> dict[str, BlockScope]:
        """Per-block BlockScope, keyed by field name above. Only `volume`
        can ever be period-scoped; every other key is always "unfiltered"
        -- Critical-1 from the Task 2 review.

        Deliberately NOT a dataclass field: `dataclasses.asdict()`/
        `fields()` only walk *declared* fields, and every current
        `/metrics/*` route serialises this type with a bare
        `asdict(await port.fetch_*())` and no response-model filtering. A
        declared `scopes` field would add a new top-level JSON key to
        those routes' responses *today*, on the unfiltered path, before
        Task 3 wires any period support in at all -- breaking "period=None
        is byte-identical to today" (Task 2 review, the Important finding
        that follows Critical 1). Populated via `attach_scopes()` after
        construction, which is legal on a frozen dataclass because it
        rebinds `_scopes` via `object.__setattr__` exactly once, in
        `__post_init__` and again here -- never by mutating in place.
        """
        return self._scopes  # type: ignore[attr-defined,no-any-return]

    def attach_scopes(self, scopes: dict[str, BlockScope]) -> None:
        object.__setattr__(self, "_scopes", scopes)


@dataclass(frozen=True)
class DeptPicRow:
    department: str
    pic: str
    cases: int
    avg_first_response_min: float | None
    avg_resolution_min: float | None
    resolution_rate: float | None


@dataclass(frozen=True)
class ReopenRow:
    dealer: str
    department: str
    pic: str
    cases: int
    reopened: int
    reopen_rate: float | None


@dataclass(frozen=True)
class SlaAchievementRow:
    channel: str
    division: str
    with_sla: int
    met: int
    sla_achievement_rate: float | None


@dataclass(frozen=True)
class TasksPerAgentRow:
    agent_id: str
    pic: str
    cases: int
    avg_first_response_min: float | None
    avg_resolution_min: float | None
    resolved_cases: int


@dataclass(frozen=True)
class FirstResponseRow:
    channel: str
    avg_first_response_min: float | None
    p50_first_response_min: int | None
    p90_first_response_min: int | None
    with_first_response: int


@dataclass(frozen=True)
class ResolutionTimeRow:
    channel: str
    division: str
    avg_min: float | None
    p50_min: int | None
    p90_min: int | None


@dataclass(frozen=True)
class ComplaintTypeRow:
    category: str
    subcategory: str
    division: str
    cases: int
    share_pct: float | None


@dataclass(frozen=True)
class PeakHourRow:
    day_of_week: int
    hour_of_day: int
    channel: str
    volume: int


@dataclass(frozen=True)
class NpsByAgentRow:
    agent_id: str
    channel: str
    respondents: int
    nps: float | None


@dataclass(frozen=True)
class CallCentreMetrics(_ScopedMetrics):
    sla: list[SlaAchievementRow]
    tasks_per_agent: list[TasksPerAgentRow]
    first_response: list[FirstResponseRow]
    resolution_time: list[ResolutionTimeRow]
    complaint_types: list[ComplaintTypeRow]
    peak_hours: list[PeakHourRow]
    nps_by_agent: list[NpsByAgentRow]


@dataclass(frozen=True)
class CaseLifecycleRow:
    conversation_id: str
    channel: str
    division: str
    department: str
    dealer: str
    status: str
    created_at: datetime | None
    first_response_at: datetime | None
    resolved_at: datetime | None
    first_response_minutes: int | None
    resolution_minutes: int | None
    reopen_count: int | None


@dataclass(frozen=True)
class StateTrendRow:
    month: str
    status: str
    division: str
    cases: int
    # Added for range-aware queries (Package E / Task 2): the calendar month's
    # first day as a real DATE, alongside the pre-existing formatted `month`
    # string, so a period filter can use a BigQuery named parameter instead of
    # string-matching `month`. Optional/trailing so old positional callers and
    # rows from the pre-widening view (missing the column) still construct.
    #
    # Populated ONLY on the unfiltered path (`v_state_trend` selects it);
    # `None` on the period path, which reads the day-grain sibling and has
    # no calendar-month concept to report. Deliberately NOT marked
    # `period_only` -- that metadata means "structurally unpopulatable in an
    # export" (see export.py's `_exportable_field_names`), and no export
    # route ever supplies a period, so `month_start` is always genuinely
    # populated wherever it is exported. It is a real column, not a blank
    # one (Package E final fix, finding M2).
    month_start: date | None = None
    # Granularity-neutral grouping key, mirroring `VolumeRow.bucket`
    # (Package E final fix, finding M6). Same value as `month` on the
    # period path -- a day/week/month bucket key from `bucket_key()`'s
    # vocabulary -- and `None` on the unfiltered path, where `month` is
    # always a real "YYYY-MM" and the sibling would be redundant. A
    # period-scoped consumer must group by `bucket`, not by `month`:
    # `month` is a month key on one path and a week key like "2026-W29" on
    # the other, and the field cannot be renamed because
    # `0020-reports-native-merge.patch`'s state-trend chart reads it
    # positionally as a month. Marked `period_only` for the same reason
    # `VolumeRow.bucket` is: no export path supplies a period, so it could
    # never be anything but blank there.
    bucket: str | None = field(default=None, metadata={"period_only": True})


@dataclass(frozen=True)
class LifecycleMetrics:
    cases: list[CaseLifecycleRow]
    state_trend: list[StateTrendRow]

    def __post_init__(self) -> None:
        object.__setattr__(self, "_scopes", {})

    @property
    def scopes(self) -> dict[str, BlockScope]:
        """See DashboardMetrics.scopes (same not-a-field rationale).
        `cases` is "unfiltered" on the no-period path and
        "unsupported_granularity" with an empty row list once a period is
        supplied -- `v_case_lifecycle` is a row-per-case view with no
        aggregate grain a period could be honoured at, so the adapter
        skips the query entirely rather than full-scanning it twice per
        page load and serialising the whole all-time case list under a
        week header (Package E final fix, finding I5). `state_trend` can
        be "ok"/"unavailable"/"unsupported_granularity" once a period is
        supplied."""
        return self._scopes  # type: ignore[attr-defined,no-any-return]

    def attach_scopes(self, scopes: dict[str, BlockScope]) -> None:
        object.__setattr__(self, "_scopes", scopes)


@dataclass(frozen=True)
class DealerEscalationRow:
    dealer: str
    cases_escalated: int
    avg_turnaround_days: float | None
    p50_turnaround_days: float | None
    p90_turnaround_days: float | None


@dataclass(frozen=True)
class DealerSlowCaseRow:
    conversation_id: str
    dealer: str
    turnaround_days: float | None
    # Task 28: additive, so a view that predates them still builds the row.
    case_type: str | None = None
    delay_reason: str | None = None


@dataclass(frozen=True)
class DealerEscalationMetrics(_ScopedMetrics):
    by_dealer: list[DealerEscalationRow]
    slowest_cases: list[DealerSlowCaseRow]


@dataclass(frozen=True)
class SlaBucketRow:
    case_type: str
    bucket_label: str | None
    cases: int


@dataclass(frozen=True)
class SlaBucketMetrics(_ScopedMetrics):
    buckets: list[SlaBucketRow]


@dataclass(frozen=True)
class CaseAgingRow:
    conversation_id: str
    case_type: str
    division: str
    dealer: str
    pic: str
    status: str
    created_at: datetime | None
    age_days: float | None
    bucket_label: str
    # Both on the live view (P3 added case_state, P4 day) but missing here,
    # so every row failed to build and Case Aging rendered empty; `day` is
    # also what a period filters this row-per-case view on.
    case_state: str = "unknown"
    day: date | None = None


@dataclass(frozen=True)
class CaseAgingMetrics(_ScopedMetrics):
    cases: list[CaseAgingRow]


@dataclass(frozen=True)
class AfterHoursVolumeRow:
    """One row of `v_volume_after_hours`.

    `arrival_window` is always one of `in_hours` / `after_hours` / `unknown` --
    the third exists because rows synced before P1 carry no intake stamp, and
    counting them as after-hours would invent an out-of-hours problem.
    """

    month: str
    channel: str
    arrival_window: str
    volume: int
    # See StateTrendRow.month_start — same widening, same reason.
    month_start: date | None = None
    bucket: str | None = field(default=None, metadata={"period_only": True})


@dataclass(frozen=True)
class AfterHoursFirstResponseRow:
    """One row of `v_first_response_by_hours_split`."""

    month: str
    channel: str
    arrival_window: str
    cases: int
    avg_first_response_working_min: float | None = None
    p90_first_response_working_min: float | None = None


@dataclass(frozen=True)
class AfterHoursMetrics:
    volume: list[AfterHoursVolumeRow]
    first_response: list[AfterHoursFirstResponseRow]

    def __post_init__(self) -> None:
        object.__setattr__(self, "_scopes", {})

    @property
    def scopes(self) -> dict[str, BlockScope]:
        """See DashboardMetrics.scopes (same not-a-field rationale)."""
        return self._scopes  # type: ignore[attr-defined,no-any-return]

    def attach_scopes(self, scopes: dict[str, BlockScope]) -> None:
        object.__setattr__(self, "_scopes", scopes)


# Wave 2 task 27 (FIX-47): the eight AI performance reports (RFP 2026_028
# 4.56) in the order the RFP lists them. key -> BigQuery view. Served as plain
# dict rows: the views are wide, each has its own columns, and every one carries
# its own definition/basis column, so a per-view dataclass would add a copy to
# keep in sync with no consumer that needs the type.
AI_PERFORMANCE_VIEWS: dict[str, str] = {
    "resolution": "v_ai_resolution",
    "ai_vs_human": "v_ai_vs_human",
    "csat": "v_csat_by_resolution",
    "escalation_reasons": "v_ai_escalation_reasons",
    "accuracy": "v_ai_accuracy",
    "deflection": "v_ai_deflection",
    "root_cause": "v_ai_root_cause",
    "kb_improvement": "v_ai_kb_improvement",
}


@dataclass(frozen=True)
class AiPerformanceMetrics(_ScopedMetrics):
    blocks: dict[str, list[dict]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_scopes", {})


@dataclass(frozen=True)
class TagVolumeRow:
    month: str
    tag: str
    channel: str
    cases: int
    month_start: date | None = None
    bucket: str | None = field(default=None, metadata={"period_only": True})


@dataclass(frozen=True)
class TagVolumeMetrics(_ScopedMetrics):
    by_tag: list[TagVolumeRow]

    @property
    def note(self) -> str:
        """Printed with the block, not left to the reader to work out.

        A case with three labels is in three buckets, so summing `cases` gives
        a number larger than the case count -- and a case with no labels is not
        here at all. Both are correct for a tag breakdown and both make the
        column un-summable, which a slide will otherwise do confidently.
        """
        return (
            "Cases are counted once per label, so these figures overlap and do "
            "not sum to the total case count; cases with no label are excluded."
        )


@dataclass(frozen=True)
class VolumeByTypeDivisionRow:
    month: str
    channel: str
    case_type: str
    division: str
    volume: int
    # See StateTrendRow.month_start — same widening, same reason.
    month_start: date | None = None
    # See StateTrendRow.bucket — same granularity-neutral sibling, same
    # reason (Package E final fix, finding M6).
    bucket: str | None = field(default=None, metadata={"period_only": True})


@dataclass(frozen=True)
class VolumeByTypeDivisionMetrics:
    volume: list[VolumeByTypeDivisionRow]

    def __post_init__(self) -> None:
        object.__setattr__(self, "_scopes", {})

    @property
    def scopes(self) -> dict[str, BlockScope]:
        """See DashboardMetrics.scopes (same not-a-field rationale)."""
        return self._scopes  # type: ignore[attr-defined,no-any-return]

    def attach_scopes(self, scopes: dict[str, BlockScope]) -> None:
        object.__setattr__(self, "_scopes", scopes)


@dataclass(frozen=True)
class CategoryByVehicleModelRow:
    category: str
    subcategory: str
    vehicle_model: str
    case_type: str
    cases: int


@dataclass(frozen=True)
class ConcernModelRow:
    """One bucket of `v_concern_model_pivot` as read from BigQuery. The
    adapter sums these across buckets into `ConcernPivotRow`s."""

    case_type: str
    division: str | None
    category: str | None
    subcategory: str | None
    vehicle_model: str | None
    count: int
    # The period read selects the bucket key as `month` (see
    # `_day_grain_block_for_period`); the pivot sums buckets away.
    month: str | None = None
    bucket: str | None = field(default=None, metadata={"period_only": True})


@dataclass(frozen=True)
class ConcernPivotRow:
    """One cell of the concern x vehicle-model pivot over the whole period."""

    division: str | None
    category: str | None
    subcategory: str | None
    vehicle_model: str | None
    count: int


@dataclass(frozen=True)
class ConcernPivotMetrics(_ScopedMetrics):
    rows: list[ConcernPivotRow]


@dataclass(frozen=True)
class CaseStateTrendRow:
    """One (bucket, state, escalated_to, division) cell of `v_case_state_trend`.

    `month` is the bucket key the read selects (an ISO week for a week period,
    "YYYY-MM" otherwise); `bucket` repeats it for period consumers. Several rows
    share a bucket and state -- one per division and escalated_to -- and a
    consumer must SUM them, not overwrite.
    """

    month: str
    case_state: str
    escalated_to: str
    division: str
    cases: int
    bucket: str | None = None


@dataclass(frozen=True)
class CaseStateTrendMetrics(_ScopedMetrics):
    rows: list[CaseStateTrendRow]


@dataclass(frozen=True)
class EscalationResponseBucket:
    """One bucket of `v_escalation_response` as read from BigQuery; the
    adapter sums these into `EscalationResponseRow`s."""

    case_type: str
    target_type: str
    target: str
    notified: int
    reply_measured: int
    replied_on_time: int
    resolved: int
    resolution_hours_sum: float
    resolution_timed: int
    month: str | None = None
    bucket: str | None = field(default=None, metadata={"period_only": True})


@dataclass(frozen=True)
class EscalationResponseRow:
    """One ranked dealer or department (Task 28, RFP 4.59). Rates are None when
    their denominator is 0, never 0."""

    target_type: str
    target: str
    notified: int
    replied_on_time: int
    on_time_rate: float | None
    resolved: int
    resolution_rate: float | None
    avg_resolution_hours: float | None
    rank: int
    # Targets whose reply outcome is KNOWN (not a window still open, not a case
    # with reply tracking off). `on_time_rate` is replied_on_time / this, so a
    # row can read "notified 10, measured 4". Added last: every other key of
    # the response is unchanged.
    reply_measured: int = 0
    # True when reply_measured is below ESCALATION_RANKING_MIN_MEASURED: the
    # rate is shown but such a row is ranked after every qualifying row.
    low_sample: bool = False


@dataclass(frozen=True)
class EscalationResponseMetrics(_ScopedMetrics):
    rows: list[EscalationResponseRow]


@dataclass(frozen=True)
class CsatByAgentBucket:
    """`v_csat_by_agent` re-aggregated over the requested window, as read from
    BigQuery. `score_sum` is SUM(daily avg_score x daily respondents): the
    daily averages are re-weighted, never averaged."""

    agent_id: str
    channel: str
    cases: int
    respondents: int
    satisfied: int
    score_sum: float | None


@dataclass(frozen=True)
class CsatByAgentRow:
    """One agent on one channel over the window (Task 31, RFP 4.63/4.72).

    `responses` always travels with `avg_score`: a per-agent score without
    its sample size is not shown. `avg_score`/`satisfied_rate` are None with
    no ratings, never 0. `rank_in_channel` is None for an agent below the
    ranking minimum (`is_rankable` false) -- suppressed from the ranking,
    never from the listing. The view has no agent name and no NPS
    (`v_nps_by_agent` is its own view), so neither is here."""

    agent_id: str
    channel: str
    cases: int
    responses: int
    avg_score: float | None
    satisfied: int
    satisfied_rate: float | None
    is_rankable: bool
    rank_in_channel: int | None


@dataclass(frozen=True)
class CsatByAgentMetrics(_ScopedMetrics):
    rows: list[CsatByAgentRow]
    ranking_min_samples: int


@dataclass(frozen=True)
class AiEscalationReasonBucket:
    """`v_ai_handoff_reasons` summed over the window, as read from BigQuery."""

    handoff_reason_code: str
    handoff_reason: str
    cases: int


@dataclass(frozen=True)
class AiEscalationReasonRow:
    """One AI handoff reason over the window (Task 33, RFP 4.56-4).

    `cases` always travels with its share; `share_of_handoffs` is of every AI
    handoff in the window (and filter), None when there were none."""

    handoff_reason_code: str
    handoff_reason: str
    cases: int
    share_of_handoffs: float | None


@dataclass(frozen=True)
class AiEscalationReasonsMetrics(_ScopedMetrics):
    rows: list[AiEscalationReasonRow]
    handoffs: int
    basis: str


@dataclass(frozen=True)
class AiDraftAccuracyBucket:
    """`v_ai_draft_accuracy` summed over the window, as read from BigQuery.
    `similarity_sum`/`scored` re-average the similarity: never an average of
    daily averages."""

    draft_outcome: str
    drafts: int
    not_reopened: int
    reopened: int
    scored: int
    similarity_sum: float | None


@dataclass(frozen=True)
class AiDraftAccuracyRow:
    """One draft outcome over the window (Task 33, RFP 4.56-5). Always one row
    per outcome, as_is / edited / discarded, zero when none. Rates are None,
    never 0, when their denominator is 0."""

    draft_outcome: str
    drafts: int
    share_of_drafts: float | None
    not_reopened: int
    reopened: int
    not_reopened_rate: float | None
    avg_similarity: float | None


@dataclass(frozen=True)
class AiDraftAccuracyMetrics(_ScopedMetrics):
    rows: list[AiDraftAccuracyRow]
    drafts: int
    basis: str


@dataclass(frozen=True)
class KbGapBucket:
    """`v_kb_search_gaps` rolled up per query over the window, as read."""

    query: str
    agents: int
    searches: int
    faq_hits: int
    faq_checked: int
    best_score: float | None


@dataclass(frozen=True)
class KbGapRow:
    """One KB gap (Task 33, RFP 4.56-8): a masked, normalised agent search made
    by `agents` different agents in the window with no live FAQ above the
    floor. `best_score` is the closest FAQ match seen (below the floor), None
    when only non-FAQ sources answered."""

    query: str
    agents: int
    searches: int
    best_score: float | None


@dataclass(frozen=True)
class KbGapsMetrics(_ScopedMetrics):
    rows: list[KbGapRow]
    min_agents: int
    basis: str


@dataclass(frozen=True)
class ComplaintRankingBucket:
    """`v_complaint_ranking` summed over the window, as read from BigQuery."""

    division: str
    category: str
    subcategory: str
    cases: int


@dataclass(frozen=True)
class ComplaintRankingRow:
    """One concern in the complaint ranking (Task 32, RFP 4.70): complaint
    cases only. `rank` is 1-based by cases, ties sharing a rank (1, 2, 2, 4);
    `share_pct` is of every complaint in the window (and filter), 0-1."""

    rank: int
    division: str
    category: str
    subcategory: str
    cases: int
    share_pct: float | None


@dataclass(frozen=True)
class ComplaintPeakHourBucket:
    """`v_complaint_peak_hours` summed over the window, as read."""

    day_of_week: int
    hour_of_day: int
    volume: int


@dataclass(frozen=True)
class ComplaintPeakHourRow:
    """Complaint volume in one Kuala Lumpur hour of one day of the week.
    `day_of_week` is BigQuery's DAYOFWEEK (1 = Sunday ... 7 = Saturday), named
    in `day_name` so no client has to know that."""

    day_of_week: int
    day_name: str
    hour_of_day: int
    volume: int


@dataclass(frozen=True)
class ComplaintRankingMetrics(_ScopedMetrics):
    """Blocks `ranking` and `peak_hours`. `complaints` is the ranking's total,
    None (never 0) when the ranking could not be read."""

    ranking: list[ComplaintRankingRow]
    peak_hours: list[ComplaintPeakHourRow]
    complaints: int | None
    timezone: str


@dataclass(frozen=True)
class ResponseAttainmentBucket:
    """`v_response_attainment` summed over the window, as read."""

    channel: str
    target_minutes: float | None
    cases: int
    responded: int
    met: int | None
    overdue: int | None
    in_flight: int | None
    closed_unanswered: int | None


@dataclass(frozen=True)
class ResponseAttainmentRow:
    """First-response attainment for one channel (Task 32, RFP 4.65/C1-S8).

    `attainment` is `met / (responded + overdue)`, 0-1: of the cases whose
    first response is due, the share answered within the target. The
    unanswered cases split three ways: `overdue`, older than the target
    (still open, or closed without a reply) -- misses; `in_flight`, still
    open inside it, not judged yet; `closed_unanswered`, closed with no
    reply inside it, never judged and outside the denominator. On a target
    row `unanswered == overdue + in_flight + closed_unanswered`. With no
    target (`target_minutes` None) `met`, the three splits and `attainment`
    are all None, never 0; `attainment` is also None when nothing is due."""

    channel: str
    target_minutes: float | None
    cases: int
    responded: int
    unanswered: int
    overdue: int | None
    in_flight: int | None
    closed_unanswered: int | None
    met: int | None
    attainment: float | None


@dataclass(frozen=True)
class CallQaRow:
    """Rolled-up `v_call_qa` row for the Monthly C1 scorecard (Row #3)."""

    calls_reviewed: int
    calls_scored: int
    avg_call_qa_percentage: float | None


@dataclass(frozen=True)
class CallQaMetrics(_ScopedMetrics):
    rows: list[CallQaRow]


@dataclass(frozen=True)
class ResponseAttainmentMetrics(_ScopedMetrics):
    """Block `rows`. `clock` is "working" or "calendar" (the SLA engine's
    SLA_WORKING_HOURS_ENABLED); `basis` says what is and is not measured."""

    rows: list[ResponseAttainmentRow]
    clock: str
    timezone: str
    basis: str


@dataclass(frozen=True)
class DepartmentsMetrics(_ScopedMetrics):
    dept_pic: list[DeptPicRow]
    reopen: list[ReopenRow]
    category_by_vehicle_model: list[CategoryByVehicleModelRow]


class MetricsQueryPort(Protocol):
    # `period=None` is "today's behaviour": unfiltered, all-time. Only the
    # three methods below carry a real date-bearing view (volume, state
    # trend, volume-by-type/division) so only they take `period`. The other
    # views group by channel/agent/dealer/etc. with no date dimension at
    # all -- there is nothing for a period to filter yet (see G2/G3/G6 in
    # the Package E spec), so adding an always-ignored `period` param to
    # them would be a dishonest API surface rather than a real capability.
    async def fetch_dashboard(self, period: PeriodRange | None = None) -> DashboardMetrics: ...
    async def fetch_anomalies(self) -> list[AnomalyRow]: ...

    # P9 task 4. Returns `(rows, ok)` rather than a bare list, unlike every
    # other method here, and the asymmetry is deliberate: `v_channel_anomaly_hourly`
    # is FLAG-GATED, so on a tenant where `anomaly_hourly_enabled` was turned on
    # but `ensure_views` has not yet run, the view genuinely does not exist. An
    # empty list would then read as "no anomalies in the last hour" -- a
    # reassurance -- when the truth is "nothing was examined". `ok=False` is what
    # lets the endpoint say so.
    async def fetch_hourly_anomalies(self) -> tuple[list[HourlyAnomalyRow], bool]: ...

    async def fetch_departments(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> DepartmentsMetrics: ...
    async def fetch_callcenter(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> CallCentreMetrics: ...
    async def fetch_lifecycle(self, period: PeriodRange | None = None) -> LifecycleMetrics: ...
    async def fetch_dealer_escalation(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> DealerEscalationMetrics: ...
    async def fetch_sla_buckets(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> SlaBucketMetrics: ...
    async def fetch_case_aging(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> CaseAgingMetrics: ...
    async def fetch_volume_by_type_division(
        self, period: PeriodRange | None = None
    ) -> VolumeByTypeDivisionMetrics: ...
    async def fetch_concern_pivot(
        self,
        period: PeriodRange | None = None,
        filters: object | None = None,
        case_type: str | None = None,
    ) -> ConcernPivotMetrics: ...
    async def fetch_case_state_trend(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> CaseStateTrendMetrics: ...
    async def fetch_escalation_response(
        self,
        period: PeriodRange | None = None,
        filters: object | None = None,
        case_type: str | None = None,
    ) -> EscalationResponseMetrics: ...
    async def fetch_csat_by_agent(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> CsatByAgentMetrics: ...
    async def fetch_after_hours(self, period: PeriodRange | None = None) -> AfterHoursMetrics: ...
    async def fetch_by_tag(
        self, period: PeriodRange | None = None, tag: str | None = None
    ) -> TagVolumeMetrics: ...
    async def fetch_ai_performance(
        self, period: PeriodRange | None = None
    ) -> AiPerformanceMetrics: ...
    # Task 33. Flag-gated views (`v_ai_handoff_reasons`, `v_ai_draft_accuracy`)
    # with no dealer/department column: unscoped callers only.
    async def fetch_ai_escalation_reasons(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> AiEscalationReasonsMetrics: ...
    async def fetch_ai_draft_accuracy(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> AiDraftAccuracyMetrics: ...
    async def fetch_ai_kb_gaps(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> KbGapsMetrics: ...
    # Task 32. Flag-gated day-grain views carrying `dealer`: dealer-scoped
    # callers are narrowed, department-scoped ones refused (403).
    async def fetch_complaint_ranking(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> ComplaintRankingMetrics: ...
    async def fetch_response_attainment(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> ResponseAttainmentMetrics: ...
    async def fetch_call_qa(self, period: PeriodRange | None = None) -> CallQaMetrics: ...


_UNFILTERED_SCOPE = BlockScope(status="unfiltered", period=None, supported_granularity=None)
_DEGRADED_SCOPE = BlockScope(status="unavailable", period=None, supported_granularity=None)


class MockMetricsQuery:
    """Returns a representative payload so dev/tests never touch BigQuery.

    Two callers construct this, and they mean opposite things (Package E
    final fix, finding I6):

    - `metrics_provider != "bigquery"` -- a *deliberate* choice to run on
      canned data (local dev, tests, a tenant with no warehouse). The rows
      are the intended answer, and every block reports "unfiltered": they
      are all-time figures, honestly labelled as such.
    - `build_metrics_query_port`'s **fail-open fallback** after
      `bigquery.Client()` init raises (`degraded=True`). Here the canned
      rows are not an answer at all -- 682 cases dated "2026-06" is an
      invented number that renders as a perfectly plausible all-time total
      on a client-facing page. Those blocks report "unavailable" instead,
      which is what a period-scoped consumer already renders as
      "temporarily unavailable" rather than as data. The posture stays
      fail-open -- a misconfigured warehouse must not 500 the page -- but
      it no longer fails open *into fabricated figures*.

    Neither mode ever applies a `period` to the rows themselves; the rows
    are canned either way. `scopes` is the only channel that can say so,
    which is why it is not enough for this class to merely satisfy the
    Protocol's return type.

    Five methods -- `fetch_departments`, `fetch_callcenter`,
    `fetch_dealer_escalation`, `fetch_sla_buckets`, `fetch_case_aging` --
    have no scopes channel at all (their `*Metrics` types carry no
    `attach_scopes`/`scopes`), and giving them one would change the
    response shape the deployed SPA already reads. So on `degraded=True`
    they take the only honest option left: return their `*Metrics` with
    every list empty instead of the canned rows, so a misconfigured
    tenant's Weekly Report renders those five sections as "no data" rather
    than as someone else's fabricated figures. `degraded=False` (the
    deliberate-mock path) is unaffected -- those rows are still the
    intended dev/test answer.
    """

    def __init__(self, *, degraded: bool = False) -> None:
        self._scope = _DEGRADED_SCOPE if degraded else _UNFILTERED_SCOPE
        self._degraded = degraded

    async def fetch_anomalies(self) -> list[AnomalyRow]:
        return [
            AnomalyRow("web", current_volume=130, baseline_mean=125.0, baseline_stddev=10.0),
            AnomalyRow("whatsapp", current_volume=260, baseline_mean=90.0, baseline_stddev=15.0),
        ]

    async def fetch_hourly_anomalies(self) -> tuple[list[HourlyAnomalyRow], bool]:
        """Canned hourly buckets: one normal, one genuine spike, one below the
        floor -- so the dev/test anomaly page renders all three labels.

        `degraded=True` returns `([], False)` and NOT the canned rows. This is
        the fail-open fallback for a BigQuery client that would not initialise,
        and a fabricated "whatsapp is at 3x baseline" on a client-facing page is
        worse than an honest "unavailable"; `fetch_anomalies` above predates that
        reasoning, and this method is not going to repeat it.
        """
        if self._degraded:
            return [], False
        return [
            HourlyAnomalyRow(
                "web",
                hour_of_day=14,
                current_volume=130,
                baseline_mean=125.0,
                baseline_stddev=10.0,
                baseline_days=7,
                min_baseline=5,
                has_sufficient_volume=True,
                zscore_k=3.5,
            ),
            HourlyAnomalyRow(
                "whatsapp",
                hour_of_day=14,
                current_volume=260,
                baseline_mean=90.0,
                baseline_stddev=15.0,
                baseline_days=7,
                min_baseline=5,
                has_sufficient_volume=True,
                zscore_k=3.5,
            ),
            HourlyAnomalyRow(
                "phone",
                hour_of_day=14,
                current_volume=3,
                baseline_mean=0.4,
                baseline_stddev=0.5,
                baseline_days=3,
                min_baseline=5,
                has_sufficient_volume=False,
                zscore_k=3.5,
            ),
        ], True

    async def fetch_departments(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> DepartmentsMetrics:
        if self._degraded:
            return DepartmentsMetrics(dept_pic=[], reopen=[], category_by_vehicle_model=[])
        return DepartmentsMetrics(
            dept_pic=[DeptPicRow("Aftersales", "Ali", 40, 12.0, 240.0, 0.9)],
            reopen=[ReopenRow("Dealer KL", "Aftersales", "Ali", 40, 4, 0.1)],
            category_by_vehicle_model=[
                CategoryByVehicleModelRow("Charging", "Home Charging", "e.MAS 5", "Complaint", 12)
            ],
        )

    async def fetch_callcenter(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> CallCentreMetrics:
        if self._degraded:
            return CallCentreMetrics(
                sla=[],
                tasks_per_agent=[],
                first_response=[],
                resolution_time=[],
                complaint_types=[],
                peak_hours=[],
                nps_by_agent=[],
            )
        return CallCentreMetrics(
            sla=[SlaAchievementRow("Phone", "Sales", 100, 95, 0.95)],
            tasks_per_agent=[TasksPerAgentRow("ALI001", "Ali", 50, 8.5, 180.0, 48)],
            first_response=[FirstResponseRow("Phone", 8.5, 5, 20, 95)],
            resolution_time=[ResolutionTimeRow("Phone", "Sales", 180.0, 150, 300)],
            complaint_types=[ComplaintTypeRow("Billing", "Late Invoice", "Finance", 25, 0.45)],
            peak_hours=[PeakHourRow(2, 14, "whatsapp", 55)],
            nps_by_agent=[NpsByAgentRow("ALI001", "Phone", 30, 45.0)],
        )

    async def fetch_dashboard(self, period: PeriodRange | None = None) -> DashboardMetrics:
        del period  # mock always returns the same canned payload
        metrics = DashboardMetrics(
            volume=[
                VolumeRow(month="2026-05", channel="web", volume=120),
                VolumeRow(month="2026-05", channel="whatsapp", volume=80),
                VolumeRow(month="2026-06", channel="web", volume=140),
                VolumeRow(month="2026-06", channel="whatsapp", volume=95),
            ],
            resolution=[
                ResolutionRow("web", 90, 30, 120, 0.75, 0.25),
                ResolutionRow("whatsapp", 60, 20, 80, 0.75, 0.25),
            ],
            csat=[
                CsatRow("web", 40, 4.3, 0.85),
                CsatRow("whatsapp", 25, 4.1, 0.80),
            ],
            nps=[
                NpsRow("web", 35, 20, 10, 5, 42.86),
                NpsRow("whatsapp", 22, 11, 7, 4, 31.82),
            ],
            speed=[
                SpeedRow("web", True, 1800, 950.0, 130),
                SpeedRow("web", False, 1200, 700.0, 410),
                SpeedRow("whatsapp", True, 2100, 1100.0, 90),
                SpeedRow("whatsapp", False, 1500, 820.0, 260),
            ],
            fallback=[
                FallbackRow("web", 0.08, 540),
                FallbackRow("whatsapp", 0.12, 350),
            ],
            bounce=[
                BounceRow("web", 18, 120, 0.15),
                BounceRow("whatsapp", 16, 80, 0.20),
            ],
            quality=[
                QualityRow("web", 20, 88.5, 91.0),
                QualityRow("whatsapp", 15, 84.0, 87.5),
            ],
        )
        metrics.attach_scopes(
            dict.fromkeys(
                (
                    "volume",
                    "resolution",
                    "csat",
                    "nps",
                    "speed",
                    "fallback",
                    "bounce",
                    "quality",
                ),
                self._scope,
            )
        )
        return metrics

    async def fetch_lifecycle(self, period: PeriodRange | None = None) -> LifecycleMetrics:
        del period  # mock always returns the same canned payload
        metrics = LifecycleMetrics(
            cases=[
                CaseLifecycleRow(
                    conversation_id="CONV001",
                    channel="whatsapp",
                    division="Sales",
                    department="Aftersales",
                    dealer="Dealer KL",
                    status="resolved",
                    created_at=None,
                    first_response_at=None,
                    resolved_at=None,
                    first_response_minutes=15,
                    resolution_minutes=240,
                    reopen_count=0,
                )
            ],
            state_trend=[
                StateTrendRow(
                    month="2026-06",
                    status="resolved",
                    division="Sales",
                    cases=45,
                )
            ],
        )
        metrics.attach_scopes({"cases": self._scope, "state_trend": self._scope})
        return metrics

    async def fetch_dealer_escalation(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> DealerEscalationMetrics:
        if self._degraded:
            return DealerEscalationMetrics(by_dealer=[], slowest_cases=[])
        return DealerEscalationMetrics(
            by_dealer=[DealerEscalationRow("Dealer KL", 12, 3.5, 3.0, 6.0)],
            slowest_cases=[DealerSlowCaseRow("CONV042", "Dealer KL", 12.0)],
        )

    async def fetch_sla_buckets(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> SlaBucketMetrics:
        if self._degraded:
            return SlaBucketMetrics(buckets=[])
        return SlaBucketMetrics(
            buckets=[
                SlaBucketRow("Inquiry", "Within 8wh", 887),
                SlaBucketRow("Inquiry", ">8wh", 137),
                SlaBucketRow("Complaint", "<24wh", 378),
                SlaBucketRow("Complaint", ">72wh", 290),
            ]
        )

    async def fetch_case_aging(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> CaseAgingMetrics:
        if self._degraded:
            return CaseAgingMetrics(cases=[])
        return CaseAgingMetrics(
            cases=[
                CaseAgingRow(
                    "CONV099",
                    "Complaint",
                    "Sales",
                    "Dealer KL",
                    "Ali",
                    "open",
                    created_at=None,
                    age_days=4.0,
                    bucket_label="4-6 days",
                )
            ]
        )

    async def fetch_volume_by_type_division(
        self, period: PeriodRange | None = None
    ) -> VolumeByTypeDivisionMetrics:
        del period  # mock always returns the same canned payload
        metrics = VolumeByTypeDivisionMetrics(
            volume=[VolumeByTypeDivisionRow("2026-06", "WhatsApp", "Inquiry", "Sales", 682)]
        )
        metrics.attach_scopes({"volume": self._scope})
        return metrics

    async def fetch_concern_pivot(
        self,
        period: PeriodRange | None = None,
        filters: object | None = None,
        case_type: str | None = None,
    ) -> ConcernPivotMetrics:
        del period, filters, case_type
        metrics = ConcernPivotMetrics(
            rows=[] if self._degraded else [ConcernPivotRow("Sales", "Pricing", "Quote", "X70", 5)]
        )
        metrics.attach_scopes({"rows": self._scope})
        return metrics

    async def fetch_case_state_trend(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> CaseStateTrendMetrics:
        del period, filters
        metrics = CaseStateTrendMetrics(
            rows=[]
            if self._degraded
            else [CaseStateTrendRow("2026-11", "temp_closed", "hq", "Sales", 2, "2026-11")]
        )
        metrics.attach_scopes({"rows": self._scope})
        return metrics

    async def fetch_escalation_response(
        self,
        period: PeriodRange | None = None,
        filters: object | None = None,
        case_type: str | None = None,
    ) -> EscalationResponseMetrics:
        del period, filters, case_type
        metrics = EscalationResponseMetrics(
            rows=[]
            if self._degraded
            else [EscalationResponseRow("dealer", "kl", 4, 3, 0.75, 2, 0.5, 12.5, 1, 4, True)]
        )
        metrics.attach_scopes({"rows": self._scope})
        return metrics

    async def fetch_csat_by_agent(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> CsatByAgentMetrics:
        del period, filters
        metrics = CsatByAgentMetrics(
            rows=[]
            if self._degraded
            else [CsatByAgentRow("29", "Phone", 20, 12, 4.5, 10, 10 / 12, True, 1)],
            ranking_min_samples=10,
        )
        metrics.attach_scopes({"rows": self._scope})
        return metrics

    async def fetch_by_tag(
        self, period: PeriodRange | None = None, tag: str | None = None
    ) -> TagVolumeMetrics:
        del period
        rows = [
            TagVolumeRow("2026-06", "dept_sales", "WhatsApp", 120),
            TagVolumeRow("2026-06", "escalate", "WhatsApp", 18),
        ]
        if tag is not None:
            rows = [r for r in rows if r.tag == tag]
        metrics = TagVolumeMetrics(by_tag=rows)
        metrics.attach_scopes({"by_tag": self._scope})
        return metrics

    async def fetch_ai_performance(self, period: PeriodRange | None = None) -> AiPerformanceMetrics:
        del period
        blocks: dict[str, list[dict]] = {key: [] for key in AI_PERFORMANCE_VIEWS}
        if not self._degraded:
            blocks["deflection"] = [
                {
                    "day": "2026-06-01",
                    "channel": "WhatsApp",
                    "cases": 100,
                    "deflected": 42,
                    "human_involved": 58,
                    "deflection_rate": 0.42,
                    "deflection_definition": "canned dev fixture",
                }
            ]
        metrics = AiPerformanceMetrics(blocks=blocks)
        metrics.attach_scopes({key: self._scope for key in AI_PERFORMANCE_VIEWS})
        return metrics

    async def fetch_ai_escalation_reasons(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> AiEscalationReasonsMetrics:
        del period, filters
        rows = (
            []
            if self._degraded
            else [
                AiEscalationReasonRow("help_request", "Customer asked for a human", 6, 0.75),
                AiEscalationReasonRow("negative_sentiment", "Negative sentiment", 2, 0.25),
            ]
        )
        metrics = AiEscalationReasonsMetrics(
            rows=rows, handoffs=sum(r.cases for r in rows), basis="canned dev fixture"
        )
        metrics.attach_scopes({"rows": self._scope})
        return metrics

    async def fetch_ai_draft_accuracy(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> AiDraftAccuracyMetrics:
        del period, filters
        rows = (
            []
            if self._degraded
            else [
                AiDraftAccuracyRow("as_is", 5, 0.5, 5, 0, 1.0, 1.0),
                AiDraftAccuracyRow("edited", 3, 0.3, 2, 1, 2 / 3, 0.8),
                AiDraftAccuracyRow("discarded", 2, 0.2, 1, 1, 0.5, 0.2),
            ]
        )
        metrics = AiDraftAccuracyMetrics(
            rows=rows, drafts=sum(r.drafts for r in rows), basis="canned dev fixture"
        )
        metrics.attach_scopes({"rows": self._scope})
        return metrics

    async def fetch_ai_kb_gaps(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> KbGapsMetrics:
        del period, filters
        metrics = KbGapsMetrics(
            rows=[]
            if self._degraded
            else [KbGapRow("towing cost outside klang valley", 4, 9, 0.41)],
            min_agents=3,
            basis="canned dev fixture",
        )
        metrics.attach_scopes({"rows": self._scope})
        return metrics

    async def fetch_complaint_ranking(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> ComplaintRankingMetrics:
        del period, filters
        canned = not self._degraded
        metrics = ComplaintRankingMetrics(
            ranking=[
                ComplaintRankingRow(1, "After Sales", "Service", "Workmanship", 6, 0.6),
                ComplaintRankingRow(2, "After Sales", "Parts", "Availability", 3, 0.3),
                ComplaintRankingRow(3, "Sales", "Delivery", "Delay", 1, 0.1),
            ]
            if canned
            else [],
            peak_hours=[
                ComplaintPeakHourRow(2, "Monday", 10, 4),
                ComplaintPeakHourRow(3, "Tuesday", 14, 3),
            ]
            if canned
            else [],
            complaints=10 if canned else None,
            timezone="Asia/Kuala_Lumpur",
        )
        metrics.attach_scopes({"ranking": self._scope, "peak_hours": self._scope})
        return metrics

    async def fetch_response_attainment(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> ResponseAttainmentMetrics:
        del period, filters
        metrics = ResponseAttainmentMetrics(
            rows=[]
            if self._degraded
            else [
                ResponseAttainmentRow("WhatsApp", 2.0, 40, 38, 2, 1, 1, 0, 30, 30 / 39),
                ResponseAttainmentRow("Web", None, 12, 12, 0, None, None, None, None, None),
            ],
            clock="calendar",
            timezone="Asia/Kuala_Lumpur",
            basis="canned dev fixture",
        )
        metrics.attach_scopes({"rows": self._scope})
        return metrics

    async def fetch_call_qa(self, period: PeriodRange | None = None) -> CallQaMetrics:
        del period
        metrics = CallQaMetrics(
            rows=[] if self._degraded else [CallQaRow(10, 10, 88.5)]
        )
        metrics.attach_scopes({"rows": self._scope})
        return metrics

    async def fetch_after_hours(self, period: PeriodRange | None = None) -> AfterHoursMetrics:
        del period  # mock always returns the same canned payload
        metrics = AfterHoursMetrics(
            volume=[
                AfterHoursVolumeRow("2026-06", "WhatsApp", "in_hours", 480),
                AfterHoursVolumeRow("2026-06", "WhatsApp", "after_hours", 202),
            ],
            first_response=[
                AfterHoursFirstResponseRow("2026-06", "WhatsApp", "in_hours", 480, 12.5, 41.0),
                AfterHoursFirstResponseRow("2026-06", "WhatsApp", "after_hours", 202, 18.0, 63.0),
            ],
        )
        metrics.attach_scopes({"volume": self._scope, "first_response": self._scope})
        return metrics


class EmptyMetricsQuery:
    """The read side for a tenant with no warehouse -- every block empty.

    This is what `metrics_provider = "noop"` (the default) now means, and it
    is a different thing from both of `MockMetricsQuery`'s two modes:

    - It is not the deliberate-mock path. `MockMetricsQuery()`'s rows are
      fixtures with a tenant's fingerprints on them ("Dealer KL",
      "Aftersales"/"Ali", "e.MAS 5", 682 cases in "2026-06"). Serving those
      to *every* provider-less deployment is how a freshly provisioned
      tenant's Reports pages came to show another customer's dealers and
      vehicle models as if they were its own. Canned rows are still the
      right dev/test answer, but they now require asking for them:
      `metrics_provider = "mock"`.
    - It is not the degraded fallback either. `MockMetricsQuery(degraded=
      True)` reports "unavailable" because the tenant *asked* for BigQuery
      and the client would not initialise -- something is broken and the
      page should say so. Here nothing is broken: no warehouse was ever
      configured, so "no rows, all-time" is the accurate answer and the
      scope stays `unfiltered`. A "temporarily unavailable" badge on a
      tenant that simply has no data yet would be its own small lie.

    Every method returns the same shape its BigQuery counterpart does, so
    the SPA's existing empty-list rendering ("no data") is all that changes.
    `fetch_hourly_anomalies` returns `ok=False` for the reason the Protocol
    documents: nothing was examined, which is not the same as "no anomalies".
    """

    # Wave 2 Task 28: every block is empty, so any data scope is trivially
    # honoured. (MockMetricsQuery deliberately lacks this: its canned rows
    # are unfiltered, so a scoped caller is refused rather than shown them.)
    supports_data_scope = True

    def __init__(self) -> None:
        self._scope = _UNFILTERED_SCOPE

    async def fetch_anomalies(self) -> list[AnomalyRow]:
        return []

    async def fetch_hourly_anomalies(self) -> tuple[list[HourlyAnomalyRow], bool]:
        return [], False

    async def fetch_departments(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> DepartmentsMetrics:
        del period, filters
        return DepartmentsMetrics(dept_pic=[], reopen=[], category_by_vehicle_model=[])

    async def fetch_callcenter(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> CallCentreMetrics:
        del period, filters
        return CallCentreMetrics(
            sla=[],
            tasks_per_agent=[],
            first_response=[],
            resolution_time=[],
            complaint_types=[],
            peak_hours=[],
            nps_by_agent=[],
        )

    async def fetch_dealer_escalation(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> DealerEscalationMetrics:
        del period, filters
        return DealerEscalationMetrics(by_dealer=[], slowest_cases=[])

    async def fetch_sla_buckets(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> SlaBucketMetrics:
        del period, filters
        return SlaBucketMetrics(buckets=[])

    async def fetch_case_aging(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> CaseAgingMetrics:
        del period, filters
        return CaseAgingMetrics(cases=[])

    async def fetch_dashboard(self, period: PeriodRange | None = None) -> DashboardMetrics:
        del period
        metrics = DashboardMetrics(
            volume=[],
            resolution=[],
            csat=[],
            nps=[],
            speed=[],
            fallback=[],
            bounce=[],
            quality=[],
        )
        metrics.attach_scopes(
            dict.fromkeys(
                (
                    "volume",
                    "resolution",
                    "csat",
                    "nps",
                    "speed",
                    "fallback",
                    "bounce",
                    "quality",
                ),
                self._scope,
            )
        )
        return metrics

    async def fetch_lifecycle(self, period: PeriodRange | None = None) -> LifecycleMetrics:
        del period
        metrics = LifecycleMetrics(cases=[], state_trend=[])
        metrics.attach_scopes({"cases": self._scope, "state_trend": self._scope})
        return metrics

    async def fetch_volume_by_type_division(
        self, period: PeriodRange | None = None
    ) -> VolumeByTypeDivisionMetrics:
        del period
        metrics = VolumeByTypeDivisionMetrics(volume=[])
        metrics.attach_scopes({"volume": self._scope})
        return metrics

    async def fetch_concern_pivot(
        self,
        period: PeriodRange | None = None,
        filters: object | None = None,
        case_type: str | None = None,
    ) -> ConcernPivotMetrics:
        del period, filters, case_type
        metrics = ConcernPivotMetrics(rows=[])
        metrics.attach_scopes({"rows": self._scope})
        return metrics

    async def fetch_case_state_trend(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> CaseStateTrendMetrics:
        del period, filters
        metrics = CaseStateTrendMetrics(rows=[])
        metrics.attach_scopes({"rows": self._scope})
        return metrics

    async def fetch_escalation_response(
        self,
        period: PeriodRange | None = None,
        filters: object | None = None,
        case_type: str | None = None,
    ) -> EscalationResponseMetrics:
        del period, filters, case_type
        metrics = EscalationResponseMetrics(rows=[])
        metrics.attach_scopes({"rows": self._scope})
        return metrics

    async def fetch_csat_by_agent(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> CsatByAgentMetrics:
        del period, filters
        metrics = CsatByAgentMetrics(rows=[], ranking_min_samples=0)
        metrics.attach_scopes({"rows": self._scope})
        return metrics

    async def fetch_by_tag(
        self, period: PeriodRange | None = None, tag: str | None = None
    ) -> TagVolumeMetrics:
        del period, tag
        metrics = TagVolumeMetrics(by_tag=[])
        metrics.attach_scopes({"by_tag": self._scope})
        return metrics

    async def fetch_ai_performance(self, period: PeriodRange | None = None) -> AiPerformanceMetrics:
        del period
        metrics = AiPerformanceMetrics(blocks={key: [] for key in AI_PERFORMANCE_VIEWS})
        metrics.attach_scopes({key: self._scope for key in AI_PERFORMANCE_VIEWS})
        return metrics

    async def fetch_ai_escalation_reasons(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> AiEscalationReasonsMetrics:
        del period, filters
        metrics = AiEscalationReasonsMetrics(rows=[], handoffs=0, basis="")
        metrics.attach_scopes({"rows": self._scope})
        return metrics

    async def fetch_ai_draft_accuracy(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> AiDraftAccuracyMetrics:
        del period, filters
        metrics = AiDraftAccuracyMetrics(rows=[], drafts=0, basis="")
        metrics.attach_scopes({"rows": self._scope})
        return metrics

    async def fetch_ai_kb_gaps(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> KbGapsMetrics:
        del period, filters
        metrics = KbGapsMetrics(rows=[], min_agents=0, basis="")
        metrics.attach_scopes({"rows": self._scope})
        return metrics

    async def fetch_complaint_ranking(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> ComplaintRankingMetrics:
        del period, filters
        metrics = ComplaintRankingMetrics(
            ranking=[], peak_hours=[], complaints=0, timezone="Asia/Kuala_Lumpur"
        )
        metrics.attach_scopes({"ranking": self._scope, "peak_hours": self._scope})
        return metrics

    async def fetch_response_attainment(
        self, period: PeriodRange | None = None, filters: object | None = None
    ) -> ResponseAttainmentMetrics:
        del period, filters
        metrics = ResponseAttainmentMetrics(
            rows=[], clock="calendar", timezone="Asia/Kuala_Lumpur", basis=""
        )
        metrics.attach_scopes({"rows": self._scope})
        return metrics

    async def fetch_call_qa(self, period: PeriodRange | None = None) -> CallQaMetrics:
        del period
        metrics = CallQaMetrics(rows=[])
        metrics.attach_scopes({"rows": self._scope})
        return metrics

    async def fetch_after_hours(self, period: PeriodRange | None = None) -> AfterHoursMetrics:
        del period
        metrics = AfterHoursMetrics(volume=[], first_response=[])
        metrics.attach_scopes({"volume": self._scope, "first_response": self._scope})
        return metrics

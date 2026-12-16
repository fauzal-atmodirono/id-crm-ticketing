"""BigQuery table schema + view DDL for the conversations metrics table.

**Time zone: every date bucket in this file is a UTC calendar day.**
`created_at` is a TIMESTAMP (absolute time, no zone), and bare
`{d_created}` / `DATE_TRUNC({d_created}, ...)` /
`EXTRACT(... FROM created_at)` all default to UTC in BigQuery -- none of
them takes the server's or the reader's zone into account. See the
day-grain views below for what that means for the period-scoped pages.
"""

# ruff: noqa: S608  # DDL generation: project/dataset/table are internal config, not user input

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any

from google.cloud import bigquery

CONVERSATIONS_SCHEMA: list[bigquery.SchemaField] = [
    bigquery.SchemaField("conversation_id", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("channel", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("created_at", "TIMESTAMP"),
    bigquery.SchemaField("updated_at", "TIMESTAMP"),
    bigquery.SchemaField("status", "STRING"),
    bigquery.SchemaField("resolved_by", "STRING"),
    bigquery.SchemaField("csat_score", "INT64"),
    bigquery.SchemaField("nps_score", "INT64"),
    bigquery.SchemaField("synced_at", "TIMESTAMP"),
    bigquery.SchemaField("division", "STRING"),
    bigquery.SchemaField("category", "STRING"),
    bigquery.SchemaField("subcategory", "STRING"),
    bigquery.SchemaField("department", "STRING"),
    bigquery.SchemaField("agent_id", "STRING"),
    bigquery.SchemaField("pic", "STRING"),
    bigquery.SchemaField("sla_minutes", "INT64"),
    bigquery.SchemaField("sla_deadline", "TIMESTAMP"),
    bigquery.SchemaField("first_response_at", "TIMESTAMP"),
    bigquery.SchemaField("resolved_at", "TIMESTAMP"),
    bigquery.SchemaField("reopen_count", "INT64"),
    bigquery.SchemaField("dealer", "STRING"),  # Phase-3: dealer dimension for CRR grouping
    bigquery.SchemaField(
        "dealer_escalated_at", "TIMESTAMP"
    ),  # Task 10: dealer escalation timestamp
    bigquery.SchemaField("case_type", "STRING"),
    bigquery.SchemaField("vehicle_model", "STRING"),
    bigquery.SchemaField("first_response_working_minutes", "INT64"),
    bigquery.SchemaField("resolution_working_minutes", "INT64"),
    # P1: NULLABLE on purpose. Every row synced before P1 has no intake stamp,
    # and NULL is the only honest value for "we never measured this" -- the
    # after-hours views bucket it as `unknown` rather than counting it against
    # either side.
    bigquery.SchemaField("received_in_business_hours", "BOOLEAN", mode="NULLABLE"),
    bigquery.SchemaField("received_at_local", "TIMESTAMP", mode="NULLABLE"),
    # P3: the case columns the client's report decks print. Every one NULLABLE
    # -- the sync reloads historical rows on every run, and a REQUIRED column
    # would fail the whole load job on the first pre-P3 conversation.
    bigquery.SchemaField("case_detail", "STRING", mode="NULLABLE"),
    bigquery.SchemaField("case_state", "STRING", mode="NULLABLE"),
    bigquery.SchemaField("escalated_to", "STRING", mode="NULLABLE"),
    bigquery.SchemaField("vehicle_plate", "STRING", mode="NULLABLE"),
    bigquery.SchemaField("vehicle_chassis", "STRING", mode="NULLABLE"),
    bigquery.SchemaField("purchased_from_dealer", "STRING", mode="NULLABLE"),
    bigquery.SchemaField("delay_reason", "STRING", mode="NULLABLE"),
    bigquery.SchemaField("wip_issue", "STRING", mode="NULLABLE"),
    bigquery.SchemaField("wip_action_taken", "STRING", mode="NULLABLE"),
    bigquery.SchemaField("wip_next_action", "STRING", mode="NULLABLE"),
    bigquery.SchemaField("temp_close_reason", "STRING", mode="NULLABLE"),
    # P4 task 8: REPEATED, not a joined string -- a comma-joined value cannot
    # be UNNESTed, and splitting it in SQL would break on any label containing
    # a comma. Every dimension derived from labels (dept, dealer, category) is
    # already its own column; this is the raw list for the tag breakdown.
    bigquery.SchemaField("labels", "STRING", mode="REPEATED"),
    # Task 28 (RFP 4.59): escalation response. All additive and NULLABLE/REPEATED
    # -- every pre-28 row has none, and the sync reloads history on every run.
    bigquery.SchemaField("escalation_notified_at", "TIMESTAMP", mode="NULLABLE"),
    bigquery.SchemaField("escalation_replied_at", "TIMESTAMP", mode="NULLABLE"),
    bigquery.SchemaField("escalation_notified_targets", "STRING", mode="NULLABLE"),
    # Fix 1: which notified target answered (JSON), stamped by the agent.
    bigquery.SchemaField("escalation_replied_targets", "STRING", mode="NULLABLE"),
    # One record per notified target; `replied_on_time` is decided in Python at
    # mapping time against the inbox's working hours (BigQuery SQL cannot walk
    # a per-inbox working-hours calendar).
    bigquery.SchemaField(
        "escalation_targets",
        "RECORD",
        mode="REPEATED",
        fields=[
            bigquery.SchemaField("target_type", "STRING"),
            bigquery.SchemaField("target", "STRING"),
            bigquery.SchemaField("notified_at", "TIMESTAMP"),
            bigquery.SchemaField("replied_at", "TIMESTAMP"),
            bigquery.SchemaField("reply_working_minutes", "INT64"),
            bigquery.SchemaField("replied_on_time", "BOOLEAN"),
        ],
    ),
    # Task 33 (RFP 4.56-4/-5): stamped by the agent service, additive and
    # NULLABLE like Task 28 -- every older row has none, and NULL means "the
    # AI never handed this case off" / "no judged draft", never zero.
    bigquery.SchemaField("ai_handoff_reason", "STRING", mode="NULLABLE"),
    bigquery.SchemaField("ai_handoff_at", "TIMESTAMP", mode="NULLABLE"),
    bigquery.SchemaField("ai_draft_outcome", "STRING", mode="NULLABLE"),
    bigquery.SchemaField("ai_draft_similarity", "FLOAT64", mode="NULLABLE"),
]


def _sla_bucket_case_sql(sla_targets_json: str) -> str:
    """Build a SQL CASE expression bucketing resolution_working_minutes per
    case_type, from RESOLUTION_SLA_TARGETS_JSON. Malformed JSON -> a CASE
    that matches nothing (ELSE NULL), so the view still creates cleanly and
    just returns zero rows until the config is fixed."""
    try:
        targets = json.loads(sla_targets_json or "{}")
    except (ValueError, TypeError):
        targets = {}
    if not isinstance(targets, dict):
        targets = {}

    branches: list[str] = []
    for case_type, spec in targets.items():
        if not isinstance(spec, dict):
            continue
        edges = spec.get("buckets_wh")
        labels = spec.get("labels")
        if (
            not isinstance(edges, list)
            or not isinstance(labels, list)
            or len(labels) != len(edges) + 1
        ):
            continue
        if not all(isinstance(label, str) for label in labels):
            continue
        case_type_branches: list[str] = []
        prev_minutes = 0
        try:
            for edge_wh, label in zip(edges, labels[:-1], strict=True):
                edge_minutes = int(edge_wh) * 60
                case_type_branches.append(
                    f"WHEN LOWER(case_type) = '{case_type.lower()}' "
                    f"AND resolution_working_minutes >= {prev_minutes} "
                    f"AND resolution_working_minutes < {edge_minutes} THEN '{label}'"
                )
                prev_minutes = edge_minutes
        except (ValueError, TypeError):
            # A non-numeric buckets_wh entry (e.g. an operator typo like "8hr")
            # -> skip this case_type entirely rather than emit a partial,
            # syntactically-broken CASE branch or crash view_ddls()/ensure_views().
            continue
        case_type_branches.append(
            f"WHEN LOWER(case_type) = '{case_type.lower()}' "
            f"AND resolution_working_minutes >= {prev_minutes} THEN '{labels[-1]}'"
        )
        branches.extend(case_type_branches)
    if not branches:
        return "NULL"
    return "CASE " + " ".join(branches) + " ELSE NULL END"


# Zones a tenant may report in. An allowlist, not a regex: this value is
# interpolated into DDL, and config is not a trust boundary worth betting a
# warehouse on. Add entries as tenants need them.
# ---------------------------------------------------------------------------
# P8 task 8 -- the four AI performance reports, and the column they must NOT
# be built on
# ---------------------------------------------------------------------------
#
# **`resolved_by` cannot distinguish AI from human, and building on it would
# overstate AI resolution by the entire resolved population.** It is derived in
# `mapping.py` from Chatwoot's `status` alone --
# `"agent" if status in {"open", "pending", "snoozed"} else "bot"` -- so
# `resolved_by='bot'` means "this case is not open, pending or snoozed", i.e.
# "resolved", and says nothing at all about who resolved it. (`v_resolution_
# split`'s existing `closed_by_bot` / `transfer_to_agent` column names are
# therefore misleading, but they are live and are deliberately left alone; the
# numbers under them are "resolved" and "not yet resolved".)
#
# So human involvement is inferred from the three signals the warehouse
# actually carries per case: a human assignee (`agent_id`, Chatwoot's
# `meta.assignee.id`), the `escalate` label the AI handoff writes, and
# `escalated_to` for a dealer or HQ escalation. One SQL fragment
# (`_HUMAN_TOUCH_SQL`), used by all four reports, so they cannot drift into
# four slightly different definitions of the same word.
#
# **What this still cannot see, named rather than papered over:** whether a
# human sent a MESSAGE without ever being assigned. `first_response_at` is
# Chatwoot's `first_reply_created_at`, which an agent-bot reply also sets, so
# it cannot separate a bot reply from a human one. Assignment is the closest
# available proxy and the definition string says so.

# Whether a human was ever involved in this case. Never NULL: `IS NOT NULL`,
# `IN UNNEST` over a REPEATED column, and `COALESCE` each return a real
# boolean, so `NOT (...)` is safe and no case falls out of both buckets.
_HUMAN_TOUCH_SQL = (
    "(agent_id IS NOT NULL "
    "OR 'escalate' IN UNNEST(labels) "
    "OR COALESCE(escalated_to, 'none') != 'none')"
)
_RESOLVED_SQL = "status = 'resolved'"
_AI_RESOLVED_SQL = f"({_RESOLVED_SQL} AND NOT {_HUMAN_TOUCH_SQL})"
_AGENT_RESOLVED_SQL = f"({_RESOLVED_SQL} AND {_HUMAN_TOUCH_SQL})"

# Returned as a column ON every one of these reports, not as documentation.
# Two reasonable readings of "deflection" differ by roughly a factor of two,
# and the one a client quotes must not be a guess about which we used.
AI_DEFLECTION_DEFINITION = (
    "Deflected means the case reached resolved status with NO human "
    "involvement at all -- no human assignee, no escalate label, no dealer "
    "or HQ (internal department) escalation. A conversation the bot answered before a human took over is "
    "NOT deflected. Human involvement is inferred from assignment, not from "
    "message authorship."
)

AI_RESOLUTION_BASIS = (
    "AI-resolved means resolved with no human assignee, no escalate label and "
    "no dealer or HQ (internal department) escalation. Deliberately NOT derived from resolved_by, which "
    "is computed from Chatwoot status alone and means resolved-vs-open rather "
    "than AI-vs-human. A human who replied without ever being assigned counts "
    "here as AI-resolved; Chatwoot first_reply_created_at is also set by "
    "agent-bot replies, so message authorship is not available to separate "
    "them."
)

AI_HANDOFF_REASON_BASIS = (
    "Reason is the AI classified subcategory on the escalated case. The "
    "model own free-text handoff reason is recorded on the ai_actions table in "
    "the agent service Postgres and is not exported to BigQuery, so it cannot "
    "be grouped here. An unclassified escalation buckets as not_classified, "
    "never folded into another reason."
)

# Task 33: the two flag-gated AI report views and the draft outcomes the
# agent service stamps. Defined here, with their DDL; every reader imports them.
AI_HANDOFF_REASONS_VIEW = "v_ai_handoff_reasons"
AI_DRAFT_ACCURACY_VIEW = "v_ai_draft_accuracy"
# Tasks 31 and 32: the flag-gated CSAT-by-agent and complaint/attainment views.
# Defined here, with their DDL; the router, adapter, filter map and scope map
# import them rather than repeating the literal.
CSAT_BY_AGENT_VIEW = "v_csat_by_agent"
COMPLAINT_RANKING_VIEW = "v_complaint_ranking"
COMPLAINT_PEAK_HOURS_VIEW = "v_complaint_peak_hours"
COMPLAINT_ROOT_CAUSE_VIEW = "v_complaint_root_cause"
RESPONSE_ATTAINMENT_VIEW = "v_response_attainment"
AI_DRAFT_OUTCOMES = ("as_is", "edited", "discarded")

# Task 33 (RFP 4.56-4): the AI's OWN handoff reason, stamped by the agent
# service. Read by `v_ai_handoff_reasons`, which replaces the subcategory proxy
# above in the ai-performance `escalation_reasons` block when
# `ai_handoff_reason_report_enabled` is on.
AI_HANDOFF_REASON_STAMPED_BASIS = (
    "Reason is the AI own handoff reason, stamped on the case by the agent "
    "service the first time the AI hands it to a human. The first reason wins: "
    "a case the AI hands off twice counts once, under its first reason. A human "
    "escalation (an agent adding the escalate or a dealer label) carries no AI "
    "reason and is not counted. Cases are bucketed by the day they were "
    "created. Cases handed off before the stamp was switched on have no reason "
    "and are not counted, so a period that starts earlier under-counts."
)
# The stamped codes, as the report prints them. An unknown code (an operator
# who edited the attribute by hand) is printed as written, never dropped.
AI_HANDOFF_REASON_LABELS: dict[str, str] = {
    "help_request": "Customer asked for a human",
    "negative_sentiment": "Negative sentiment",
    "keyword": "Escalation keyword",
    "unknown_retry_limit": "Could not answer after retries",
    "sales_lead": "Sales lead",
    "needs_specialist": "Needs a specialist",
    "uncertain": "AI unsure of the answer",
    "model_no_action": "AI gave no decision",
    "unrecognised_action": "AI chose an unknown action",
    "ai_unavailable": "AI unavailable",
    "ai_empty_reply": "AI gave an empty reply",
    "other": "Other",
}

# Task 33 (RFP 4.56-5): suggest-mode draft acceptance.
AI_DRAFT_ACCURACY_BASIS = (
    "Each suggest-mode AI draft is judged on the human first public reply "
    "after it: as_is when the reply is the draft (ignoring whitespace, case and "
    "bold or italic marks), edited when at least the configured share of its "
    "words survive in order (AI_DRAFT_EDITED_MIN_SIMILARITY, default 0.6), "
    "discarded otherwise or when the case is resolved with no reply after the "
    "draft. A case counts its latest judged draft. Not reopened reads a case "
    "with no recorded reopen as not reopened, which is only true while reopen "
    "tracking (REOPEN_TRACKING_ENABLED) is on; a case still open has not had "
    "the chance to be reopened. agent_id is the current assignee, not "
    "necessarily who sent the reply. A signature appended to replies lowers "
    "the similarity of an otherwise unchanged draft."
)


# Wave 2 task 27 (FIX-47): §4.56 ⑤ accuracy, ⑦ root cause, ⑧ KB improvement.
# Each is built on the nearest signal the warehouse really carries, and says
# so on every row.
AI_ACCURACY_BASIS = (
    "Accuracy is the share of AI-resolved cases that stayed resolved: a "
    "reopened AI resolution counts as inaccurate. A case whose reopen count "
    "was never synced (NULL) is excluded from the rate rather than counted as "
    "not reopened, and is reported in ai_resolved_reopen_unknown. Draft acceptance (AI "
    "draft sent as-is vs edited) and categorisation corrections are not "
    "captured in the warehouse, so they are not measured here. FAQ helpful "
    "ratings are reported separately by the FAQ quality report."
)
AI_ROOT_CAUSE_BASIS = (
    "Root cause is an issue-volume proxy: cases grouped by the classified "
    "category and subcategory, with week-over-week change. It shows what "
    "recurs and what is growing, not a verified cause. A new issue with no "
    "prior week has no growth rate rather than an infinite one. "
    "week_complete is false for the current, still partial, week."
)
AI_KB_IMPROVEMENT_BASIS = (
    "Unanswered means the bot classified the enquiry as Unresolved Query or "
    "handed it off with the escalate label. Topics with the most unanswered "
    "enquiries are candidates for a new or extended FAQ entry. Agent search "
    "frequency (many agents searching the same topic) is not captured in the "
    "warehouse yet, and whether a matching FAQ already exists is not joined "
    "here, so each suggestion needs a human check against the live FAQ list."
)

# Task 32 (RFP 4.70, 4.56-7, 4.65): the client's days and hours are Kuala
# Lumpur's. REPORTING_TIMEZONE defaults to UTC on every tenant -- the identity
# transform that keeps every existing view byte-identical -- and a complaint
# "peak hour" bucketed in UTC is eight hours off. So the Task 32 views bucket
# in KL whatever that setting says. They are new views: nothing already
# published is re-bucketed.
KL_TIMEZONE = "Asia/Kuala_Lumpur"
# What "complaint" means: the same case-insensitive prefix the concern pivot
# and the escalation ranking's `?case_type=` match on (`_case_type_prefixes`),
# so "Complaint" and any spelling that starts the same way.
COMPLAINT_CASE_TYPE_PREFIX = "complain"
_COMPLAINT_SQL = (
    f"STARTS_WITH(LOWER(TRIM(COALESCE(case_type, ''))), '{COMPLAINT_CASE_TYPE_PREFIX}')"
)
COMPLAINT_ROOT_CAUSE_BASIS = (
    "Complaint cases only (case type starting with Complain), grouped by the "
    "classified category and subcategory per Kuala Lumpur week, Monday to "
    "Sunday, with week-over-week change. case_details breaks each issue down "
    "by the case_detail taxonomy level where one was recorded "
    "(case_detail_recorded of the cases). It shows which complaints recur and "
    "grow, not a verified cause. A new issue with no prior week has no growth "
    "rate rather than an infinite one. week_complete is false for the "
    "current, still partial, week."
)
RESPONSE_ATTAINMENT_BASIS = (
    "Attainment is met / (responded + overdue): of the cases whose first "
    "response is due, the share answered within the channel's first-response "
    "target. A case with no reply is overdue, and counts as a miss, once its "
    "age passes the target: still open past it, or closed without a reply "
    "after it. A case still open inside its target is in flight and not "
    "judged yet. A case closed without a reply inside its target (spam, a "
    "duplicate, a temporary close) is closed_unanswered: it will never be "
    "judged and is outside the attainment denominator. Unanswered is all "
    "three: overdue + in_flight + closed_unanswered. Responses are measured "
    "on the SLA engine's clock (working "
    "minutes when SLA_WORKING_HOURS_ENABLED is on), but the age of a case "
    "with no reply is always wall-clock time, open or closed. On the "
    "working-hours clock a case can therefore count as overdue out of hours "
    "before its working-hours target has run out, which makes attainment "
    "conservative, never flattering. The targets are the SLA engine's own "
    "per-channel ack targets (SLA_ACK_MINUTES_BY_CHANNEL_JSON; Phone is the "
    "call target); a channel with no entry has no target, and its met, "
    "overdue, in_flight, closed_unanswered and attainment are empty, never 0. "
    "Only SLA_ACK_MINUTES_BY_CHANNEL_JSON is read: the engine's fallback "
    "for a channel with no entry (SLA_RESPONSE_HOURS) and a per-inbox SLA "
    "policy that overrides the targets are not, so there the engine can "
    "alert on a target this report does not show. The first response is "
    "Chatwoot's first reply, which a bot reply also sets, so on an inbox the "
    "bot answers first it measures the bot. The targets in force when the "
    "view was last created apply to every past case. Days are Kuala Lumpur "
    "days."
)


def _ack_targets(raw: str) -> dict[str, float]:
    """`SLA_ACK_MINUTES_BY_CHANNEL_JSON` as {engine channel key: minutes}.

    Read like the SLA engine reads it (`chat/sla._parse_ack_minutes`: keys
    verbatim, malformed input means no per-channel targets), and stricter on
    values: a target must be a positive, finite number. The engine would take
    0 or -5 and alert on every case; a report measuring attainment against
    them would print a meaningless 0%, so such an entry is no target. The
    engine's fallback, SLA_RESPONSE_HOURS, is deliberately NOT used: it is a
    code default applied when nothing was configured, not a target anybody
    set for a channel."""
    try:
        data = json.loads(raw) if raw and raw.strip() else {}
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    targets: dict[str, float] = {}
    for key, value in data.items():
        if isinstance(value, bool):
            continue
        try:
            minutes = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(minutes) and minutes > 0:
            targets[str(key)] = minutes
    return targets


def _attainment_target_sql(raw: str) -> str:
    """The per-channel first-response target, in minutes, as a SQL expression
    over the warehouse `channel`. The engine keys channels by short name
    (`chat/sla._CHANNEL_MAP`): every report channel is its own lower-cased
    name there except Phone, which the engine calls "call". A channel with no
    target is NULL. Keys are config, but they are pasted into a DDL, so each
    is a quoted, escaped string literal."""
    targets = _ack_targets(raw)
    if not targets:
        return "CAST(NULL AS FLOAT64)"
    branches = " ".join(
        f"WHEN {_sql_string(key)} THEN {minutes!r}" for key, minutes in sorted(targets.items())
    )
    return f"CASE IF(channel = 'Phone', 'call', LOWER(channel)) {branches} ELSE NULL END"


def kb_coverage_basis(kb_score_floor: float) -> str:
    """What `v_kb_coverage`'s numbers actually measure, as a report column.

    Takes the floor so the string names the value that was in force. A coverage
    figure compared across a floor change without noticing is a trend that is
    entirely an artefact of configuration.
    """
    return (
        f"Coverage is the share of enquiries NOT classified "
        f"Subcategory='Unresolved Query'. The KB match score floor "
        f"(KB_SCORE_FLOOR={kb_score_floor}) is applied upstream inside the "
        f"live-FAQ search and the per-enquiry score is not persisted, so the "
        f"below-floor case is measured by the classification the bot writes "
        f"before handing off. Unresolved Query counts AGAINST coverage; "
        f"excluding it would make coverage rise as the KB got worse."
    )


SUPPORTED_REPORTING_TIMEZONES = frozenset(
    {"UTC", "Asia/Kuala_Lumpur", "Asia/Jakarta", "Asia/Singapore", "Asia/Bangkok"}
)


def _validate_timezone(reporting_timezone: str) -> str:
    """Return the zone, or raise. A typo must fail HERE -- at view creation,
    where somebody is watching -- rather than becoming a view that errors at
    query time on a dashboard in front of the client."""
    zone = (reporting_timezone or "UTC").strip()
    if zone not in SUPPORTED_REPORTING_TIMEZONES:
        raise ValueError(
            f"Unsupported REPORTING_TIMEZONE {zone!r}. Supported: "
            f"{', '.join(sorted(SUPPORTED_REPORTING_TIMEZONES))}."
        )
    return zone


# P9 task 4: how many preceding days the hourly baseline averages over.
#
# Seven, and NOT a setting: `config.py` has no field for it, and inventing an
# env var here would be a knob nobody documented (the same reason
# `first_response_target_minutes` keeps its default in `ensure_views` instead of
# being fabricated from settings). Seven same-hour samples is the smallest
# window that gives `STDDEV` something to work with while still reacting inside
# a week.
#
# The trade-off this window makes, recorded rather than hidden: the baseline for
# Monday 14:00 includes Saturday and Sunday 14:00. A same-WEEKDAY baseline
# ("this Tuesday 14:00 against the preceding Tuesdays") would be cleaner, but at
# one sample per week it needs 28+ days of history to have a usable standard
# deviation and it reacts to a shift in traffic a month late. The looser hourly
# `k` (3.5 vs the daily 3.0) is what absorbs the extra weekday variance.
HOURLY_BASELINE_DAYS = 7


def view_ddls(
    project: str,
    dataset: str,
    table: str = "conversations",
    sla_targets_json: str = "{}",
    reporting_timezone: str = "UTC",
    first_response_target_minutes: int = 120,
    csat_by_agent_enabled: bool = False,
    csat_ranking_min_samples: int = 10,
    kb_score_floor: float = 0.55,
    anomaly_hourly_enabled: bool = False,
    anomaly_hourly_zscore_k: float = 3.5,
    anomaly_hourly_min_baseline: int = 5,
    ai_handoff_reason_report_enabled: bool = False,
    ai_draft_accuracy_report_enabled: bool = False,
    complaint_ranking_enabled: bool = False,
    complaint_root_cause_enabled: bool = False,
    response_attainment_enabled: bool = False,
    sla_ack_minutes_by_channel_json: str = "",
    response_attainment_working_hours: bool = False,
) -> dict[str, str]:
    """The CREATE OR REPLACE VIEW statements for the Looker tiles.

    ``reporting_timezone`` defaults to UTC, and that default is the IDENTITY
    TRANSFORM: the emitted DDL is byte-identical to what shipped before this
    parameter existed -- not merely equivalent. `DATE(x, 'UTC')` means the same
    thing to BigQuery but is a different string, and "the string is unchanged"
    is what proves no live tenant's numbers moved. See
    test_bigquery_schema_timezone.py.

    ``csat_by_agent_enabled`` defaults False and omits `v_csat_by_agent`
    entirely, so the defaulted call returns the exact same key set it returned
    before P8 -- flags-off means "not created", not "created and empty",
    because `ensure_views` runs this over a live warehouse.

    ``anomaly_hourly_enabled`` behaves the same way for
    `v_channel_anomaly_hourly` (P9 task 4), and its two tunables are
    parameters rather than constants for the reason P8 established: a view
    that hardcodes a value the operator believes they configured is inert
    configuration.

    ``ai_handoff_reason_report_enabled`` / ``ai_draft_accuracy_report_enabled``
    (Task 33) gate `v_ai_handoff_reasons` / `v_ai_draft_accuracy` the same way:
    off, the key set is exactly what it was before.

    ``complaint_ranking_enabled`` / ``complaint_root_cause_enabled`` /
    ``response_attainment_enabled`` (Task 32) gate the complaint ranking and
    peak-hours views, the complaint root cause and the first-response
    attainment the same way. They bucket in Kuala Lumpur time whatever
    ``reporting_timezone`` says (see `KL_TIMEZONE`).
    ``sla_ack_minutes_by_channel_json`` and
    ``response_attainment_working_hours`` only shape `v_response_attainment`.
    """
    fq = f"`{project}.{dataset}.{table}`"
    bucket_case = _sla_bucket_case_sql(sla_targets_json)

    zone = _validate_timezone(reporting_timezone)
    _tz = "" if zone == "UTC" else f", '{zone}'"
    _today = "CURRENT_DATE()" if zone == "UTC" else f"CURRENT_DATE('{zone}')"
    d_created = f"DATE(created_at{_tz})"
    d_resolved = f"DATE(resolved_at{_tz})"
    d_escalated = f"DATE(dealer_escalated_at{_tz})"
    # EXTRACT takes the zone in a different position from DATE.
    at_zone = "" if zone == "UTC" else f" AT TIME ZONE '{zone}'"
    ddls: dict[str, str] = {
        "v_volume_by_month_channel": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_volume_by_month_channel` AS "
            f"SELECT FORMAT_DATE('%Y-%m', {d_created}) AS month, channel, "
            f"COUNT(*) AS volume FROM {fq} GROUP BY month, channel"
        ),
        "v_resolution_split": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_resolution_split` AS "
            f"SELECT channel, "
            f"COUNTIF(resolved_by='bot') AS closed_by_bot, "
            f"COUNTIF(resolved_by='agent') AS transfer_to_agent, "
            f"COUNT(*) AS total, "
            f"SAFE_DIVIDE(COUNTIF(resolved_by='bot'), COUNT(*)) AS closed_by_bot_pct, "
            f"SAFE_DIVIDE(COUNTIF(resolved_by='agent'), COUNT(*)) AS transfer_to_agent_pct "
            f"FROM {fq} GROUP BY channel"
        ),
        "v_csat": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_csat` AS "
            f"SELECT channel, "
            f"COUNTIF(csat_score IS NOT NULL) AS respondents, "
            f"AVG(csat_score) AS avg_score, "
            f"SAFE_DIVIDE(COUNTIF(csat_score >= 4), COUNTIF(csat_score IS NOT NULL)) "
            f"AS satisfied_rate "
            f"FROM {fq} GROUP BY channel"
        ),
        "v_nps": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_nps` AS "
            f"SELECT channel, "
            f"COUNTIF(nps_score IS NOT NULL) AS respondents, "
            f"COUNTIF(nps_score >= 9) AS promoters, "
            f"COUNTIF(nps_score BETWEEN 7 AND 8) AS passives, "
            f"COUNTIF(nps_score IS NOT NULL AND nps_score <= 6) AS detractors, "
            f"SAFE_DIVIDE("
            f"COUNTIF(nps_score >= 9) - COUNTIF(nps_score IS NOT NULL AND nps_score <= 6), "
            f"COUNTIF(nps_score IS NOT NULL)) * 100 AS nps "
            f"FROM {fq} GROUP BY channel"
        ),
        # P1: the two after-hours tiles. Three buckets, never two -- a row with
        # no intake stamp is `unknown`, because counting unmeasured history as
        # after-hours would invent an out-of-hours problem the tenant may not
        # have.
        "v_first_response_by_hours_split": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_first_response_by_hours_split` AS "
            f"SELECT FORMAT_DATE('%Y-%m', {d_created}) AS month, channel, "
            f"CASE WHEN received_in_business_hours IS NULL THEN 'unknown' "
            f"WHEN received_in_business_hours THEN 'in_hours' ELSE 'after_hours' END "
            f"AS arrival_window, "
            f"COUNT(*) AS cases, "
            f"AVG(first_response_working_minutes) AS avg_first_response_working_min, "
            f"APPROX_QUANTILES(first_response_working_minutes, 100)[OFFSET(90)] "
            f"AS p90_first_response_working_min "
            f"FROM {fq} GROUP BY month, channel, arrival_window"
        ),
        "v_volume_after_hours": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_volume_after_hours` AS "
            f"SELECT FORMAT_DATE('%Y-%m', {d_created}) AS month, "
            f"{d_created} AS day, channel, "
            f"CASE WHEN received_in_business_hours IS NULL THEN 'unknown' "
            f"WHEN received_in_business_hours THEN 'in_hours' ELSE 'after_hours' END "
            f"AS arrival_window, "
            f"COUNT(*) AS volume "
            f"FROM {fq} GROUP BY month, day, channel, arrival_window"
        ),
        "v_volume_by_division": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_volume_by_division` AS "
            f"SELECT FORMAT_DATE('%Y-%m', {d_created}) AS month, "
            f"COALESCE(division, 'Unknown') AS division, COUNT(*) AS volume "
            f"FROM {fq} GROUP BY month, division"
        ),
        "v_dept_pic_performance": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_dept_pic_performance` AS "
            f"SELECT {d_created} AS day, {_EXTRA_DIMS_SQL}"
            f"COALESCE(department, 'Unknown') AS department, "
            f"COALESCE(pic, 'Unassigned') AS pic, COUNT(*) AS cases, "
            f"AVG(TIMESTAMP_DIFF(first_response_at, created_at, MINUTE)) AS avg_first_response_min, "
            f"AVG(TIMESTAMP_DIFF(resolved_at, created_at, MINUTE)) AS avg_resolution_min, "
            f"SAFE_DIVIDE(COUNTIF(resolved_at IS NOT NULL), COUNT(*)) AS resolution_rate "
            f"FROM {fq} GROUP BY day, channel, agent_id, department, pic ORDER BY cases DESC"
        ),
        "v_sla_achievement": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_sla_achievement` AS "
            f"SELECT {d_created} AS day, channel, COALESCE(division, 'Unknown') AS division, "
            f"COUNTIF(sla_deadline IS NOT NULL) AS with_sla, "
            f"COUNTIF(resolved_at IS NOT NULL AND resolved_at <= sla_deadline) AS met, "
            f"SAFE_DIVIDE(COUNTIF(resolved_at IS NOT NULL AND resolved_at <= sla_deadline), "
            f"COUNTIF(sla_deadline IS NOT NULL)) AS sla_achievement_rate "
            f"FROM {fq} GROUP BY day, channel, division"
        ),
        "v_reopen_rate": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_reopen_rate` AS "
            f"SELECT {d_created} AS day, {_EXTRA_DIMS_SQL}"
            f"COALESCE(dealer, 'Unknown') AS dealer, "
            f"COALESCE(department, 'Unknown') AS department, "
            f"COALESCE(pic, 'Unassigned') AS pic, COUNT(*) AS cases, "
            f"COUNTIF(reopen_count > 0) AS reopened, "
            f"SAFE_DIVIDE(COUNTIF(reopen_count > 0), COUNT(*)) AS reopen_rate "
            f"FROM {fq} GROUP BY day, channel, agent_id, dealer, department, pic"
        ),
        "v_resolution_time": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_resolution_time` AS "
            f"SELECT {d_resolved} AS day, channel, COALESCE(division, 'Unknown') AS division, "
            f"AVG(TIMESTAMP_DIFF(resolved_at, created_at, MINUTE)) AS avg_min, "
            f"APPROX_QUANTILES(TIMESTAMP_DIFF(resolved_at, created_at, MINUTE), 100)[OFFSET(50)] AS p50_min, "
            f"APPROX_QUANTILES(TIMESTAMP_DIFF(resolved_at, created_at, MINUTE), 100)[OFFSET(90)] AS p90_min "
            f"FROM {fq} WHERE resolved_at IS NOT NULL GROUP BY day, channel, division"
        ),
        "v_nps_by_agent": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_nps_by_agent` AS "
            f"SELECT {d_created} AS day, COALESCE(agent_id, 'Unassigned') AS agent_id, channel, "
            f"COUNTIF(nps_score IS NOT NULL) AS respondents, "
            f"SAFE_DIVIDE("
            f"COUNTIF(nps_score >= 9) - COUNTIF(nps_score IS NOT NULL AND nps_score <= 6), "
            f"COUNTIF(nps_score IS NOT NULL)) * 100 AS nps "
            f"FROM {fq} WHERE channel IN ('Phone', 'WhatsApp') GROUP BY day, agent_id, channel"
        ),
        # ── The three day-grain views (`v_volume_daily`,
        # `v_state_trend_daily`, `v_volume_by_type_division_daily`) are the
        # sources every period-scoped read filters through
        # (`query_adapter._day_grain_block_for_period`, `WHERE day BETWEEN
        # @start AND @end`). Their `day` column, and therefore every week
        # and month bucket derived from it, is a **UTC calendar day**:
        # `{d_created}` on a TIMESTAMP defaults to UTC in BigQuery.
        #
        # The Weekly Report picker builds its window from **browser-local**
        # dates and sends them as bare `from`/`to` date strings. For a
        # Malaysian tenant (UTC+8) the two disagree by 8 hours at both
        # edges: a case created 07:00 MYT on Fri 17 Jul is 23:00 UTC on
        # Thu 16 Jul and lands in the *previous* week's bucket, while one
        # created 23:00 MYT on Thu 23 Jul lands in the next. The visible
        # effect is a small, systematic shift of cases between adjacent
        # buckets -- not a total that is wrong by a fixed amount, which is
        # why it will not show up as an obvious error at the acceptance
        # gate; it will show up as "close but not quite" against a deck
        # that is presumably compiled in MYT.
        #
        # This is documented, not silently "fixed": changing these to
        # `DATE(created_at, 'Asia/Kuala_Lumpur')` would re-bucket every
        # historical figure on every existing dashboard in one deploy,
        # including the month-grain views patch 0020's live charts read.
        # P4 BUILT THAT FIX: `view_ddls(..., reporting_timezone=...)`, fed by
        # the `REPORTING_TIMEZONE` setting and defaulted to UTC, where the
        # default is the *identity transform* (byte-identical DDL, asserted in
        # test_bigquery_schema_timezone.py). The paragraphs above still
        # describe exactly what a tenant sees while it remains UTC, which is
        # every tenant until someone changes it deliberately -- so this is
        # updated rather than deleted. Before switching a live tenant, run
        # scripts/compare-reporting-timezone.py and keep its output: the switch
        # re-buckets every historical figure on every existing dashboard
        # here. Logged in the Package E spec's §11.4 discrepancy log so the
        # live reconciliation attributes any edge-of-window mismatch to this
        # rather than to a definitional difference. (Package E final fix,
        # finding I4.)
        "v_volume_daily": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_volume_daily` AS "
            f"SELECT {d_created} AS day, channel, COUNT(*) AS volume "
            f"FROM {fq} GROUP BY day, channel"
        ),
        "v_volume_weekly": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_volume_weekly` AS "
            f"SELECT DATE_TRUNC({d_created}, WEEK) AS week, channel, COUNT(*) AS volume "
            f"FROM {fq} GROUP BY week, channel"
        ),
        "v_channel_anomaly": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_channel_anomaly` AS "
            f"WITH daily AS (SELECT channel, {d_created} AS d, COUNT(*) AS v "
            f"FROM {fq} WHERE created_at IS NOT NULL GROUP BY channel, d), "
            f"cur AS (SELECT channel, v AS current_volume FROM daily "
            f"WHERE d = DATE_SUB(CURRENT_DATE(), INTERVAL 1 DAY)), "
            f"base AS (SELECT channel, AVG(v) AS baseline_mean, STDDEV(v) AS baseline_stddev "
            f"FROM daily WHERE d BETWEEN DATE_SUB(CURRENT_DATE(), INTERVAL 8 DAY) "
            f"AND DATE_SUB(CURRENT_DATE(), INTERVAL 2 DAY) GROUP BY channel) "
            f"SELECT b.channel, COALESCE(c.current_volume, 0) AS current_volume, "
            f"b.baseline_mean, b.baseline_stddev "
            f"FROM base b LEFT JOIN cur c USING (channel)"
        ),
        # Phase-3 additions
        "v_peak_hours": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_peak_hours` AS "
            f"SELECT EXTRACT(DAYOFWEEK FROM created_at{at_zone}) AS day_of_week, "
            f"EXTRACT(HOUR FROM created_at{at_zone}) AS hour_of_day, "
            f"channel, COUNT(*) AS volume "
            f"FROM {fq} WHERE created_at IS NOT NULL "
            f"GROUP BY day_of_week, hour_of_day, channel "
            f"ORDER BY day_of_week, hour_of_day"
        ),
        "v_complaint_type_ranking": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_complaint_type_ranking` AS "
            f"SELECT COALESCE(category, 'Unknown') AS category, "
            f"COALESCE(subcategory, 'Unknown') AS subcategory, "
            f"COALESCE(division, 'Unknown') AS division, "
            f"COUNT(*) AS cases, "
            f"SAFE_DIVIDE(COUNT(*), SUM(COUNT(*)) OVER ()) AS share_pct "
            f"FROM {fq} "
            f"GROUP BY category, subcategory, division "
            f"ORDER BY cases DESC"
        ),
        "v_tasks_per_agent": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_tasks_per_agent` AS "
            f"SELECT {d_created} AS day, COALESCE(agent_id, 'Unassigned') AS agent_id, "
            f"COALESCE(pic, 'Unassigned') AS pic, "
            f"COUNT(*) AS cases, "
            f"AVG(TIMESTAMP_DIFF(first_response_at, created_at, MINUTE)) AS avg_first_response_min, "
            f"AVG(TIMESTAMP_DIFF(resolved_at, created_at, MINUTE)) AS avg_resolution_min, "
            f"COUNTIF(status = 'resolved') AS resolved_cases "
            f"FROM {fq} GROUP BY day, agent_id, pic ORDER BY cases DESC"
        ),
        "v_first_response_by_channel": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_first_response_by_channel` AS "
            f"SELECT {d_created} AS day, channel, "
            f"AVG(TIMESTAMP_DIFF(first_response_at, created_at, MINUTE)) AS avg_first_response_min, "
            f"APPROX_QUANTILES(TIMESTAMP_DIFF(first_response_at, created_at, MINUTE), 100)[OFFSET(50)] AS p50_first_response_min, "
            f"APPROX_QUANTILES(TIMESTAMP_DIFF(first_response_at, created_at, MINUTE), 100)[OFFSET(90)] AS p90_first_response_min, "
            f"COUNT(*) AS with_first_response "
            f"FROM {fq} WHERE first_response_at IS NOT NULL GROUP BY day, channel"
        ),
        "v_case_lifecycle": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_case_lifecycle` AS "
            f"SELECT conversation_id, channel, "
            f"COALESCE(division, 'Unknown') AS division, "
            f"COALESCE(department, 'Unknown') AS department, "
            f"COALESCE(dealer, 'Unknown') AS dealer, "
            f"status, created_at, first_response_at, resolved_at, "
            f"TIMESTAMP_DIFF(first_response_at, created_at, MINUTE) AS first_response_minutes, "
            f"TIMESTAMP_DIFF(resolved_at, created_at, MINUTE) AS resolution_minutes, "
            f"reopen_count "
            f"FROM {fq} WHERE created_at IS NOT NULL"
        ),
        "v_state_trend": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_state_trend` AS "
            f"SELECT FORMAT_DATE('%Y-%m', {d_created}) AS month, "
            # Task 2 (Package E): month_start widens the view with a real DATE
            # so range queries can filter with a named parameter instead of
            # string-matching `month`. Same (month, status, division) grain as
            # before -- one row per group, unchanged -- so this is additive:
            # existing `SELECT *` readers keep getting identical rows plus one
            # new column.
            f"DATE_TRUNC({d_created}, MONTH) AS month_start, "
            f"status, "
            f"COALESCE(division, 'Unknown') AS division, "
            f"COUNT(*) AS cases "
            f"FROM {fq} WHERE created_at IS NOT NULL "
            f"GROUP BY month, month_start, status, division "
            f"ORDER BY month, status"
        ),
        # Task 2 (Package E) reopened: `v_state_trend` is grouped at month
        # grain, and `0020-reports-native-merge.patch`'s state-trend chart
        # reads it as lookup[f"{r.month}__{r.status}"] = r.cases -- an
        # *overwriting* assignment that assumes exactly one row per
        # (month, status, division). Widening THAT view to day grain (the
        # only way a week window's own total can be recovered -- a week
        # can't be reconstructed from a value already collapsed to a
        # month) would return ~30x the rows and silently corrupt that
        # chart, exactly like `v_volume_by_month_channel` would have (see
        # `v_volume_daily`'s comment above, and query_adapter.py's module
        # docstring). So this is a second, deliberately separate day-grain
        # view, not a widening of `v_state_trend` -- same precedent as
        # `v_volume_daily` alongside `v_volume_by_month_channel`. Do not
        # "tidy up" this duplication into one view; the two grains exist
        # because the plan's general prefer-widening-over-parallel-views
        # rule (Task 2 Step 3) is infeasible for exactly this shape.
        # `day` here is a UTC calendar day -- see the note above
        # `v_volume_daily` for the tenant-timezone consequence.
        "v_state_trend_daily": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_state_trend_daily` AS "
            f"SELECT {d_created} AS day, status, "
            f"COALESCE(division, 'Unknown') AS division, "
            f"COUNT(*) AS cases "
            f"FROM {fq} WHERE created_at IS NOT NULL "
            f"GROUP BY day, status, division"
        ),
        "v_resolution_sla_buckets": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_resolution_sla_buckets` AS "
            # P4: keyed on resolved_at. Grouping by creation date would put a
            # January case resolved in March into January's attainment figure.
            f"SELECT {d_resolved} AS day, {_EXTRA_DIMS_SQL}"
            f"COALESCE(case_type, 'Unknown') AS case_type, "
            f"{bucket_case} AS bucket_label, "
            f"COUNT(*) AS cases "
            f"FROM {fq} WHERE resolution_working_minutes IS NOT NULL "
            f"GROUP BY day, channel, agent_id, case_type, bucket_label"
        ),
        "v_dealer_escalation": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_dealer_escalation` AS "
            # P4: keyed on dealer_escalated_at, NOT created_at. A dealer's
            # turnaround clock starts when the escalation reaches them, so a
            # case created in May and escalated in June belongs to June's
            # rows -- which is why this view's monthly total does not sum to
            # that month's case count.
            f"SELECT {d_escalated} AS day, {_EXTRA_DIMS_SQL}"
            f"COALESCE(dealer, 'Unknown') AS dealer, "
            f"COUNT(*) AS cases_escalated, "
            f"AVG(TIMESTAMP_DIFF(resolved_at, dealer_escalated_at, HOUR)) / 24.0 AS avg_turnaround_days, "
            f"APPROX_QUANTILES(TIMESTAMP_DIFF(resolved_at, dealer_escalated_at, HOUR), 100)[OFFSET(50)] "
            f"/ 24.0 AS p50_turnaround_days, "
            f"APPROX_QUANTILES(TIMESTAMP_DIFF(resolved_at, dealer_escalated_at, HOUR), 100)[OFFSET(90)] "
            f"/ 24.0 AS p90_turnaround_days "
            f"FROM {fq} WHERE dealer_escalated_at IS NOT NULL GROUP BY day, channel, agent_id, dealer"
        ),
        "v_dealer_escalation_slowest_cases": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_dealer_escalation_slowest_cases` AS "
            f"SELECT conversation_id, COALESCE(dealer, 'Unknown') AS dealer, "
            f"TIMESTAMP_DIFF(resolved_at, dealer_escalated_at, HOUR) / 24.0 AS turnaround_days, "
            f"case_type, delay_reason "
            f"FROM {fq} WHERE dealer_escalated_at IS NOT NULL AND resolved_at IS NOT NULL "
            f"ORDER BY turnaround_days DESC LIMIT 50"
        ),
        "v_case_aging": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_case_aging` AS "
            f"SELECT conversation_id, COALESCE(case_type, 'Unknown') AS case_type, "
            f"COALESCE(division, 'Unknown') AS division, COALESCE(dealer, 'Unknown') AS dealer, "
            f"COALESCE(pic, 'Unassigned') AS pic, status, "
            f"channel, COALESCE(agent_id, 'Unassigned') AS agent_id, "
            f"COALESCE(case_state, 'unknown') AS case_state, created_at, "
            f"{d_created} AS day, "
            f"TIMESTAMP_DIFF(CURRENT_TIMESTAMP(), created_at, HOUR) / 24.0 AS age_days, "
            f"CASE "
            f"WHEN TIMESTAMP_DIFF(CURRENT_TIMESTAMP(), created_at, DAY) <= 3 THEN '1-3 days' "
            f"WHEN TIMESTAMP_DIFF(CURRENT_TIMESTAMP(), created_at, DAY) <= 6 THEN '4-6 days' "
            f"ELSE '7+ days' END AS bucket_label "
            f"FROM {fq} WHERE status IN ('open', 'pending') AND created_at IS NOT NULL "
            f"ORDER BY age_days DESC"
        ),
        "v_volume_by_type_division": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_volume_by_type_division` AS "
            f"SELECT FORMAT_DATE('%Y-%m', {d_created}) AS month, "
            # Task 2 (Package E): same additive month_start widening as
            # v_state_trend -- see that view's comment.
            f"DATE_TRUNC({d_created}, MONTH) AS month_start, "
            f"channel, "
            f"COALESCE(case_type, 'Unknown') AS case_type, "
            f"COALESCE(division, 'Unknown') AS division, COUNT(*) AS volume "
            f"FROM {fq} GROUP BY month, month_start, channel, case_type, division"
        ),
        # Task 2 (Package E) reopened: same two-grains-not-one reasoning as
        # v_state_trend_daily above -- v_volume_by_type_division is
        # month-grain and has no known fork consumer yet (checked in the
        # original Task 2 pass), but widening it to day grain would still
        # be a live landmine for whoever adds one later, using the exact
        # same SELECT * assumption every other reader in this codebase
        # uses. A separate day-grain sibling avoids ever having to find
        # out the hard way.
        # `day` here is a UTC calendar day -- see the note above
        # `v_volume_daily` for the tenant-timezone consequence.
        "v_volume_by_type_division_daily": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_volume_by_type_division_daily` AS "
            f"SELECT {d_created} AS day, channel, "
            f"COALESCE(case_type, 'Unknown') AS case_type, "
            f"COALESCE(division, 'Unknown') AS division, COUNT(*) AS volume "
            f"FROM {fq} GROUP BY day, channel, case_type, division"
        ),
        # Task 27 (C1-6/7, C2-3/8): concern x vehicle-model pivot at day grain,
        # so any week/month window can be summed from it. `vehicle_model` is the
        # `vehicle_model` conversation custom attribute (mapping.py). `channel`
        # and `dealer` ride along so the report filter bar can narrow it.
        # division/category/subcategory/vehicle_model stay NULL when unset: the
        # fork renders null as "Unspecified" and the totals keep agreeing with
        # the headline case count. `case_type` is COALESCEd like its siblings.
        "v_concern_model_pivot": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_concern_model_pivot` AS "
            f"SELECT {d_created} AS day, "
            f"COALESCE(case_type, 'Unknown') AS case_type, "
            f"channel, dealer, division, category, subcategory, vehicle_model, "
            f"COUNT(*) AS count "
            f"FROM {fq} WHERE created_at IS NOT NULL "
            f"GROUP BY day, case_type, channel, dealer, division, category, subcategory, "
            f"vehicle_model"
        ),
        # Task 28 (RFP 4.59, C1-9/10): response ranking per notified dealer or
        # department, day grain (by the day the target was notified) so any
        # week/month window sums from it. One row per escalation_targets entry.
        # `replied_on_time` was decided at mapping time (2 working hours, the
        # inbox calendar). `replied_on_time` is NULL when the outcome is not
        # known (window still open, reply tracking off, label-only target), so
        # `reply_measured` -- the targets with a decided outcome -- is the
        # denominator of the on-time rate, not `notified`. Resolution time is calendar hours notified -> resolved,
        # as v_dealer_escalation does. `dealer` is the target's own slug for a
        # dealer row (so a dealer scope can never see another dealer's row), and
        # the case's dealer label for a department row.
        "v_escalation_response": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_escalation_response` AS "
            f"SELECT day, case_type, channel, dealer, target_type, target, "
            f"COUNT(*) AS notified, "
            f"COUNTIF(on_time IS NOT NULL) AS reply_measured, "
            f"COUNTIF(on_time) AS replied_on_time, "
            f"COUNTIF(resolved_at IS NOT NULL) AS resolved, "
            f"COALESCE(SUM(IF(resolved_at >= notified_at, "
            f"TIMESTAMP_DIFF(resolved_at, notified_at, MINUTE) / 60.0, NULL)), 0.0) "
            f"AS resolution_hours_sum, "
            f"COUNTIF(resolved_at >= notified_at) AS resolution_timed "
            f"FROM (SELECT DATE(t.notified_at{_tz}) AS day, "
            f"COALESCE(c.case_type, 'Unknown') AS case_type, c.channel AS channel, "
            f"IF(t.target_type = 'dealer', t.target, c.dealer) AS dealer, "
            f"t.target_type AS target_type, t.target AS target, "
            f"t.replied_on_time AS on_time, c.resolved_at AS resolved_at, "
            f"t.notified_at AS notified_at "
            f"FROM {fq} AS c, UNNEST(c.escalation_targets) AS t "
            f"WHERE t.notified_at IS NOT NULL) "
            f"GROUP BY day, case_type, channel, dealer, target_type, target"
        ),
        "v_category_by_vehicle_model": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_category_by_vehicle_model` AS "
            f"SELECT COALESCE(category, 'Unknown') AS category, "
            f"COALESCE(subcategory, 'Unknown') AS subcategory, "
            f"COALESCE(vehicle_model, 'Unknown') AS vehicle_model, "
            f"COALESCE(case_type, 'Unknown') AS case_type, "
            f"COALESCE(case_detail, 'Unspecified') AS case_detail, COUNT(*) AS cases "
            f"FROM {fq} "
            f"GROUP BY category, subcategory, vehicle_model, case_type, case_detail "
            f"ORDER BY cases DESC"
        ),
        # P3: the client's concern pivot -- Level 1 (subcategory) nested under
        # its division, drilling into Level 2 (case_detail), with a grand total.
        #
        # `case_detail` is COALESCEd to 'Unspecified' rather than filtered out.
        # Dropping null-detail rows would make this pivot's total disagree with
        # the headline case count -- which is exactly the C2 297-vs-264
        # discrepancy the gap analysis raised as question Q8. One instance of
        # that problem is enough.
        # P4 task 7: per-dealer first response against a working-minutes
        # target. `first_response_working_minutes` has been stored since
        # Package E and read by nothing; P1 was its first reader, this is its
        # second.
        #
        # Cases with no first response are EXCLUDED, not counted as failures.
        # An open case has not missed the target -- it has not answered it, and
        # counting it against the rate would make attainment fall as volume
        # rises, which reads as a service regression that did not happen.
        # `measured_cases` ships alongside the percentage because 100% over 3
        # cases and 100% over 3,000 are different statements.
        "v_first_response_by_dealer": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_first_response_by_dealer` AS "
            f"SELECT {d_created} AS day, COALESCE(dealer, 'Unknown') AS dealer, "
            f"COUNT(*) AS measured_cases, "
            f"AVG(first_response_working_minutes) AS avg_first_response_working_min, "
            f"APPROX_QUANTILES(first_response_working_minutes, 100)[OFFSET(90)] "
            f"AS p90_first_response_working_min, "
            f"SAFE_DIVIDE("
            f"COUNTIF(first_response_working_minutes <= {int(first_response_target_minutes)}), "
            f"COUNT(*)) AS attainment_rate "
            f"FROM {fq} WHERE first_response_working_minutes IS NOT NULL "
            f"GROUP BY day, dealer"
        ),
        # P4 task 8 (§4.80): volume per label.
        #
        # UNNEST means a case with three labels appears in three buckets, so
        # this view's total is deliberately LARGER than the case count, and a
        # case with no labels does not appear at all. Both are correct for a
        # tag breakdown and both make the column un-summable -- which is why
        # /metrics/by-tag carries a note saying so.
        "v_volume_by_tag": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_volume_by_tag` AS "
            f"SELECT {d_created} AS day, tag, channel, COUNT(*) AS cases "
            f"FROM {fq}, UNNEST(labels) AS tag "
            f"GROUP BY day, tag, channel"
        ),
        "v_concern_pivot": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_concern_pivot` AS "
            f"SELECT FORMAT_DATE('%Y-%m', {d_created}) AS month, "
            f"COALESCE(division, 'Unknown') AS division, "
            f"COALESCE(subcategory, 'Unspecified') AS concern_level_1, "
            f"COALESCE(case_detail, 'Unspecified') AS concern_level_2, "
            f"COUNT(*) AS cases "
            f"FROM {fq} "
            f"GROUP BY ROLLUP(month, division, concern_level_1, concern_level_2)"
        ),
        # Task 29: widened ADDITIVELY -- `month` stays (Proton's Power BI Trend
        # page reads this view directly) beside the new day grain (any
        # week/month window sums from it); it also carries
        # `division` -- the series are per (state, escalated_to, division), so a
        # consumer must SUM across divisions, never overwrite one with another.
        # `escalated_to` is dealer | hq | none; `temp_closed` is its own state.
        # P3: the four series the client's status slide asks for, from the
        # real case_state -- not inferred from Chatwoot's `status`, which
        # cannot distinguish WIP from temp-closed. `v_state_trend` above still
        # reads `status` and is deliberately untouched.
        #
        # A NULL case_state reports as 'unknown', never folded into 'closed' or
        # 'open': every row synced before P3 has none, and quietly assigning
        # them a state would invent a trend.
        "v_case_state_trend": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_case_state_trend` AS "
            f"SELECT FORMAT_DATE('%Y-%m', {d_created}) AS month, "
            f"{d_created} AS day, "
            f"CASE WHEN case_state IS NULL OR TRIM(case_state) = '' THEN 'unknown' "
            f"WHEN UPPER(case_state) = 'WIP' THEN 'wip' "
            f"WHEN UPPER(case_state) = 'TEMP_CLOSED' THEN 'temp_closed' "
            f"WHEN UPPER(case_state) IN ('SOLVED', 'CLOSED') THEN 'closed' "
            f"ELSE LOWER(case_state) END AS case_state, "
            f"COALESCE(escalated_to, 'none') AS escalated_to, "
            f"COALESCE(division, 'Unknown') AS division, channel, dealer, "
            f"COUNT(*) AS cases "
            f"FROM {fq} WHERE created_at IS NOT NULL "
            f"GROUP BY month, day, case_state, escalated_to, division, channel, dealer"
        ),
        # ── P8 task 8: the four AI performance reports (§4.56 ①-④ plus the
        # satisfaction split). See `_HUMAN_TOUCH_SQL` above for why none of
        # them reads `resolved_by`.
        #
        # Every rate ships its denominator, and the denominator is `cases`
        # (every case in the bucket), not `resolved` -- an AI resolution rate
        # computed over resolved cases only rises as the backlog grows, which
        # reads as an improvement that did not happen.
        "v_ai_resolution": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_ai_resolution` AS "
            f"SELECT {d_created} AS day, channel, "
            f"COUNT(*) AS cases, "
            f"COUNTIF{_AI_RESOLVED_SQL} AS ai_resolved, "
            f"COUNTIF{_AGENT_RESOLVED_SQL} AS agent_resolved, "
            f"COUNTIF(NOT ({_RESOLVED_SQL})) AS unresolved, "
            f"SAFE_DIVIDE(COUNTIF{_AI_RESOLVED_SQL}, COUNT(*)) AS ai_resolution_rate, "
            f"SAFE_DIVIDE(COUNTIF{_AGENT_RESOLVED_SQL}, COUNT(*)) AS agent_resolution_rate, "
            f"{_sql_string(AI_RESOLUTION_BASIS)} AS resolution_basis "
            f"FROM {fq} GROUP BY day, channel, resolution_basis"
        ),
        # Long form, one row per bucket, deliberately three buckets and not
        # two: `ai_resolved + agent_resolved` alone would not sum to the case
        # count, and a reader who checks (they do) would find the report
        # disagreeing with the headline volume -- the same C2 discrepancy
        # `v_concern_pivot` was written to avoid.
        "v_ai_vs_human": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_ai_vs_human` AS "
            # The window runs over the grouped rows in an outer SELECT:
            # BigQuery rejects a PARTITION BY on the raw column of a grouped
            # query ("neither grouped nor aggregated").
            f"SELECT day, channel, resolution_path, cases, "
            f"SUM(cases) OVER (PARTITION BY day, channel) AS cases_in_bucket, "
            f"resolution_basis FROM ("
            f"SELECT {d_created} AS day, channel, "
            f"CASE WHEN NOT ({_RESOLVED_SQL}) THEN 'unresolved' "
            f"WHEN {_HUMAN_TOUCH_SQL} THEN 'agent_resolved' "
            f"ELSE 'ai_resolved' END AS resolution_path, "
            f"COUNT(*) AS cases, "
            f"{_sql_string(AI_RESOLUTION_BASIS)} AS resolution_basis "
            f"FROM {fq} GROUP BY day, channel, resolution_path, resolution_basis)"
        ),
        # A `not_classified` bucket of its own, never folded into another
        # reason: an escalation nobody classified is a gap in classification,
        # not a category of problem.
        "v_ai_escalation_reasons": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_ai_escalation_reasons` AS "
            f"SELECT day, handoff_reason, cases, "
            f"SUM(cases) OVER (PARTITION BY day) AS escalated_cases, "
            f"SAFE_DIVIDE(cases, SUM(cases) OVER (PARTITION BY day)) "
            f"AS share_of_escalations, "
            f"handoff_reason_basis FROM ("
            f"SELECT {d_created} AS day, "
            f"COALESCE(NULLIF(TRIM(subcategory), ''), 'not_classified') AS handoff_reason, "
            f"COUNT(*) AS cases, "
            f"{_sql_string(AI_HANDOFF_REASON_BASIS)} AS handoff_reason_basis "
            f"FROM {fq} WHERE {_HUMAN_TOUCH_SQL} "
            f"GROUP BY day, handoff_reason, handoff_reason_basis) "
            f"ORDER BY cases DESC"
        ),
        "v_ai_deflection": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_ai_deflection` AS "
            f"SELECT {d_created} AS day, channel, "
            f"COUNT(*) AS cases, "
            f"COUNTIF{_AI_RESOLVED_SQL} AS deflected, "
            f"COUNTIF({_HUMAN_TOUCH_SQL}) AS human_involved, "
            f"SAFE_DIVIDE(COUNTIF{_AI_RESOLVED_SQL}, COUNT(*)) AS deflection_rate, "
            f"{_sql_string(AI_DEFLECTION_DEFINITION)} AS deflection_definition "
            f"FROM {fq} GROUP BY day, channel, deflection_definition"
        ),
        # The satisfaction split. `respondents` is the denominator of both
        # rates and is not the same as `cases` -- a path with better CSAT and
        # a quarter of the response rate is not a better path, and the reader
        # needs both numbers to see that.
        "v_csat_by_resolution": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_csat_by_resolution` AS "
            f"SELECT {d_created} AS day, channel, "
            f"CASE WHEN NOT ({_RESOLVED_SQL}) THEN 'unresolved' "
            f"WHEN {_HUMAN_TOUCH_SQL} THEN 'agent_resolved' "
            f"ELSE 'ai_resolved' END AS resolution_path, "
            f"COUNT(*) AS cases, "
            f"COUNTIF(csat_score IS NOT NULL) AS respondents, "
            f"AVG(csat_score) AS avg_score, "
            f"SAFE_DIVIDE(COUNTIF(csat_score >= 4), COUNTIF(csat_score IS NOT NULL)) "
            f"AS satisfied_rate, "
            f"{_sql_string(AI_RESOLUTION_BASIS)} AS resolution_basis "
            f"FROM {fq} GROUP BY day, channel, resolution_path, resolution_basis"
        ),
        # ── Wave 2 task 27: ⑤ accuracy proxy.
        "v_ai_accuracy": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_ai_accuracy` AS "
            f"SELECT {d_created} AS day, channel, "
            f"COUNTIF{_AI_RESOLVED_SQL} AS ai_resolved, "
            f"COUNTIF({_AI_RESOLVED_SQL} AND reopen_count IS NULL) "
            f"AS ai_resolved_reopen_unknown, "
            f"COUNTIF({_AI_RESOLVED_SQL} AND reopen_count > 0) "
            f"AS ai_resolved_reopened, "
            f"COUNTIF({_AI_RESOLVED_SQL} AND reopen_count = 0) "
            f"AS ai_resolved_not_reopened, "
            f"SAFE_DIVIDE(COUNTIF({_AI_RESOLVED_SQL} AND reopen_count = 0), "
            f"COUNTIF({_AI_RESOLVED_SQL} AND reopen_count IS NOT NULL)) AS accuracy_rate, "
            f"{_sql_string(AI_ACCURACY_BASIS)} AS accuracy_basis "
            f"FROM {fq} GROUP BY day, channel, accuracy_basis"
        ),
        # ⑦ root cause proxy: weekly category/subcategory volume with
        # week-over-week change. `day` is the Monday of the week so the shared
        # period filter (`day BETWEEN`) works. The previous week is an exact
        # self-join, not LAG: LAG would compare against the last week the
        # issue appeared, and a gap week must read as zero.
        "v_ai_root_cause": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_ai_root_cause` AS "
            f"WITH w AS (SELECT DATE_TRUNC({d_created}, WEEK(MONDAY)) AS day, "
            f"COALESCE(NULLIF(TRIM(category), ''), 'not_classified') AS category, "
            f"COALESCE(NULLIF(TRIM(subcategory), ''), 'not_classified') AS subcategory, "
            f"COUNT(*) AS cases, "
            f"COUNTIF({_HUMAN_TOUCH_SQL}) AS escalated_cases "
            f"FROM {fq} GROUP BY 1, 2, 3) "
            f"SELECT w.day, w.category, w.subcategory, w.cases, w.escalated_cases, "
            f"COALESCE(p.cases, 0) AS prev_week_cases, "
            f"w.cases - COALESCE(p.cases, 0) AS wow_change, "
            f"w.day < DATE_TRUNC({_today}, WEEK(MONDAY)) AS week_complete, "
            f"SAFE_DIVIDE(w.cases - COALESCE(p.cases, 0), NULLIF(p.cases, 0)) AS wow_growth_rate, "
            f"{_sql_string(AI_ROOT_CAUSE_BASIS)} AS root_cause_basis "
            f"FROM w LEFT JOIN w AS p ON p.category = w.category "
            f"AND p.subcategory = w.subcategory "
            f"AND p.day = DATE_SUB(w.day, INTERVAL 7 DAY)"
        ),
        # ⑧ KB improvement: topics the bot could not answer.
        "v_ai_kb_improvement": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_ai_kb_improvement` AS "
            f"SELECT {d_created} AS day, "
            f"COALESCE(NULLIF(TRIM(category), ''), 'not_classified') AS topic, "
            f"COUNT(*) AS unanswered_cases, "
            f"'Add or extend an FAQ entry covering this topic' AS faq_suggestion, "
            f"{_sql_string(AI_KB_IMPROVEMENT_BASIS)} AS kb_basis "
            f"FROM {fq} "
            f"WHERE LOWER(TRIM(COALESCE(subcategory, ''))) = 'unresolved query' "
            f"OR 'escalate' IN UNNEST(labels) "
            f"GROUP BY day, topic, faq_suggestion, kb_basis"
        ),
        # ── P8 task 9: KB coverage.
        #
        # The score floor (`KB_SCORE_FLOOR`, default 0.55) is applied UPSTREAM,
        # inside the live-FAQ search, and the per-enquiry match score is not
        # persisted anywhere the warehouse can see. What IS observable is the
        # consequence: an enquiry the KB could not answer above the floor is
        # the one the bot classified `Subcategory='Unresolved Query'` before
        # handing off (see `features/chat/prompts.py`). So coverage is measured
        # from that classification, and `coverage_basis` says which floor was
        # in force so a coverage figure cannot be compared across a floor
        # change without noticing.
        #
        # An `Unresolved Query` counts AGAINST coverage rather than being
        # excluded, which is the whole point -- excluding the failures would
        # make coverage rise as the KB got worse.
        "v_kb_coverage": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_kb_coverage` AS "
            f"SELECT {d_created} AS day, channel, "
            f"COALESCE(division, 'Unknown') AS division, "
            f"COUNT(*) AS enquiries, "
            f"COUNTIF(LOWER(TRIM(COALESCE(subcategory, ''))) = 'unresolved query') "
            f"AS unresolved_queries, "
            f"COUNTIF(LOWER(TRIM(COALESCE(subcategory, ''))) != 'unresolved query') "
            f"AS matched_enquiries, "
            f"SAFE_DIVIDE("
            f"COUNTIF(LOWER(TRIM(COALESCE(subcategory, ''))) != 'unresolved query'), "
            f"COUNT(*)) AS coverage_rate, "
            f"{_sql_string(kb_coverage_basis(kb_score_floor))} AS coverage_basis "
            f"FROM {fq} GROUP BY day, channel, division, coverage_basis"
        ),
    }

    # ── P8 task 6: CSAT per agent.
    #
    # A SIBLING of `v_csat`, never a widening of it. `v_csat` is grouped by
    # channel and read by live dashboards; adding `agent_id` to it would
    # multiply its rows and silently change every tile built on it. So `v_csat`
    # above is byte-identical (`test_v_csat_is_completely_unchanged`) and this
    # is a second view.
    #
    # **The ranking floor suppresses the RANKING, not the row.** An agent with
    # one 5-star response next to one with 200 responses averaging 4.7 is not
    # a comparison, and publishing it as a league table is how a measurement
    # becomes a grievance. But hiding the low-sample agent entirely makes the
    # list look complete when it is not -- the reader cannot tell "this agent
    # has too few ratings to rank" from "this agent has no cases". So every
    # agent gets a row with their real `respondents` count, and
    # `rank_in_channel` is NULL below the floor while `is_rankable` says why.
    # `ranking_min_samples` travels ON the row so a consumer renders the
    # actual configured floor rather than a hardcoded guess.
    #
    # **Every rate ships its denominator.** `avg_score` and `satisfied_rate`
    # are meaningless without `respondents`, and `respondents` is meaningless
    # without `cases` -- 100% satisfied over 2 responses from 300 cases is a
    # response-rate story, not a satisfaction story.
    #
    # **An agent with no ratings has a NULL score, never a 0.** `AVG` over an
    # all-NULL column is NULL and it is deliberately not COALESCEd: 0 is the
    # worst possible rating and "nobody answered" is not a rating at all. The
    # partition trick in `rank_in_channel` (`PARTITION BY ... is_rankable`)
    # exists so the suppressed rows do not consume rank positions -- ranking
    # over every row and then blanking some would leave the visible ranks
    # reading 1, 3, 7.
    if csat_by_agent_enabled:
        floor = int(csat_ranking_min_samples)
        ddls[CSAT_BY_AGENT_VIEW] = (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.{CSAT_BY_AGENT_VIEW}` AS "
            f"WITH per_agent AS (SELECT {d_created} AS day, "
            f"COALESCE(agent_id, 'Unassigned') AS agent_id, channel, "
            f"COUNT(*) AS cases, "
            f"COUNTIF(csat_score IS NOT NULL) AS respondents, "
            f"AVG(csat_score) AS avg_score, "
            f"COUNTIF(csat_score >= 4) AS satisfied, "
            f"SAFE_DIVIDE(COUNTIF(csat_score >= 4), COUNTIF(csat_score IS NOT NULL)) "
            f"AS satisfied_rate "
            f"FROM {fq} GROUP BY day, agent_id, channel) "
            f"SELECT day, agent_id, channel, cases, respondents, avg_score, "
            f"satisfied, satisfied_rate, "
            f"{floor} AS ranking_min_samples, "
            f"respondents >= {floor} AS is_rankable, "
            f"CASE WHEN respondents >= {floor} THEN RANK() OVER ("
            f"PARTITION BY day, channel, respondents >= {floor} "
            f"ORDER BY avg_score DESC) END AS rank_in_channel "
            f"FROM per_agent"
        )

    # ── P9 task 4: the hourly channel-volume anomaly source.
    #
    # A SIBLING of `v_channel_anomaly`, never a widening of it. The daily view
    # above is byte-identical (`test_the_daily_detector_is_completely_unchanged`)
    # and is what the deployed anomaly page and the report scheduler still read.
    #
    # **The baseline is the SAME HOUR ACROSS PRECEDING DAYS, never the trailing
    # hours of today.** That is what `same_hour` (`WHERE hour_of_day =
    # <reference hour>`) plus `GROUP BY channel, hour_of_day` plus the
    # `USING (channel, hour_of_day)` join express, and it is the whole design:
    # comparing 14:00 against 13:00, 12:00 and 11:00 flags every lunchtime dip
    # and every morning ramp as an anomaly, and a detector that fires on the
    # daily traffic shape is one an operator mutes within a week -- after which
    # it detects nothing at all, forever.
    #
    # **`min_baseline` travels ON the row and is not a filter.** No `WHERE`
    # removes a low-volume hour, for the reason `v_csat_by_agent`'s ranking
    # floor is also not a filter: "we did not look" and "we looked and it was
    # fine" have to stay distinguishable on the dashboard (P5's `no_data`
    # principle). So a below-floor hour is present, carries its real
    # `current_volume`, and says `has_sufficient_volume = false` -- the
    # dashboard renders it as "insufficient volume", not as normal.
    #
    # The floor is mandatory rather than a refinement: at 03:00 a channel's
    # baseline may be 0.3 cases an hour, two cases is then a z-score of 6, and
    # without the floor the detector alerts every single night.
    #
    # **The reference bucket is the last COMPLETE hour**, not the hour in
    # progress. `TIMESTAMP_TRUNC(TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 1
    # HOUR), HOUR)` is the same choice the daily view makes with yesterday: a
    # partially-elapsed bucket is systematically under-counted against complete
    # ones, so every query would see the current hour as a collapse in volume.
    # (Hour truncation is zone-independent for every zone in
    # SUPPORTED_REPORTING_TIMEZONES -- all whole-hour offsets.)
    #
    # `baseline_days` is emitted because the mean is over days that had ANY
    # traffic in that hour: an hour with zero conversations produces no row in
    # `hourly` and is absent rather than zero, which raises the mean for sparse
    # hours. That bias is conservative -- a higher baseline makes a spike LESS
    # likely to be flagged -- and the floor suppresses exactly the sparse hours
    # where it is largest, so it is documented rather than corrected with a
    # generated day spine.
    #
    # No z-score and no flagged/normal verdict here, deliberately: that
    # decision lives once, in `features/metrics/anomaly.py`
    # (`evaluate_hourly_anomalies`), exactly as it does for the daily grain.
    # Two implementations of one threshold is a drift waiting to happen.
    # `min_baseline` and `zscore_k` are echoed as columns only so a Looker tile
    # renders the configured values instead of a hardcoded guess.
    if anomaly_hourly_enabled:
        hourly_floor = int(anomaly_hourly_min_baseline)
        hourly_k = float(anomaly_hourly_zscore_k)
        ref_ts = "TIMESTAMP_TRUNC(TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 1 HOUR), HOUR)"
        ref_day = f"DATE({ref_ts}{_tz})"
        ref_hour = f"EXTRACT(HOUR FROM {ref_ts}{at_zone})"
        ddls["v_channel_anomaly_hourly"] = (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_channel_anomaly_hourly` AS "
            f"WITH hourly AS (SELECT channel, {d_created} AS d, "
            f"EXTRACT(HOUR FROM created_at{at_zone}) AS hour_of_day, COUNT(*) AS v "
            f"FROM {fq} WHERE created_at IS NOT NULL GROUP BY channel, d, hour_of_day), "
            f"same_hour AS (SELECT * FROM hourly WHERE hour_of_day = {ref_hour}), "
            f"cur AS (SELECT channel, hour_of_day, v AS current_volume FROM same_hour "
            f"WHERE d = {ref_day}), "
            f"base AS (SELECT channel, hour_of_day, AVG(v) AS baseline_mean, "
            f"STDDEV(v) AS baseline_stddev, COUNT(*) AS baseline_days FROM same_hour "
            f"WHERE d BETWEEN DATE_SUB({ref_day}, INTERVAL {HOURLY_BASELINE_DAYS} DAY) "
            f"AND DATE_SUB({ref_day}, INTERVAL 1 DAY) "
            f"GROUP BY channel, hour_of_day) "
            f"SELECT b.channel, b.hour_of_day, {ref_day} AS day, "
            f"COALESCE(c.current_volume, 0) AS current_volume, "
            f"b.baseline_mean, b.baseline_stddev, b.baseline_days, "
            f"{hourly_floor} AS min_baseline, "
            f"b.baseline_mean >= {hourly_floor} AS has_sufficient_volume, "
            f"{hourly_k} AS zscore_k "
            f"FROM base b LEFT JOIN cur c USING (channel, hour_of_day)"
        )

    # ── Task 33 (RFP 4.56-4): AI handoffs by the AI's OWN stamped reason.
    #
    # The same row shape as `v_ai_escalation_reasons` (day, handoff_reason,
    # cases, escalated_cases, share_of_escalations, handoff_reason_basis) plus
    # `channel` and the raw `handoff_reason_code`, so the Bot report's existing
    # block renders it unchanged when ai-performance reads it instead. Only
    # cases the AI handed off -- `ai_handoff_reason IS NOT NULL` -- so a human
    # escalation, which carries no stamp, is never counted as an AI one. The
    # share is within the day and channel.
    if ai_handoff_reason_report_enabled:
        label = (
            "CASE ai_handoff_reason "
            + " ".join(
                f"WHEN {_sql_string(code)} THEN {_sql_string(text)}"
                for code, text in AI_HANDOFF_REASON_LABELS.items()
            )
            + " ELSE ai_handoff_reason END"
        )
        ddls[AI_HANDOFF_REASONS_VIEW] = (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.{AI_HANDOFF_REASONS_VIEW}` AS "
            f"SELECT day, channel, handoff_reason_code, handoff_reason, cases, "
            f"SUM(cases) OVER (PARTITION BY day, channel) AS escalated_cases, "
            f"SAFE_DIVIDE(cases, SUM(cases) OVER (PARTITION BY day, channel)) "
            f"AS share_of_escalations, "
            f"handoff_reason_basis FROM ("
            f"SELECT {d_created} AS day, channel, "
            f"ai_handoff_reason AS handoff_reason_code, "
            f"{label} AS handoff_reason, "
            f"COUNT(*) AS cases, "
            f"{_sql_string(AI_HANDOFF_REASON_STAMPED_BASIS)} AS handoff_reason_basis "
            f"FROM {fq} WHERE ai_handoff_reason IS NOT NULL "
            f"GROUP BY day, channel, handoff_reason_code, handoff_reason, "
            f"handoff_reason_basis)"
        )

    # ── Task 33 (RFP 4.56-5): suggest-mode draft acceptance, with the reopen
    # outcome of each case. One row per (day, channel, assignee, outcome).
    # `scored`/`similarity_sum` let a window re-average the similarity without
    # averaging averages (a resolve-time discard has no similarity). The
    # `COALESCE(reopen_count, 0) = 0` reading is deliberate and printed in the
    # basis: the reopen writer only ever writes on a reopen, so NULL is "never
    # reopened" once reopen tracking is on (unlike `v_ai_accuracy`, which
    # waits for an explicit 0 that is never written).
    if ai_draft_accuracy_report_enabled:
        outcomes = ", ".join(_sql_string(o) for o in AI_DRAFT_OUTCOMES)
        ddls[AI_DRAFT_ACCURACY_VIEW] = (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.{AI_DRAFT_ACCURACY_VIEW}` AS "
            f"SELECT {d_created} AS day, channel, "
            f"COALESCE(agent_id, 'Unassigned') AS agent_id, "
            f"ai_draft_outcome AS draft_outcome, "
            f"COUNT(*) AS drafts, "
            f"COUNTIF(COALESCE(reopen_count, 0) = 0) AS not_reopened, "
            f"COUNTIF(reopen_count > 0) AS reopened, "
            f"COUNTIF(ai_draft_similarity IS NOT NULL) AS scored, "
            f"SUM(ai_draft_similarity) AS similarity_sum, "
            f"{_sql_string(AI_DRAFT_ACCURACY_BASIS)} AS accuracy_basis "
            f"FROM {fq} WHERE ai_draft_outcome IN ({outcomes}) "
            f"GROUP BY day, channel, agent_id, draft_outcome, accuracy_basis"
        )

    ddls.update(
        _task32_view_ddls(
            project,
            dataset,
            fq,
            complaint_ranking_enabled=complaint_ranking_enabled,
            complaint_root_cause_enabled=complaint_root_cause_enabled,
            response_attainment_enabled=response_attainment_enabled,
            sla_ack_minutes_by_channel_json=sla_ack_minutes_by_channel_json,
            response_attainment_working_hours=response_attainment_working_hours,
        )
    )
    return ddls


def _task32_view_ddls(
    project: str,
    dataset: str,
    fq: str,
    *,
    complaint_ranking_enabled: bool,
    complaint_root_cause_enabled: bool,
    response_attainment_enabled: bool,
    sla_ack_minutes_by_channel_json: str,
    response_attainment_working_hours: bool,
) -> dict[str, str]:
    """The Task 32 views, each only while its flag is on (off: no key at all,
    so `ensure_views` creates nothing). Split out of `view_ddls`, which is
    already at the linter's statement limit.

    All Kuala Lumpur time (`KL_TIMEZONE`), all day grain (the root cause at
    week grain, its `day` the week's Monday like `v_ai_root_cause`) so any
    period can be summed from them, and the three filterable ones carry
    `channel` and `dealer` for the filter bar and the dealer data scope.
    """
    kl_day = f"DATE(created_at, '{KL_TIMEZONE}')"
    kl_at = f" AT TIME ZONE '{KL_TIMEZONE}'"
    complaints = f"WHERE created_at IS NOT NULL AND {_COMPLAINT_SQL}"
    ddls: dict[str, str] = {}

    # RFP 4.70: complaints ranked by concern. The labels COALESCE to 'Unknown'
    # exactly like `v_complaint_type_ranking`, whose block this replaces on
    # /metrics/callcenter, so the Departments page reads the same labels.
    if complaint_ranking_enabled:
        ddls[COMPLAINT_RANKING_VIEW] = (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.{COMPLAINT_RANKING_VIEW}` AS "
            f"SELECT {kl_day} AS day, channel, dealer, "
            f"COALESCE(NULLIF(TRIM(division), ''), 'Unknown') AS division, "
            f"COALESCE(NULLIF(TRIM(category), ''), 'Unknown') AS category, "
            f"COALESCE(NULLIF(TRIM(subcategory), ''), 'Unknown') AS subcategory, "
            f"COUNT(*) AS cases "
            f"FROM {fq} {complaints} "
            f"GROUP BY day, channel, dealer, division, category, subcategory"
        )
        # RFP 4.70: complaint volume by KL day of week (BigQuery's DAYOFWEEK,
        # 1 = Sunday) and hour, with the KL day so a period can be applied.
        ddls[COMPLAINT_PEAK_HOURS_VIEW] = (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.{COMPLAINT_PEAK_HOURS_VIEW}` AS "
            f"SELECT {kl_day} AS day, "
            f"EXTRACT(DAYOFWEEK FROM created_at{kl_at}) AS day_of_week, "
            f"EXTRACT(HOUR FROM created_at{kl_at}) AS hour_of_day, "
            f"channel, dealer, COUNT(*) AS cases "
            f"FROM {fq} {complaints} "
            f"GROUP BY day, day_of_week, hour_of_day, channel, dealer"
        )

    # RFP 4.56-7: `v_ai_root_cause`'s row shape (the Bot report's Recurring
    # Issues block keys a row by category/subcategory), complaints only, plus
    # the fourth taxonomy level: `case_details` (case_detail, cases) largest
    # first, and `case_detail_recorded` so a thin breakdown reads as thin. A
    # NULL array (no detail recorded) reaches the client as an empty list.
    if complaint_root_cause_enabled:
        ddls[COMPLAINT_ROOT_CAUSE_VIEW] = (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.{COMPLAINT_ROOT_CAUSE_VIEW}` AS "
            f"WITH c AS (SELECT DATE_TRUNC({kl_day}, WEEK(MONDAY)) AS day, "
            f"COALESCE(NULLIF(TRIM(category), ''), 'not_classified') AS category, "
            f"COALESCE(NULLIF(TRIM(subcategory), ''), 'not_classified') AS subcategory, "
            f"NULLIF(TRIM(case_detail), '') AS case_detail, "
            f"{_HUMAN_TOUCH_SQL} AS escalated "
            f"FROM {fq} {complaints}), "
            f"w AS (SELECT day, category, subcategory, COUNT(*) AS cases, "
            f"COUNTIF(escalated) AS escalated_cases, "
            f"COUNTIF(case_detail IS NOT NULL) AS case_detail_recorded "
            f"FROM c GROUP BY day, category, subcategory), "
            f"d AS (SELECT day, category, subcategory, "
            f"ARRAY_AGG(STRUCT(case_detail, cases) ORDER BY cases DESC, case_detail) "
            f"AS case_details "
            f"FROM (SELECT day, category, subcategory, case_detail, COUNT(*) AS cases "
            f"FROM c WHERE case_detail IS NOT NULL "
            f"GROUP BY day, category, subcategory, case_detail) "
            f"GROUP BY day, category, subcategory) "
            f"SELECT w.day, w.category, w.subcategory, w.cases, w.escalated_cases, "
            f"w.case_detail_recorded, d.case_details, "
            f"COALESCE(p.cases, 0) AS prev_week_cases, "
            f"w.cases - COALESCE(p.cases, 0) AS wow_change, "
            f"w.day < DATE_TRUNC(CURRENT_DATE('{KL_TIMEZONE}'), WEEK(MONDAY)) "
            f"AS week_complete, "
            f"SAFE_DIVIDE(w.cases - COALESCE(p.cases, 0), NULLIF(p.cases, 0)) "
            f"AS wow_growth_rate, "
            f"{_sql_string(COMPLAINT_ROOT_CAUSE_BASIS)} AS root_cause_basis "
            f"FROM w LEFT JOIN d ON d.day = w.day AND d.category = w.category "
            f"AND d.subcategory = w.subcategory "
            f"LEFT JOIN w AS p ON p.category = w.category "
            f"AND p.subcategory = w.subcategory "
            f"AND p.day = DATE_SUB(w.day, INTERVAL 7 DAY)"
        )

    # RFP 4.65 / C1-S8: per channel and KL day, how many cases, how many were
    # answered, and -- only where the channel has a target -- how many were
    # answered within it (`met`) and how many have no reply and are older
    # than it (`overdue`: still open past the target, aged to now, or closed
    # without a reply after it, aged to `resolved_at`). The rest of the
    # unanswered cases split into `in_flight` (still open inside the target,
    # not judged yet) and `closed_unanswered` (closed with no reply inside it,
    # never judged, outside the denominator): on a target row
    # cases - responded = overdue + in_flight + closed_unanswered. All four
    # are NULL, never 0, with no target. The response clock is the SLA engine's
    # (`SLA_WORKING_HOURS_ENABLED`): working minutes on the inbox's hours,
    # else wall-clock minutes. The age is wall-clock on both clocks (SQL
    # cannot walk an inbox's working hours), so on the working clock it is an
    # upper bound: a case can be overdue here before its working-hours target
    # has run out. Attainment is conservative for those, never flattering.
    if response_attainment_enabled:
        if response_attainment_working_hours:
            response_sql, clock = "first_response_working_minutes", "working"
        else:
            response_sql = "TIMESTAMP_DIFF(first_response_at, created_at, SECOND) / 60.0"
            clock = "calendar"
        ddls[RESPONSE_ATTAINMENT_VIEW] = (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.{RESPONSE_ATTAINMENT_VIEW}` AS "
            f"SELECT day, channel, dealer, target_minutes, clock, COUNT(*) AS cases, "
            f"COUNTIF(response_minutes IS NOT NULL) AS responded, "
            f"IF(target_minutes IS NULL, NULL, "
            f"COUNTIF(response_minutes <= target_minutes)) AS met, "
            f"IF(target_minutes IS NULL, NULL, "
            f"COUNTIF(response_minutes IS NULL AND age_minutes > target_minutes)) AS overdue, "
            f"IF(target_minutes IS NULL, NULL, "
            f"COUNTIF(response_minutes IS NULL AND resolved_at IS NULL "
            f"AND age_minutes <= target_minutes)) AS in_flight, "
            f"IF(target_minutes IS NULL, NULL, "
            f"COUNTIF(response_minutes IS NULL AND resolved_at IS NOT NULL "
            f"AND age_minutes <= target_minutes)) AS closed_unanswered "
            f"FROM (SELECT {kl_day} AS day, channel, dealer, resolved_at, "
            f"{response_sql} AS response_minutes, "
            f"TIMESTAMP_DIFF(COALESCE(resolved_at, CURRENT_TIMESTAMP()), created_at, SECOND) "
            f"/ 60.0 AS age_minutes, "
            f"{_attainment_target_sql(sla_ack_minutes_by_channel_json)} AS target_minutes, "
            f"'{clock}' AS clock "
            f"FROM {fq} WHERE created_at IS NOT NULL) "
            f"GROUP BY day, channel, dealer, target_minutes, clock"
        )
    return ddls


def view_ddls_for_settings(settings: Any) -> dict[str, str]:
    """`view_ddls` with the tenant's own settings.

    The one place the settings -> DDL arguments mapping lives: `ensure_views`
    builds the live views from it, and the query adapter derives its report
    queries from the same DDL (`windowed_aggregate_sql`). Two copies of this
    argument list could drift (a time zone applied to the views but not to the
    window), and that is the kind of drift this module has been bitten by.
    """
    return view_ddls(
        settings.bigquery_project_id,
        settings.bigquery_dataset,
        settings.bigquery_conversations_table,
        settings.resolution_sla_targets_json,
        # P4: UTC unless the tenant deliberately changed it. Note this
        # RE-CREATES every view -- switching the zone re-buckets all history
        # on the next ensure_views() run, which is why it is an operator
        # decision, not a deploy-time default.
        settings.reporting_timezone,
        # `first_response_target_minutes` is skipped deliberately: there is no
        # setting for it (checked -- `config.py` has no such field), so it
        # keeps its 120-minute default rather than being invented here.
        csat_by_agent_enabled=settings.csat_by_agent_enabled,
        csat_ranking_min_samples=settings.csat_ranking_min_samples,
        # P8 task 9: `v_kb_coverage` prints the floor that was in force in its
        # `coverage_basis` column, so a coverage trend cannot be read across a
        # floor change without noticing.
        kb_score_floor=settings.kb_score_floor,
        anomaly_hourly_enabled=settings.anomaly_hourly_enabled,
        anomaly_hourly_zscore_k=settings.anomaly_hourly_zscore_k,
        anomaly_hourly_min_baseline=settings.anomaly_hourly_min_baseline,
        ai_handoff_reason_report_enabled=getattr(
            settings, "ai_handoff_reason_report_enabled", False
        ),
        ai_draft_accuracy_report_enabled=getattr(
            settings, "ai_draft_accuracy_report_enabled", False
        ),
        # Task 32. The attainment targets and response clock are the SLA
        # engine's own settings. For a channel with a
        # SLA_ACK_MINUTES_BY_CHANNEL_JSON entry and no per-inbox SLA policy
        # override, every case the engine alerts on as NO_RESPONSE_BREACH
        # (open, no reply, past the target) is a miss here too; the report
        # also counts a case closed without a reply after its target, and ages
        # an unanswered case on the wall clock even on the working-hours
        # clock, so it can count a miss before the engine would alert:
        # conservative, never flattering. That parity holds ONLY there:
        # for a channel with no entry the engine alerts on its fallback
        # (SLA_RESPONSE_HOURS) while the report shows no target (null), and
        # where an inbox's SLA policy overrides the targets the engine uses
        # the policy's while the report still uses this map.
        complaint_ranking_enabled=getattr(settings, "complaint_ranking_enabled", False),
        complaint_root_cause_enabled=getattr(settings, "complaint_root_cause_enabled", False),
        response_attainment_enabled=getattr(settings, "response_attainment_enabled", False),
        sla_ack_minutes_by_channel_json=getattr(settings, "sla_ack_minutes_by_channel_json", ""),
        response_attainment_working_hours=getattr(settings, "sla_working_hours_enabled", False),
    )


# ---------------------------------------------------------------------------
# The day-keyed aggregate views, read without their day grain
# ---------------------------------------------------------------------------
#
# P4 gave these nine views a leading `day` column so a period could filter
# them. Their measures are rates, averages and quantiles, which cannot be
# summed back across days, so neither "SELECT * FROM <view>" (one row per day,
# and a `day` key the row types do not have) nor a SUM-based re-bucket is a
# correct read. The correct read is the view's own aggregate without the day
# grain, optionally restricted to a date window -- and the only way to keep
# that in step with the view is to derive it from the view's DDL rather than
# write it out a second time.
DATED_AGGREGATE_VIEWS: tuple[str, ...] = (
    "v_dept_pic_performance",
    "v_sla_achievement",
    "v_reopen_rate",
    "v_resolution_time",
    "v_nps_by_agent",
    "v_tasks_per_agent",
    "v_first_response_by_channel",
    "v_resolution_sla_buckets",
    "v_dealer_escalation",
)

# Task 24b (RFP 4.51): the report filter bar offers `channel` and `agent_id`.
# Four aggregate views gained both as grouped columns so a filter has a column
# to narrow on -- but a rate, average or quantile cannot be re-summed across
# channels or agents, so an endpoint answering WITHOUT such a filter must not
# read the finer grain. `windowed_aggregate_sql(strip=...)` removes the
# dimensions from the derived query (select list and GROUP BY), which gives
# back exactly the pre-24b aggregate; a filtered request keeps just the
# dimension it filters on, so the average/quantile is computed over that
# channel's (or agent's) cases and is true, not an average of averages.
# Insertion order is the order in the DDLs above.
EXTRA_FILTER_DIMENSIONS: dict[str, str] = {
    "channel": "channel",
    "agent_id": "COALESCE(agent_id, 'Unassigned') AS agent_id",
}
_EXTRA_DIMS_SQL = "".join(f"{expr}, " for expr in EXTRA_FILTER_DIMENSIONS.values())

# The day-keyed views that carry the extra dimensions (a subset of
# DATED_AGGREGATE_VIEWS; the others already had channel/agent_id as real
# dimensions of their own and keep them).
EXTRA_DIMENSION_VIEWS: tuple[str, ...] = (
    "v_dept_pic_performance",
    "v_reopen_rate",
    "v_dealer_escalation",
    "v_resolution_sla_buckets",
)

_DAY_SELECT = re.compile(
    r"^CREATE OR REPLACE VIEW `[^`]+` AS SELECT (?P<day>DATE\([^()]*\)) AS day, "
)


def windowed_aggregate_sql(ddl: str, *, window: bool, strip: tuple[str, ...] = ()) -> str:
    """A day-keyed view's aggregate, without the day grain.

    `window=False` is the all-time aggregate: the view as it was before P4.
    `window=True` adds `<the view's date expression> BETWEEN @start AND @end`
    (DATE parameters the caller binds), ANDed onto any WHERE the view already
    has. The date expression is the view's own, so a view keyed on
    `resolved_at` or `dealer_escalated_at`, and the reporting time zone, carry
    over unchanged.

    `strip` removes `EXTRA_FILTER_DIMENSIONS` (Task 24b) from the result.

    Raises ValueError for a DDL that is not of the shape
    `SELECT DATE(...) AS day, ... GROUP BY day, ...`: guessing at another
    shape is how a report ends up silently wrong.
    """
    head = _DAY_SELECT.match(ddl)
    if head is None or ddl.count(" GROUP BY day, ") != 1 or ddl.count(" WHERE ") > 1:
        raise ValueError("not a day-keyed aggregate view DDL")
    day_expr = head.group("day")
    sql = "SELECT " + ddl[head.end() :]
    sql = sql.replace(" GROUP BY day, ", " GROUP BY ")
    for dim in strip:
        # `strip` names `EXTRA_FILTER_DIMENSIONS` keys (Task 24b): drop the
        # dimension from the select list and from the GROUP BY.
        expr = EXTRA_FILTER_DIMENSIONS[dim]
        select_part, sep, group_part = sql.partition(" GROUP BY ")
        if not sep or select_part.count(f"{expr}, ") != 1:
            raise ValueError(f"dimension {dim!r} is not carried by this DDL")
        select_part = select_part.replace(f"{expr}, ", "", 1)
        group_part = re.sub(rf"^((?:\w+, )*?){dim}, ", r"\1", group_part, count=1)
        sql = select_part + sep + group_part
    if window:
        predicate = f"{day_expr} BETWEEN @start AND @end"
        if " WHERE " in sql:
            sql = sql.replace(" WHERE ", f" WHERE {predicate} AND ")
        else:
            sql = sql.replace(" GROUP BY ", f" WHERE {predicate} GROUP BY ")
    return sql


# ---------------------------------------------------------------------------
# P8 task 4 -- AI cost, and the honesty problem it inherits
# ---------------------------------------------------------------------------
#
# These views read `token_usage` (see `features/metrics/token_usage.py`), NOT
# `conversations`, which is why they live in their own function rather than in
# `view_ddls`: one DDL builder per base table, the same split `faq_schema.py`
# and `turn_schema.py` already use.
#
# **There is no cost column in any of them, and that is deliberate.** Prices
# are effective-dated and stored in Firestore (`features/metrics/
# price_table.py`), so a BigQuery view cannot join to a rate at all -- tokens
# become money in Python, in `features/metrics/ai_cost.py`, at the point where
# `PriceTable.price_for(model, token_class, at=day)` can be asked about the
# date of the usage rather than about today. A view that emitted a
# `cost_usd` column would have to hardcode a rate to do it.
#
# **What these views exist to make structural: the cost report cannot be
# complete, and must not read as if it were.** Five of the nine surfaces this
# product calls Gemini from are metered; one is visible but unpriceable; three
# produce no row at all. A `SELECT SUM(...) FROM token_usage` would therefore
# print a number that silently omits the busiest surface in the product, and
# would print it as a total. So the inventory below is published *into the
# warehouse* as its own view and LEFT JOINed onto the usage aggregate: every
# declared surface gets a row in `v_ai_cost` whether or not it has ever
# produced usage, and an unmetered one carries NULL tokens and a
# `cost_status_reason` saying why. A zero is a claim about spend; a NULL is a
# statement about instrumentation, and the two must not be interchangeable on
# a dashboard that reads only SQL.

AI_COST_STATUS_METERED = "metered"
AI_COST_STATUS_UNPRICEABLE = "unpriceable"
AI_COST_STATUS_UNMETERED = "unmetered"


@dataclass(frozen=True)
class SurfaceCoverage:
    """One product surface that calls Gemini, and whether its spend is
    knowable.

    `status` is one of the three `AI_COST_STATUS_*` constants above.
    `reason` is shown to the reader of the report -- it is the sentence that
    stops a NULL being read as a zero, so it says what is missing and why,
    not "unavailable".
    """

    service: str
    surface: str
    status: str
    reason: str


# The exact inventory established by P8 tasks 1-3 and the metering routing
# fix. Any change here is a change to what the cost report claims, so it is
# one list, in one place, read by both the warehouse view and the endpoint.
AI_COST_SURFACE_COVERAGE: tuple[SurfaceCoverage, ...] = (
    SurfaceCoverage(
        "backend",
        "assist.suggest",
        AI_COST_STATUS_METERED,
        "Metered at the google-genai client boundary. /assist/summarize and "
        "/assist/ask roll up here -- one router, one client.",
    ),
    SurfaceCoverage(
        "backend",
        "assist.copilot",
        AI_COST_STATUS_METERED,
        "Metered at the google-genai client boundary.",
    ),
    SurfaceCoverage(
        "backend",
        "assist.translate",
        AI_COST_STATUS_METERED,
        "Metered at the google-genai client boundary.",
    ),
    SurfaceCoverage(
        "backend",
        "chat.transcribe",
        AI_COST_STATUS_METERED,
        "Metered, but this is the speech-to-text call only. The /chat/turn "
        "reply on the same path is generated by google-adk and is not "
        "metered -- see the chat.turn row.",
    ),
    SurfaceCoverage(
        "backend",
        "phone.classify",
        AI_COST_STATUS_METERED,
        "Metered at the google-genai client boundary.",
    ),
    SurfaceCoverage(
        "backend",
        "embed",
        AI_COST_STATUS_UNPRICEABLE,
        "Visible but unpriceable. Embeddings bill per CHARACTER and "
        "EmbedContentResponse carries no usage_metadata at all, so all three "
        "token counts are NULL by construction. The price table has a "
        "per-character class, but token_usage has no character-count column, "
        "so embedding cost is not computable end to end. Reported as "
        "unpriced, never as 0.",
    ),
    SurfaceCoverage(
        "backend",
        "chat.turn",
        AI_COST_STATUS_UNMETERED,
        "Absent entirely, and this is the largest gap. google-adk takes a "
        "model STRING and constructs its own Gemini client inside the "
        "installed package, so the busiest surface in the product cannot be "
        "metered at our client boundary. No usage row is ever written, so "
        "its spend is missing from this report rather than being zero.",
    ),
    SurfaceCoverage(
        "backend",
        "phone.live",
        AI_COST_STATUS_UNMETERED,
        "Absent entirely. Live API usage arrives in server messages rather "
        "than on a response object, so no usage row is produced even though "
        "the session is routed through the metered client.",
    ),
    SurfaceCoverage(
        "agent",
        "orchestrator",
        AI_COST_STATUS_UNMETERED,
        "Absent from the warehouse. The agent service records all three "
        "token counts onto its ai_actions table in Postgres, and nothing "
        "exports them to BigQuery, so this service contributes no priced "
        "spend here yet.",
    ),
)

# Billed token classes `TokenUsage` never captures, so no report built on it
# can include them. Named rather than dropped: dropping them understates
# spend for any thinking-enabled model.
AI_COST_EXCLUDED_TOKEN_CLASSES: tuple[str, ...] = (
    "thoughts_token_count",
    "tool_use_prompt_token_count",
)


def _sql_string(value: str) -> str:
    """A single-quoted BigQuery string literal. Escapes with backslashes:
    GoogleSQL has no doubled-quote escape (`'a''b'` is two adjacent literals,
    a syntax error), so a reason sentence acquiring an apostrophe used to make
    CREATE VIEW fail and stop ensure_views for every view after it."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def ai_cost_view_ddls(
    project: str,
    dataset: str,
    table: str = "token_usage",
    reporting_timezone: str = "UTC",
) -> dict[str, str]:
    """The three `token_usage` views behind `GET /metrics/ai-cost`.

    - **`v_ai_token_usage`** -- day x service x surface x model: the token
      sums, and beside each sum the number of calls that actually carried
      that count. The counts are not decoration. `SUM()` skips NULLs, so a
      surface whose responses carry no usage metadata sums to NULL and one
      that carried it on 3 of 3000 calls sums to a small number; without
      `calls_with_*` beside it a reader cannot tell a small bill from a small
      sample. `calls_without_usage_metadata` counts the calls that carried
      none of the three, which is exactly the embedding case.
    - **`v_ai_cost_surface_coverage`** -- the `AI_COST_SURFACE_COVERAGE`
      inventory as SQL rows, so the caveat lives in the warehouse and not
      only in an endpoint payload a BI tool never reads.
    - **`v_ai_cost`** -- the coverage inventory LEFT JOINed onto the usage
      aggregate. Every declared surface appears. An unmetered surface has
      `day IS NULL` and NULL tokens, never 0, with its reason on the row.

    None of the three carries money; see the module comment above.
    """
    fq = f"`{project}.{dataset}.{table}`"
    zone = _validate_timezone(reporting_timezone)
    _tz = "" if zone == "UTC" else f", '{zone}'"
    d_occurred = f"DATE(occurred_at{_tz})"

    coverage_structs = ", ".join(
        f"STRUCT({_sql_string(row.service)} AS service, "
        f"{_sql_string(row.surface)} AS surface, "
        f"{_sql_string(row.status)} AS cost_status, "
        f"{_sql_string(row.reason)} AS cost_status_reason)"
        for row in AI_COST_SURFACE_COVERAGE
    )

    return {
        "v_ai_token_usage": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_ai_token_usage` AS "
            f"SELECT {d_occurred} AS day, service, surface, model, "
            f"COUNT(*) AS calls, "
            f"SUM(prompt_tokens) AS prompt_tokens, "
            f"SUM(output_tokens) AS output_tokens, "
            f"SUM(cached_tokens) AS cached_tokens, "
            f"COUNTIF(prompt_tokens IS NOT NULL) AS calls_with_prompt_tokens, "
            f"COUNTIF(output_tokens IS NOT NULL) AS calls_with_output_tokens, "
            f"COUNTIF(cached_tokens IS NOT NULL) AS calls_with_cached_tokens, "
            f"COUNTIF(prompt_tokens IS NULL AND output_tokens IS NULL "
            f"AND cached_tokens IS NULL) AS calls_without_usage_metadata "
            f"FROM {fq} GROUP BY day, service, surface, model"
        ),
        "v_ai_cost_surface_coverage": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_ai_cost_surface_coverage` AS "
            f"SELECT * FROM UNNEST([{coverage_structs}])"
        ),
        "v_ai_cost": (
            f"CREATE OR REPLACE VIEW `{project}.{dataset}.v_ai_cost` AS "
            f"SELECT c.service, c.surface, c.cost_status, c.cost_status_reason, "
            f"u.day, u.model, u.calls, "
            f"u.prompt_tokens, u.output_tokens, u.cached_tokens, "
            f"u.calls_with_prompt_tokens, u.calls_with_output_tokens, "
            f"u.calls_with_cached_tokens, u.calls_without_usage_metadata "
            f"FROM `{project}.{dataset}.v_ai_cost_surface_coverage` c "
            f"LEFT JOIN `{project}.{dataset}.v_ai_token_usage` u "
            f"ON u.service = c.service AND u.surface = c.surface"
        ),
    }

"""The fourteen scorecard rows of the Monthly Report (Appendix C1, slide 48).

Order and labels are the client deck's ("MONTHLY REPORTING FOR Proton e.MAS",
slide 48), because the report is read row by row against the printed original.

**Eight rows have a source. Six do not.** A row with no source carries a
client-facing reason and reports `no_data` (an actual of None, and a status of
`no_data` when it has a target or `no_target` when it has none) -- never `0`,
and never `missed`. Rendering `0` for "Response time (WhatsApp)" would claim we
respond instantly -- excellent performance, and false. Not measured is what is
true.

A reason names a task only when that task's listed scope really supplies the
row; otherwise it says the row is not built yet.

Each row is reported for the month AND year-to-date, with the same target
(`scorecard.py`). Targets are per tenant (`CONTROL_ITEM_TARGETS_JSON`), so a
spec only names the target KEY.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ControlItemSpec:
    number: int
    label: str
    # None when nothing can measure this yet.
    source_view: str | None
    metric_field: str | None
    target_key: str | None
    # Client-facing. Required whenever source_view is None.
    blocking_reason: str | None = None
    # Forced display unit for rows that are percentages ("%").
    unit: str | None = None

    @property
    def measurable(self) -> bool:
        return self.source_view is not None


def _gap(number: int, label: str, reason: str) -> ControlItemSpec:
    return ControlItemSpec(number, label, None, None, None, blocking_reason=reason)


# `daily_stats` is the call-queue visit store (Task 30); the "v_" names are
# BigQuery views. A target key on a row with no source is deliberately absent:
# there is nothing to compare yet.
CONTROL_ITEMS: list[ControlItemSpec] = [
    ControlItemSpec(1, "Total incoming contact", "v_volume_by_type_division", "volume", None),
    ControlItemSpec(
        2, "Total incoming cases from each channel", "v_volume_by_type_division", "volume", None
    ),
    _gap(
        3, "QA performance (Calls)",
        "QA scoring form — not built yet; call quality is not scored anywhere, "
        "so this is not a zero result.",
    ),
    ControlItemSpec(
        4, "Response time (call) - (Exclude misdial data)", "daily_stats",
        "careline_avg_queue_seconds", "call_response",
    ),
    ControlItemSpec(
        5, "AHT call (Exclude misdial data)", "daily_stats", "careline_aht_seconds", "aht",
    ),
    _gap(
        6, "Response time (WhatsApp)",
        "The human first reply on WhatsApp is not separated from the bot's reply yet, "
        "so it is not measured; Task 32 (per-channel response attainment) will supply it.",
    ),
    ControlItemSpec(
        7, "Complaint Resolution Time / (No. of Cases)", "v_resolution_sla_buckets", "cases", None,
    ),
    _gap(
        8, "Case Resolution",
        "The percentage of cases resolved within target is not computed yet, "
        "so it is not measured; Task 32 (percentages from data we hold) will supply it.",
    ),
    ControlItemSpec(
        9, "Number of WIP cases (Cut off date: end of period)", "v_case_aging", "cases", None,
    ),
    ControlItemSpec(
        10, "Abandon call during working hour", "daily_stats", "careline_abandoned",
        "abandon_rate_wh", unit="%",
    ),
    _gap(
        11, "RSA arrival time <60 min",
        "RSA arrival timestamps are captured but nothing computes the arrival time "
        "yet; this is not built yet and is not a zero result.",
    ),
    ControlItemSpec(
        12, "RSA AHT call <10mins", "daily_stats", "rsa.within_10min", "rsa_aht_pct", unit="%",
    ),
    _gap(
        13, "Social Media response time <2WH",
        "Per-channel response attainment is not built yet, so social media response "
        "time is not measured; Task 32 will supply it.",
    ),
    _gap(
        14, "Email response time <2WD",
        "Per-channel response attainment is not built yet, so email response "
        "time is not measured; Task 32 will supply it.",
    ),
]

MEASURABLE_ITEMS = [item for item in CONTROL_ITEMS if item.measurable]
UNMEASURABLE_ITEMS = [item for item in CONTROL_ITEMS if not item.measurable]

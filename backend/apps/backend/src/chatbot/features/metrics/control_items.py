"""The fifteen scorecard rows of the Monthly Report (Appendix C1, "S" rows).

This is the scorecard the client reads first, so what it does with a metric it
cannot measure matters more than what it does with one it can.

**Eight rows have a source. Seven do not.** The seven report `no_data` with a
client-facing reason that names the task that will supply them, never `0`, and
never `missed`. Rendering `0` for, say, "WhatsApp response" would claim we
respond instantly -- excellent performance, and false. `no_data` says "not
measured", which is what is true.

Order and labels are C1's (the report is read row by row against the printed
original). Each row is reported for the month AND year-to-date, with the same
target (`scorecard.py`).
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

    @property
    def measurable(self) -> bool:
        return self.source_view is not None


def _gap(number: int, label: str, reason: str) -> ControlItemSpec:
    return ControlItemSpec(number, label, None, None, None, blocking_reason=reason)


# `daily_stats` is the call-queue visit store (Task 30); the "v_" names are
# BigQuery views. Rows 4-6, 11 and 13 are all `daily_stats`. A target key on a
# row with no source is deliberately absent: there is nothing to compare yet.
CONTROL_ITEMS: list[ControlItemSpec] = [
    ControlItemSpec(1, "Total incoming contact", "v_volume_by_type_division", "volume", None),
    _gap(
        2, "Cases per channel",
        "A single per-channel case figure needs the HQ and temp-closed case states "
        "to be modelled first; this is not a zero result. It is supplied by Task 29.",
    ),
    _gap(
        3, "QA calls against the 85% target",
        "Call quality scoring is not captured yet, so there is nothing to score; "
        "this is not a zero result. It is supplied by Task 31.",
    ),
    ControlItemSpec(
        4, "Calls answered within 20 seconds (working hours)", "daily_stats",
        "wh_answered_within_target", None,
    ),
    ControlItemSpec(
        5, "Average queue time (working hours)", "daily_stats", "wh_avg_queue_seconds", "aqt_wh",
    ),
    ControlItemSpec(6, "Average handling time (AHT)", "daily_stats", "aht_seconds", "aht"),
    _gap(
        7, "WhatsApp response within 4 minutes",
        "Human first-reply time on WhatsApp is not separated from the bot's reply "
        "yet, so there is no attainment to compute. It is supplied by Task 32.",
    ),
    ControlItemSpec(
        8, "Complaint resolution (cases in resolution buckets)",
        "v_resolution_sla_buckets", "cases", None,
    ),
    _gap(
        9, "Percentage resolved within target",
        "The percentage is not computed from the resolution buckets yet; "
        "this is not a zero result. It is supplied by Task 32.",
    ),
    ControlItemSpec(10, "Work in progress (open cases)", "v_case_aging", "cases", None),
    ControlItemSpec(
        11, "Call abandon rate (working hours)", "daily_stats", "wh_abandoned", "abandon_rate_wh",
    ),
    _gap(
        12, "RSA arrival within 60 minutes",
        "RSA arrival timestamps are captured but nothing computes the arrival "
        "time yet; this is not a zero result. It is supplied by Task 32.",
    ),
    ControlItemSpec(
        13, "RSA average handling time", "daily_stats", "rsa.aht_seconds", "rsa_aht",
    ),
    _gap(
        14, "Social media response within 2 working hours",
        "Per-channel response attainment is not built yet, so social media "
        "response time is not measured. It is supplied by Task 32.",
    ),
    _gap(
        15, "Email response within 2 working days",
        "Per-channel response attainment is not built yet, so email response "
        "time is not measured. It is supplied by Task 32.",
    ),
]

MEASURABLE_ITEMS = [item for item in CONTROL_ITEMS if item.measurable]
UNMEASURABLE_ITEMS = [item for item in CONTROL_ITEMS if not item.measurable]

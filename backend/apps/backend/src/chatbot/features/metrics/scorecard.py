"""The scorecard: every C1 row evaluated for the month and for year-to-date.

One code path. YTD is the SAME actuals provider called on a second period
(1 Jan of the period's end year -> the period's end), compared with the SAME
target. Shared by `GET /metrics/control-items` and the monthly bundle, so the
page and the emailed workbook cannot disagree.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import date
from typing import Any

import structlog

from chatbot.features.metrics.attainment import evaluate
from chatbot.features.metrics.control_items import CONTROL_ITEMS
from chatbot.features.metrics.period import PeriodRange

_log = structlog.get_logger(__name__)


def ytd_period(period: PeriodRange) -> PeriodRange:
    return PeriodRange(date(period.end.year, 1, 1), period.end, "month")


async def _actuals(provider: Any, period: PeriodRange | None, scope: str) -> dict[Any, Any]:
    if provider is None:
        return {}
    try:
        return dict(await provider(period, scope))
    except Exception as exc:
        # Every row degrades to no_data -- the honest outcome of "we could not
        # measure anything this run", and never reported as missed.
        _log.warning("control_items_actuals_failed", error=str(exc))
        return {}


async def build_scorecard(
    period: PeriodRange | None, scope: str, targets_store: Any, actuals_provider: Any | None
) -> list[dict[str, Any]]:
    month = await _actuals(actuals_provider, period, scope)
    ytd = await _actuals(actuals_provider, ytd_period(period), scope) if period else {}

    rows: list[dict[str, Any]] = []
    for item in CONTROL_ITEMS:
        target = (
            await targets_store.resolve(item.target_key, scope) if item.target_key else None
        )
        actual = month.get(item.number) if item.measurable else None
        ytd_actual = ytd.get(item.number) if item.measurable else None
        month_att = asdict(evaluate(actual, target))
        ytd_att = asdict(evaluate(ytd_actual, target))
        if item.unit:  # percentage rows always say so, with or without a target
            month_att["unit"] = ytd_att["unit"] = item.unit
        row = {
            "number": item.number,
            "label": item.label,
            "measurable": item.measurable,
            "blocking_reason": item.blocking_reason,
            **month_att,
            "ytd": ytd_att,
        }
        # Per-channel / per-bucket detail (C1 rows 2 and 7), when the source gave it.
        if (detail := month.get(f"breakdown:{item.number}")) is not None:
            row["breakdown"] = detail
            row["ytd"]["breakdown"] = ytd.get(f"breakdown:{item.number}")
        if (gap := month.get(f"breakdown_unmeasured:{item.number}")) is not None:
            row["breakdown_unmeasured"] = gap
        rows.append(row)
    return rows

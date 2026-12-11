"""The scorecard's actuals provider: `provider(period, scope) -> {row: value}`.

Call-centre rows (4, 5, 6, 11, 13) come from the call-queue store's
`daily_stats` (Task 30); the others from the BigQuery reads that already exist.
Each source is read independently: one failing leaves ITS rows out (reported
`no_data`), never zero and never missed.

Combining days is where averages go wrong, so every average is weighted by the
count it was averaged over, and a total of 0 is `None` (no data), not 0:

- AQT (row 5): `wh_avg_queue_seconds` weighted by `wh_answered`.
- AHT (rows 6, 13): `aht_seconds` weighted by `aht_calls` -- NOT `answered`,
  which also counts answered calls with no recorded talk time.
- Percentages (rows 4, 11) are summed counts over summed offered calls.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import structlog

from chatbot.features.metrics.period import PeriodRange

_log = structlog.get_logger(__name__)


def _weighted(rows: list[dict[str, Any]], value: str, weight: str) -> float | None:
    total = sum(r.get(weight) or 0 for r in rows)
    if not total:
        return None
    return sum((r.get(value) or 0.0) * (r.get(weight) or 0) for r in rows) / total


def _pct(rows: list[dict[str, Any]], part: str) -> float | None:
    offered = sum(r.get("wh_offered") or 0 for r in rows)
    if not offered:
        return None
    return 100.0 * sum(r.get(part) or 0 for r in rows) / offered


def combine_call_days(days: list[dict[str, Any]]) -> dict[int, float | None]:
    rsa = [d.get("rsa") or {} for d in days]
    return {
        4: _pct(days, "wh_answered_within_target"),
        5: _weighted(days, "wh_avg_queue_seconds", "wh_answered"),
        6: _weighted(days, "aht_seconds", "aht_calls"),
        11: _pct(days, "wh_abandoned"),
        13: _weighted(rsa, "aht_seconds", "aht_calls"),
    }


def build_actuals_provider(port: Any, queue_getter: Callable[[], Any]) -> Any:
    """`queue_getter()` returns the call-queue store or None (flag off)."""

    async def provider(period: PeriodRange | None, scope: str) -> dict[int, float | None]:  # noqa: ARG001
        out: dict[int, float | None] = {}
        if period is None:
            return out

        queue = queue_getter()
        if queue is not None:
            try:
                out.update(combine_call_days(await queue.daily_stats(period.start, period.end)))
            except Exception as exc:
                _log.warning("scorecard_call_stats_failed", error=str(exc))

        try:
            vol = await port.fetch_volume_by_type_division(period)
            out[1] = float(sum(r.volume for r in vol.volume))
        except Exception as exc:
            _log.warning("scorecard_volume_failed", error=str(exc))
        try:
            sla = await port.fetch_sla_buckets(period)
            out[8] = float(sum(b.cases for b in sla.buckets if b.case_type.lower() == "complaint"))
        except Exception as exc:
            _log.warning("scorecard_sla_failed", error=str(exc))
        try:
            aging = await port.fetch_case_aging(period)
            out[10] = float(
                sum(1 for c in aging.cases if c.status.lower() not in ("resolved", "closed"))
            )
        except Exception as exc:
            _log.warning("scorecard_wip_failed", error=str(exc))
        return out

    return provider

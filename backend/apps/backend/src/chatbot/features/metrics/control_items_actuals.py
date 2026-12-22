"""The scorecard's actuals provider: `provider(period, scope) -> {row: value}`.

Rows follow C1 slide 48 (`control_items.py`). Call-centre rows (4, 5, 10, 12)
come from the call-queue store's `daily_stats` (Task 30): the **careline** keys
(working hours, no RSA, no misdial) for rows 4, 5 and 10, and `rsa` for row 12.
The others come from the BigQuery reads that already exist.

**A failed or missing read is `None`, never 0.** The adapter fails open with
an empty block and an `unavailable` scope; summing that empty list would put
"Total incoming contact 0" on the page and in the emailed workbook. A block is
trusted only when its scope says `ok` -- an `ok` empty block (the query ran and
found nothing) is a true zero; everything else (unavailable, unfiltered, or a
port that reports no scope, such as the degraded mock and the no-warehouse
port) is no data.

Combining days is where averages go wrong, so every average is weighted by the
count it was averaged over, and a total of 0 is `None` (no data), not 0:

- Response time (row 4): `careline_avg_queue_seconds` by `careline_answered`.
- AHT (row 5): `careline_aht_seconds` by `careline_aht_calls`.
- Abandon (row 10) and RSA AHT (row 12) are summed counts over summed counts.

Per-channel / per-bucket detail rides along under `"breakdown:<row>"` keys.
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


def _ratio_pct(numerator: int, denominator: int) -> float | None:
    return 100.0 * numerator / denominator if denominator else None


def combine_call_days(days: list[dict[str, Any]]) -> dict[int, float | None]:
    rsa = [d.get("rsa") or {} for d in days]
    return {
        4: _weighted(days, "careline_avg_queue_seconds", "careline_answered"),
        5: _weighted(days, "careline_aht_seconds", "careline_aht_calls"),
        10: _ratio_pct(
            sum(d.get("careline_abandoned") or 0 for d in days),
            sum(d.get("careline_offered") or 0 for d in days),
        ),
        12: _ratio_pct(
            sum(r.get("within_10min") or 0 for r in rsa),
            sum(r.get("aht_calls") or 0 for r in rsa),
        ),
    }


def _scope_ok(metrics: Any, block: str) -> bool:
    scope = (getattr(metrics, "scopes", None) or {}).get(block)
    return getattr(scope, "status", None) == "ok"


def _sum_by(rows: list[Any], key: str, value: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for r in rows:
        raw = getattr(r, key)
        label = "Unspecified" if raw is None else str(raw)
        out[label] = out.get(label, 0.0) + float(getattr(r, value))
    return out


def build_actuals_provider(port: Any, queue_getter: Callable[[], Any]) -> Any:
    """`queue_getter()` returns the call-queue store or None (flag off)."""

    async def provider(period: PeriodRange | None, scope: str) -> dict[Any, Any]:  # noqa: ARG001
        out: dict[Any, Any] = {}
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
            if _scope_ok(vol, "volume"):
                by_channel = _sum_by(vol.volume, "channel", "volume")
                out[1] = out[2] = float(sum(by_channel.values()))
                out["breakdown:2"] = by_channel
                # The deck lists an HQ channel; nothing here models it. Say so
                # rather than leaving it silently out of the breakdown.
                out["breakdown_unmeasured:2"] = ["HQ"]
        except Exception as exc:
            _log.warning("scorecard_volume_failed", error=str(exc))
        try:
            sla = await port.fetch_sla_buckets(period)
            if _scope_ok(sla, "buckets"):
                complaints = [b for b in sla.buckets if b.case_type.lower() == "complaint"]
                out[7] = float(sum(b.cases for b in complaints))
                out["breakdown:7"] = _sum_by(complaints, "bucket_label", "cases")
        except Exception as exc:
            _log.warning("scorecard_sla_failed", error=str(exc))
        try:
            aging = await port.fetch_case_aging(period)
            if _scope_ok(aging, "cases"):
                out[9] = float(
                    sum(1 for c in aging.cases if c.status.lower() not in ("resolved", "closed"))
                )
        except Exception as exc:
            _log.warning("scorecard_wip_failed", error=str(exc))

        # Row 3: QA performance (Calls) from v_call_qa (weighted by calls_scored).
        if hasattr(port, "fetch_call_qa"):
            try:
                qa = await port.fetch_call_qa(period)
                if _scope_ok(qa, "rows"):
                    scored = sum(int(getattr(r, "calls_scored", 0) or 0) for r in qa.rows)
                    if scored > 0:
                        weighted = sum(
                            float(getattr(r, "avg_call_qa_percentage", 0.0) or 0.0)
                            * int(getattr(r, "calls_scored", 0) or 0)
                            for r in qa.rows
                            if getattr(r, "avg_call_qa_percentage", None) is not None
                        )
                        out[3] = round(weighted / scored, 2)
            except Exception as exc:
                _log.warning("scorecard_call_qa_failed", error=str(exc))

        # Row 6 (WhatsApp first response min) & Row 8 (Case Resolution % within SLA)
        # from callcenter metrics (v_first_response_by_channel & v_sla_achievement).
        if hasattr(port, "fetch_callcenter"):
            try:
                cc = await port.fetch_callcenter(period)
                if _scope_ok(cc, "first_response"):
                    wa_rows = [
                        r
                        for r in cc.first_response
                        if str(getattr(r, "channel", "") or "").strip().lower() == "whatsapp"
                        and getattr(r, "avg_first_response_min", None) is not None
                        and int(getattr(r, "with_first_response", 0) or 0) > 0
                    ]
                    if wa_rows:
                        total_wa = sum(int(r.with_first_response) for r in wa_rows)
                        out[6] = round(
                            sum(
                                float(r.avg_first_response_min) * int(r.with_first_response)
                                for r in wa_rows
                            )
                            / total_wa,
                            2,
                        )
                if _scope_ok(cc, "sla"):
                    total_with_sla = sum(int(getattr(r, "with_sla", 0) or 0) for r in cc.sla)
                    total_met = sum(int(getattr(r, "met", 0) or 0) for r in cc.sla)
                    if total_with_sla > 0:
                        out[8] = round(100.0 * total_met / total_with_sla, 2)
            except Exception as exc:
                _log.warning("scorecard_callcenter_failed", error=str(exc))

        # Row 14: Email response time <2WD attainment % from v_response_attainment.
        if hasattr(port, "fetch_response_attainment"):
            try:
                att = await port.fetch_response_attainment(period)
                if _scope_ok(att, "rows"):
                    email_row = next(
                        (
                            r
                            for r in att.rows
                            if str(getattr(r, "channel", "") or "").strip().lower() == "email"
                            and getattr(r, "attainment", None) is not None
                        ),
                        None,
                    )
                    if email_row is not None:
                        out[14] = round(float(email_row.attainment) * 100.0, 2)
            except Exception as exc:
                _log.warning("scorecard_response_attainment_failed", error=str(exc))

        return out

    return provider

"""GET /metrics/anomalies{,/hourly} — currently-flagged channel-volume anomalies.

Two grains, two thresholds. `/metrics/anomalies` is the daily detector the
deployed page already reads and is unchanged. `/metrics/anomalies/hourly` (P9
task 4) is the intra-day one §4.79 actually asks for; it 404s unless
`anomaly_hourly_enabled`, so a tenant that has not opted in sees no new surface
at all.

The hourly response returns **every** evaluated hour, not just the detections.
An hour suppressed by the minimum-volume floor has to appear labelled
`insufficient_volume` rather than be filtered out, because "we looked and it was
fine" and "there was not enough traffic to look" are different statements and a
page that shows only detections makes them identical.

Task 35 A: with `anomaly_thresholds_admin_enabled`, both endpoints take their
`zscore_k`/`min_baseline` from `AnomalyThresholdsStore` (env fallback) AT
REQUEST TIME and echo the pair plus `thresholds_source` (`admin`/`env`). Neither
view computes a verdict -- the flag/status is decided here from each row's
baseline and z-score -- so an edit needs no view rebuild. The hourly view still
prints the ENV tunables on its rows, but those columns never reach this
response: every `hours[]` row carries the floor actually applied, which is the
echoed one. Flag off: the store is never read and neither response gains a key.
The daily anomaly EMAIL (`scheduler.run_report_job`) resolves the daily grain
the same way, so with the flag on the page and the email apply the same pair;
with it off both use env.

Task 35 B (hourly only, behind the same `anomaly_hourly_enabled` gate, no flag
of its own): the response also says `reporting_timezone`, `reference_hour` (ISO,
in that zone) and `synced_at` (the last completed metrics sync, from the
freshness module; null when this process has not run one). When the last sync
ended before the reference hour did, `status` is `not_synced` and every hour's
`current_volume`/`z_score` is null with status `not_synced` -- the view
COALESCEs an unloaded hour to 0 cases, and 0 evaluates `normal`.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException

from chatbot.features.authz.data_scope import build_unscoped_only_dependency
from chatbot.features.metrics.anomaly import (
    HOURLY_STATUS_FLAGGED,
    HOURLY_STATUS_NOT_SYNCED,
    evaluate_hourly_anomalies,
    flag_anomalies,
    mark_not_synced,
    reference_hour_start,
    reference_hour_synced,
)
from chatbot.features.metrics.anomaly_thresholds_store import (
    GRAIN_DAILY,
    GRAIN_HOURLY,
    AnomalyThresholdsStore,
    build_anomaly_thresholds_store,
)
from chatbot.features.metrics.freshness import (
    batch_freshness,
    last_sync_completed_at,
    stamp_freshness,
)
from chatbot.features.metrics.freshness_router import build_metrics_freshness_router

if TYPE_CHECKING:
    from collections.abc import Callable

    from chatbot.features.metrics.query_port import MetricsQueryPort
    from chatbot.platform.config import Settings


def _reporting_zone(settings: Settings) -> tuple[str, ZoneInfo]:
    """The zone the hour is named in, and its name AS USED -- an unparseable
    setting falls back to UTC and says "UTC", never the name it could not use
    (`bigquery_schema` refuses such a zone before any view exists anyway)."""
    name = (getattr(settings, "reporting_timezone", "") or "UTC").strip() or "UTC"
    try:
        return name, ZoneInfo(name)
    except Exception:
        return "UTC", ZoneInfo("UTC")


def build_metrics_anomaly_router(
    port: MetricsQueryPort,
    settings: Settings,
    *,
    thresholds_store: AnomalyThresholdsStore | None = None,
    clock: Callable[[], datetime] | None = None,
) -> APIRouter:
    # Wave 2 Task 28: no view behind this router carries a scope dimension
    # on every block, so a data-scoped caller is refused (data_scope.py rule
    # 6). Flag off: a no-op that never reads the session.
    router = APIRouter(
        tags=["metrics"],
        dependencies=[Depends(build_unscoped_only_dependency(settings, "The anomaly report"))],
    )

    def _stamp(payload: dict[str, Any]) -> dict[str, Any]:
        """P9 task 5. `batch_freshness`, not live: both endpoints below read
        `v_channel_anomaly*`, which the Chatwoot->BigQuery sync feeds on an
        interval. §3.5 calls the anomaly page real-time and the push on top of
        it is, but the figures underneath are as fresh as the last sync -- and
        stamping them `live_stream` because the page feels live is the
        per-surface lie the contract exists to prevent."""
        return stamp_freshness(
            payload, batch_freshness(settings), enabled=settings.dashboard_freshness_enabled
        )

    # Task 35 A. None = flag off: the store is never constructed or read.
    store: AnomalyThresholdsStore | None = None
    if getattr(settings, "anomaly_thresholds_admin_enabled", False):
        store = thresholds_store or build_anomaly_thresholds_store(settings)
    # Task 35 B: injectable so a test can pin "now" against a recorded sync.
    now: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))

    @router.get("/metrics/anomalies")
    async def anomalies() -> dict[str, Any]:
        if store is None:
            rows = await port.fetch_anomalies()
            flagged = flag_anomalies(rows, settings.anomaly_zscore_k, settings.anomaly_min_baseline)
            return _stamp({"anomalies": [asdict(a) for a in flagged]})
        rows, used = await asyncio.gather(port.fetch_anomalies(), store.resolve(GRAIN_DAILY))
        flagged = flag_anomalies(rows, used.zscore_k, used.min_baseline)
        return _stamp(
            {
                "anomalies": [asdict(a) for a in flagged],
                "zscore_k": used.zscore_k,
                "min_baseline": used.min_baseline,
                "thresholds_source": used.source,
            }
        )

    @router.get("/metrics/anomalies/hourly")
    async def anomalies_hourly() -> dict[str, Any]:
        """4.79's intra-day detector.

        `status` is about the EXAMINATION, not about the channels:
        `unavailable` means `v_channel_anomaly_hourly` could not be read (most
        likely `ensure_views` has not run since the flag was turned on), and in
        that case `hours` is empty because nothing was examined -- not because
        nothing was wrong.
        """
        if not settings.anomaly_hourly_enabled:
            raise HTTPException(status_code=404, detail="Hourly anomaly detection is not enabled")
        if store is None:
            rows, ok = await port.fetch_hourly_anomalies()
            k, floor = settings.anomaly_hourly_zscore_k, settings.anomaly_hourly_min_baseline
            source: dict[str, str] = {}
        else:
            (rows, ok), used = await asyncio.gather(
                port.fetch_hourly_anomalies(), store.resolve(GRAIN_HOURLY)
            )
            k, floor = used.zscore_k, used.min_baseline
            source = {"thresholds_source": used.source}
        evaluated = evaluate_hourly_anomalies(rows, k, floor)
        status = "ok" if ok else "unavailable"

        # Task 35 B: which hour, in which zone, as of which sync -- and an hour
        # the last sync did not cover is `not_synced` with null volumes, never
        # the view's COALESCEd zeros evaluated as "normal". `unavailable` wins:
        # nothing was read at all.
        zone_name, zone = _reporting_zone(settings)
        reference_start = reference_hour_start(now())
        synced_at = last_sync_completed_at()
        if ok and reference_hour_synced(reference_start, synced_at) is False:
            status = HOURLY_STATUS_NOT_SYNCED
            evaluated = mark_not_synced(evaluated)

        return _stamp(
            {
                "status": status,
                "hours": [asdict(h) for h in evaluated],
                "anomalies": [asdict(h) for h in evaluated if h.status == HOURLY_STATUS_FLAGGED],
                # The configuration in force for THIS answer, so the page renders
                # the operator's floor and threshold rather than a hardcoded pair.
                # Each `hours[]` row's `min_baseline` is this same `floor`.
                "zscore_k": k,
                "min_baseline": floor,
                **source,
                "reporting_timezone": zone_name,
                "reference_hour": reference_start.astimezone(zone).isoformat(),
                "synced_at": synced_at.isoformat() if synced_at else None,
            }
        )

    # P9 task 5. `GET /metrics/freshness` is mounted through this already-wired
    # router rather than directly in `main.py`, so the freshness statement is
    # reachable over HTTP the moment it exists instead of waiting on a wiring
    # change. It is a plain factory and `main.py` may include it directly later.
    router.include_router(build_metrics_freshness_router(settings))

    return router

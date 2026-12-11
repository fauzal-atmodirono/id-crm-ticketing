"""Task 35 B -- the hourly anomaly response says WHICH hour, in WHICH zone, as of
WHICH sync, and never reports an hour the sync has not covered as zero.

The bug this closes: the warehouse is fed every 6 hours, but the reference hour
is always "the last complete hour". For most of the day that hour is after the
last sync, so `v_channel_anomaly_hourly`'s `COALESCE(current_volume, 0)` gives
every channel 0 cases -- and 0 against a normal baseline evaluates `normal`. The
tile read "0 cases / Within expected" about an hour nobody had looked at.

An hour counts as synced only when the last completed sync is at or after the
hour's END: a sync in the middle of the hour loaded part of it, and a part-hour
under-counts against complete ones in exactly the way the view's own "last
COMPLETE hour" rule exists to avoid. When the sync time is not known (this
process has not run one since it started), nothing is asserted either way --
the freshness contract's rule that "unknown" is not "stale".
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.metrics.anomaly_router import build_metrics_anomaly_router
from chatbot.features.metrics.freshness import record_sync_completed, reset_sync_clock
from chatbot.features.metrics.query_port import MockMetricsQuery
from chatbot.platform.config import Settings

# 14:20 in Kuala Lumpur. The reference hour is the last complete one: 13:00-14:00
# KL, i.e. 05:00-06:00 UTC.
NOW = datetime(2026, 12, 11, 6, 20, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _clean_clock() -> Any:
    reset_sync_clock()
    yield
    reset_sync_clock()


def _client(*, degraded: bool = False, hourly: bool = True, **extra: Any) -> TestClient:
    fields: dict[str, Any] = {
        "anomaly_hourly_enabled": hourly,
        "anomaly_hourly_zscore_k": 3.5,
        "anomaly_hourly_min_baseline": 5,
        "anomaly_thresholds_admin_enabled": False,
        "dashboard_freshness_enabled": False,
        "reporting_timezone": "Asia/Kuala_Lumpur",
    }
    fields.update(extra)
    app = FastAPI()
    app.include_router(
        build_metrics_anomaly_router(
            MockMetricsQuery(degraded=degraded),
            Settings(_env_file=None, **fields),  # type: ignore[call-arg]
            clock=lambda: NOW,
        )
    )
    return TestClient(app)


def _hourly(client: TestClient) -> dict[str, Any]:
    res = client.get("/metrics/anomalies/hourly")
    assert res.status_code == 200, res.text
    return res.json()


def test_the_response_names_the_hour_the_zone_and_the_last_sync() -> None:
    record_sync_completed(datetime(2026, 12, 11, 6, 5, tzinfo=UTC))
    body = _hourly(_client())
    assert body["reporting_timezone"] == "Asia/Kuala_Lumpur"
    assert body["reference_hour"] == "2026-12-11T13:00:00+08:00"
    assert body["synced_at"] == "2026-12-11T06:05:00+00:00"
    # synced after the hour ended: the verdicts stand
    assert body["status"] == "ok"
    assert [a["channel"] for a in body["anomalies"]] == ["whatsapp"]
    assert all(isinstance(h["current_volume"], int) for h in body["hours"])


def test_an_unsynced_reference_hour_is_not_reported_as_zero() -> None:
    record_sync_completed(datetime(2026, 12, 11, 3, 0, tzinfo=UTC))  # 11:00 KL
    body = _hourly(_client())
    assert body["status"] == "not_synced"
    assert body["synced_at"] == "2026-12-11T03:00:00+00:00"
    assert body["reference_hour"] == "2026-12-11T13:00:00+08:00"
    assert body["hours"], "the baselines are still worth showing"
    for h in body["hours"]:
        assert h["current_volume"] is None  # null, never 0
        assert h["z_score"] is None
        assert h["status"] == "not_synced"  # not "normal": nothing was concluded
        assert h["baseline_mean"] is not None
    # nothing can be flagged from an hour nobody has loaded
    assert body["anomalies"] == []


def test_a_sync_part_way_through_the_reference_hour_is_still_not_synced() -> None:
    record_sync_completed(datetime(2026, 12, 11, 5, 30, tzinfo=UTC))  # 13:30 KL
    assert _hourly(_client())["status"] == "not_synced"


def test_a_sync_exactly_at_the_end_of_the_reference_hour_counts_as_synced() -> None:
    record_sync_completed(datetime(2026, 12, 11, 6, 0, tzinfo=UTC))
    assert _hourly(_client())["status"] == "ok"


def test_an_unknown_sync_time_leaves_the_verdicts_alone_and_says_so() -> None:
    body = _hourly(_client())
    assert body["synced_at"] is None
    assert body["status"] == "ok"
    assert [a["channel"] for a in body["anomalies"]] == ["whatsapp"]


def test_an_unreadable_view_stays_unavailable_even_when_unsynced() -> None:
    record_sync_completed(datetime(2026, 12, 11, 3, 0, tzinfo=UTC))
    body = _hourly(_client(degraded=True))
    assert body["status"] == "unavailable"
    assert body["hours"] == []
    assert body["reference_hour"] == "2026-12-11T13:00:00+08:00"


def test_utc_is_the_default_zone() -> None:
    body = _hourly(_client(reporting_timezone="UTC"))
    assert body["reporting_timezone"] == "UTC"
    assert body["reference_hour"] == "2026-12-11T05:00:00+00:00"


def test_the_new_fields_stay_behind_the_hourly_gate() -> None:
    assert _client(hourly=False).get("/metrics/anomalies/hourly").status_code == 404


def test_the_existing_keys_are_untouched_and_the_new_ones_are_additive() -> None:
    record_sync_completed(datetime(2026, 12, 11, 6, 5, tzinfo=UTC))
    body = _hourly(_client())
    assert set(body) == {
        "status",
        "hours",
        "anomalies",
        "zscore_k",
        "min_baseline",
        "reporting_timezone",
        "reference_hour",
        "synced_at",
    }

"""`/metrics/callcenter` gains a `queue` block when the call queue is wired."""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.metrics.insights_router import build_metrics_insights_router
from chatbot.features.metrics.query_port import MockMetricsQuery
from chatbot.platform.config import Settings

_ROW = {"day": "2026-11-10", "offered": 3, "answered": 2, "answered_within_target": 1,
        "abandoned": 0, "voicemail": 1, "avg_queue_seconds": 27.5, "max_queue_seconds": 40.0}


class _Reader:
    async def daily_stats(self, start: date, end: date) -> list[dict[str, Any]]:
        return [_ROW]


def _client(reader: Any | None) -> TestClient:
    settings = Settings(_env_file=None, metrics_api_key="k")
    app = FastAPI()
    app.include_router(
        build_metrics_insights_router(MockMetricsQuery(), settings, queue_reader=reader)
    )
    return TestClient(app)


def test_callcenter_includes_queue_block() -> None:
    res = _client(_Reader()).get(
        "/metrics/callcenter?from=2026-11-10&to=2026-11-10&granularity=day",
        headers={"x-api-key": "k"},
    )
    assert res.status_code == 200
    assert res.json()["queue"] == {"daily": [_ROW], "ok": True}


def test_callcenter_omits_queue_block_when_not_wired() -> None:
    res = _client(None).get("/metrics/callcenter", headers={"x-api-key": "k"})
    assert res.status_code == 200
    assert "queue" not in res.json()


def test_callcenter_survives_queue_reader_failure() -> None:
    class _Bad:
        async def daily_stats(self, *a: Any) -> list[dict[str, Any]]:
            raise RuntimeError("db down")

    res = _client(_Bad()).get(
        "/metrics/callcenter?from=2026-11-10&to=2026-11-10&granularity=day",
        headers={"x-api-key": "k"},
    )
    assert res.status_code == 200
    assert res.json()["queue"] == {"daily": [], "ok": False}

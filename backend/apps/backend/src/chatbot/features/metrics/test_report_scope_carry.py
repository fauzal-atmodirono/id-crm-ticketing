"""Task 35 C -- /metrics/by-tag, /metrics/sla-buckets and /metrics/departments
carry the per-block scopes their fetchers attach.

The adapter has always attached a `BlockScope` per block (`unavailable` when the
view could not be read), and these three routes threw it away: they serialised
a bare `asdict(...)`, which walks declared fields only, so a failed read reached
the page as an empty block under no warning at all -- the By Tag page printed
"no tagged cases" over a BigQuery error. They now go through `_with_scopes`, the
way dealer-escalation, callcenter and the Task 31-33 routes already do.

Driven through the REAL `BigQueryMetricsQuery` with a fake client that fails the
named views, because the scope is produced in the adapter and dropped in the
router; a canned port would test neither half.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.metrics.insights_router import build_metrics_insights_router
from chatbot.features.metrics.query_adapter import BigQueryMetricsQuery
from chatbot.platform.config import Settings

KEY = "k"
MONTH = {"from": "2026-11-01", "to": "2026-11-30", "granularity": "month"}


class _Job:
    def __init__(self, rows: list[dict[str, Any]] | None) -> None:
        self._rows = rows

    def result(self) -> list[dict[str, Any]]:
        if self._rows is None:
            raise RuntimeError("bigquery unavailable")
        return self._rows


class _Client:
    """Fails every query that names one of `fail_views`; empty otherwise."""

    def __init__(self, fail_views: frozenset[str] = frozenset()) -> None:
        self._fail = fail_views

    def query(self, sql: str, job_config: Any = None) -> _Job:
        del job_config
        return _Job(None if any(v in sql for v in self._fail) else [])


def _client(*fail_views: str) -> TestClient:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        metrics_api_key=KEY,
        bigquery_project_id="proj",
        bigquery_dataset="ds",
        dashboard_freshness_enabled=False,
    )
    port = BigQueryMetricsQuery(settings, client=_Client(frozenset(fail_views)))
    app = FastAPI()
    app.include_router(build_metrics_insights_router(port, settings))
    return TestClient(app)


def _get(client: TestClient, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
    res = client.get(path, params=params or {}, headers={"x-api-key": KEY})
    assert res.status_code == 200, res.text
    return res.json()


def _status(body: dict[str, Any], block: str) -> str:
    return body["scopes"][block]["status"]


def test_a_failed_tag_read_is_reported_unavailable() -> None:
    body = _get(_client("v_volume_by_tag"), "/metrics/by-tag", MONTH)
    assert body["by_tag"] == []
    assert _status(body, "by_tag") == "unavailable"
    # the honesty note is untouched
    assert "do not sum" in body["note"]


def test_a_failed_sla_bucket_read_is_reported_unavailable() -> None:
    body = _get(_client("v_resolution_sla_buckets"), "/metrics/sla-buckets", MONTH)
    assert body["buckets"] == []
    assert _status(body, "buckets") == "unavailable"


def test_a_failed_department_read_is_reported_unavailable() -> None:
    body = _get(
        _client("v_dept_pic_performance", "v_reopen_rate", "v_category_by_vehicle_model"),
        "/metrics/departments",
        MONTH,
    )
    assert _status(body, "dept_pic") == "unavailable"
    assert _status(body, "reopen") == "unavailable"
    # The taxonomy block has no day column, so a successful read is
    # `unfiltered` -- but a FAILED one is a failure, not all-time data.
    assert _status(body, "category_by_vehicle_model") == "unavailable"


@pytest.mark.parametrize(
    ("path", "view", "block"),
    [
        ("/metrics/by-tag", "v_volume_by_tag", "by_tag"),
        ("/metrics/sla-buckets", "v_resolution_sla_buckets", "buckets"),
        ("/metrics/departments", "v_dept_pic_performance", "dept_pic"),
        ("/metrics/departments", "v_reopen_rate", "reopen"),
    ],
)
def test_a_failed_read_with_no_period_is_unavailable_not_unfiltered(
    path: str, view: str, block: str
) -> None:
    """No period = the all-time read. A successful one is `unfiltered`; a failed
    one used to be labelled `unfiltered` too, i.e. "these are all-time figures"
    over an empty list. It is `unavailable`."""
    assert _status(_get(_client(view), path), block) == "unavailable"


@pytest.mark.parametrize(
    ("path", "blocks"),
    [
        ("/metrics/by-tag", {"by_tag": "ok"}),
        ("/metrics/sla-buckets", {"buckets": "ok"}),
        (
            "/metrics/departments",
            {"dept_pic": "ok", "reopen": "ok", "category_by_vehicle_model": "unfiltered"},
        ),
    ],
)
def test_a_successful_read_reports_its_real_scope(path: str, blocks: dict[str, str]) -> None:
    body = _get(_client(), path, MONTH)
    assert {name: s["status"] for name, s in body["scopes"].items()} == blocks


@pytest.mark.parametrize(
    ("path", "keys"),
    [
        ("/metrics/by-tag", {"by_tag", "note"}),
        ("/metrics/sla-buckets", {"buckets"}),
        ("/metrics/departments", {"dept_pic", "reopen", "category_by_vehicle_model"}),
    ],
)
def test_scopes_are_purely_additive(path: str, keys: set[str]) -> None:
    """Every key the deployed pages read is still there; `scopes` is the only
    new one."""
    assert set(_get(_client(), path, MONTH)) == keys | {"scopes"}


@pytest.mark.parametrize(
    ("path", "unfiltered_block"),
    [
        ("/metrics/by-tag", "by_tag"),
        ("/metrics/sla-buckets", "buckets"),
        ("/metrics/departments", "dept_pic"),
    ],
)
def test_a_successful_read_with_no_period_stays_unfiltered(
    path: str, unfiltered_block: str
) -> None:
    assert _status(_get(_client(), path), unfiltered_block) == "unfiltered"

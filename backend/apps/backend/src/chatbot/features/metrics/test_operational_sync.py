"""Unit tests for Postgres -> BigQuery operational tables sync."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from chatbot.features.metrics.operational_sync import (
    OPERATIONAL_TABLES,
    operational_view_ddls,
    sync_operational_tables_to_bigquery,
)


class _FakeJob:
    def result(self) -> None:
        return None


class _FakeBqClient:
    def __init__(self) -> None:
        self.loaded: list[tuple[str, list[dict[str, Any]]]] = []
        self.created: list[str] = []
        self.queries: list[str] = []

    def load_table_from_json(
        self, rows: list[dict[str, Any]], table_ref: str, job_config: Any = None
    ) -> _FakeJob:
        del job_config
        self.loaded.append((table_ref, rows))
        return _FakeJob()

    def create_table(self, table: Any, exists_ok: bool = False) -> None:
        del exists_ok
        self.created.append(str(table.table_id))

    def query(self, ddl: str) -> _FakeJob:
        self.queries.append(ddl)
        return _FakeJob()


def _settings() -> Any:
    return SimpleNamespace(
        bigquery_project_id="nbs-presales",
        bigquery_dataset="proton_crm",
        database_url="postgresql://user:pass@localhost/db",
    )


def test_operational_view_ddls_cover_all_three_powerbi_views():
    ddls = operational_view_ddls("nbs-presales", "proton_crm")
    assert set(ddls) == {"v_rsa_summary", "v_call_queue_daily", "v_call_dial_outcomes_daily"}
    assert "arrived_within_60min" in ddls["v_rsa_summary"]
    assert "careline_avg_queue_seconds" in ddls["v_call_queue_daily"]
    assert "rsa_within_10min_pct" in ddls["v_call_queue_daily"]


def test_sync_loads_non_empty_tables_creates_empty_and_refreshes_views():
    bq = _FakeBqClient()

    def fake_fetch(_url: str, table: str, _cols: list[str]) -> list[dict[str, Any]] | None:
        if table == "rsa_incidents":
            return [{"id": "1", "external_case_id": "211226-PROEV-46666", "source": "carfix"}]
        if table == "call_queue_visits":
            return [{"call_sid": "CA123", "outcome": "answered", "talk_seconds": 120}]
        if table == "call_dial_outcomes":
            return []
        return None

    counts = sync_operational_tables_to_bigquery(
        _settings(), bq_client=bq, fetch_rows=fake_fetch
    )
    assert counts == {"rsa_incidents": 1, "call_queue_visits": 1, "call_dial_outcomes": 0}
    assert [t for t, _ in bq.loaded] == [
        "nbs-presales.proton_crm.rsa_incidents",
        "nbs-presales.proton_crm.call_queue_visits",
    ]
    assert bq.created == ["call_dial_outcomes"]
    assert len(bq.queries) == 3


def test_sync_is_fail_open_when_one_table_errors():
    bq = _FakeBqClient()

    def flaky_fetch(_url: str, table: str, _cols: list[str]) -> list[dict[str, Any]] | None:
        if table == "rsa_incidents":
            raise RuntimeError("pg timeout")
        return [{"call_sid": "CA999"}]

    counts = sync_operational_tables_to_bigquery(
        _settings(), bq_client=bq, fetch_rows=flaky_fetch
    )
    assert "rsa_incidents" not in counts
    assert counts["call_queue_visits"] == 1
    assert counts["call_dial_outcomes"] == 1
    assert set(OPERATIONAL_TABLES) == {"rsa_incidents", "call_queue_visits", "call_dial_outcomes"}

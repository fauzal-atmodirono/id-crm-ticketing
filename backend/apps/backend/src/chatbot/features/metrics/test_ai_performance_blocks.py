"""Task 6 (RFP 4.56): the three AI blocks that never showed on the Bot report.

Code-provable causes covered here: the block-to-view key map, rows becoming
`blocks[...]`, and `ensure_views` letting one invalid view stop every view
after it (so a single bad DDL left later AI views uncreated and they read as
empty). Warehouse-side causes are in the task report, not tested here.
"""

from __future__ import annotations

from typing import Any

import pytest

from chatbot.features.metrics import sync
from chatbot.features.metrics.query_adapter import BigQueryMetricsQuery
from chatbot.features.metrics.query_port import AI_PERFORMANCE_VIEWS
from chatbot.platform.config import Settings


class _Job:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def result(self) -> list[dict[str, Any]]:
        return self._rows


class _ViewClient:
    def __init__(self, by_view: dict[str, list[dict[str, Any]]]) -> None:
        self._by_view = by_view

    def query(self, sql: str, job_config: Any = None) -> _Job:
        for view, rows in self._by_view.items():
            if f".{view}`" in sql:
                return _Job(rows)
        return _Job([])


def test_the_three_blocks_map_to_their_views() -> None:
    assert AI_PERFORMANCE_VIEWS["ai_vs_human"] == "v_ai_vs_human"
    assert AI_PERFORMANCE_VIEWS["csat"] == "v_csat_by_resolution"
    assert AI_PERFORMANCE_VIEWS["escalation_reasons"] == "v_ai_escalation_reasons"


def test_rows_from_the_three_views_become_non_empty_blocks() -> None:
    client = _ViewClient(
        {
            "v_ai_vs_human": [{"resolution_path": "ai_resolved", "cases": 3}],
            "v_csat_by_resolution": [{"resolution_path": "ai_resolved", "respondents": 2}],
            "v_ai_escalation_reasons": [{"handoff_reason": "not_classified", "cases": 1}],
        }
    )
    adapter = BigQueryMetricsQuery(
        Settings(bigquery_project_id="proj", bigquery_dataset="ds"), client=client
    )
    metrics = adapter._fetch_ai_performance_sync(None)
    for key in ("ai_vs_human", "csat", "escalation_reasons"):
        assert metrics.blocks[key], key
        assert metrics.scopes[key].status != "unavailable", key


def test_ensure_views_keeps_creating_views_after_one_fails(monkeypatch) -> None:
    created: list[str] = []

    class _Client:
        def __init__(self, *a: Any, **k: Any) -> None: ...

        def query(self, ddl: str) -> _Job:
            if ".v_ai_vs_human`" in ddl:
                raise RuntimeError("invalid view")
            created.append(ddl)
            return _Job([])

    monkeypatch.setattr(sync.bigquery, "Client", _Client)
    with pytest.raises(RuntimeError, match="v_ai_vs_human"):
        sync.ensure_views(Settings(bigquery_project_id="proj", bigquery_dataset="ds"))
    names = " ".join(created)
    assert ".v_csat_by_resolution`" in names
    assert ".v_ai_escalation_reasons`" in names

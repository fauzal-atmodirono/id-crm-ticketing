"""Task 33 (RFP 4.56-8): agent KB searches are logged, and KB gaps reported.

`GET /kb/suggest` is the agent's FAQ search; the customer-facing bot never
calls it. With KB_SEARCH_LOG_ENABLED on, each explicit search (`source=search`)
made from an identified agent session is written -- masked and normalised -- to the BigQuery table
`kb_search_log`, after the response, so a slow or failed write never touches
the search. `v_kb_search_gaps` and `GET /metrics/ai-kb-gaps` then report the
queries at least KB_GAP_MIN_AGENTS different agents searched with no FAQ
above the score floor.

No test reaches Chatwoot or BigQuery: the session validator, the stores and
the BigQuery client are all fakes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.chat.kb_suggest_router import build_kb_suggest_router
from chatbot.features.metrics import sync
from chatbot.features.metrics.filter_query import MetricFilters, UnsupportedFilter
from chatbot.features.metrics.insights_router import build_metrics_insights_router
from chatbot.features.metrics.kb_search_log import (
    KB_SEARCH_LOG_SCHEMA,
    BigQueryKbSearchLog,
    KbSearchRecord,
    NoOpKbSearchLog,
    build_kb_search_log_port,
    ensure_kb_search_log,
    kb_search_gaps_view_ddl,
    normalise_kb_query,
)
from chatbot.features.metrics.period import PeriodRange
from chatbot.features.metrics.query_adapter import BigQueryMetricsQuery
from chatbot.features.metrics.query_port import (
    BlockScope,
    EmptyMetricsQuery,
    KbGapsMetrics,
    MockMetricsQuery,
)
from chatbot.platform.config import Settings

# --- normalisation ----------------------------------------------------------------


def test_phones_emails_ids_and_plates_are_masked() -> None:
    q = normalise_kb_query(
        "Customer +60 12-345 6789, ali.baba@gmail.com, IC 900101-14-5678, "
        "plate WXY 1234 / vab1234 wants the X50 service at 10am!"
    )
    for leaked in ("6789", "ali", "baba", "gmail", "5678", "wxy", "1234", "vab"):
        assert leaked not in q, leaked
    assert q.count("<masked>") == 3
    assert q.count("<plate>") == 2
    # Model names and ordinary numbers are not plates.
    assert "x50" in q and "at 10am" in q
    assert q == q.lower() and "," not in q and "!" not in q


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("How do I  book a SERVICE?", "how do i book a service"),
        ("warranty   period\nfor S70", "Warranty period for S70."),
        ("call 012-345 6789", "call 019-876 5432"),  # different numbers, same search
    ],
)
def test_the_same_search_normalises_to_the_same_query(a: str, b: str) -> None:
    assert normalise_kb_query(a) == normalise_kb_query(b)


def test_a_long_query_is_truncated() -> None:
    assert len(normalise_kb_query("word " * 200)) <= 200


@pytest.mark.parametrize("tail", [" 0123456789", " WXY 1234", " ali@gmail.com"])
def test_the_cap_never_cuts_a_placeholder(tail: str) -> None:
    """Fix 1 (4): the 200-character cap falls on a word boundary, so a
    placeholder is kept whole or dropped whole, never cut to `<mas`."""
    q = normalise_kb_query("x" * 195 + tail)
    assert len(q) <= 200
    assert q == "x" * 195
    assert all(t in ("<masked>", "<plate>") for t in re.findall(r"<[^ ]*", q))


# Fix 1 (1): every shape the review ran. The first block leaked before fix 1;
# the second was already masked and must stay masked. Each entry is the raw
# query and the fragments that must not survive normalisation.
_LEAKED_BEFORE_FIX1 = [
    ("wxy 1234", ["wxy", "1234"]),
    ("w 1234 x", ["1234"]),
    ("Wxy 1234", ["wxy", "1234"]),
    ("Wxy1234", ["wxy", "1234"]),
    ("wxy-1234", ["wxy", "1234"]),
    ("W1234X", ["w1234x", "1234"]),
    ("hp:0123456789", ["0123456789", "6789"]),
    ("no.0123456789", ["0123456789", "6789"]),
    ("phone 012/345/6789", ["345", "6789"]),
    ("0123456789/0198765432", ["6789", "5432"]),
    ("ic 900101 14 5678", ["900101", "5678"]),
    ("123456789", ["123456789", "6789"]),
    # Fix round 2: a spaced number with a glued suffix letter, a plate glued to
    # a word by `.` or `-` between letters, and `_` as a separator.
    ("WA 1234A", ["1234"]),
    ("W 1234A", ["1234"]),
    ("QAA 1234A", ["qaa", "1234"]),
    ("kereta wxy 1234a", ["wxy", "1234"]),
    ("no.WXY1234", ["wxy", "1234"]),
    ("plate-WXY1234", ["wxy", "1234"]),
    ("vba_1234", ["vba", "1234"]),
    # An address the e-mail masker cannot parse must not be glued back together
    # by the strip ("ali!@x.com" -> "alixcom").
    ("ali!@x.com", ["ali", "alixcom"]),
    ("ali(b)@x.com", ["ali", "alibxcom"]),
]
_MASKED_BEFORE_FIX1 = [
    ("customer 0123456789 towing", ["0123456789", "6789"]),
    ("+60 12-345 6789 towing", ["345", "6789"]),
    ("ali@gmail.com refund", ["ali", "gmail"]),
    ("email:ali.b@proton.com.my", ["ali", "com"]),
    ("900101-14-5678", ["900101", "5678"]),
    ("900101145678", ["900101", "5678"]),
    ("ic:900101145678", ["900101", "5678"]),
    ("WXY 1234", ["wxy", "1234"]),
    ("W 1234 X", ["1234"]),
    ("VBA1234", ["vba", "1234"]),
    ("vba1234", ["vba", "1234"]),
    ("VBA 1234 A", ["vba", "1234"]),
    ("QAA1234A", ["qaa", "1234"]),
    ("WA 1234 B", ["1234"]),
    ("60123456789", ["6789"]),
    ("012-3456789", ["6789"]),
    ("call 012 345 6789 now", ["345", "6789"]),
    ("plate WXY1234 towing cost", ["wxy", "1234"]),
    ("tel:+60123456789", ["6789"]),
    ("wa.me/60123456789", ["6789"]),
    ("(012) 345 6789", ["345", "6789"]),
    ("ali@gmail", ["ali", "gmail"]),
    ("1HGCM82633A004352 chassis", ["hgcm", "4352"]),
    ("0123456789,0198765432", ["6789", "5432"]),
]


# The one source that is logged (logging is opt-in).
_SEARCH = {"source": "search"}

# --- the /kb/suggest hook -------------------------------------------------------------


@dataclass
class _Entry:
    id: str
    question: str
    answer: str


class _Live:
    def __init__(self, hits: list[tuple[_Entry, float]], fail: bool = False) -> None:
        self._hits = hits
        self._fail = fail

    async def search(self, embedding, limit, *, query_text=None):
        if self._fail:
            raise RuntimeError("firestore down")
        return self._hits


class _Embedder:
    async def embed(self, text: str) -> list[float]:
        return [0.1, 0.2]


class _Vertex:
    def __init__(self, articles: list[Any] | None = None) -> None:
        self._articles = articles or []

    async def search_kb(self, query: str, limit: int) -> list[Any]:
        return self._articles


class _Validator:
    def __init__(self, user_id: int | None = 9) -> None:
        self._user_id = user_id
        self.calls: list[tuple[str, str, str]] = []

    async def resolve_identity(self, token: str, client: str, uid: str):
        self.calls.append((token, client, uid))
        return None if self._user_id is None else (self._user_id, False)


class _Log:
    def __init__(self, fail: bool = False) -> None:
        self.records: list[KbSearchRecord] = []
        self._fail = fail

    async def record(self, rec: KbSearchRecord) -> None:
        if self._fail:
            raise RuntimeError("bigquery down")
        self.records.append(rec)


_SESSION = {
    "x-chatwoot-access-token": "tok",
    "x-chatwoot-client": "cli",
    "x-chatwoot-uid": "ani@proton.test",
}
_FAQ = _Entry("faq-7", "How long is the warranty?", "Five years.")


def _suggest_app(
    log: Any,
    *,
    live: Any = None,
    vertex: Any = None,
    validator: Any = None,
    floor: float = 0.55,
) -> TestClient:
    app = FastAPI()
    app.include_router(
        build_kb_suggest_router(
            vertex or _Vertex(),
            live if live is not None else _Live([(_FAQ, 0.8123)]),
            _Embedder(),
            search_log=log,
            validator=validator if validator is not None else _Validator(),
            score_floor=floor,
        )
    )
    return TestClient(app)


@pytest.mark.parametrize(("raw", "secrets"), _LEAKED_BEFORE_FIX1 + _MASKED_BEFORE_FIX1)
def test_kb_search_is_logged_with_pii_masked(raw: str, secrets: list[str]) -> None:
    log = _Log()
    r = _suggest_app(log).get("/kb/suggest", params={"q": raw, **_SEARCH}, headers=_SESSION)
    assert r.status_code == 200
    (rec,) = log.records
    for secret in secrets:
        assert secret not in rec.query, (raw, rec.query)
    assert not re.search(r"\d{4,}", rec.query), (raw, rec.query)
    assert "<masked>" in rec.query or "<plate>" in rec.query, (raw, rec.query)


@pytest.mark.parametrize(
    ("raw", "kept"),
    [
        ("x50", "x50"),
        ("X70 price", "x70 price"),
        ("x90 launch", "x90 launch"),
        ("s70", "s70"),
        ("S70 at 10 km", "s70 at 10 km"),
        ("e.mas 7", "e mas 7"),
        ("e.MAS 5 range", "e mas 5 range"),
        ("e.MAS7", "e mas7"),
        ("e-mas 5", "e mas 5"),
        ("e mas 7", "e mas 7"),
        ("emas7 charging", "emas7 charging"),
        ("proton saga 2024", "proton saga 2024"),
        ("Persona 1.6 vs Iriz", "persona 1 6 vs iriz"),
        ("Exora Preve Ertiga", "exora preve ertiga"),
        ("service at 10", "service at 10"),
    ],
)
def test_model_names_survive_masking(raw: str, kept: str) -> None:
    assert normalise_kb_query(raw) == kept


def test_a_logged_search_carries_the_hit_the_floor_and_the_agent() -> None:
    log = _Log()
    raw = "warranty for WXY 1234, call me on +60 12-345 6789"
    r = _suggest_app(log).get("/kb/suggest", params={"q": raw, **_SEARCH}, headers=_SESSION)
    assert r.status_code == 200
    assert r.json()["suggestions"][0]["id"] == "faq-7"  # the response is unchanged
    (rec,) = log.records
    assert rec.agent_id == "9"
    assert rec.query == "warranty for <plate> call me on <masked>"
    assert "6789" not in rec.query and "1234" not in rec.query
    assert rec.top_hit_id == "faq-7"
    assert rec.top_hit_source == "live_faq"
    assert rec.top_hit_score == pytest.approx(0.8123)
    assert rec.faq_above_floor is True
    assert rec.score_floor == 0.55
    assert rec.source == "search"
    assert rec.searched_at.tzinfo is not None


def test_a_hit_below_the_configured_floor_is_not_an_faq_answer() -> None:
    log = _Log()
    _suggest_app(log, live=_Live([(_FAQ, 0.6)]), floor=0.7).get(
        "/kb/suggest", params={"q": "warranty", **_SEARCH}, headers=_SESSION
    )
    assert log.records[0].faq_above_floor is False
    assert log.records[0].top_hit_score == pytest.approx(0.6)


def test_a_vertex_only_answer_is_not_an_faq_and_has_no_score() -> None:
    article = SimpleNamespace(
        title="Service manual", content="...", url="https://kb/x", source_type="vertex"
    )
    log = _Log()
    _suggest_app(log, live=_Live([]), vertex=_Vertex([article])).get(
        "/kb/suggest", params={"q": "torque spec", **_SEARCH}, headers=_SESSION
    )
    (rec,) = log.records
    assert rec.faq_above_floor is False
    assert rec.top_hit_id == "https://kb/x"
    assert rec.top_hit_source == "vertex"
    assert rec.top_hit_score is None


def test_a_search_while_the_faq_store_is_down_is_neither_a_hit_nor_a_gap() -> None:
    log = _Log()
    _suggest_app(log, live=_Live([], fail=True)).get(
        "/kb/suggest", params={"q": "warranty", **_SEARCH}, headers=_SESSION
    )
    assert log.records[0].faq_above_floor is None


@pytest.mark.parametrize(
    "source", ["customer_message", "Customer_Message", "draft", "DRAFT", "panel"]
)
def test_customer_messages_and_typing_drafts_are_never_logged(source: str) -> None:
    """Fix 1 (5): a customer's own message and a typed reply draft carry names
    and addresses the masker cannot catch, so they are dropped before anything
    is written -- not even the session is looked up. Only an explicit agent
    search (source=search) is logged."""
    log = _Log()
    validator = _Validator()
    r = _suggest_app(log, validator=validator).get(
        "/kb/suggest",
        params={"q": "Mr Tan at 12 Jalan Ampang", "source": source},
        headers=_SESSION,
    )
    assert r.status_code == 200 and r.json()["suggestions"]
    assert log.records == []
    assert validator.calls == []


def test_an_untagged_search_is_not_logged() -> None:
    """Logging is opt-in: the fork's composer lookups (the customer's message,
    the agent's typing draft) carry no source today, so a call with no source
    is never logged -- even with a full agent session -- and the session is
    not even resolved."""
    log = _Log()
    validator = _Validator()
    r = _suggest_app(log, validator=validator).get(
        "/kb/suggest", params={"q": "Mr Tan at 12 Jalan Ampang"}, headers=_SESSION
    )
    assert r.status_code == 200 and r.json()["suggestions"]
    assert log.records == []
    assert validator.calls == []


def test_an_explicit_agent_search_is_logged() -> None:
    log = _Log()
    _suggest_app(log).get(
        "/kb/suggest", params={"q": "warranty", "source": "Search"}, headers=_SESSION
    )
    assert log.records[0].source == "search"


def test_an_anonymous_search_is_not_logged() -> None:
    log = _Log()
    validator = _Validator()
    r = _suggest_app(log, validator=validator).get(
        "/kb/suggest", params={"q": "warranty", **_SEARCH}
    )
    assert r.status_code == 200
    assert log.records == [] and validator.calls == []


def test_a_session_that_does_not_resolve_is_not_logged() -> None:
    log = _Log()
    _suggest_app(log, validator=_Validator(user_id=None)).get(
        "/kb/suggest", params={"q": "warranty", **_SEARCH}, headers=_SESSION
    )
    assert log.records == []


def test_an_empty_query_is_not_logged() -> None:
    log = _Log()
    _suggest_app(log).get("/kb/suggest", params={"q": "   ", **_SEARCH}, headers=_SESSION)
    assert log.records == []


def test_a_failed_write_never_breaks_the_search() -> None:
    r = _suggest_app(_Log(fail=True)).get(
        "/kb/suggest", params={"q": "warranty", **_SEARCH}, headers=_SESSION
    )
    assert r.status_code == 200
    assert r.json()["suggestions"]


def test_flag_off_writes_nothing() -> None:
    """No search log wired (the flag-off path in main.py) = no identity lookup,
    no write, and the same response."""
    validator = _Validator()
    app = FastAPI()
    app.include_router(
        build_kb_suggest_router(_Vertex(), _Live([(_FAQ, 0.8)]), _Embedder(), validator=validator)
    )
    r = TestClient(app).get("/kb/suggest", params={"q": "warranty", **_SEARCH}, headers=_SESSION)
    assert r.status_code == 200 and r.json()["suggestions"][0]["id"] == "faq-7"
    assert validator.calls == []
    port = build_kb_search_log_port(
        Settings(_env_file=None, metrics_provider="bigquery", kb_search_log_enabled=False)
    )
    assert isinstance(port, NoOpKbSearchLog)


def test_without_a_warehouse_the_port_is_a_noop() -> None:
    port = build_kb_search_log_port(
        Settings(_env_file=None, metrics_provider="noop", kb_search_log_enabled=True)
    )
    assert isinstance(port, NoOpKbSearchLog)


# --- the BigQuery writer ------------------------------------------------------------------


class _InsertClient:
    def __init__(self, errors: list | None = None, fail: bool = False) -> None:
        self.inserts: list[tuple[str, list[dict]]] = []
        self._errors = errors or []
        self._fail = fail

    def insert_rows_json(self, table: str, rows: list[dict]) -> list:
        if self._fail:
            raise RuntimeError("bigquery down")
        self.inserts.append((table, rows))
        return self._errors


def _record() -> KbSearchRecord:

    return KbSearchRecord(
        searched_at=datetime(2026, 12, 3, 2, 0, tzinfo=UTC),
        agent_id="9",
        query="warranty for <plate>",
        top_hit_id="faq-7",
        top_hit_source="live_faq",
        top_hit_score=0.81,
        faq_above_floor=True,
        score_floor=0.55,
        source=None,
    )


async def test_the_writer_inserts_one_row_into_the_log_table() -> None:
    client = _InsertClient()
    settings = Settings(_env_file=None, bigquery_project_id="proj", bigquery_dataset="ds")
    await BigQueryKbSearchLog(settings, client=client).record(_record())
    ((table, rows),) = client.inserts
    assert table == "proj.ds.kb_search_log"
    assert rows == [
        {
            "searched_at": "2026-12-03T02:00:00+00:00",
            "agent_id": "9",
            "query": "warranty for <plate>",
            "top_hit_id": "faq-7",
            "top_hit_source": "live_faq",
            "top_hit_score": 0.81,
            "faq_above_floor": True,
            "score_floor": 0.55,
            "source": None,
        }
    ]
    assert set(rows[0]) == {f.name for f in KB_SEARCH_LOG_SCHEMA}


@pytest.mark.parametrize("client", [_InsertClient(errors=[{"e": 1}]), _InsertClient(fail=True)])
async def test_a_failed_insert_never_raises(client: _InsertClient) -> None:
    settings = Settings(_env_file=None, bigquery_project_id="proj", bigquery_dataset="ds")
    await BigQueryKbSearchLog(settings, client=client).record(_record())


# --- the table and the view -------------------------------------------------------------------


def test_the_gap_view_is_day_grain_per_query_and_agent() -> None:
    sql = kb_search_gaps_view_ddl("p", "d", "kb_search_log", "Asia/Kuala_Lumpur")
    assert "CREATE OR REPLACE VIEW `p.d.v_kb_search_gaps`" in sql
    assert "DATE(searched_at, 'Asia/Kuala_Lumpur') AS day" in sql
    assert "GROUP BY day, query, agent_id" in sql
    assert "COUNTIF(faq_above_floor) AS faq_hits" in sql
    assert "COUNTIF(faq_above_floor IS NOT NULL) AS faq_checked" in sql
    # Only explicit agent searches count (nothing else is stored, but the view
    # says so too).
    assert "WHERE source = 'search'" in sql


class _Job:
    def __init__(self, rows: list[dict] | None = None) -> None:
        self._rows = rows or []

    def result(self) -> list[dict]:
        return self._rows


def _run_ensure_views(**kw: Any) -> list[str]:
    ran: list[str] = []
    base: dict[str, Any] = {
        "bigquery_project_id": "proj",
        "bigquery_dataset": "ds",
        "bigquery_conversations_table": "conversations",
        "resolution_sla_targets_json": "",
        "reporting_timezone": "UTC",
        "csat_by_agent_enabled": False,
        "csat_ranking_min_samples": 5,
        "kb_score_floor": 0.5,
        "anomaly_hourly_enabled": False,
        "anomaly_hourly_zscore_k": 3.0,
        "anomaly_hourly_min_baseline": 5,
        "ai_cost_reporting_enabled": False,
        **kw,
    }

    class _Client:
        def __init__(self, *a: Any, **k: Any) -> None:
            pass

        def query(self, ddl: str) -> _Job:
            ran.append(ddl)
            return _Job()

        def create_table(self, table: Any, exists_ok: bool = False) -> None:
            assert exists_ok
            ran.append(f"TABLE {table.project}.{table.dataset_id}.{table.table_id}")

    with mock.patch.object(sync.bigquery, "Client", _Client):
        sync.ensure_views(cast(Settings, SimpleNamespace(**base)))
    return ran


def test_ensure_views_creates_the_log_table_then_the_gap_view_when_on() -> None:
    ran = _run_ensure_views(kb_search_log_enabled=True)
    table = ran.index("TABLE proj.ds.kb_search_log")
    view = next(i for i, d in enumerate(ran) if "v_kb_search_gaps`" in d)
    assert view > table


def test_ensure_views_creates_neither_when_off() -> None:
    ran = _run_ensure_views()
    assert not any("kb_search_log" in d or "v_kb_search_gaps" in d for d in ran)


def test_a_failed_table_create_skips_the_view_and_never_raises() -> None:
    class _Client:
        def create_table(self, table: Any, exists_ok: bool = False) -> None:
            raise RuntimeError("403")

        def query(self, ddl: str) -> _Job:
            raise AssertionError("the view must not be attempted without its table")

    ensure_kb_search_log(
        _Client(),
        cast(
            Settings,
            SimpleNamespace(
                bigquery_project_id="proj",
                bigquery_dataset="ds",
                reporting_timezone="UTC",
                kb_search_log_enabled=True,
            ),
        ),
    )


# --- the gaps read -------------------------------------------------------------------------------

_PERIOD = PeriodRange(date(2026, 12, 1), date(2026, 12, 31), "month")


class _QueryClient:
    def __init__(self, rows: list[dict] | None = None, fail: bool = False) -> None:
        self._rows = rows or []
        self._fail = fail
        self.queries: list[str] = []
        self.configs: list[Any] = []

    def query(self, sql: str, job_config: Any = None) -> _Job:
        self.queries.append(sql)
        self.configs.append(job_config)
        if self._fail:
            raise RuntimeError("view missing")
        return _Job([dict(r) for r in self._rows])


def _adapter(client: _QueryClient, **settings: Any) -> BigQueryMetricsQuery:
    return BigQueryMetricsQuery(
        Settings(_env_file=None, bigquery_project_id="proj", bigquery_dataset="ds", **settings),
        client=client,
    )


def _gap(query: str, agents: int, faq_hits: int = 0, checked: int = 4) -> dict:
    return {
        "query": query,
        "agents": agents,
        "searches": agents * 2,
        "faq_hits": faq_hits,
        "faq_checked": checked,
        "best_score": 0.41,
    }


async def test_kb_gap_needs_three_distinct_agents() -> None:
    client = _QueryClient(
        [
            _gap("towing cost", 4),
            _gap("ev charger rebate", 3),
            _gap("spare key price", 2),  # two agents: not yet a gap
            _gap("warranty", 5, faq_hits=1),  # an FAQ answered it once: not a gap
            _gap("aircond smell", 3, checked=0),  # never checked against FAQs
        ]
    )
    metrics = await _adapter(client).fetch_ai_kb_gaps(_PERIOD)
    assert [(r.query, r.agents) for r in metrics.rows] == [
        ("towing cost", 4),
        ("ev charger rebate", 3),
    ]
    assert metrics.min_agents == 3
    sql = client.queries[0]
    assert "COUNT(DISTINCT agent_id) >= @min_agents" in sql
    assert "SUM(faq_hits) = 0" in sql
    assert "day BETWEEN @start AND @end" in sql
    params = {p.name: p.value for p in client.configs[0].query_parameters}
    assert params["min_agents"] == 3
    assert metrics.scopes["rows"].status == "ok"


async def test_the_minimum_comes_from_settings() -> None:
    client = _QueryClient([_gap("towing cost", 4), _gap("ev charger rebate", 3)])
    metrics = await _adapter(client, kb_gap_min_agents=4).fetch_ai_kb_gaps(_PERIOD)
    assert [r.query for r in metrics.rows] == ["towing cost"]
    params = {p.name: p.value for p in client.configs[0].query_parameters}
    assert params["min_agents"] == 4


async def test_a_failed_gaps_read_is_unavailable() -> None:
    metrics = await _adapter(_QueryClient(fail=True)).fetch_ai_kb_gaps(_PERIOD)
    assert metrics.rows == []
    assert metrics.scopes["rows"].status == "unavailable"


async def test_the_gaps_read_takes_no_filter() -> None:
    with pytest.raises(UnsupportedFilter):
        await _adapter(_QueryClient()).fetch_ai_kb_gaps(_PERIOD, MetricFilters(channel="x"))


async def test_the_canned_ports_answer_too() -> None:
    assert (await MockMetricsQuery().fetch_ai_kb_gaps()).rows
    assert (await EmptyMetricsQuery().fetch_ai_kb_gaps()).rows == []


# --- the endpoint ------------------------------------------------------------------------------------

_H = {"x-api-key": "secret"}
_Q = {"from": "2026-12-01", "to": "2026-12-31", "granularity": "month"}


class _S:
    metrics_api_key = "secret"
    kb_search_log_enabled = True


def _app(port: Any, settings: Any = None) -> TestClient:
    app = FastAPI()
    app.include_router(build_metrics_insights_router(port, settings or _S()))
    return TestClient(app)


def test_the_gaps_endpoint_needs_the_key() -> None:
    assert _app(MockMetricsQuery()).get("/metrics/ai-kb-gaps", params=_Q).status_code == 401


def test_the_gaps_endpoint_is_off_while_the_log_is_off() -> None:
    class _Off:
        metrics_api_key = "secret"

    r = _app(MockMetricsQuery(), _Off()).get("/metrics/ai-kb-gaps", headers=_H, params=_Q)
    assert r.status_code == 404


@pytest.mark.parametrize("name", ["channel", "agent_id", "dealer", "department", "team"])
def test_any_filter_is_a_400(name: str) -> None:
    r = _app(MockMetricsQuery()).get("/metrics/ai-kb-gaps", headers=_H, params={**_Q, name: "x"})
    assert r.status_code == 400


def test_a_failed_gaps_read_reports_unavailable() -> None:
    class _Failed(MockMetricsQuery):
        async def fetch_ai_kb_gaps(self, period=None, filters=None):  # type: ignore[no-untyped-def]
            m = KbGapsMetrics(rows=[], min_agents=3, basis="b")
            m.attach_scopes({"rows": BlockScope("unavailable", period, None)})
            return m

    r = _app(_Failed()).get("/metrics/ai-kb-gaps", headers=_H, params=_Q)
    assert r.status_code == 200
    assert r.json()["rows"] == []
    assert r.json()["scopes"]["rows"]["status"] == "unavailable"


def test_the_gaps_endpoint_serialises_the_pinned_shape() -> None:
    r = _app(_adapter(_QueryClient([_gap("towing cost", 4)]))).get(
        "/metrics/ai-kb-gaps", headers=_H, params=_Q
    )
    assert r.status_code == 200
    body = r.json()
    assert body["rows"] == [
        {"query": "towing cost", "agents": 4, "searches": 8, "best_score": 0.41}
    ]
    assert body["min_agents"] == 3 and body["basis"]
    assert body["scopes"]["rows"]["status"] == "ok"

"""Data scope enforcement on every backend-owned surface (Wave 2 Task 28).

Each test goes through the real router over HTTP, so a surface that forgets
to apply the scope fails here -- unlike the P10 tests this file replaces,
which called the filter helper by hand and could not see a missing caller.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.authz.data_scope import Scope
from chatbot.features.authz.router import build_authz_router
from chatbot.features.authz.test_data_scope import (
    FakeValidator,
    make_repo,
    scoped_settings,
    session,
)
from chatbot.features.chat.ai_activity_router import build_ai_activity_router
from chatbot.features.chat.case_fields_router import build_case_fields_router
from chatbot.features.chat.customer360_router import build_customer360_router
from chatbot.features.chat.pic_admin_router import build_pic_admin_router
from chatbot.features.chat.pic_store import DealerRecord, PicRecord
from chatbot.features.metrics.dashboard_router import build_metrics_query_router
from chatbot.features.metrics.insights_router import build_metrics_insights_router
from chatbot.features.metrics.query_adapter import BigQueryMetricsQuery
from chatbot.features.metrics.test_ai_cost import _FakePrices, _FakeUsagePort
from chatbot.features.rsa.rsa_repository import InMemoryRsaRepository
from chatbot.features.rsa.rsa_router import build_rsa_router

METRICS_KEY = "metrics-key"
TOKENS = {"admin": (5, False), "scoped": (7, False), "plain": (8, False)}


async def _repo_with_scoped_user(tmp_path, scope: Scope, *perms: str):
    """User 7 holds `agent` + a scoped role carrying `perms`; user 5 is
    administrator; user 8 holds the same perms with no scope."""
    repo = await make_repo(tmp_path)
    await repo.create_role("scoped_role", "Scoped")
    await repo.create_role("plain_role", "Plain")
    for perm in perms:
        await repo.grant_permission("scoped_role", perm)
        await repo.grant_permission("plain_role", perm)
    await repo.set_role_scope("scoped_role", scope)
    await repo.assign_role(7, "agent")
    await repo.assign_role(7, "scoped_role")
    await repo.assign_role(8, "plain_role")
    await repo.assign_role(5, "administrator")
    return repo


def _client(*routers, repo=None, validator=None) -> TestClient:
    app = FastAPI()
    for r in routers:
        app.include_router(r)
    app.state.authz_repo = repo
    app.state.authz_validator = validator
    return TestClient(app)


def _conv(cid: int, inbox: int, labels: list[str] | None = None, **extra: Any) -> dict:
    return {"id": cid, "inbox_id": inbox, "labels": labels or [], "status": "pending", **extra}


# --- Customer 360 -----------------------------------------------------------


async def test_scoped_user_sees_only_their_inbox_conversations(tmp_path) -> None:
    repo = await _repo_with_scoped_user(
        tmp_path, Scope.build(inbox_ids=[3]), "customer360.view"
    )
    chatwoot = AsyncMock()
    chatwoot.search_contacts.return_value = [{"id": 11, "phone_number": "+60123456789"}]
    chatwoot.list_contact_conversations.return_value = [_conv(1, 3), _conv(2, 4), _conv(3, 3)]
    rsa = InMemoryRsaRepository()
    await rsa.create_incident(
        incident_date="2026-11-01", vehicle_no="WXY1", cause="flat",
        customer_phone="+60123456789", purchased_from="kl",
    )
    validator = FakeValidator(TOKENS)
    settings = scoped_settings()
    client = _client(build_customer360_router(chatwoot, rsa, repo, validator, settings))

    scoped = client.get(
        "/admin/customer360/search?q=+60123456789", headers=session("scoped")
    ).json()
    assert [c["id"] for c in scoped["conversations"]] == [1, 3]
    # An RSA incident names no inbox, so an inbox-scoped user cannot see it.
    assert scoped["rsa_incidents"] == []

    plain = client.get("/admin/customer360/search?q=+60123456789", headers=session("plain"))
    assert [c["id"] for c in plain.json()["conversations"]] == [1, 2, 3]
    assert len(plain.json()["rsa_incidents"]) == 1


# --- Cases (case-record panel) -----------------------------------------------


async def test_case_fields_outside_scope_read_as_not_found(tmp_path) -> None:
    repo = await _repo_with_scoped_user(
        tmp_path, Scope.build(inbox_ids=[3]), "cases.view", "cases.manage"
    )
    convs = {"1": _conv(1, 3), "2": _conv(2, 4)}

    async def _read(conv_id):
        return convs[str(conv_id)]

    merge = AsyncMock()
    settings = scoped_settings(case_fields_enabled=True)
    client = _client(
        build_case_fields_router(_read, merge, repo, FakeValidator(TOKENS), settings)
    )
    assert client.get("/cases/1/fields", headers=session("scoped")).status_code == 200
    assert client.get("/cases/2/fields", headers=session("scoped")).status_code == 404
    res = client.patch(
        "/cases/2/fields", json={"fields": {}}, headers=session("scoped")
    )
    assert res.status_code == 404
    merge.assert_not_called()
    assert client.get("/cases/2/fields", headers=session("plain")).status_code == 200


# --- Reports -----------------------------------------------------------------


class _ScopeHonouringClient:
    """Fake BigQuery client that really applies bound `scope_dealer_*`
    parameters, so the response -- not just the SQL -- shows the filter."""

    def __init__(self, by_view: dict[str, list[dict]]) -> None:
        self._by_view = by_view
        self.queries: list[str] = []

    def query(self, sql: str, job_config: Any = None):
        self.queries.append(sql)
        params = {p.name: p.value for p in getattr(job_config, "query_parameters", None) or []}
        dealers = {v for k, v in params.items() if k.startswith("scope_dealer_")}
        view = next((v for v in sorted(self._by_view, key=len, reverse=True) if v in sql), None)
        rows = self._by_view.get(view, [])
        if dealers:
            rows = [r for r in rows if r["dealer"].lower() in dealers]

        class _Job:
            def result(self_inner):
                return rows

        return _Job()


def _dealer_rows(dealer: str) -> dict:
    return {
        "dealer": dealer,
        "cases_escalated": 4,
        "avg_turnaround_days": 1.0,
        "p50_turnaround_days": 1.0,
        "p90_turnaround_days": 2.0,
    }


async def test_reports_filtered_by_scope(tmp_path) -> None:
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(dealer_slugs=["kl"]))
    fake = _ScopeHonouringClient(
        {
            "v_dealer_escalation": [_dealer_rows("kl"), _dealer_rows("penang")],
            "v_dealer_escalation_slowest_cases": [
                {"conversation_id": "1", "dealer": "kl", "turnaround_days": 3.0},
                {"conversation_id": "2", "dealer": "penang", "turnaround_days": 9.0},
            ],
        }
    )
    settings = scoped_settings(metrics_api_key=METRICS_KEY, metrics_provider="bigquery")
    port = BigQueryMetricsQuery(settings, client=fake)
    client = _client(
        build_metrics_insights_router(port, settings),
        build_metrics_query_router(port, settings),
        repo=repo,
        validator=FakeValidator(TOKENS),
    )

    def _get(path: str, who: str):
        return client.get(path, headers={"x-api-key": METRICS_KEY, **session(who)})

    scoped = _get("/metrics/dealer-escalation", "scoped")
    assert scoped.status_code == 200
    assert [r["dealer"] for r in scoped.json()["by_dealer"]] == ["kl"]
    assert [r["dealer"] for r in scoped.json()["slowest_cases"]] == ["kl"]

    admin = _get("/metrics/dealer-escalation", "admin").json()
    assert sorted(r["dealer"] for r in admin["by_dealer"]) == ["kl", "penang"]

    # A report with no dealer dimension is refused, never served unfiltered.
    assert _get("/metrics/callcenter", "scoped").status_code == 403
    assert _get("/metrics/lifecycle", "scoped").status_code == 403
    assert _get("/metrics/dashboard", "scoped").status_code == 403
    assert _get("/metrics/dashboard", "admin").status_code == 200
    # Flag on: the shared metrics key alone carries no person, so no scope.
    no_session = client.get(
        "/metrics/dealer-escalation", headers={"x-api-key": METRICS_KEY}
    )
    assert no_session.status_code == 401


async def test_reports_flag_off_need_no_session() -> None:
    settings = scoped_settings(
        metrics_api_key=METRICS_KEY, metrics_provider="bigquery", data_scoped_rbac_enabled=False
    )
    fake = _ScopeHonouringClient({"v_dealer_escalation": [_dealer_rows("kl")]})
    port = BigQueryMetricsQuery(settings, client=fake)
    client = _client(
        build_metrics_insights_router(port, settings), build_metrics_query_router(port, settings)
    )
    res = client.get("/metrics/dealer-escalation", headers={"x-api-key": METRICS_KEY})
    assert res.status_code == 200
    assert not any("scope_" in q for q in fake.queries)
    assert client.get("/metrics/dashboard").status_code == 200


# --- Escalation admin ----------------------------------------------------------


async def test_escalation_admin_lists_only_scoped_dealers(tmp_path) -> None:
    repo = await _repo_with_scoped_user(
        tmp_path, Scope.build(dealer_slugs=["kl"]), "escalation.manage"
    )
    dealer_store = AsyncMock()
    dealer_store.list_all.return_value = [DealerRecord(dealer="kl"), DealerRecord(dealer="penang")]
    dealer_store.get.return_value = None
    pic_store = AsyncMock()
    pic_store.list_all.return_value = []
    client = _client(
        build_pic_admin_router(pic_store, dealer_store, repo, FakeValidator(TOKENS), scoped_settings())
    )
    listed = client.get("/admin/escalation/dealers", headers=session("scoped")).json()
    assert [d["dealer"] for d in listed["dealers"]] == ["kl"]
    res = client.put(
        "/admin/escalation/dealers/penang", json={"emails": ["a@b.c"]}, headers=session("scoped")
    )
    assert res.status_code == 403
    dealer_store.set.assert_not_called()


def _plate_chatwoot(*, plate_convs=(), phone_contacts=()) -> AsyncMock:
    chatwoot = AsyncMock()
    chatwoot.find_contacts_by_vehicle_no.return_value = []
    chatwoot.find_conversations_by_vehicle_plate.return_value = list(plate_convs)
    chatwoot.search_contacts.return_value = list(phone_contacts)
    chatwoot.list_contact_conversations.return_value = list(plate_convs)
    return chatwoot


async def test_plate_on_out_of_scope_conversation_reveals_no_contact(tmp_path) -> None:
    """R57/PDPA: the contact behind a plate-matched case is shown only when
    the caller's scope permits that case."""
    owner = {"id": 61, "name": "Hidden Owner"}
    conv = _conv(90, 4, ["dealer_penang"], custom_attributes={"vehicle_plate": "VAB1234"},
                 meta={"sender": owner})
    for scope, user_sees in (
        (Scope.build(inbox_ids=[3]), False),
        (Scope.build(dealer_slugs=["kl"]), False),
        (Scope.build(inbox_ids=[4]), True),
        (Scope.build(dealer_slugs=["penang"]), True),
    ):
        sub = tmp_path / str(id(scope))
        sub.mkdir()
        repo = await _repo_with_scoped_user(sub, scope, "customer360.view")
        client = _client(build_customer360_router(
            _plate_chatwoot(plate_convs=[conv]), InMemoryRsaRepository(), repo,
            FakeValidator(TOKENS), scoped_settings(),
        ))
        body = client.get(
            "/admin/customer360/search?q=VAB1234", headers=session("scoped")
        ).json()
        if user_sees:
            assert body["contact"] == owner, scope
            assert [c["id"] for c in body["conversations"]] == [90]
        else:
            assert body["contact"] is None, scope
            assert body["conversations"] == []


async def test_plate_on_out_of_scope_rsa_incident_reveals_no_contact(tmp_path) -> None:
    contact = {"id": 62, "name": "Rsa Owner", "phone_number": "+60120000062"}
    for scope, user_sees in (
        (Scope.build(inbox_ids=[3]), False),  # an incident names no inbox
        (Scope.build(dealer_slugs=["kl"]), False),
        (Scope.build(dealer_slugs=["penang"]), True),
    ):
        rsa = InMemoryRsaRepository()
        await rsa.create_incident(
            incident_date="2026-11-01", vehicle_no="VCD5678", vehicle_model="X50",
            cause="x", customer_phone="012-000 0062", purchased_from="penang",
        )
        sub = tmp_path / str(id(scope))
        sub.mkdir()
        repo = await _repo_with_scoped_user(sub, scope, "customer360.view")
        chatwoot = _plate_chatwoot(phone_contacts=[contact])
        client = _client(build_customer360_router(
            chatwoot, rsa, repo, FakeValidator(TOKENS), scoped_settings(),
        ))
        body = client.get(
            "/admin/customer360/search?q=VCD5678", headers=session("scoped")
        ).json()
        assert (body["contact"] == contact) is user_sees, scope
        if not user_sees:
            chatwoot.search_contacts.assert_not_awaited()


# --- RSA incidents -------------------------------------------------------------


async def test_rsa_incidents_filtered_by_dealer_scope(tmp_path) -> None:
    repo = await _repo_with_scoped_user(
        tmp_path, Scope.build(dealer_slugs=["kl"]), "sla.manage"
    )
    rsa = InMemoryRsaRepository()
    kl = await rsa.create_incident(
        incident_date="2026-11-01", vehicle_no="A1", cause="x", purchased_from="KL"
    )
    other = await rsa.create_incident(
        incident_date="2026-11-01", vehicle_no="B2", cause="x", purchased_from="penang"
    )
    await rsa.create_incident(incident_date="2026-11-01", vehicle_no="C3", cause="x")
    client = _client(build_rsa_router(rsa, scoped_settings(), repo, FakeValidator(TOKENS)))
    listed = client.get("/rsa/incidents", headers=session("scoped")).json()["incidents"]
    assert [i["id"] for i in listed] == [kl]
    assert client.get(f"/rsa/incidents/{other}", headers=session("scoped")).status_code == 404
    assert client.get("/rsa/incidents/aggregate", headers=session("scoped")).status_code == 403
    assert len(client.get("/rsa/incidents", headers=session("plain")).json()["incidents"]) == 3


# --- AI activity -----------------------------------------------------------------


async def test_ai_activity_shows_only_scoped_conversations(tmp_path) -> None:
    repo = await _repo_with_scoped_user(
        tmp_path, Scope.build(inbox_ids=[3]), "ai_activity.view"
    )
    chatwoot = AsyncMock()

    async def _by_status(status, **kw):
        return [_conv(1, 3), _conv(2, 4)] if status == "pending" else []

    chatwoot.list_conversations_by_status.side_effect = _by_status
    chatwoot.is_ai_paused.return_value = False
    client = _client(
        build_ai_activity_router(chatwoot, repo, FakeValidator(TOKENS), scoped_settings())
    )
    scoped_res = client.get("/admin/ai-activity", headers=session("scoped"))
    assert scoped_res.status_code == 200, scoped_res.text
    scoped = scoped_res.json()
    assert [r["conversation_id"] for r in scoped["conversations"]] == [1]
    assert scoped["summary"]["ai_active"] == 1
    # Same cache window, different caller: the cache must not leak the scope.
    plain = client.get("/admin/ai-activity", headers=session("plain")).json()
    assert sorted(r["conversation_id"] for r in plain["conversations"]) == [1, 2]
    assert plain["summary"]["ai_active"] == 2


# --- the admin surface -----------------------------------------------------------


async def test_role_scope_admin_endpoints(tmp_path) -> None:
    repo = await make_repo(tmp_path)
    await repo.create_role("kl_dealer", "KL dealer")
    await repo.assign_role(5, "administrator")
    await repo.assign_role(7, "kl_dealer")
    validator = FakeValidator(TOKENS)
    client = _client(build_authz_router(repo, validator, scoped_settings()))

    put = client.put(
        "/authz/roles/kl_dealer/scope",
        json={"dealer_slugs": ["Dealer_KL"], "inbox_ids": [3]},
        headers=session("admin"),
    )
    assert put.status_code == 200, put.text
    got = client.get("/authz/roles/kl_dealer/scope", headers=session("admin")).json()
    assert got["scope"]["dealer_slugs"] == ["kl"]
    assert got["scope"]["inbox_ids"] == [3]
    assert got["enabled"] is True
    # A scoped user may read their own scope but not edit anyone's.
    mine = client.get("/authz/me/scope", headers=session("scoped")).json()
    assert mine["scope"]["dealer_slugs"] == ["kl"]
    denied = client.put(
        "/authz/roles/kl_dealer/scope", json={}, headers=session("scoped")
    )
    assert denied.status_code == 403
    # The administrator role can never be scoped.
    admin_role = client.put(
        "/authz/roles/administrator/scope", json={"inbox_ids": [3]}, headers=session("admin")
    )
    assert admin_role.status_code == 400
    # Clearing returns the role to unrestricted.
    client.put("/authz/roles/kl_dealer/scope", json={}, headers=session("admin"))
    cleared = client.get("/authz/roles/kl_dealer/scope", headers=session("admin")).json()
    assert cleared["scope"]["unrestricted"] is True


# --- security review fixes (C1, I1, I3, minors) ---------------------------------


def _report_client(repo, port=None, settings=None):
    settings = settings or scoped_settings(
        metrics_api_key=METRICS_KEY, metrics_provider="bigquery", ai_cost_reporting_enabled=True
    )
    port = port or BigQueryMetricsQuery(settings, client=_ScopeHonouringClient({}))
    # Fakes for the ai-cost readers, so a regression that lets a scoped
    # caller through can never reach a real BigQuery/Firestore.
    return _client(
        build_metrics_insights_router(
            port, settings, ai_cost_port=_FakeUsagePort(), price_table=_FakePrices()
        ),
        repo=repo,
        validator=FakeValidator(TOKENS),
    )


async def test_ai_cost_and_unfilterable_reports_refuse_a_scoped_caller(tmp_path) -> None:
    """C1: ai-cost reads token usage through its own raw queries that never
    see the scope, so it must refuse, not serve tenant-wide cost."""
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(dealer_slugs=["kl"]))
    client = _report_client(repo)
    headers = {"x-api-key": METRICS_KEY, **session("scoped")}
    for path in ("ai-cost", "departments", "callcenter", "sla-buckets"):
        assert client.get(f"/metrics/{path}", headers=headers).status_code == 403, path


async def test_csat_by_agent_refuses_a_scoped_caller_and_serves_an_unrestricted_one(
    tmp_path,
) -> None:
    """Task 31: v_csat_by_agent has no dealer/department column, so a scoped
    caller cannot be narrowed: 403, never the tenant-wide ranking. An
    unrestricted caller is served."""
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(dealer_slugs=["kl"]))
    settings = scoped_settings(
        metrics_api_key=METRICS_KEY, metrics_provider="bigquery", csat_by_agent_enabled=True
    )
    fake = _ScopeHonouringClient(
        {
            "v_csat_by_agent": [
                {
                    "agent_id": "29", "channel": "Phone", "cases": 3,
                    "respondents": 2, "satisfied": 2, "score_sum": 9.0,
                }
            ]
        }
    )
    client = _report_client(repo, BigQueryMetricsQuery(settings, client=fake), settings)

    scoped = client.get(
        "/metrics/csat-by-agent", headers={"x-api-key": METRICS_KEY, **session("scoped")}
    )
    assert scoped.status_code == 403
    assert fake.queries == []  # refused before any read

    admin = client.get(
        "/metrics/csat-by-agent", headers={"x-api-key": METRICS_KEY, **session("admin")}
    )
    assert admin.status_code == 200
    assert [r["agent_id"] for r in admin.json()["rows"]] == ["29"]


@pytest.mark.parametrize(
    ("path", "view", "row", "field"),
    [
        (
            "/metrics/ai-escalation-reasons",
            "v_ai_handoff_reasons",
            {"handoff_reason_code": "help_request", "handoff_reason": "Asked", "cases": 2},
            "handoff_reason_code",
        ),
        (
            "/metrics/ai-draft-accuracy",
            "v_ai_draft_accuracy",
            {"draft_outcome": "as_is", "drafts": 2, "not_reopened": 2, "reopened": 0,
             "scored": 2, "similarity_sum": 2.0},
            "draft_outcome",
        ),
        (
            "/metrics/ai-kb-gaps",
            "v_kb_search_gaps",
            {"query": "towing cost", "agents": 3, "searches": 5, "faq_hits": 0,
             "faq_checked": 5, "best_score": 0.4},
            "query",
        ),
    ],
)
async def test_the_task33_ai_reports_refuse_a_scoped_caller_and_serve_an_unrestricted_one(
    tmp_path, path: str, view: str, row: dict, field: str
) -> None:
    """Task 33: neither AI view has a dealer or department column, so a scoped
    caller is refused (403) before any read; an unrestricted caller is served."""
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(dealer_slugs=["kl"]))
    settings = scoped_settings(
        metrics_api_key=METRICS_KEY,
        metrics_provider="bigquery",
        ai_handoff_reason_report_enabled=True,
        ai_draft_accuracy_report_enabled=True,
        kb_search_log_enabled=True,
    )
    fake = _ScopeHonouringClient({view: [row]})
    client = _report_client(repo, BigQueryMetricsQuery(settings, client=fake), settings)

    scoped = client.get(path, headers={"x-api-key": METRICS_KEY, **session("scoped")})
    assert scoped.status_code == 403
    assert fake.queries == []

    admin = client.get(path, headers={"x-api-key": METRICS_KEY, **session("admin")})
    assert admin.status_code == 200
    assert row[field] in [r[field] for r in admin.json()["rows"]]


def test_only_provably_filtered_report_routes_take_the_scoped_dependency() -> None:
    """Sweep guard: EVERY insights route declares a scope stance (`scoped`
    or `unscoped_only`), and a route may bind the scope (so serve a scoped
    caller) only if every read behind it goes through the adapter's
    scope-aware blocks on a SCOPABLE_VIEW_COLUMNS view. Adding one means
    proving it."""
    import re
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "metrics" / "insights_router.py").read_text()
    routes = re.findall(r"@router\.\w+\(([^)]*)\)", src)
    assert len(routes) >= 11, "guard is not seeing the router's routes"
    unmarked = [
        r for r in routes if not re.search(r"dependencies=(scoped|unscoped_only)\s*$", r.strip())
    ]
    assert not unmarked, f"routes without a data-scope stance: {unmarked}"
    scoped = set(re.findall(r'@router\.get\("/metrics/([a-z-]+)", dependencies=scoped\)', src))
    # Task 24b: concern-pivot joined -- its only block reads v_concern_model_pivot
    # through the scope-aware `_query_block` / `_day_grain_block_for_period`, and
    # that view carries `dealer`. departments / sla-buckets / lifecycle stay
    # unscoped_only (see the comment above `scoped` in insights_router.py).
    assert scoped == {
        "dealer-escalation",
        "case-aging",
        "concern-pivot",
        "escalation-response",
        "case-state-trend",
        # Task 32: both blocks of complaint-ranking (v_complaint_ranking,
        # v_complaint_peak_hours) and response-attainment's one block
        # (v_response_attainment) read dealer-carrying views through
        # `_windowed_block` -> `_query_block`.
        "complaint-ranking",
        "response-attainment",
    }


async def test_case_aging_is_filtered_by_scope(tmp_path) -> None:
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(dealer_slugs=["kl"]))
    row = {
        "case_type": "t", "division": "d", "pic": "p", "status": "open",
        "created_at": None, "age_days": 1.0, "bucket_label": "1-3 days",
    }
    fake = _ScopeHonouringClient(
        {"v_case_aging": [{**row, "conversation_id": "1", "dealer": "kl"},
                          {**row, "conversation_id": "2", "dealer": "penang"}]}
    )
    settings = scoped_settings(metrics_api_key=METRICS_KEY, metrics_provider="bigquery")
    client = _report_client(repo, BigQueryMetricsQuery(settings, client=fake), settings)
    res = client.get("/metrics/case-aging", headers={"x-api-key": METRICS_KEY, **session("scoped")})
    assert res.status_code == 200, res.text
    assert [c["dealer"] for c in res.json()["cases"]] == ["kl"]


async def test_freshness_metadata_is_not_blocked_for_scoped_users(tmp_path) -> None:
    from chatbot.features.metrics.freshness_router import (
        build_metrics_freshness_router,
    )

    repo = await _repo_with_scoped_user(tmp_path, Scope.build(dealer_slugs=["kl"]))
    settings = scoped_settings(dashboard_freshness_enabled=True)
    client = _client(build_metrics_freshness_router(settings), repo=repo, validator=FakeValidator(TOKENS))
    assert client.get("/metrics/freshness", headers=session("scoped")).status_code == 200


def _escalation_client(repo, *, pronet=None):
    dealer_store = AsyncMock()
    dealer_store.list_all.return_value = [DealerRecord(dealer="kl"), DealerRecord(dealer="penang")]
    dealer_store.get.return_value = None
    pic_store = AsyncMock()
    pic_store.list_all.return_value = [
        PicRecord(department="sales", pic_name="a", pic_email="a@x", pic_whatsapp=""),
        PicRecord(department="service", pic_name="b", pic_email="b@x", pic_whatsapp=""),
    ]
    pic_store.get.return_value = None
    client = _client(
        build_pic_admin_router(
            pic_store, dealer_store, repo, FakeValidator(TOKENS), scoped_settings(),
            pronet_store=pronet,
        )
    )
    return client, pic_store, dealer_store


_PIC_BODY = {"pic_name": "n", "pic_email": "n@x.com"}
_DEALER_BODY = {"emails": ["a@b.c"]}


async def test_dealer_scoped_manager_cannot_touch_pics(tmp_path) -> None:
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(dealer_slugs=["kl"]), "escalation.manage")
    client, pic_store, _ = _escalation_client(repo)
    assert client.get("/admin/escalation/pics", headers=session("scoped")).json()["pics"] == []
    res = client.put("/admin/escalation/pics/sales", json=_PIC_BODY, headers=session("scoped"))
    assert res.status_code == 403
    assert client.delete("/admin/escalation/pics/sales", headers=session("scoped")).status_code == 403
    pic_store.set.assert_not_called()
    pic_store.delete.assert_not_called()


async def test_department_scoped_manager_sees_only_their_pics_and_no_dealers(tmp_path) -> None:
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(departments=["sales"]), "escalation.manage")
    client, pic_store, dealer_store = _escalation_client(repo)
    pics = client.get("/admin/escalation/pics", headers=session("scoped")).json()["pics"]
    assert [p["department"] for p in pics] == ["sales"]
    assert client.put("/admin/escalation/pics/service", json=_PIC_BODY, headers=session("scoped")).status_code == 403
    assert client.put("/admin/escalation/pics/sales", json=_PIC_BODY, headers=session("scoped")).status_code == 200
    assert client.get("/admin/escalation/dealers", headers=session("scoped")).json()["dealers"] == []
    assert client.put("/admin/escalation/dealers/kl", json=_DEALER_BODY, headers=session("scoped")).status_code == 403
    dealer_store.set.assert_not_called()


async def test_mixed_or_inbox_scope_gets_no_routing_rows(tmp_path) -> None:
    repo = await _repo_with_scoped_user(
        tmp_path, Scope.build(dealer_slugs=["kl"], inbox_ids=[3]), "escalation.manage"
    )
    client, _, dealer_store = _escalation_client(repo)
    assert client.get("/admin/escalation/dealers", headers=session("scoped")).json()["dealers"] == []
    assert client.get("/admin/escalation/pics", headers=session("scoped")).json()["pics"] == []
    assert client.put("/admin/escalation/dealers/kl", json=_DEALER_BODY, headers=session("scoped")).status_code == 403
    dealer_store.set.assert_not_called()


async def test_deny_all_lists_nothing_and_refuses_writes(tmp_path) -> None:
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(dealer_slugs=["kl"]), "escalation.manage")

    async def _boom(user_id):
        raise RuntimeError("down")

    repo.effective_scope = _boom  # type: ignore[method-assign]
    pronet = AsyncMock()
    pronet.list_all.return_value = []
    client, _, dealer_store = _escalation_client(repo, pronet=pronet)
    assert client.get("/admin/escalation/dealers", headers=session("scoped")).json()["dealers"] == []
    assert client.get("/admin/escalation/pics", headers=session("scoped")).json()["pics"] == []
    assert client.put("/admin/escalation/dealers/kl", json=_DEALER_BODY, headers=session("scoped")).status_code == 403
    assert client.get("/admin/escalation/pronet", headers=session("scoped")).status_code == 403
    dealer_store.set.assert_not_called()


async def test_pronet_routing_is_unrestricted_only(tmp_path) -> None:
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(dealer_slugs=["kl"]), "escalation.manage")
    pronet = AsyncMock()
    pronet.list_all.return_value = []
    pronet.get.return_value = None
    client, _, _ = _escalation_client(repo, pronet=pronet)
    assert client.get("/admin/escalation/pronet", headers=session("scoped")).status_code == 403
    assert client.put("/admin/escalation/pronet/central", json={}, headers=session("scoped")).status_code == 403
    assert client.delete("/admin/escalation/pronet/central", headers=session("scoped")).status_code == 403
    pronet.set.assert_not_called()
    pronet.delete.assert_not_called()
    assert client.get("/admin/escalation/pronet", headers=session("plain")).status_code == 200


async def test_case_fields_patch_cannot_move_a_case_out_of_dealer_scope(tmp_path) -> None:
    repo = await _repo_with_scoped_user(
        tmp_path, Scope.build(dealer_slugs=["kl"]), "cases.view", "cases.manage"
    )

    async def _read(conv_id):
        return _conv(1, 3, ["dealer_kl"])

    merge = AsyncMock()
    client = _client(
        build_case_fields_router(
            _read, merge, repo, FakeValidator(TOKENS), scoped_settings(case_fields_enabled=True)
        )
    )

    def _patch(value):
        return client.patch(
            "/cases/1/fields", json={"fields": {"purchased_from_dealer": value}},
            headers=session("scoped"),
        )

    assert _patch("penang").status_code == 403
    assert _patch("").status_code == 403
    merge.assert_not_called()
    assert _patch("kl").status_code == 200
    merge.assert_called_once()


async def test_customer360_returns_nothing_under_deny_all(tmp_path) -> None:
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(inbox_ids=[3]), "customer360.view")

    async def _boom(user_id):
        raise RuntimeError("down")

    repo.effective_scope = _boom  # type: ignore[method-assign]
    chatwoot = AsyncMock()
    client = _client(
        build_customer360_router(
            chatwoot, InMemoryRsaRepository(), repo, FakeValidator(TOKENS), scoped_settings()
        )
    )
    body = client.get("/admin/customer360/search?q=+60123456789", headers=session("scoped")).json()
    assert body == {"contact": None, "conversations": [], "rsa_incidents": []}
    chatwoot.search_contacts.assert_not_called()


async def test_put_role_scope_unknown_role_reread_failure_and_unchanged_audit(tmp_path) -> None:
    repo = await make_repo(tmp_path)
    await repo.create_role("kl_dealer", "KL dealer")
    await repo.assign_role(5, "administrator")
    audit = AsyncMock()
    client = _client(build_authz_router(repo, FakeValidator(TOKENS), scoped_settings(), audit=audit))
    admin = session("admin")
    assert client.put("/authz/roles/nope/scope", json={}, headers=admin).status_code == 404

    assert client.put("/authz/roles/kl_dealer/scope", json={"dealer_slugs": ["kl"]}, headers=admin).status_code == 200
    writes = audit.append.await_count
    assert writes == 1
    # Same scope again: applied (idempotent), but no audit row for a no-op.
    assert client.put("/authz/roles/kl_dealer/scope", json={"dealer_slugs": ["kl"]}, headers=admin).status_code == 200
    assert audit.append.await_count == writes

    real_get = repo.get_role_scope
    calls = {"n": 0}

    async def _flaky(role_id):
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("read failed after write")
        return await real_get(role_id)

    repo.get_role_scope = _flaky  # type: ignore[method-assign]
    res = client.put("/authz/roles/kl_dealer/scope", json={"dealer_slugs": ["penang"]}, headers=admin)
    assert res.status_code == 200
    assert res.json()["scope"]["dealer_slugs"] == ["penang"]
    repo.get_role_scope = real_get  # type: ignore[method-assign]
    assert (await repo.get_role_scope("kl_dealer")).dealer_slugs == {"penang"}


async def test_dealer_and_case_aging_csv_exports_follow_their_json_routes(tmp_path) -> None:
    """Final review M3: the two CSV exports whose JSON routes are scoped
    (dealer-escalation, case-aging) serve a scoped caller filtered rows, like
    those routes; the rest of the export router still refuses one (403)."""
    from chatbot.features.metrics.export_router import build_metrics_export_router

    repo = await _repo_with_scoped_user(tmp_path, Scope.build(dealer_slugs=["kl"]))
    fake = _ScopeHonouringClient(
        {
            "v_dealer_escalation": [_dealer_rows("kl"), _dealer_rows("penang")],
            "v_dealer_escalation_slowest_cases": [],
        }
    )
    settings = scoped_settings(metrics_api_key=METRICS_KEY, metrics_provider="bigquery")
    port = BigQueryMetricsQuery(settings, client=fake)
    client = _client(
        build_metrics_export_router(port, settings), repo=repo, validator=FakeValidator(TOKENS)
    )
    headers = {"x-api-key": METRICS_KEY, **session("scoped")}

    res = client.get("/metrics/dealer-escalation/export", headers=headers)
    assert res.status_code == 200, res.text
    assert "penang" not in res.text and "kl" in res.text
    assert client.get("/metrics/case-aging/export", headers=headers).status_code == 200
    for path in ("sla-buckets", "volume-by-type", "departments"):
        assert client.get(f"/metrics/{path}/export", headers=headers).status_code == 403, path
    assert client.get("/metrics/weekly-report/export", headers=headers).status_code == 403
    admin = client.get(
        "/metrics/dealer-escalation/export", headers={"x-api-key": METRICS_KEY, **session("admin")}
    )
    assert "penang" in admin.text


# --- Brief 11 / R59: the conversation-panel DMS card ------------------------


class _DealerDms:
    """A reachable DMS whose customer owns one KL and one Penang car."""

    async def find_customer(self, *, phone, vehicle_no):
        from chatbot.features.chat.dms_client import DmsCustomer

        return DmsCustomer(ref="C1", name="Card Owner", phone=phone)

    async def list_vehicles(self, customer_ref):
        from chatbot.features.chat.dms_client import DmsVehicle

        return [
            DmsVehicle(vehicle_no="VKL1", model="X50", purchased_from="kl"),
            DmsVehicle(vehicle_no="VPG1", model="S70", purchased_from="penang"),
        ]

    async def list_service_history(self, vehicle_no):
        from chatbot.features.chat.dms_client import DmsServiceRecord

        dealer = "kl" if vehicle_no == "VKL1" else "penang"
        return [DmsServiceRecord(date="2026-10-01", description=f"svc {vehicle_no}", dealer=dealer)]


class _DmsStore:
    async def get(self):
        from chatbot.features.chat.dms_config_store import DmsConfig

        return DmsConfig(
            enabled=True, provider_label="DMS", base_url="https://dms.example.com",
            auth_type="api_key_header", extra_header_name="", extra_header_value="",
            timeout_seconds=5.0, retries=0,
        )


def _dms_c360(repo, chatwoot):
    return _client(
        build_customer360_router(
            chatwoot, InMemoryRsaRepository(), repo, FakeValidator(TOKENS), scoped_settings(),
            dms_config_store=_DmsStore(), dms_client=_DealerDms(),
        )
    )


def _card_conversation(labels):
    return _conv(1, 3, labels, meta={"sender": {"id": 11, "phone_number": "+60000000011"}})


async def test_dms_card_conversation_out_of_scope_is_null(tmp_path) -> None:
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(inbox_ids=[4]), "customer360.view")
    chatwoot = AsyncMock()
    chatwoot.get_conversation.return_value = _card_conversation([])
    client = _dms_c360(repo, chatwoot)
    assert client.get("/admin/customer360/dms?conversation_id=1",
                      headers=session("scoped")).json() == {"dms": None}
    assert client.get("/admin/customer360/dms?conversation_id=1",
                      headers=session("plain")).json()["dms"]["status"] == "ok"


async def test_dms_card_returns_null_under_deny_all(tmp_path) -> None:
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(inbox_ids=[3]), "customer360.view")

    async def _boom(user_id):
        raise RuntimeError("down")

    repo.effective_scope = _boom  # type: ignore[method-assign]
    chatwoot = AsyncMock()
    client = _dms_c360(repo, chatwoot)
    assert client.get("/admin/customer360/dms?conversation_id=1",
                      headers=session("scoped")).json() == {"dms": None}
    chatwoot.get_conversation.assert_not_called()


async def test_dealer_scoped_caller_sees_only_own_dealer_dms_rows(tmp_path) -> None:
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(dealer_slugs=["kl"]), "customer360.view")
    chatwoot = AsyncMock()
    chatwoot.get_conversation.return_value = _card_conversation(["dealer_kl"])
    chatwoot.search_contacts.return_value = []
    chatwoot.list_contact_conversations.return_value = []
    client = _dms_c360(repo, chatwoot)

    card = client.get("/admin/customer360/dms?conversation_id=1", headers=session("scoped")).json()
    assert [v["vehicle_no"] for v in card["dms"]["vehicles"]] == ["VKL1"]
    assert [r["description"] for r in card["dms"]["service_history"]] == ["svc VKL1"]

    # /search's DMS block is narrowed the same way.
    found = client.get("/admin/customer360/search?q=+60000000011", headers=session("scoped")).json()
    assert [v["vehicle_no"] for v in found["dms"]["vehicles"]] == ["VKL1"]
    assert [r["dealer"] for r in found["dms"]["service_history"]] == ["kl"]

    plain = client.get("/admin/customer360/dms?conversation_id=1", headers=session("plain")).json()
    assert len(plain["dms"]["vehicles"]) == 2


async def test_concern_pivot_is_filtered_by_dealer_scope(tmp_path) -> None:
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(dealer_slugs=["kl"]))
    cell = {
        "case_type": "Inquiry", "division": "Sales", "category": "c",
        "subcategory": "s", "vehicle_model": "X70", "count": 3,
    }
    class _Rolled(_ScopeHonouringClient):
        """The adapter's rollup selects only the group columns, so the rows
        BigQuery returns carry no `dealer`; filter on it, then drop it."""

        def query(self, sql, job_config=None):
            job = super().query(sql, job_config)
            rows = [{k: v for k, v in r.items() if k != "dealer"} for r in job.result()]

            class _J:
                def result(self_inner):
                    return rows

            return _J()

    fake = _Rolled(
        {
            "v_concern_model_pivot": [
                {**cell, "dealer": "kl"},
                {**cell, "dealer": "penang", "count": 9},
            ]
        }
    )
    settings = scoped_settings(metrics_api_key=METRICS_KEY, metrics_provider="bigquery")
    client = _report_client(repo, BigQueryMetricsQuery(settings, client=fake), settings)
    headers = {"x-api-key": METRICS_KEY}
    scoped = client.get("/metrics/concern-pivot", headers={**headers, **session("scoped")})
    assert scoped.status_code == 200, scoped.text
    assert [r["count"] for r in scoped.json()["rows"]] == [3]
    admin = client.get("/metrics/concern-pivot", headers={**headers, **session("admin")})
    assert [r["count"] for r in admin.json()["rows"]] == [12]  # both dealers, summed per cell


async def test_concern_pivot_refuses_a_department_scoped_caller(tmp_path) -> None:
    """The pivot has no department column, so a department scope cannot be
    applied: 403, never served unfiltered."""
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(departments=["sales"]))
    settings = scoped_settings(metrics_api_key=METRICS_KEY, metrics_provider="bigquery")
    client = _report_client(
        repo, BigQueryMetricsQuery(settings, client=_ScopeHonouringClient({})), settings
    )
    res = client.get(
        "/metrics/concern-pivot", headers={"x-api-key": METRICS_KEY, **session("scoped")}
    )
    assert res.status_code == 403


async def test_case_state_trend_is_filtered_by_dealer_scope(tmp_path) -> None:
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(dealer_slugs=["kl"]))
    cell = {
        "month": "2026-12", "case_state": "temp_closed", "escalated_to": "hq",
        "division": "Sales", "cases": 3,
    }

    class _Rolled(_ScopeHonouringClient):
        """The all-time rollup selects only its group columns, so the rows
        BigQuery returns carry no `dealer`; filter on it, then drop it."""

        def query(self, sql, job_config=None):
            job = super().query(sql, job_config)
            rows = [{k: v for k, v in r.items() if k != "dealer"} for r in job.result()]

            class _J:
                def result(self_inner):
                    return rows

            return _J()

    fake = _Rolled(
        {
            "v_case_state_trend": [
                {**cell, "dealer": "kl"},
                {**cell, "dealer": "penang", "cases": 9},
            ]
        }
    )
    settings = scoped_settings(metrics_api_key=METRICS_KEY, metrics_provider="bigquery")
    client = _report_client(repo, BigQueryMetricsQuery(settings, client=fake), settings)
    headers = {"x-api-key": METRICS_KEY}
    scoped = client.get("/metrics/case-state-trend", headers={**headers, **session("scoped")})
    assert scoped.status_code == 200, scoped.text
    assert [r["cases"] for r in scoped.json()["rows"]] == [3]
    admin = client.get("/metrics/case-state-trend", headers={**headers, **session("admin")})
    assert sorted(r["cases"] for r in admin.json()["rows"]) == [3, 9]


async def test_case_state_trend_refuses_a_department_scoped_caller(tmp_path) -> None:
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(departments=["sales"]))
    settings = scoped_settings(metrics_api_key=METRICS_KEY, metrics_provider="bigquery")
    client = _report_client(
        repo, BigQueryMetricsQuery(settings, client=_ScopeHonouringClient({})), settings
    )
    res = client.get(
        "/metrics/case-state-trend", headers={"x-api-key": METRICS_KEY, **session("scoped")}
    )
    assert res.status_code == 403


async def test_escalation_response_is_filtered_by_dealer_scope(tmp_path) -> None:
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(dealer_slugs=["kl"]))
    row = {
        "case_type": "Complaint", "target_type": "dealer", "notified": 4,
        "reply_measured": 4, "replied_on_time": 3, "resolved": 2, "resolution_hours_sum": 20.0,
        "resolution_timed": 2,
    }
    class _Rolled(_ScopeHonouringClient):
        """The all-time rollup selects only the group and measure columns, so
        the rows BigQuery returns carry no `dealer`; filter on it, then drop it."""

        def query(self, sql, job_config=None):
            job = super().query(sql, job_config)
            rows = [{k: v for k, v in r.items() if k != "dealer"} for r in job.result()]

            class _J:
                def result(self_inner):
                    return rows

            return _J()

    fake = _Rolled(
        {
            "v_escalation_response": [
                {**row, "target": "kl", "dealer": "kl"},
                {**row, "target": "penang", "dealer": "penang", "notified": 9},
            ]
        }
    )
    settings = scoped_settings(metrics_api_key=METRICS_KEY, metrics_provider="bigquery")
    client = _report_client(repo, BigQueryMetricsQuery(settings, client=fake), settings)
    headers = {"x-api-key": METRICS_KEY}
    scoped = client.get("/metrics/escalation-response", headers={**headers, **session("scoped")})
    assert scoped.status_code == 200, scoped.text
    assert [(r["target"], r["notified"]) for r in scoped.json()["rows"]] == [("kl", 4)]
    admin = client.get("/metrics/escalation-response", headers={**headers, **session("admin")})
    assert sorted(r["target"] for r in admin.json()["rows"]) == ["kl", "penang"]


async def test_escalation_response_refuses_a_department_scoped_caller(tmp_path) -> None:
    """The view has no department column, so a department scope cannot be
    applied: 403, never served unfiltered."""
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(departments=["sales"]))
    settings = scoped_settings(metrics_api_key=METRICS_KEY, metrics_provider="bigquery")
    client = _report_client(
        repo, BigQueryMetricsQuery(settings, client=_ScopeHonouringClient({})), settings
    )
    res = client.get(
        "/metrics/escalation-response", headers={"x-api-key": METRICS_KEY, **session("scoped")}
    )
    assert res.status_code == 403


async def test_escalation_response_period_path_is_filtered_by_dealer_scope(tmp_path) -> None:
    """The period (day-grain) read must carry the same scope as the all-time
    rollup: bound `scope_dealer_*` parameters, and only the caller's rows."""
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(dealer_slugs=["kl"]))
    row = {
        "month": "2026-12", "case_type": "Complaint", "target_type": "dealer",
        "notified": 4, "reply_measured": 4, "replied_on_time": 3, "resolved": 2,
        "resolution_hours_sum": 20.0, "resolution_timed": 2,
    }
    class _Bucketed(_ScopeHonouringClient):
        """The period read selects only bucket, group and measure columns, so
        BigQuery's rows carry no `dealer`; filter on it, then drop it."""

        def query(self, sql, job_config=None):
            job = super().query(sql, job_config)
            rows = [{k: v for k, v in r.items() if k != "dealer"} for r in job.result()]

            class _J:
                def result(self_inner):
                    return rows

            return _J()

    fake = _Bucketed(
        {
            "v_escalation_response": [
                {**row, "target": "kl", "dealer": "kl"},
                {**row, "target": "penang", "dealer": "penang", "notified": 9},
            ]
        }
    )
    settings = scoped_settings(metrics_api_key=METRICS_KEY, metrics_provider="bigquery")
    client = _report_client(repo, BigQueryMetricsQuery(settings, client=fake), settings)
    period = {"from": "2026-12-01", "to": "2026-12-31", "granularity": "month"}
    res = client.get(
        "/metrics/escalation-response",
        params=period,
        headers={"x-api-key": METRICS_KEY, **session("scoped")},
    )
    assert res.status_code == 200, res.text
    assert [(r["target"], r["notified"]) for r in res.json()["rows"]] == [("kl", 4)]
    assert "@scope_dealer_0" in fake.queries[-1]
    assert "BETWEEN @start AND @end" in fake.queries[-1]


# --- Task 32: complaint ranking and response attainment ---------------------------------


class _DealerDropped(_ScopeHonouringClient):
    """The rollup selects only group and measure columns, so BigQuery's rows
    carry no `dealer`: filter on it (the bound scope), then drop it."""

    def query(self, sql, job_config=None):
        job = super().query(sql, job_config)
        rows = [{k: v for k, v in r.items() if k != "dealer"} for r in job.result()]

        class _J:
            def result(self_inner):
                return rows

        return _J()


def _t32_settings(**extra):
    return scoped_settings(
        metrics_api_key=METRICS_KEY,
        metrics_provider="bigquery",
        complaint_ranking_enabled=True,
        response_attainment_enabled=True,
        **extra,
    )


_T32_PERIOD = {"from": "2026-12-01", "to": "2026-12-31", "granularity": "month"}


@pytest.mark.parametrize("params", [{}, _T32_PERIOD])
async def test_complaint_ranking_is_filtered_by_dealer_scope(tmp_path, params) -> None:
    """Both blocks read dealer-carrying views through the scope-aware helpers,
    on the all-time and the period path: a dealer-scoped caller sees only
    their dealer's complaints."""
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(dealer_slugs=["kl"]))
    concern = {"division": "After Sales", "category": "Service", "subcategory": "Price"}
    hour = {"day_of_week": 4, "hour_of_day": 7}
    fake = _DealerDropped(
        {
            "v_complaint_ranking": [
                {**concern, "cases": 2, "dealer": "kl"},
                {**concern, "subcategory": "Parts", "cases": 9, "dealer": "penang"},
            ],
            "v_complaint_peak_hours": [
                {**hour, "volume": 2, "dealer": "kl"},
                {**hour, "hour_of_day": 9, "volume": 9, "dealer": "penang"},
            ],
        }
    )
    settings = _t32_settings()
    client = _report_client(repo, BigQueryMetricsQuery(settings, client=fake), settings)
    scoped = client.get(
        "/metrics/complaint-ranking",
        params=params,
        headers={"x-api-key": METRICS_KEY, **session("scoped")},
    )
    assert scoped.status_code == 200, scoped.text
    body = scoped.json()
    assert [(r["subcategory"], r["cases"]) for r in body["ranking"]] == [("Price", 2)]
    assert [(r["hour_of_day"], r["volume"]) for r in body["peak_hours"]] == [(7, 2)]
    assert body["complaints"] == 2
    assert all("@scope_dealer_0" in q for q in fake.queries)
    admin = client.get(
        "/metrics/complaint-ranking",
        params=params,
        headers={"x-api-key": METRICS_KEY, **session("admin")},
    ).json()
    assert admin["complaints"] == 11


@pytest.mark.parametrize("params", [{}, _T32_PERIOD])
async def test_response_attainment_is_filtered_by_dealer_scope(tmp_path, params) -> None:
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(dealer_slugs=["kl"]))
    fake = _DealerDropped(
        {
            "v_response_attainment": [
                {
                    "channel": "WhatsApp",
                    "target_minutes": 4.0,
                    "cases": 4,
                    "responded": 4,
                    "met": 3,
                    "overdue": 0,
                    "in_flight": 0,
                    "closed_unanswered": 0,
                    "dealer": "kl",
                },
                {
                    "channel": "Email",
                    "target_minutes": None,
                    "cases": 9,
                    "responded": 9,
                    "met": None,
                    "overdue": None,
                    "in_flight": None,
                    "closed_unanswered": None,
                    "dealer": "penang",
                },
            ]
        }
    )
    settings = _t32_settings()
    client = _report_client(repo, BigQueryMetricsQuery(settings, client=fake), settings)
    scoped = client.get(
        "/metrics/response-attainment",
        params=params,
        headers={"x-api-key": METRICS_KEY, **session("scoped")},
    )
    assert scoped.status_code == 200, scoped.text
    assert [(r["channel"], r["attainment"]) for r in scoped.json()["rows"]] == [("WhatsApp", 0.75)]
    assert "@scope_dealer_0" in fake.queries[-1]
    admin = client.get(
        "/metrics/response-attainment",
        params=params,
        headers={"x-api-key": METRICS_KEY, **session("admin")},
    ).json()
    assert sorted(r["channel"] for r in admin["rows"]) == ["Email", "WhatsApp"]


@pytest.mark.parametrize("path", ["/metrics/complaint-ranking", "/metrics/response-attainment"])
async def test_task32_reports_refuse_a_department_scoped_caller(tmp_path, path) -> None:
    """The views carry dealer but no department: a department scope cannot be
    applied, so 403 before any read -- never served unfiltered."""
    repo = await _repo_with_scoped_user(tmp_path, Scope.build(departments=["sales"]))
    fake = _ScopeHonouringClient({})
    settings = _t32_settings()
    client = _report_client(repo, BigQueryMetricsQuery(settings, client=fake), settings)
    res = client.get(path, headers={"x-api-key": METRICS_KEY, **session("scoped")})
    assert res.status_code == 403
    assert fake.queries == []

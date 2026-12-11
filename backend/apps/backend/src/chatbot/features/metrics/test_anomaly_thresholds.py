"""Task 35 A (RFP 4.79) -- anomaly thresholds an operator edits in the CRM.

Three things are being held here, and each has a way of quietly going wrong:

**The thresholds apply at REQUEST time.** Neither anomaly view computes a
verdict; `anomaly.py` does, per request. So an admin edit is live on the next
read with no `ensure_views` re-run -- and the response says which values it
used and where they came from (`thresholds_source`), so "why did this flag?"
has an answer on the page.

**The hourly response must not contradict itself.** `v_channel_anomaly_hourly`
prints the ENV tunables on every row (sync.py's note); every `hours[]` row's
`min_baseline` must be the floor actually applied, i.e. the echoed one.

**Flag off is today, byte for byte.** `ANOMALY_THRESHOLDS_ADMIN_ENABLED=false`:
the admin routes 404 and both anomaly endpoints neither read the store nor
gain a key.

No real Firestore: the store's `firestore.Client` is replaced by an in-memory
fake, as `test_targets_store.py` and `alerts/test_rules_router.py` do.
"""

from __future__ import annotations

import math
from dataclasses import asdict
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.authz.db import build_engine, build_session_maker, init_authz_db
from chatbot.features.authz.identity import TokenValidator
from chatbot.features.authz.repository import AuthzRepository
from chatbot.features.authz.seed import seed_defaults
from chatbot.features.metrics.anomaly import flag_anomalies
from chatbot.features.metrics.anomaly_router import build_metrics_anomaly_router
from chatbot.features.metrics.anomaly_thresholds_router import (
    THRESHOLDS_PERMISSION,
    build_anomaly_thresholds_router,
)
from chatbot.features.metrics.anomaly_thresholds_store import (
    GRAIN_DAILY,
    GRAIN_HOURLY,
    AnomalyThresholdsStore,
    InvalidThresholds,
    Thresholds,
    validate_thresholds,
)
from chatbot.features.metrics.email_port import MockEmailReport
from chatbot.features.metrics.freshness import reset_sync_clock
from chatbot.features.metrics.query_port import MockMetricsQuery
from chatbot.features.metrics.scheduler import run_report_job
from chatbot.platform.config import Settings

ADMIN_KEY = "adm"
STORE_CLIENT = "chatbot.features.metrics.anomaly_thresholds_store.firestore.Client"

# The env values, stated explicitly: `Settings(...)` still reads os.environ,
# and the flags-ON gate run sets the hourly tunables deliberately (see
# test_anomaly_hourly._client's docstring).
ENV = {
    "anomaly_zscore_k": 3.0,
    "anomaly_min_baseline": 20,
    "anomaly_hourly_zscore_k": 3.5,
    "anomaly_hourly_min_baseline": 5,
}


# ---------------------------------------------------------------------------
# Fake Firestore
# ---------------------------------------------------------------------------


class _FakeDoc:
    def __init__(self, store: dict[str, dict[str, Any]], key: str) -> None:
        self._store, self._key = store, key

    def get(self) -> Any:
        snap = MagicMock()
        snap.exists = self._key in self._store
        snap.to_dict.return_value = self._store.get(self._key)
        snap.id = self._key
        return snap

    def set(self, data: dict[str, Any]) -> None:
        self._store[self._key] = dict(data)

    def delete(self) -> None:
        self._store.pop(self._key, None)


class _FakeCollection:
    def __init__(self, store: dict[str, dict[str, Any]]) -> None:
        self._store = store

    def document(self, key: str) -> _FakeDoc:
        return _FakeDoc(self._store, key)


class _FakeFirestore:
    def __init__(self) -> None:
        self.collections: dict[str, dict[str, dict[str, Any]]] = {}
        self.reads = 0

    def collection(self, name: str) -> _FakeCollection:
        self.reads += 1
        return _FakeCollection(self.collections.setdefault(name, {}))

    def docs(self) -> dict[str, dict[str, Any]]:
        return self.collections.setdefault("anomaly_thresholds", {})


class _DeadFirestore:
    def collection(self, name: str) -> Any:
        raise RuntimeError("firestore unavailable")


@pytest.fixture(autouse=True)
def fs(monkeypatch: pytest.MonkeyPatch) -> _FakeFirestore:
    fake = _FakeFirestore()
    monkeypatch.setattr(STORE_CLIENT, lambda *_a, **_k: fake)
    return fake


@pytest.fixture(autouse=True)
def _no_inherited_sync_clock() -> Any:
    """The hourly verdicts here must not turn `not_synced` because another
    test left a sync time behind (Task 35 B; test_anomaly_hourly_freshness)."""
    reset_sync_clock()
    yield
    reset_sync_clock()


def _settings(*, admin: bool = True, **extra: Any) -> Settings:
    fields: dict[str, Any] = {
        **ENV,
        "anomaly_thresholds_admin_enabled": admin,
        "anomaly_hourly_enabled": True,
        "dashboard_freshness_enabled": False,
        "rbac_enabled": False,
        "faq_admin_api_key": ADMIN_KEY,
    }
    fields.update(extra)
    return Settings(_env_file=None, **fields)  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# The flag
# ---------------------------------------------------------------------------


def test_the_flag_defaults_off_and_is_documented_in_example_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANOMALY_THRESHOLDS_ADMIN_ENABLED", raising=False)
    assert Settings(_env_file=None).anomaly_thresholds_admin_enabled is False  # type: ignore[call-arg]
    example = (
        Path(__file__).resolve().parents[7] / "deploy" / "tenants" / "example.env"
    ).read_text(encoding="utf-8")
    assert "\nANOMALY_THRESHOLDS_ADMIN_ENABLED=false\n" in example


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------


async def test_an_unset_grain_resolves_to_the_env_values() -> None:
    store = AnomalyThresholdsStore(_settings())
    daily = await store.resolve(GRAIN_DAILY)
    hourly = await store.resolve(GRAIN_HOURLY)
    assert (daily.zscore_k, daily.min_baseline, daily.source) == (3.0, 20, "env")
    assert (hourly.zscore_k, hourly.min_baseline, hourly.source) == (3.5, 5, "env")


async def test_a_stored_grain_overrides_the_env_value_and_the_other_grain_is_untouched() -> None:
    store = AnomalyThresholdsStore(_settings())
    assert await store.set(GRAIN_HOURLY, Thresholds(zscore_k=2.5, min_baseline=8)) is True
    hourly = await store.resolve(GRAIN_HOURLY)
    assert (hourly.zscore_k, hourly.min_baseline, hourly.source) == (2.5, 8, "admin")
    daily = await store.resolve(GRAIN_DAILY)
    assert daily.source == "env"


async def test_clearing_a_grain_returns_it_to_the_env_value() -> None:
    store = AnomalyThresholdsStore(_settings())
    await store.set(GRAIN_DAILY, Thresholds(zscore_k=4.0, min_baseline=50))
    assert await store.clear(GRAIN_DAILY) is True
    assert (await store.resolve(GRAIN_DAILY)).source == "env"


async def test_a_firestore_outage_falls_back_to_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(STORE_CLIENT, lambda *_a, **_k: _DeadFirestore())
    resolved = await AnomalyThresholdsStore(_settings()).resolve(GRAIN_DAILY)
    assert (resolved.zscore_k, resolved.min_baseline, resolved.source) == (3.0, 20, "env")


async def test_a_failed_write_reports_false_rather_than_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(STORE_CLIENT, lambda *_a, **_k: _DeadFirestore())
    store = AnomalyThresholdsStore(_settings())
    assert await store.set(GRAIN_DAILY, Thresholds(zscore_k=4.0, min_baseline=50)) is False


@pytest.mark.parametrize(
    "doc",
    [
        {"zscore_k": 0, "min_baseline": 5},  # out of bounds
        {"zscore_k": 3.0, "min_baseline": 0},
        {"zscore_k": "3", "min_baseline": 5},  # wrong type
        {"zscore_k": 3.0},  # incomplete
        {"something": "else"},
    ],
)
async def test_an_unusable_stored_document_is_ignored_for_env(
    fs: _FakeFirestore, doc: dict[str, Any]
) -> None:
    """A document hand-edited in the Firestore console, or written by a newer
    build, must not become a threshold of 0 -- which would flag every hour."""
    fs.docs()[GRAIN_HOURLY] = doc
    resolved = await AnomalyThresholdsStore(_settings()).resolve(GRAIN_HOURLY)
    assert (resolved.zscore_k, resolved.min_baseline, resolved.source) == (3.5, 5, "env")


@pytest.mark.parametrize(
    ("k", "floor"),
    [
        (0, 5),
        (-1.0, 5),
        (10.000001, 5),
        (math.nan, 5),
        (math.inf, 5),
        (True, 5),
        ("3", 5),
        (3.0, 0),
        (3.0, 10_001),
        (3.0, 5.5),
        (3.0, 5.0),
        (3.0, True),
        (3.0, "5"),
    ],
)
def test_out_of_bounds_thresholds_are_refused(k: Any, floor: Any) -> None:
    with pytest.raises(InvalidThresholds):
        validate_thresholds(k, floor)


@pytest.mark.parametrize(("k", "floor"), [(10, 1), (0.01, 10_000), (3, 20)])
def test_the_bounds_are_inclusive_at_k_10_and_baseline_1_and_10000(k: Any, floor: int) -> None:
    t = validate_thresholds(k, floor)
    assert t == Thresholds(zscore_k=float(k), min_baseline=floor)
    assert isinstance(t.zscore_k, float)


async def test_the_store_refuses_to_write_invalid_values(fs: _FakeFirestore) -> None:
    store = AnomalyThresholdsStore(_settings())
    with pytest.raises(InvalidThresholds):
        await store.set(GRAIN_DAILY, Thresholds(zscore_k=0.0, min_baseline=5))
    assert fs.docs() == {}


# ---------------------------------------------------------------------------
# The admin routes (RBAC off: shared-secret fallback)
# ---------------------------------------------------------------------------


def _admin(settings: Settings | None = None) -> TestClient:
    settings = settings or _settings()
    app = FastAPI()
    app.include_router(build_anomaly_thresholds_router(settings))
    return TestClient(app)


_H = {"x-api-key": ADMIN_KEY}


def test_the_thresholds_admin_reuses_the_alerts_manage_permission() -> None:
    assert THRESHOLDS_PERMISSION == "alerts.manage"


@pytest.mark.parametrize(
    ("method", "body"),
    [
        ("get", None),
        ("put", {"daily": {"zscore_k": 4.0, "min_baseline": 30}}),
        # an INVALID body is still a 404, not a 422: the route is not there
        ("put", {"daily": {"zscore_k": 0, "min_baseline": 0}}),
    ],
)
def test_the_admin_routes_404_when_the_flag_is_off(
    fs: _FakeFirestore, method: str, body: dict[str, Any] | None
) -> None:
    client = _admin(_settings(admin=False))
    kwargs: dict[str, Any] = {"headers": _H}
    if body is not None:
        kwargs["json"] = body
    assert getattr(client, method)("/admin/anomaly-thresholds", **kwargs).status_code == 404
    assert fs.docs() == {}


def test_the_admin_routes_need_a_key() -> None:
    assert _admin().get("/admin/anomaly-thresholds").status_code == 401


def test_get_shows_both_grains_their_source_the_env_defaults_and_the_bounds(
    fs: _FakeFirestore,
) -> None:
    fs.docs()[GRAIN_HOURLY] = {"zscore_k": 2.5, "min_baseline": 8}
    body = _admin().get("/admin/anomaly-thresholds", headers=_H).json()
    assert body["daily"] == {
        "zscore_k": 3.0,
        "min_baseline": 20,
        "source": "env",
        "env": {"zscore_k": 3.0, "min_baseline": 20},
    }
    assert body["hourly"] == {
        "zscore_k": 2.5,
        "min_baseline": 8,
        "source": "admin",
        "env": {"zscore_k": 3.5, "min_baseline": 5},
    }
    assert body["bounds"] == {
        "zscore_k": {"exclusive_min": 0, "max": 10},
        "min_baseline": {"min": 1, "max": 10_000},
    }


def test_put_stores_a_grain_and_get_reports_it_as_admin(fs: _FakeFirestore) -> None:
    client = _admin()
    res = client.put(
        "/admin/anomaly-thresholds",
        json={"daily": {"zscore_k": 4, "min_baseline": 30}},
        headers=_H,
    )
    assert res.status_code == 200, res.text
    assert res.json()["daily"]["source"] == "admin"
    assert fs.docs()[GRAIN_DAILY] == {"zscore_k": 4.0, "min_baseline": 30}
    after = client.get("/admin/anomaly-thresholds", headers=_H).json()
    assert (after["daily"]["zscore_k"], after["daily"]["min_baseline"]) == (4.0, 30)
    # omitted grain: untouched
    assert after["hourly"]["source"] == "env"


def test_put_null_returns_a_grain_to_env(fs: _FakeFirestore) -> None:
    fs.docs()[GRAIN_DAILY] = {"zscore_k": 4.0, "min_baseline": 30}
    fs.docs()[GRAIN_HOURLY] = {"zscore_k": 2.5, "min_baseline": 8}
    res = _admin().put("/admin/anomaly-thresholds", json={"daily": None}, headers=_H)
    assert res.status_code == 200, res.text
    assert res.json()["daily"]["source"] == "env"
    assert res.json()["hourly"]["source"] == "admin"
    assert GRAIN_DAILY not in fs.docs()


@pytest.mark.parametrize(
    "grain_body",
    [
        {"zscore_k": 0, "min_baseline": 5},
        {"zscore_k": 10.5, "min_baseline": 5},
        {"zscore_k": -2, "min_baseline": 5},
        {"zscore_k": 3, "min_baseline": 0},
        {"zscore_k": 3, "min_baseline": 10_001},
        {"zscore_k": 3, "min_baseline": 5.5},
        {"zscore_k": 3, "min_baseline": True},
        {"zscore_k": "3", "min_baseline": 5},
        {"zscore_k": 3},
        {"zscore_k": 3, "min_baseline": 5, "extra": 1},
    ],
)
def test_put_refuses_anything_out_of_bounds_with_422(
    fs: _FakeFirestore, grain_body: dict[str, Any]
) -> None:
    res = _admin().put("/admin/anomaly-thresholds", json={"hourly": grain_body}, headers=_H)
    assert res.status_code == 422, res.text
    assert fs.docs() == {}


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_put_refuses_non_finite_k_with_422_not_a_500(fs: _FakeFirestore, literal: str) -> None:
    """Python's json accepts these literals; FastAPI's default 422 handler
    cannot serialise them back, so they must be refused before that point."""
    res = _admin().put(
        "/admin/anomaly-thresholds",
        content=f'{{"daily": {{"zscore_k": {literal}, "min_baseline": 5}}}}',
        headers={**_H, "content-type": "application/json"},
    )
    assert res.status_code == 422
    assert fs.docs() == {}


@pytest.mark.parametrize(
    "raw",
    [
        '{"daily": {"zscore_k": 3, "min_baseline": NaN}}',
        '{"daily": {"zscore_k": 3, "min_baseline": 1e400}}',
        '{"daily": {"zscore_k": 3, "min_baseline": Infinity}}',
        '{"daily": {"zscore_k": 1e400, "min_baseline": 5}}',
        '{"daily": {"zscore_k": 3, "min_baseline": 5, "x": Infinity}}',
        '{"daily": NaN}',
        '{"daily": Infinity}',
        '{"daily": [NaN]}',
        '{"weekly": NaN}',
        '{"hourly": {"zscore_k": 3, "min_baseline": 5}, "weekly": -Infinity}',
        "NaN",
        "[NaN]",
        '"text"',
        "not json",
    ],
)
def test_put_refuses_unencodable_or_malformed_input_with_422_not_a_500(
    fs: _FakeFirestore, raw: str
) -> None:
    """Fix round 1: FastAPI's default 422 handler echoes the offending input,
    and JSON cannot encode NaN/Infinity (1e400 parses to inf), so ANY such value
    anywhere in the body -- not only in `zscore_k` -- used to become a 500."""
    client = TestClient(_admin().app, raise_server_exceptions=False)
    res = client.put(
        "/admin/anomaly-thresholds",
        content=raw,
        headers={**_H, "content-type": "application/json"},
    )
    assert res.status_code == 422, res.text
    assert isinstance(res.json()["detail"], str)
    assert fs.docs() == {}


def test_put_refuses_an_unknown_grain() -> None:
    res = _admin().put(
        "/admin/anomaly-thresholds",
        json={"weekly": {"zscore_k": 3, "min_baseline": 5}},
        headers=_H,
    )
    assert res.status_code == 422


def test_a_failed_write_is_a_503_not_a_silent_200(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(STORE_CLIENT, lambda *_a, **_k: _DeadFirestore())
    res = _admin().put(
        "/admin/anomaly-thresholds",
        json={"daily": {"zscore_k": 4, "min_baseline": 30}},
        headers=_H,
    )
    assert res.status_code == 503


# ---------------------------------------------------------------------------
# The admin routes under RBAC
# ---------------------------------------------------------------------------


@pytest.fixture
async def rbac_client(tmp_path: Any, respx_mock: Any) -> TestClient:
    """User 2 is a plain agent; user 3 holds ONLY `alerts.manage` through a
    custom role -- so a pass for user 3 proves the gate is that permission and
    not the platform-owner floor user 1 would hit."""
    settings = _settings(rbac_enabled=True)
    engine = build_engine(f"sqlite+aiosqlite:///{tmp_path}/thresholds_rbac.db")
    await init_authz_db(engine)
    repo = AuthzRepository(build_session_maker(engine))
    await seed_defaults(repo)
    await repo.assign_role(chatwoot_user_id=2, role_id="agent")
    await repo.create_role("alert_ops", "Alert ops")
    await repo.grant_permission("alert_ops", "alerts.manage")
    await repo.assign_role(chatwoot_user_id=3, role_id="alert_ops")
    ids = {"agent-tok": 2, "ops-tok": 3}
    respx_mock.get(f"{settings.chatwoot_api_url}/api/v1/profile").mock(
        side_effect=lambda request: httpx.Response(
            200, json={"id": ids[request.headers["access-token"]]}
        )
    )
    app = FastAPI()
    app.include_router(build_anomaly_thresholds_router(settings, repo, TokenValidator(settings)))
    return TestClient(app)


def _session(token: str) -> dict[str, str]:
    return {
        "x-chatwoot-access-token": token,
        "x-chatwoot-client": "c",
        "x-chatwoot-uid": "u",
    }


def test_an_agent_without_alerts_manage_cannot_read_or_change_thresholds(
    rbac_client: TestClient, fs: _FakeFirestore
) -> None:
    assert (
        rbac_client.get("/admin/anomaly-thresholds", headers=_session("agent-tok")).status_code
        == 403
    )
    res = rbac_client.put(
        "/admin/anomaly-thresholds",
        json={"daily": {"zscore_k": 4, "min_baseline": 30}},
        headers=_session("agent-tok"),
    )
    assert res.status_code == 403
    assert fs.docs() == {}


def test_a_holder_of_alerts_manage_can_change_thresholds(
    rbac_client: TestClient, fs: _FakeFirestore
) -> None:
    res = rbac_client.put(
        "/admin/anomaly-thresholds",
        json={"hourly": {"zscore_k": 2.5, "min_baseline": 8}},
        headers=_session("ops-tok"),
    )
    assert res.status_code == 200, res.text
    assert fs.docs()[GRAIN_HOURLY] == {"zscore_k": 2.5, "min_baseline": 8}


# ---------------------------------------------------------------------------
# The anomaly endpoints apply them at request time
# ---------------------------------------------------------------------------


def _anomalies(settings: Settings) -> TestClient:
    app = FastAPI()
    app.include_router(build_metrics_anomaly_router(MockMetricsQuery(), settings))
    return TestClient(app)


def test_an_admin_threshold_overrides_the_env_value_at_request_time(fs: _FakeFirestore) -> None:
    client = _anomalies(_settings())
    before = client.get("/metrics/anomalies").json()
    assert [a["channel"] for a in before["anomalies"]] == ["whatsapp"]
    assert (before["zscore_k"], before["min_baseline"], before["thresholds_source"]) == (
        3.0,
        20,
        "env",
    )

    # An operator raises the daily floor above whatsapp's baseline (90). No
    # view rebuild, no restart: the very next read uses it.
    fs.docs()[GRAIN_DAILY] = {"zscore_k": 3.0, "min_baseline": 100}
    after = client.get("/metrics/anomalies").json()
    assert after["anomalies"] == []
    assert (after["zscore_k"], after["min_baseline"], after["thresholds_source"]) == (
        3.0,
        100,
        "admin",
    )


def test_an_admin_hourly_threshold_relabels_every_hour_and_the_rows_agree_with_the_echo(
    fs: _FakeFirestore,
) -> None:
    fs.docs()[GRAIN_HOURLY] = {"zscore_k": 2.0, "min_baseline": 100}
    body = _anomalies(_settings()).get("/metrics/anomalies/hourly").json()
    assert (body["zscore_k"], body["min_baseline"], body["thresholds_source"]) == (
        2.0,
        100,
        "admin",
    )
    assert {h["channel"]: h["status"] for h in body["hours"]} == {
        "web": "normal",  # baseline 125 >= 100, z = 0.5
        "whatsapp": "insufficient_volume",  # baseline 90 < 100: no longer flagged
        "phone": "insufficient_volume",
    }
    assert body["anomalies"] == []
    # The view printed the ENV floor (5) on every row; the response must not.
    assert {h["min_baseline"] for h in body["hours"]} == {body["min_baseline"]}


def test_the_hourly_endpoint_says_env_when_no_admin_value_is_stored() -> None:
    body = _anomalies(_settings()).get("/metrics/anomalies/hourly").json()
    assert (body["zscore_k"], body["min_baseline"], body["thresholds_source"]) == (3.5, 5, "env")
    assert [a["channel"] for a in body["anomalies"]] == ["whatsapp"]


def test_a_store_outage_falls_back_to_env_on_both_endpoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(STORE_CLIENT, lambda *_a, **_k: _DeadFirestore())
    client = _anomalies(_settings())
    daily = client.get("/metrics/anomalies")
    hourly = client.get("/metrics/anomalies/hourly")
    assert daily.status_code == hourly.status_code == 200
    assert daily.json()["thresholds_source"] == hourly.json()["thresholds_source"] == "env"
    assert [a["channel"] for a in daily.json()["anomalies"]] == ["whatsapp"]


def test_flag_off_the_daily_endpoint_is_byte_identical_and_never_reads_the_store(
    fs: _FakeFirestore,
) -> None:
    fs.docs()[GRAIN_DAILY] = {"zscore_k": 3.0, "min_baseline": 100}  # must be ignored
    res = _anomalies(_settings(admin=False)).get("/metrics/anomalies")
    import asyncio  # noqa: PLC0415

    rows = asyncio.run(MockMetricsQuery().fetch_anomalies())
    expected = {"anomalies": [asdict(a) for a in flag_anomalies(rows, 3.0, 20)]}
    assert res.json() == expected
    assert set(res.json()) == {"anomalies"}
    assert fs.reads == 0


def test_flag_off_the_hourly_endpoint_uses_env_and_adds_no_thresholds_key(
    fs: _FakeFirestore,
) -> None:
    fs.docs()[GRAIN_HOURLY] = {"zscore_k": 2.0, "min_baseline": 100}  # must be ignored
    body = _anomalies(_settings(admin=False)).get("/metrics/anomalies/hourly").json()
    assert "thresholds_source" not in body
    assert (body["zscore_k"], body["min_baseline"]) == (3.5, 5)
    assert [a["channel"] for a in body["anomalies"]] == ["whatsapp"]
    assert fs.reads == 0


# ---------------------------------------------------------------------------
# Fix round 1: the daily anomaly EMAIL uses the same thresholds as the page
# ---------------------------------------------------------------------------

_ALERT_SUBJECT = "Channel anomaly detected"


def _alerts(email: MockEmailReport) -> list[dict[str, Any]]:
    return [m for m in email.sent if _ALERT_SUBJECT in m["subject"]]


def test_a_stored_daily_floor_suppresses_the_anomaly_email(fs: _FakeFirestore) -> None:
    """With the flag on, the email and the page cannot disagree: whatsapp's
    baseline (90) is under the stored floor (100), so neither flags it."""
    fs.docs()[GRAIN_DAILY] = {"zscore_k": 3.0, "min_baseline": 100}
    email = MockEmailReport()
    run_report_job(_settings(report_recipients="mgmt@x.com"), MockMetricsQuery(), email)
    assert _alerts(email) == []
    # the report itself still went out
    assert any(len(m["attachments"]) == 2 for m in email.sent)


def test_with_no_stored_value_the_email_falls_back_to_env(fs: _FakeFirestore) -> None:
    email = MockEmailReport()
    run_report_job(_settings(report_recipients="mgmt@x.com"), MockMetricsQuery(), email)
    [alert] = _alerts(email)
    assert "whatsapp" in alert["body"]
    assert fs.reads == 1  # flag on: the store WAS consulted, and was empty


def test_a_store_outage_does_not_stop_the_anomaly_email(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(STORE_CLIENT, lambda *_a, **_k: _DeadFirestore())
    email = MockEmailReport()
    run_report_job(_settings(report_recipients="mgmt@x.com"), MockMetricsQuery(), email)
    [alert] = _alerts(email)  # env thresholds: whatsapp flagged
    assert "whatsapp" in alert["body"]


def test_flag_off_the_email_uses_env_and_never_touches_the_store(fs: _FakeFirestore) -> None:
    fs.docs()[GRAIN_DAILY] = {"zscore_k": 3.0, "min_baseline": 100}  # must be ignored
    email = MockEmailReport()
    run_report_job(
        _settings(admin=False, report_recipients="mgmt@x.com"), MockMetricsQuery(), email
    )
    [alert] = _alerts(email)
    assert "whatsapp" in alert["body"]
    assert fs.reads == 0

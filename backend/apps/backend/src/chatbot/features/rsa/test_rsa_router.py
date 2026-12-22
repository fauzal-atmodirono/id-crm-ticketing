import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.rsa.rsa_repository import InMemoryRsaRepository
from chatbot.features.rsa.rsa_router import build_rsa_router
from chatbot.platform.config import get_settings


@pytest.fixture
def client():
    settings = get_settings().model_copy(update={"faq_admin_api_key": "test-key"})
    repo = InMemoryRsaRepository()
    app = FastAPI()
    app.include_router(build_rsa_router(repo, settings))
    return TestClient(app)


def _headers():
    return {"x-api-key": "test-key"}


def test_create_requires_api_key(client):
    response = client.post("/rsa/incidents", json={
        "incident_date": "2026-07-01", "vehicle_no": "VPP8636", "cause": "Flat Tyre",
    })
    assert response.status_code == 401


def test_create_list_get_incident(client):
    create_res = client.post(
        "/rsa/incidents",
        json={"incident_date": "2026-07-01", "vehicle_no": "VPP8636", "cause": "Flat Tyre", "vehicle_model": "e.MAS 7"},
        headers=_headers(),
    )
    assert create_res.status_code == 200
    incident_id = create_res.json()["id"]

    list_res = client.get("/rsa/incidents", headers=_headers())
    assert list_res.status_code == 200
    assert len(list_res.json()["incidents"]) == 1

    get_res = client.get(f"/rsa/incidents/{incident_id}", headers=_headers())
    assert get_res.status_code == 200
    assert get_res.json()["vehicle_no"] == "VPP8636"


def test_get_missing_incident_404(client):
    response = client.get("/rsa/incidents/does-not-exist", headers=_headers())
    assert response.status_code == 404


def test_update_and_delete_incident(client):
    incident_id = client.post(
        "/rsa/incidents",
        json={"incident_date": "2026-07-01", "vehicle_no": "VPP8636", "cause": "Flat Tyre", "vehicle_model": "e.MAS 7"},
        headers=_headers(),
    ).json()["id"]

    patch_res = client.patch(
        f"/rsa/incidents/{incident_id}", json={"remarks": "resolved"}, headers=_headers()
    )
    assert patch_res.status_code == 200

    delete_res = client.delete(f"/rsa/incidents/{incident_id}", headers=_headers())
    assert delete_res.status_code == 200
    assert client.get(f"/rsa/incidents/{incident_id}", headers=_headers()).status_code == 404


def test_aggregate_endpoint(client):
    client.post(
        "/rsa/incidents",
        json={"incident_date": "2026-07-01", "vehicle_no": "A1", "cause": "Flat Tyre", "vehicle_model": "e.MAS 7"},
        headers=_headers(),
    )
    response = client.get("/rsa/incidents/aggregate", headers=_headers())
    assert response.status_code == 200
    assert response.json()["by_cause"] == [{"cause": "Flat Tyre", "count": 1}]


def test_csv_export(client):
    client.post(
        "/rsa/incidents",
        json={"incident_date": "2026-07-01", "vehicle_no": "A1", "cause": "Flat Tyre", "vehicle_model": "e.MAS 7"},
        headers=_headers(),
    )
    response = client.get("/rsa/incidents/export?format=csv", headers=_headers())
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert response.text.splitlines()[0].split(",")[-1] == "customer_phone"


# --- FIX-24: RSA routes behind RBAC ---------------------------------------


class _FakeValidator:
    """Resolves tokens "admin"/"agent" to non-superadmin user ids 7/8."""

    async def resolve_identity(self, token, _client, _uid):
        return {"admin": (7, False), "agent": (8, False)}.get(token)


class _FakeRepo:
    async def permissions_for_user(self, user_id):
        return {"sla.manage"} if user_id == 7 else set()


def _rbac_client(rbac_enabled=True):
    settings = get_settings().model_copy(
        update={"faq_admin_api_key": "test-key", "rbac_enabled": rbac_enabled}
    )
    app = FastAPI()
    app.include_router(
        build_rsa_router(InMemoryRsaRepository(), settings, _FakeRepo(), _FakeValidator())
    )
    return TestClient(app)


def _session(token):
    return {
        "x-chatwoot-access-token": token,
        "x-chatwoot-client": "c",
        "x-chatwoot-uid": "u@example.com",
    }


_FULL = {"incident_date": "2026-07-01", "vehicle_no": "VPP8636", "cause": "Flat Tyre",
         "vehicle_model": "e.MAS 7"}

_BODY = {"incident_date": "2026-07-01", "vehicle_no": "VPP8636", "cause": "Flat Tyre", "vehicle_model": "e.MAS 7"}


def test_rsa_shared_key_only_is_401_when_rbac_on():
    c = _rbac_client()
    assert c.get("/rsa/incidents", headers=_headers()).status_code == 401
    assert c.post("/rsa/incidents", json=_BODY, headers=_headers()).status_code == 401


def test_rsa_write_without_sla_manage_is_403():
    c = _rbac_client()
    assert c.post("/rsa/incidents", json=_BODY, headers=_session("agent")).status_code == 403
    assert c.get("/rsa/incidents", headers=_session("agent")).status_code == 403
    assert c.delete("/rsa/incidents/x", headers=_session("agent")).status_code == 403


def test_rsa_with_sla_manage_session_is_200():
    c = _rbac_client()
    res = c.post("/rsa/incidents", json=_BODY, headers=_session("admin"))
    assert res.status_code == 200
    assert c.get("/rsa/incidents", headers=_session("admin")).status_code == 200
    assert c.get("/rsa/incidents/aggregate", headers=_session("admin")).status_code == 200
    assert c.get("/rsa/incidents/export?format=csv", headers=_session("admin")).status_code == 200


def test_rsa_shared_key_ok_when_rbac_off():
    c = _rbac_client(rbac_enabled=False)
    assert c.get("/rsa/incidents", headers=_headers()).status_code == 200
    assert c.get("/rsa/incidents").status_code == 401


def test_csv_export_neutralises_formula_cells(client):
    """Final review M1: operator-typed text starting with = + - @ is exported
    with a leading apostrophe so a spreadsheet shows it instead of running it."""
    client.post(
        "/rsa/incidents",
        json={"incident_date": "2026-07-01", "vehicle_no": "A1", "cause": "=HYPERLINK(\"x\")", "vehicle_model": "e.MAS 7"},
        headers=_headers(),
    )
    response = client.get("/rsa/incidents/export?format=csv", headers=_headers())
    assert "'=HYPERLINK" in response.text
    assert ",=HYPERLINK" not in response.text


# --- RSA-001: vehicle model is required on the operator API ----------------


def test_create_without_vehicle_model_is_422_naming_field(client):
    for body in (
        {"incident_date": "2026-07-01", "vehicle_no": "A1", "cause": "Flat Tyre"},
        {"incident_date": "2026-07-01", "vehicle_no": "A1", "cause": "Flat Tyre",
         "vehicle_model": "   "},
        {"incident_date": "2026-07-01", "vehicle_no": "A1", "cause": "Flat Tyre",
         "vehicle_model": None},
    ):
        res = client.post("/rsa/incidents", json=body, headers=_headers())
        assert res.status_code == 422, body
        assert "vehicle_model is required" in res.text
    assert client.get("/rsa/incidents", headers=_headers()).json()["incidents"] == []


def test_create_with_vehicle_model_saves_trimmed(client):
    res = client.post("/rsa/incidents", json={**_FULL, "vehicle_model": " e.MAS 7 "},
                      headers=_headers())
    assert res.status_code == 200
    got = client.get(f"/rsa/incidents/{res.json()['id']}", headers=_headers()).json()
    assert got["vehicle_model"] == "e.MAS 7"


def test_patch_cannot_blank_vehicle_model(client):
    iid = client.post("/rsa/incidents", json=_FULL, headers=_headers()).json()["id"]
    for value in ("", "  "):
        res = client.patch(f"/rsa/incidents/{iid}", json={"vehicle_model": value},
                           headers=_headers())
        assert res.status_code == 422
        assert "vehicle_model is required" in res.text
    got = client.get(f"/rsa/incidents/{iid}", headers=_headers()).json()
    assert got["vehicle_model"] == "e.MAS 7"


def test_legacy_incident_without_model_still_lists_and_patches():
    """Records saved before the rule (or by the seeder) still load and can be
    edited without being forced to add a model in the same PATCH."""
    import asyncio

    settings = get_settings().model_copy(update={"faq_admin_api_key": "test-key"})
    repo = InMemoryRsaRepository()
    iid = asyncio.run(repo.create_incident(
        incident_date="2026-07-01", vehicle_no="OLD1", cause="Flat Tyre"))
    app = FastAPI()
    app.include_router(build_rsa_router(repo, settings))
    c = TestClient(app)
    rows = c.get("/rsa/incidents", headers=_headers()).json()["incidents"]
    assert rows[0]["vehicle_model"] is None
    assert c.patch(f"/rsa/incidents/{iid}", json={"remarks": "ok"},
                   headers=_headers()).status_code == 200


def test_carfix_rsa_fields_search_filters_and_read_only_guard():
    import asyncio
    from chatbot.platform.config import get_settings

    settings = get_settings().model_copy(update={"faq_admin_api_key": "test-key"})
    repo = InMemoryRsaRepository()
    carfix_id = asyncio.run(
        repo.upsert_external_incident(
            "211226-PROEV-46666",
            source="carfix",
            incident_date="2026-12-21 12:42:41",
            status="WORK IN PROGRESS",
            assigned_to="NEEVITHA SHRI",
            nature_of_call="BREAKDOWN",
            cause="BREAKDOWN",
            service_needed="TOWING - VEHICLE CARRIER",
            caller_name="MS AJDA HADIRAH",
            customer_phone="60133735340",
            vehicle_model="PROTON E.MAS E.MAS 5 PREMIUM",
            vehicle_no="VRA7486",
            workshop="CARFIX PERAK SDN. BHD. VPV8863",
        )
    )
    # Second upsert with same external_case_id updates in place instead of duplicating.
    carfix_id_2 = asyncio.run(
        repo.upsert_external_incident(
            "211226-PROEV-46666",
            source="carfix",
            incident_date="2026-12-21 12:42:41",
            status="WORK IN PROGRESS",
            assigned_to="NEEVITHA SHRI",
            nature_of_call="BREAKDOWN",
            cause="BREAKDOWN",
            service_needed="TOWING - VEHICLE CARRIER",
            caller_name="MS AJDA HADIRAH",
            customer_phone="60133735340",
            vehicle_model="PROTON E.MAS E.MAS 5 PREMIUM",
            vehicle_no="VRA7486",
            workshop="CARFIX PERAK SDN. BHD. VPV8863",
        )
    )
    assert carfix_id_2 == carfix_id

    app = FastAPI()
    app.include_router(build_rsa_router(repo, settings))
    c = TestClient(app)

    # Search by plate, phone (with +60 prefix), status, and q.
    by_q = c.get("/rsa/incidents?q=46666", headers=_headers()).json()["incidents"]
    assert len(by_q) == 1
    assert by_q[0]["external_case_id"] == "211226-PROEV-46666"
    assert by_q[0]["workshop"] == "CARFIX PERAK SDN. BHD. VPV8863"
    assert by_q[0]["source"] == "carfix"

    by_phone = c.get("/rsa/incidents?phone=%2B60133735340", headers=_headers()).json()["incidents"]
    assert len(by_phone) == 1

    by_status = c.get("/rsa/incidents?status=WORK+IN+PROGRESS", headers=_headers()).json()["incidents"]
    assert len(by_status) == 1

    no_match = c.get("/rsa/incidents?status=COMPLETED", headers=_headers()).json()["incidents"]
    assert no_match == []

    # Carfix records are read-only via PATCH / DELETE (409 Conflict).
    assert c.patch(
        f"/rsa/incidents/{carfix_id}", json={"remarks": "edit"}, headers=_headers()
    ).status_code == 409
    assert c.delete(f"/rsa/incidents/{carfix_id}", headers=_headers()).status_code == 409

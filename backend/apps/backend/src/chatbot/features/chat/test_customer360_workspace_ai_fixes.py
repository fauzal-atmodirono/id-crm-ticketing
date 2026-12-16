"""Customer 360 review fixes (workspace-ai I4, I5, m9, m11)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest

from chatbot.features.authz.data_scope import Scope
from chatbot.features.chat.customer360_router import build_customer360_router
from chatbot.features.chat.test_customer360_router import (
    HEADERS,
    _app_with_router,
    _authorized,
    _build_authz_repo,
    _fake_chatwoot,
)
from chatbot.features.authz.identity import TokenValidator
from chatbot.features.authz.seed import seed_defaults
from chatbot.features.rsa.rsa_repository import InMemoryRsaRepository
from chatbot.platform.config import get_settings

AHMAD = {
    "id": 91,
    "name": "Ahmad bin Ali",
    "phone_number": "+60123450091",
    "custom_attributes": {"vehicle_no": "DMO1101"},
}


def _profile(respx_mock, settings, uid):
    respx_mock.get(f"{settings.chatwoot_api_url}/api/v1/profile").mock(
        return_value=httpx.Response(200, json={"id": uid})
    )


async def _client(tmp_path, respx_mock, name, uid, chatwoot, rsa=None, **flags):
    settings, repo, validator = await _authorized(tmp_path, name, uid)
    settings = settings.model_copy(update=flags)
    _profile(respx_mock, settings, uid)
    router = build_customer360_router(
        chatwoot, rsa or InMemoryRsaRepository(), repo, validator, settings
    )
    return _app_with_router(router)


# --- I4: contact_id lookup ---------------------------------------------------


@pytest.mark.asyncio
async def test_contact_id_lookup_returns_the_customer(tmp_path, respx_mock):
    conv = {"id": 901, "status": "open", "inbox_id": 1}
    chatwoot = _fake_chatwoot(contact_conversations=[conv])
    chatwoot.get_contact = AsyncMock(return_value=AHMAD)
    rsa = InMemoryRsaRepository()
    await rsa.create_incident(
        incident_date="2026-08-01", vehicle_no="DMO1101", vehicle_model="X", cause="flat"
    )
    client = await _client(tmp_path, respx_mock, "cid1", 60, chatwoot, rsa)

    res = client.get("/admin/customer360/search?contact_id=91", headers=HEADERS)
    assert res.status_code == 200
    body = res.json()
    assert body["contact"]["id"] == 91
    assert body["conversations"] == [conv]
    assert len(body["rsa_incidents"]) == 1
    chatwoot.get_contact.assert_awaited_once_with(91)
    chatwoot.search_contacts.assert_not_awaited()


@pytest.mark.asyncio
async def test_contact_id_must_be_digits(tmp_path, respx_mock):
    client = await _client(tmp_path, respx_mock, "cid2", 61, _fake_chatwoot())
    res = client.get("/admin/customer360/search?contact_id=91/../x", headers=HEADERS)
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_search_needs_q_or_contact_id(tmp_path, respx_mock):
    client = await _client(tmp_path, respx_mock, "cid3", 62, _fake_chatwoot())
    assert client.get("/admin/customer360/search", headers=HEADERS).status_code == 422


@pytest.mark.asyncio
async def test_out_of_scope_contact_id_returns_nothing(tmp_path, respx_mock):
    settings = get_settings().model_copy(
        update={"rbac_enabled": True, "data_scoped_rbac_enabled": True}
    )
    repo = await _build_authz_repo(tmp_path, "cid4")
    await seed_defaults(repo)
    await repo.create_role("scoped_agent", "Scoped Agent", "Inbox 1 only")
    await repo.grant_permission("scoped_agent", "customer360.view")
    await repo.set_role_scope("scoped_agent", Scope(inbox_ids=frozenset({1})))
    await repo.assign_role(chatwoot_user_id=63, role_id="scoped_agent")
    _profile(respx_mock, settings, 63)
    chatwoot = _fake_chatwoot(contact_conversations=[{"id": 902, "status": "open", "inbox_id": 99}])
    chatwoot.get_contact = AsyncMock(return_value=AHMAD)
    router = build_customer360_router(
        chatwoot, InMemoryRsaRepository(), repo, TokenValidator(settings), settings
    )
    body = _app_with_router(router).get(
        "/admin/customer360/search?contact_id=91", headers=HEADERS
    ).json()
    assert body["contact"] is None
    assert body["conversations"] == []
    assert body["rsa_incidents"] == []


@pytest.mark.asyncio
async def test_contact_id_lookup_masks_pii_for_a_masked_caller(tmp_path, respx_mock):
    settings = get_settings().model_copy(
        update={"rbac_enabled": True, "pii_masking_enabled": True}
    )
    repo = await _build_authz_repo(tmp_path, "cid5")
    await seed_defaults(repo)
    await repo.create_role("masked_viewer", "Masked Viewer", "No PII")
    await repo.grant_permission("masked_viewer", "customer360.view")
    await repo.assign_role(chatwoot_user_id=64, role_id="masked_viewer")
    _profile(respx_mock, settings, 64)
    chatwoot = _fake_chatwoot(contact_conversations=[])
    chatwoot.get_contact = AsyncMock(return_value=AHMAD)
    router = build_customer360_router(
        chatwoot, InMemoryRsaRepository(), repo, TokenValidator(settings), settings
    )
    body = _app_with_router(router).get(
        "/admin/customer360/search?contact_id=91", headers=HEADERS
    ).json()
    assert body["contact"]["id"] == 91
    assert "+60123450091" not in str(body["contact"]["phone_number"])


@pytest.mark.asyncio
async def test_unknown_contact_id_returns_empty(tmp_path, respx_mock):
    chatwoot = _fake_chatwoot()
    chatwoot.get_contact = AsyncMock(return_value=None)
    client = await _client(tmp_path, respx_mock, "cid6", 65, chatwoot)
    body = client.get("/admin/customer360/search?contact_id=5", headers=HEADERS).json()
    assert body["contact"] is None and body["conversations"] == []


@pytest.mark.asyncio
async def test_choices_carry_contact_id_and_truncation_flag(tmp_path, respx_mock):
    # A full Chatwoot search page (15) means there may be more matches.
    contacts = [
        {"id": 100 + i, "name": f"Ahmad {i}", "phone_number": f"+6012345{i:04d}"}
        for i in range(15)
    ]
    chatwoot = _fake_chatwoot(contacts=contacts)
    client = await _client(
        tmp_path, respx_mock, "ch1", 66, chatwoot, customer360_name_search_enabled=True
    )
    body = client.get("/admin/customer360/search?q=Ahmad", headers=HEADERS).json()
    assert len(body["choices"]) == 15
    assert body["choices"][0]["contact_id"] == 100
    assert body["choices_truncated"] is True


@pytest.mark.asyncio
async def test_short_choices_list_is_not_flagged_truncated(tmp_path, respx_mock):
    c2 = {"id": 92, "name": "Ahmad Faris", "phone_number": "+60123450092"}
    chatwoot = _fake_chatwoot(contacts=[AHMAD, c2])
    client = await _client(
        tmp_path, respx_mock, "ch2", 67, chatwoot, customer360_name_search_enabled=True
    )
    body = client.get("/admin/customer360/search?q=Ahmad", headers=HEADERS).json()
    assert [c["contact_id"] for c in body["choices"]] == [91, 92]
    assert "choices_truncated" not in body


# --- I5: partial plates keep working with the name flag on --------------------


@pytest.mark.asyncio
async def test_partial_plate_still_finds_rsa_incident_with_name_flag_on(tmp_path, respx_mock):
    rsa = InMemoryRsaRepository()
    await rsa.create_incident(
        incident_date="2026-08-01", vehicle_no="VAB5518", vehicle_model="X50", cause="flat"
    )
    results = {}
    for flag in (False, True):
        chatwoot = _fake_chatwoot()  # no contact matches "5518" by name
        client = await _client(
            tmp_path,
            respx_mock,
            f"i5{flag}",
            68 + int(flag),
            chatwoot,
            rsa,
            customer360_name_search_enabled=flag,
        )
        results[flag] = client.get("/admin/customer360/search?q=5518", headers=HEADERS).json()
    assert len(results[False]["rsa_incidents"]) == 1
    assert results[True]["rsa_incidents"] == results[False]["rsa_incidents"]


# --- m9: single name match uses plate equality, not substring -----------------


@pytest.mark.asyncio
async def test_single_name_match_rsa_uses_plate_equality(tmp_path, respx_mock):
    rsa = InMemoryRsaRepository()
    await rsa.create_incident(
        incident_date="2026-08-01", vehicle_no="DMO1101", vehicle_model="X", cause="a"
    )
    await rsa.create_incident(
        incident_date="2026-08-02", vehicle_no="DMO11019", vehicle_model="X", cause="b"
    )
    chatwoot = _fake_chatwoot(contacts=[AHMAD], contact_conversations=[])
    client = await _client(
        tmp_path, respx_mock, "m9", 70, chatwoot, rsa, customer360_name_search_enabled=True
    )
    body = client.get("/admin/customer360/search?q=Ahmad", headers=HEADERS).json()
    assert [r["vehicle_no"] for r in body["rsa_incidents"]] == ["DMO1101"]

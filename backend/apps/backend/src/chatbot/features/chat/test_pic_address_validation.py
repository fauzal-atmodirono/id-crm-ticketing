"""Escalation routing refuses addresses that can never be delivered.

A typo'd or deliberately blocked address saved here would sit in routing until
an escalation tried it, bounced, and put the sending mailbox's reputation at
risk. The PUT is the cheapest place to stop it, and a refused PUT writes
nothing at all.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import httpx
import pytest

from chatbot.features.authz.identity import TokenValidator
from chatbot.features.authz.seed import seed_defaults
from chatbot.features.chat.pic_admin_router import (
    build_pic_admin_router,
    validate_email_address,
)
from chatbot.features.chat.test_pic_admin_router import (
    HEADERS,
    _app_with_router,
    _build_authz_repo,
    _build_stores,
    _FakeFirestoreClient,
)
from chatbot.platform.config import get_settings

BLOCKED = "pic@emas.proton.com, Proton.Demo@Demo.com"
PIC_BODY: dict[str, Any] = {
    "pic_name": "John Doe",
    "pic_email": "john@example.com",
    "pic_whatsapp": "+1234567890",
}


async def _client(tmp_path, respx_mock, name: str, **settings_update: Any):
    settings = get_settings().model_copy(
        update={"rbac_enabled": True, "email_blocked_recipients": BLOCKED, **settings_update}
    )
    repo = await _build_authz_repo(tmp_path, name)
    await seed_defaults(repo)
    await repo.assign_role(chatwoot_user_id=10, role_id="administrator")
    respx_mock.get(f"{settings.chatwoot_api_url}/api/v1/profile").mock(
        return_value=httpx.Response(200, json={"id": 10})
    )
    pic_store, dealer_store = _build_stores(settings)
    router = build_pic_admin_router(
        pic_store, dealer_store, repo, TokenValidator(settings), settings
    )
    return _app_with_router(router)


def test_validate_email_address_unit() -> None:
    settings = get_settings().model_copy(update={"email_blocked_recipients": BLOCKED})
    assert validate_email_address("ok@example.com", settings) is None
    assert validate_email_address("  ok@example.com  ", settings) is None
    assert validate_email_address("pic@", settings) is not None
    assert validate_email_address("no-at-sign.com", settings) is not None
    assert validate_email_address("a b@example.com", settings) is not None
    assert validate_email_address("a@b@example.com", settings) is not None
    assert validate_email_address("a@example.c", settings) is not None
    # blocked: trimmed and case-insensitive
    assert validate_email_address("  PIC@Emas.Proton.com ", settings) is not None
    assert validate_email_address("proton.demo@demo.com", settings) is not None


@pytest.mark.asyncio
async def test_put_pic_rejects_malformed_address(tmp_path, respx_mock):
    client = await _client(tmp_path, respx_mock, "malformed")
    with patch("chatbot.features.chat.pic_store.firestore.Client", autospec=True) as mc:
        mc.return_value = _FakeFirestoreClient()
        res = client.put(
            "/admin/escalation/pics/sales",
            json={**PIC_BODY, "pic_email": "pic@"},
            headers=HEADERS,
        )
        assert res.status_code == 422
        assert res.json()["detail"].startswith("pic@:")
        assert client.get("/admin/escalation/pics", headers=HEADERS).json() == {"pics": []}


@pytest.mark.asyncio
async def test_put_pic_rejects_blocked_address(tmp_path, respx_mock):
    client = await _client(tmp_path, respx_mock, "blocked")
    with patch("chatbot.features.chat.pic_store.firestore.Client", autospec=True) as mc:
        mc.return_value = _FakeFirestoreClient()
        res = client.put(
            "/admin/escalation/pics/sales",
            json={**PIC_BODY, "cc_emails": ["fine@example.com", " PIC@emas.proton.com "]},
            headers=HEADERS,
        )
        assert res.status_code == 422
        assert "PIC@emas.proton.com" in res.json()["detail"]
        assert client.get("/admin/escalation/pics", headers=HEADERS).json() == {"pics": []}


@pytest.mark.asyncio
async def test_put_pic_rejects_bad_manager_email_but_allows_empty(tmp_path, respx_mock):
    client = await _client(tmp_path, respx_mock, "manager")
    with patch("chatbot.features.chat.pic_store.firestore.Client", autospec=True) as mc:
        mc.return_value = _FakeFirestoreClient()
        bad = client.put(
            "/admin/escalation/pics/sales",
            json={**PIC_BODY, "escalation_manager_email": "boss"},
            headers=HEADERS,
        )
        assert bad.status_code == 422
        ok = client.put(
            "/admin/escalation/pics/sales",
            json={**PIC_BODY, "escalation_manager_email": "", "cc_emails": []},
            headers=HEADERS,
        )
        assert ok.status_code == 200


@pytest.mark.asyncio
async def test_put_pic_accepts_valid_list(tmp_path, respx_mock):
    client = await _client(tmp_path, respx_mock, "valid")
    with patch("chatbot.features.chat.pic_store.firestore.Client", autospec=True) as mc:
        mc.return_value = _FakeFirestoreClient()
        res = client.put(
            "/admin/escalation/pics/sales",
            json={
                **PIC_BODY,
                "cc_emails": ["a@example.com", "b@example.org"],
                "escalation_manager_email": "boss@example.com",
            },
            headers=HEADERS,
        )
        assert res.status_code == 200
        assert len(client.get("/admin/escalation/pics", headers=HEADERS).json()["pics"]) == 1


@pytest.mark.asyncio
async def test_put_dealer_validates_members_cc_and_contacts(tmp_path, respx_mock):
    client = await _client(tmp_path, respx_mock, "dealer")
    with patch("chatbot.features.chat.pic_store.firestore.Client", autospec=True) as mc:
        mc.return_value = _FakeFirestoreClient()
        for body in (
            {"emails": ["good@example.com", "bad@"]},
            {"email": "bad"},
            {"emails": ["good@example.com"], "cc_emails": ["pic@emas.proton.com"]},
            {"contacts": {"sales_manager": "nope"}},
        ):
            res = client.put("/admin/escalation/dealers/acme", json=body, headers=HEADERS)
            assert res.status_code == 422, body
        assert client.get("/admin/escalation/dealers", headers=HEADERS).json() == {"dealers": []}
        ok = client.put(
            "/admin/escalation/dealers/acme",
            json={"emails": ["good@example.com"], "cc_emails": ["cc@example.com"]},
            headers=HEADERS,
        )
        assert ok.status_code == 200

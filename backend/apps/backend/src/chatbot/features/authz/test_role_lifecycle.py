"""FIX-83 (ROLE-001/ROLE-005) and FIX-84 (RBAC-004): a role can be renamed and
deleted, and the role catalogue is an admin read.

Rename and delete sit behind `roles.manage` like role creation; the built-in
roles `seed_defaults` creates cannot be renamed or deleted; a role with members
cannot be deleted; names stay unique. Both write a `role_change` audit row the
way create/assign do. The Chatwoot role mirror is per USER (`RBAC user {id}`),
never per role, so neither write touches it: a rename changes no permission,
and only a memberless role can be deleted, so no member's resolved native set
moves.
"""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chatbot.features.authz.data_scope import Scope
from chatbot.features.authz.db import build_engine, build_session_maker, init_authz_db
from chatbot.features.authz.identity import TokenValidator
from chatbot.features.authz.repository import AuthzRepository
from chatbot.features.authz.router import build_authz_router
from chatbot.features.authz.seed import SYSTEM_ROLE_IDS, seed_defaults
from chatbot.features.authz.test_router import _FakeMirror
from chatbot.features.chat.adapters.audit_log import InMemoryAuditLog
from chatbot.platform.config import get_settings

# User 1 is the platform-owner floor (deps.is_platform_superadmin), so the
# admin here is user 7: a plain `administrator` member, proving the gate is
# the role's roles.manage and not the superadmin bypass.
_ADMIN = {"x-chatwoot-access-token": "admin-tok", "x-chatwoot-client": "c", "x-chatwoot-uid": "u"}
_AGENT = {"x-chatwoot-access-token": "agent-tok", "x-chatwoot-client": "c", "x-chatwoot-uid": "u"}


@pytest.fixture
async def env(tmp_path, respx_mock):
    settings = get_settings().model_copy(update={"rbac_enabled": True})
    engine = build_engine(f"sqlite+aiosqlite:///{tmp_path}/role_lifecycle.db")
    await init_authz_db(engine)
    repo = AuthzRepository(build_session_maker(engine))
    await seed_defaults(repo)
    await repo.assign_role(chatwoot_user_id=7, role_id="administrator")
    await repo.assign_role(chatwoot_user_id=6, role_id="agent")
    await repo.create_role("leader", "Team Leader", "Leads a shift")
    await repo.create_role("dealer_kl", "Dealer KL", "")

    respx_mock.get(f"{settings.chatwoot_api_url}/api/v1/profile").mock(
        side_effect=lambda request: httpx.Response(
            200,
            json={"id": 7, "name": "Ops Admin"}
            if request.headers["access-token"] == "admin-tok"
            else {"id": 6, "name": "Desk Agent"},
        )
    )
    audit = InMemoryAuditLog()
    mirror = _FakeMirror()
    app = FastAPI()
    app.include_router(
        build_authz_router(repo, TokenValidator(settings), settings, mirror=mirror, audit=audit)
    )
    return TestClient(app), repo, audit, mirror


# --- FIX-84: the role catalogue is an admin read -------------------------------


def test_agent_cannot_list_roles(env):
    client, *_ = env
    assert client.get("/authz/roles", headers=_AGENT).status_code == 403


def test_agent_cannot_list_role_members(env):
    client, *_ = env
    assert client.get("/authz/roles/administrator/users", headers=_AGENT).status_code == 403


def test_agent_still_reads_own_permissions(env):
    """The SPA's nav gating reads /authz/permissions, not /authz/roles."""
    client, *_ = env
    res = client.get("/authz/permissions", headers=_AGENT)
    assert res.status_code == 200
    assert "cases.view" in res.json()["permissions"]


def test_list_roles_requires_a_session(env):
    client, *_ = env
    assert client.get("/authz/roles").status_code == 401


def test_admin_lists_roles_with_system_flag(env):
    client, *_ = env
    res = client.get("/authz/roles", headers=_ADMIN)
    assert res.status_code == 200
    by_id = {r["id"]: r for r in res.json()["roles"]}
    assert by_id["administrator"]["system"] is True
    assert by_id["agent"]["system"] is True
    assert by_id["leader"] == {
        "id": "leader",
        "name": "Team Leader",
        "description": "Leads a shift",
        "system": False,
    }


def test_system_roles_are_exactly_the_seeded_ones():
    assert frozenset({"administrator", "agent"}) == SYSTEM_ROLE_IDS


# --- FIX-83: rename -------------------------------------------------------------


def test_rename_requires_roles_manage(env):
    client, *_ = env
    res = client.patch("/authz/roles/leader", json={"name": "Shift Lead"}, headers=_AGENT)
    assert res.status_code == 403


async def test_admin_renames_role_and_audits_it(env):
    client, repo, audit, mirror = env
    res = client.patch(
        "/authz/roles/leader",
        json={"name": "  Shift Lead ", "description": "Runs the floor"},
        headers=_ADMIN,
    )
    assert res.status_code == 200
    assert res.json()["role"] == {
        "id": "leader",
        "name": "Shift Lead",
        "description": "Runs the floor",
        "system": False,
    }
    role = await repo.get_role("leader")
    assert (role.name, role.description) == ("Shift Lead", "Runs the floor")

    (row,) = await audit.list_filtered(event_type="role_change")
    assert row.actor_user_id == 7
    assert row.target == "role:leader"
    assert row.before == {"name": "Team Leader", "description": "Leads a shift"}
    assert row.after == {"name": "Shift Lead", "description": "Runs the floor"}
    assert row.remark == "role renamed"
    # The mirror is per user, named after the user: a rename touches nothing.
    assert (mirror.ensure_calls, mirror.delete_calls, mirror.agent_calls) == ([], [], [])


async def test_rename_keeps_description_when_omitted(env):
    client, repo, *_ = env
    res = client.patch("/authz/roles/leader", json={"name": "Shift Lead"}, headers=_ADMIN)
    assert res.status_code == 200
    assert (await repo.get_role("leader")).description == "Leads a shift"


@pytest.mark.parametrize("role_id", ["administrator", "agent"])
async def test_built_in_role_cannot_be_renamed(env, role_id):
    client, repo, audit, _ = env
    before = (await repo.get_role(role_id)).name
    res = client.patch(f"/authz/roles/{role_id}", json={"name": "Boss"}, headers=_ADMIN)
    assert res.status_code == 409
    assert (await repo.get_role(role_id)).name == before
    assert await audit.list_filtered(event_type="role_change") == []


@pytest.mark.parametrize("taken", ["Dealer KL", "dealer kl", "  DEALER KL  ", "Administrator"])
async def test_rename_to_a_name_in_use_is_refused(env, taken):
    client, repo, *_ = env
    res = client.patch("/authz/roles/leader", json={"name": taken}, headers=_ADMIN)
    assert res.status_code == 409
    assert (await repo.get_role("leader")).name == "Team Leader"


def test_rename_to_own_name_with_new_case_is_allowed(env):
    client, *_ = env
    res = client.patch("/authz/roles/leader", json={"name": "TEAM LEADER"}, headers=_ADMIN)
    assert res.status_code == 200


@pytest.mark.parametrize("body", [{"name": ""}, {"name": "   "}, {}])
def test_rename_needs_a_name_or_description(env, body):
    client, *_ = env
    res = client.patch("/authz/roles/leader", json=body, headers=_ADMIN)
    assert res.status_code in (400, 422)


def test_rename_unknown_role_is_404(env):
    client, *_ = env
    res = client.patch("/authz/roles/ghost", json={"name": "Ghost"}, headers=_ADMIN)
    assert res.status_code == 404


# --- FIX-83: delete -------------------------------------------------------------


def test_delete_requires_roles_manage(env):
    client, *_ = env
    assert client.delete("/authz/roles/leader", headers=_AGENT).status_code == 403


async def test_admin_deletes_memberless_role_with_its_grants_and_scope(env):
    client, repo, audit, mirror = env
    await repo.grant_permission("leader", "sla.manage")
    # A native (Chatwoot-mirrored) key on a memberless role: nobody resolves
    # it, so deleting the role must not call the mirror at all.
    await repo.grant_permission("leader", "chatwoot.conversation_manage")
    await repo.set_role_scope("leader", Scope.build(inbox_ids=[3]))

    res = client.delete("/authz/roles/leader", headers=_ADMIN)
    assert res.status_code == 200
    assert not await repo.role_exists("leader")
    assert await repo.role_permissions("leader") == set()
    assert (await repo.get_role_scope("leader")).unrestricted
    assert "leader" not in {r.id for r in await repo.list_roles()}

    (row,) = await audit.list_filtered(event_type="role_change")
    assert row.actor_user_id == 7
    assert row.target == "role:leader"
    assert row.remark == "role deleted"
    assert row.before["name"] == "Team Leader"
    assert row.before["permissions"] == ["chatwoot.conversation_manage", "sla.manage"]
    assert row.before["scope"]["inbox_ids"] == [3]
    assert row.after == {}
    assert (mirror.ensure_calls, mirror.delete_calls, mirror.agent_calls) == ([], [], [])


async def test_role_with_members_cannot_be_deleted(env):
    client, repo, audit, _ = env
    await repo.assign_role(chatwoot_user_id=11, role_id="leader")
    await repo.grant_permission("leader", "sla.manage")
    res = client.delete("/authz/roles/leader", headers=_ADMIN)
    assert res.status_code == 409
    assert "1 member" in res.json()["detail"]
    assert await repo.role_exists("leader")
    assert await repo.role_permissions("leader") == {"sla.manage"}
    assert await repo.users_for_role("leader") == [11]
    assert await audit.list_filtered(event_type="role_change") == []


async def test_built_in_role_cannot_be_deleted_even_when_empty(env):
    """`agent` with nobody in it is still refused: built-in, not memberless,
    is the reason."""
    client, repo, audit, _ = env
    await repo.unassign_role(6, "agent")
    res = client.delete("/authz/roles/agent", headers=_ADMIN)
    assert res.status_code == 409
    assert "built-in" in res.json()["detail"]
    assert await repo.role_exists("agent")
    assert await audit.list_filtered(event_type="role_change") == []


async def test_administrator_role_cannot_be_deleted(env):
    client, repo, *_ = env
    res = client.delete("/authz/roles/administrator", headers=_ADMIN)
    assert res.status_code == 409
    assert await repo.role_exists("administrator")


def test_delete_unknown_role_is_404(env):
    client, *_ = env
    assert client.delete("/authz/roles/ghost", headers=_ADMIN).status_code == 404


async def test_deleted_role_id_can_be_created_again_clean(env):
    client, repo, *_ = env
    await repo.grant_permission("leader", "sla.manage")
    assert client.delete("/authz/roles/leader", headers=_ADMIN).status_code == 200
    res = client.post("/authz/roles", json={"id": "leader", "name": "Leader"}, headers=_ADMIN)
    assert res.status_code == 200
    assert await repo.role_permissions("leader") == set()


async def test_repository_delete_refuses_when_members_appear(env):
    """The member check and the delete share one transaction in the
    repository, so a caller that skipped the router's check still cannot
    orphan a membership."""
    from chatbot.features.authz.repository import RoleInUseError  # noqa: PLC0415

    _, repo, *_ = env
    await repo.assign_role(chatwoot_user_id=12, role_id="dealer_kl")
    with pytest.raises(RoleInUseError):
        await repo.delete_role("dealer_kl")
    assert await repo.role_exists("dealer_kl")

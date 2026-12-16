"""Fork patch 0108 (FIX-83 / FIX-84): rename + delete on the Roles page, and the
Cases list gated on `cases.view` instead of admin-only. Content-level checks
on the patch's added/removed lines; the chain-apply against upstream v4.15.1
is run separately (see PATCH-INVENTORY.md)."""
from pathlib import Path

PATCH = (
    Path(__file__).resolve().parent.parent
    / "patches"
    / "0108-role-rename-delete-cases-gate.patch"
)
LINES = PATCH.read_text().split("\n")
ADDED = "\n".join(l[1:] for l in LINES if l.startswith("+") and not l.startswith("+++"))
REMOVED = "\n".join(l[1:] for l in LINES if l.startswith("-") and not l.startswith("---"))


def test_api_talks_to_the_backend_rename_and_delete_routes():
    # backend: features/authz/router.py PATCH/DELETE /authz/roles/{role_id}
    assert "export function renameRole(roleId, { name, description })" in ADDED
    assert "export function deleteRole(roleId)" in ADDED
    assert "method: 'PATCH'" in ADDED
    assert "method: 'DELETE'" in ADDED
    assert "/authz/roles/${encodeURIComponent(roleId)}`" in ADDED


def test_roles_page_offers_rename_and_delete_only_for_custom_roles():
    assert "  renameRole,\n  deleteRole," in ADDED
    assert '<div v-if="!selectedRoleBuiltIn" class="flex gap-2">' in ADDED
    assert "role.system === true || BUILT_IN_ROLE_IDS.includes(role.id)" in ADDED
    assert "const BUILT_IN_ROLE_IDS = ['administrator', 'agent'];" in ADDED


def test_delete_is_blocked_while_the_role_has_members_and_confirmed_otherwise():
    assert "Remove its ${members} member" in ADDED
    assert 'v-if="deletePromptOpen && selectedRole"' in ADDED
    assert "await deleteRole(roleId);" in ADDED


def test_cases_sidebar_gates_on_cases_view_not_customer360():
    assert "protonHasFeature('cases') && protonHasPermission('cases.view')" in ADDED
    assert "protonHasFeature('cases') && protonHasPermission('customer360.view')" in REMOVED


def test_cases_route_is_no_longer_administrator_only():
    # The FIX-84 comment and the new meta block are the only added lines in
    # dashboard.routes.js; the path/name/component lines are context.
    route = ADDED[ADDED.index("// FIX-84: Chatwoot's role check") :]
    route = route[: route.index("],")]
    for perm in (
        "'administrator'",
        "'agent'",
        "'conversation_manage'",
        "'conversation_unassigned_manage'",
        "'conversation_participating_manage'",
    ):
        assert perm in route, perm

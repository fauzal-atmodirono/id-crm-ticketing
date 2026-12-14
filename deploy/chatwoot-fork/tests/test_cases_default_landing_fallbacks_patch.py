"""Fork patch 0165: ensure permission-bounce, account-switch, and onboarding
fallbacks all land on `proton/cases` instead of `dashboard` (Conversations),
closing the gaps left by patch 0136.
"""

from __future__ import annotations

from pathlib import Path

FORK = Path(__file__).resolve().parent.parent
P0165 = FORK / "patches" / "0165-cases-default-landing-fallbacks.patch"

EXPECTED_FILES = [
    "app/javascript/dashboard/components-next/sidebar/SidebarAccountSwitcher.vue",
    "app/javascript/dashboard/components/app/AddAccountModal.vue",
    "app/javascript/dashboard/helper/routeHelpers.js",
    "app/javascript/dashboard/helper/specs/routeHelpers.spec.js",
    "app/javascript/dashboard/routes/dashboard/onboarding/InboxSetup.vue",
    "app/javascript/dashboard/routes/dashboard/onboarding/Index.vue",
    "app/javascript/dashboard/routes/index.js",
    "app/javascript/dashboard/routes/index.spec.js",
]


def _diff_section(patch_text: str, relpath: str) -> str:
    marker = f"diff --git a/{relpath} b/{relpath}"
    start = patch_text.index(marker)
    next_idx = patch_text.find("\ndiff --git ", start + len(marker))
    return patch_text[start:] if next_idx == -1 else patch_text[start:next_idx]


def test_patch_touches_exact_expected_files():
    files = [
        line.split(" b/", 1)[1]
        for line in P0165.read_text().splitlines()
        if line.startswith("diff --git ")
    ]
    assert files == EXPECTED_FILES


def test_route_helpers_redirects_permission_bounce_and_suspended_to_cases():
    sec = _diff_section(P0165.read_text(), "app/javascript/dashboard/helper/routeHelpers.js")
    assert "-      path: 'dashboard'," in sec
    assert "+      path: 'proton/cases'," in sec
    assert "-  return `accounts/${accountId}/${route ? route.path : 'dashboard'}`;" in sec
    assert "+  return `accounts/${accountId}/${route ? route.path : 'proton/cases'}`;" in sec
    assert "-  const accountDashboardURL = `accounts/${to.params.accountId}/dashboard`;" in sec
    assert "+  const accountDashboardURL = `accounts/${to.params.accountId}/proton/cases`;" in sec


def test_routes_index_onboarding_exit_goes_to_cases():
    sec = _diff_section(P0165.read_text(), "app/javascript/dashboard/routes/index.js")
    assert "-    return next(frontendURL(`accounts/${routeAccountId}/dashboard`));" in sec
    assert "+    return next(frontendURL(`accounts/${routeAccountId}/proton/cases`));" in sec


def test_account_switch_create_and_onboarding_finish_go_to_cases():
    text = P0165.read_text()

    switcher = _diff_section(
        text,
        "app/javascript/dashboard/components-next/sidebar/SidebarAccountSwitcher.vue",
    )
    assert "-  const accountUrl = `/app/accounts/${newId}/dashboard`;" in switcher
    assert "+  const accountUrl = `/app/accounts/${newId}/proton/cases`;" in switcher

    add_modal = _diff_section(
        text,
        "app/javascript/dashboard/components/app/AddAccountModal.vue",
    )
    assert "-        window.location = `/app/accounts/${account_id}/dashboard`;" in add_modal
    assert "+        window.location = `/app/accounts/${account_id}/proton/cases`;" in add_modal

    onboarding = _diff_section(
        text,
        "app/javascript/dashboard/routes/dashboard/onboarding/Index.vue",
    )
    assert "-      router.push({ name: 'home', params: { accountId: accountId.value } });" in onboarding
    assert "+        name: 'proton_cases'," in onboarding

    inbox_setup = _diff_section(
        text,
        "app/javascript/dashboard/routes/dashboard/onboarding/InboxSetup.vue",
    )
    assert "-    router.push({ name: 'home', params: { accountId: accountId.value } });" in inbox_setup
    assert "+      name: 'proton_cases'," in inbox_setup


def test_specs_cover_custom_role_agent_bounce_to_cases():
    sec = _diff_section(
        P0165.read_text(),
        "app/javascript/dashboard/helper/specs/routeHelpers.spec.js",
    )
    assert "conversation_unassigned_manage" in sec
    assert "proton_roles_permissions" in sec
    assert "+          ).toEqual(`accounts/1/proton/cases`);" in sec

"""Fork patch 0131: SLA Policies moves into Escalation Routing as an "SLA targets"
tab, and leaves the sidebar.

Two of the four files are upstream (Sidebar.vue, dashboard.routes.js), so the
full check needs the reference checkout `_patch_chain` reads; without it those
tests skip and the hunk-text checks still run. The other two files are created
by fork patches, so their chain is provable anywhere git is installed.
"""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from _patch_chain import reference_available, rebuild

FORK = Path(__file__).resolve().parent.parent
PATCHES = FORK / "patches"
P0131 = PATCHES / "0131-sla-into-escalation-routing.patch"
D = "app/javascript/dashboard"
SIDEBAR = f"{D}/components-next/sidebar/Sidebar.vue"
ROUTES = f"{D}/routes/dashboard/dashboard.routes.js"
SLA_PAGE = f"{D}/views/ProtonSlaPoliciesPage.vue"
ROUTING = f"{D}/views/ProtonEscalationRoutingPage.vue"
FORK_FILES = [SLA_PAGE, ROUTING]
UPSTREAM_FILES = [SIDEBAR, ROUTES]


def _fork_chain(tmp: Path) -> Path:
    """The fork-created files after every patch that names them, 0131 included."""
    subprocess.run(["git", "init", "-q", str(tmp)], check=True)
    for patch in sorted(PATCHES.glob("*.patch")):
        if patch.name > P0131.name:
            break
        text = patch.read_text(errors="ignore")
        for path in FORK_FILES:
            if f"\n+++ b/{path}\n" in text:
                done = subprocess.run(
                    ["git", "apply", f"--include={path}", str(patch)],
                    cwd=tmp, capture_output=True, text=True,
                )
                assert done.returncode == 0, f"{patch.name} on {path}: {done.stderr}"
    return tmp


@pytest.fixture
def upstream_tree():
    if not reference_available():
        pytest.skip("reference Chatwoot checkout not on this machine")
    root = rebuild(UPSTREAM_FILES, before="0131")
    if root is None:
        pytest.skip("reference checkout lacks the pinned revision")
    yield root
    shutil.rmtree(root, ignore_errors=True)


def test_patch_touches_exactly_four_files():
    text = P0131.read_text()
    touched = sorted(re.findall(r"^diff --git a/\S+ b/(\S+)", text, re.M))
    assert touched == sorted(FORK_FILES + UPSTREAM_FILES)


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_routing_page_gains_an_sla_tab(tmp_path):
    page = (_fork_chain(tmp_path) / ROUTING).read_text()
    assert "import SlaTargetsTab from './ProtonSlaPoliciesPage.vue'" in page
    assert "{ id: 'sla', label: 'SLA targets' }" in page
    # Shown with the same gate the sidebar item used.
    assert "this.hasFeature('sla_policies') && this.hasPermission('sla.manage')" in page
    assert '<SlaTargetsTab v-if="tab === \'sla\'" embedded />' in page


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_sla_tab_survives_a_routing_load_failure(tmp_path):
    """The SLA tab must not hide behind the PIC/dealer load: a role with
    sla.manage but no escalation.manage gets 403 there and still needs SLA."""
    page = (_fork_chain(tmp_path) / ROUTING).read_text()
    tablist = page.index('role="tablist"')
    assert page.index("<SlaTargetsTab") < page.index('v-else-if="loading"')
    assert page.index('v-else-if="loading"') > tablist
    # The tab bar is no longer inside the loaded-only template.
    assert '<template v-else>\n        <div role="tablist"' not in page


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_sla_page_has_an_embedded_mode(tmp_path):
    page = (_fork_chain(tmp_path) / SLA_PAGE).read_text()
    assert "embedded: { type: Boolean, default: false }" in page
    assert 'v-if="!embedded"' in page
    # Every field and the save call are unchanged.
    for field in ("response_hours", "resolution_hours", "tier2_hours", "reminder_warning_minutes", "ack_minutes_by_channel_json"):
        assert f'v-model.number="form.{field}"' in page or f'v-model="form.{field}"' in page
    assert "putSlaDefault(this.form)" in page and "putSlaForInbox(this.selectedInboxId, this.form)" in page


def test_upstream_hunks_say_what_they_do():
    text = P0131.read_text()
    assert "-            label: 'SLA Policies'," in text
    assert "redirect: to => ({" in text
    assert "query: { tab: 'sla' }" in text


def test_patch_applies_on_the_upstream_chain(upstream_tree):
    done = subprocess.run(
        ["git", "apply", "--check", f"--include={SIDEBAR}", f"--include={ROUTES}", str(P0131)],
        cwd=upstream_tree, capture_output=True, text=True,
    )
    assert done.returncode == 0, done.stderr


def test_sidebar_after_0131(upstream_tree):
    subprocess.run(["git", "apply", f"--include={SIDEBAR}", str(P0131)], cwd=upstream_tree, check=True)
    side = (upstream_tree / SIDEBAR).read_text()
    assert "label: 'SLA Policies'" not in side
    assert "proton_sla_policies" not in side
    # Escalation Routing is reachable with either permission; an SLA-only
    # user lands straight on the SLA tab.
    assert "protonHasPermission('escalation.manage')" in side
    assert "canEditSla" in side and "{ tab: 'sla' }" in side
    # The RSA log keeps its sla.manage gate.
    assert "protonHasFeature('rsa_incidents') && protonHasPermission('sla.manage')" in side


def test_routes_after_0131(upstream_tree):
    subprocess.run(["git", "apply", f"--include={ROUTES}", str(P0131)], cwd=upstream_tree, check=True)
    routes = (upstream_tree / ROUTES).read_text()
    block = routes[routes.index("path: 'proton/sla-policies'"):]
    block = block[: block.index("\n        },\n")]
    assert "name: 'proton_sla_policies'" in block
    assert "name: 'proton_escalation_routing'" in block and "query: { tab: 'sla' }" in block
    assert "ProtonSlaPoliciesPage.vue" not in block

"""Fork patch 0128 (Phase 3 review, Critical 1): a user on an RBAC-mirrored
Chatwoot custom role keeps Knowledge, My status and Alert preferences.

Chatwoot gives a custom-role member `custom_role.permissions + ['custom_role']`
and drops `agent`, so the three fork routes gated ['administrator', 'agent']
(0009, 0054, 0057) bounced them as soon as the Q1 grant was ticked. 0128 adds
'custom_role' to exactly those three routes and nothing else.

dashboard.routes.js is upstream-owned, so the full-chain apply is checked
against the pinned upstream checkout when it is present (skipped otherwise);
the patch text itself is always checked.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

FORK = Path(__file__).resolve().parent.parent
PATCHES = FORK / "patches"
P0128 = PATCHES / "0128-custom-role-keeps-fork-pages.patch"
ROUTES = "app/javascript/dashboard/routes/dashboard/dashboard.routes.js"
UPSTREAM = Path("/Users/yudaadipratama/Archive/chatwoot-fork-work/chatwoot")
OLD = "meta: { permissions: ['administrator', 'agent'] },"
NEW = "meta: { permissions: ['administrator', 'agent', 'custom_role'] },"


def _lines(prefix: str) -> list[str]:
    return [
        l[1:].strip() for l in P0128.read_text().splitlines()
        if l.startswith(prefix) and not l.startswith(prefix * 3)
    ]


def test_touches_only_the_routes_file():
    files = [
        l.split(" b/", 1)[1] for l in P0128.read_text().splitlines()
        if l.startswith("diff --git ")
    ]
    assert files == [ROUTES]


def test_exactly_three_routes_gain_custom_role():
    assert _lines("-") == [OLD] * 3
    assert _lines("+") == [NEW] * 3


def test_the_three_routes_are_knowledge_my_status_and_alert_preferences():
    # Each changed line is preceded (within the hunk context) by its route.
    text = P0128.read_text()
    for path in ("proton/knowledge/:section", "proton/my-status", "proton/alert-preferences"):
        pat = re.compile(
            r"path: '%s',\n(?:[ +-].*\n){1,3}?\+\s+meta: \{ permissions: \['administrator', 'agent', 'custom_role'\] \}," % re.escape(path)
        )
        assert pat.search(text), path


def test_leaves_the_other_agent_routes_alone():
    # admin/custom-features (0073) is gated the same way and is not in scope.
    assert "custom-features" not in _lines("+") and "CustomFeatures" not in P0128.read_text().split("---\n", 1)[1]


def _rebuild_chain(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    out = subprocess.run(
        ["git", "-C", str(UPSTREAM), "archive", "97bb8ec", "--", ROUTES],
        check=True, capture_output=True,
    ).stdout
    subprocess.run(["tar", "x", "-C", str(tmp_path)], input=out, check=True)
    for patch in sorted(PATCHES.glob("*.patch")):
        if f"diff --git a/{ROUTES} " not in patch.read_text():
            continue
        subprocess.run(
            ["git", "apply", "--whitespace=fix", f"--include={ROUTES}", str(patch)],
            cwd=tmp_path, check=True,
        )
    return tmp_path / ROUTES


@pytest.mark.skipif(not UPSTREAM.exists(), reason="pristine Chatwoot checkout not present")
def test_applies_after_the_chain_and_gates_only_those_routes(tmp_path):
    routes = _rebuild_chain(tmp_path).read_text()
    for name in ("proton_knowledge", "proton_my_status", "proton_alert_preferences"):
        block = routes.split(f"name: '{name}'", 1)[1].split("},", 1)[0]
        assert "'custom_role'" in block, name
    # Everything else keeps its old list: only custom-features is still agent-only.
    assert routes.count(OLD) == 1
    left = routes.split(OLD, 1)[0].rsplit("path:", 1)[1]
    assert "name: 'custom_features'" in left

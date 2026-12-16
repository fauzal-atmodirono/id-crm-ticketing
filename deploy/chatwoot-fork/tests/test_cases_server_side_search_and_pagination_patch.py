"""Fork patch 0175: server-side status scoping, archive search, Load More
pagination, and historical CaseSmart operator display on the Cases page.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

FORK = Path(__file__).resolve().parent.parent
PATCHES = FORK / "patches"
P0175 = PATCHES / "0175-cases-server-side-status-search-and-pagination.patch"

FILES = [
    "app/javascript/dashboard/api/protonCases.js",
    "app/javascript/dashboard/components/widgets/ProtonCasesTable.vue",
    "app/javascript/dashboard/views/ProtonCasesPage.vue",
]


def test_0175_touches_exact_cases_files():
    touched = [
        line.split(" b/", 1)[1]
        for line in P0175.read_text().splitlines()
        if line.startswith("diff --git ")
    ]
    assert touched == FILES


def test_0175_applies_cleanly_over_full_cases_patch_chain(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for patch in sorted(PATCHES.glob("*.patch")):
        text = patch.read_text(errors="ignore")
        inc = [f"--include={f}" for f in FILES if f"diff --git a/{f} " in text]
        if inc:
            subprocess.run(
                ["git", "apply", "--whitespace=fix", *inc, str(patch)],
                cwd=tmp_path,
                check=True,
            )

    api = (tmp_path / FILES[0]).read_text()
    table = (tmp_path / FILES[1]).read_text()
    page = (tmp_path / FILES[2]).read_text()

    assert "export async function searchCasesServerSide(" in api
    assert "status = 'all'" in api
    assert "startPage = 1" in api
    assert "nextPage: reachedEnd ? null : page" in api
    assert "imported_modified_by" in api
    assert "customAttributes.vehicle_plate" in api

    assert "'status-change'" in table
    assert "'search-change'" in table
    assert "statusFilter(next)" in table
    assert "searchQuery(next)" in table

    assert "statusFilter: 'open'" in page
    assert "async changeStatus(" in page
    assert "async changeSearch(" in page
    assert "async loadMore(" in page
    assert 'data-test="proton-cases-load-more"' in page

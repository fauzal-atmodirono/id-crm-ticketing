"""Fork patch 0163: place Cases at the top of the left sidebar menu because
Cases is the default landing page on sign-in (patch 0136 / MOM-03).
"""

from __future__ import annotations

from pathlib import Path

FORK = Path(__file__).resolve().parent.parent
P0163 = FORK / "patches" / "0163-cases-top-of-sidebar.patch"
SIDEBAR = "app/javascript/dashboard/components-next/sidebar/Sidebar.vue"


def test_patch_touches_only_sidebar():
    files = [
        line.split(" b/", 1)[1]
        for line in P0163.read_text().splitlines()
        if line.startswith("diff --git ")
    ]
    assert files == [SIDEBAR]


def test_cases_is_inserted_before_inbox_and_removed_from_bottom():
    text = P0163.read_text()
    hunks = text.split("\n@@ ")[1:]
    assert len(hunks) == 2
    top_hunk, bottom_hunk = hunks[0], hunks[1]

    # Top hunk places ProtonCases right after `return [` and before `name: 'Inbox'`
    assert " const menuItems = computed(() => {" in top_hunk
    assert "+            name: 'ProtonCases'," in top_hunk
    assert "+            label: 'Cases'," in top_hunk
    assert "+            to: accountScopedRoute('proton_cases')," in top_hunk
    assert top_hunk.index("+            name: 'ProtonCases',") < top_hunk.index("       name: 'Inbox',")

    # Bottom hunk removes the old entry right above Alert preferences
    assert "-            name: 'ProtonCases'," in bottom_hunk
    assert "-            to: accountScopedRoute('proton_cases')," in bottom_hunk
    assert "     // Alert preferences" in bottom_hunk

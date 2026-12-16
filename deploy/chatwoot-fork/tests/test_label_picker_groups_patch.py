"""Fork patch 0114 (roadmap Q10, MOM 10 Dec #23): search and Departments /
Dealers / Other groups in the right-click "Assign label" menu and the sidebar
label picker.

The helper and its spec are new files (the spec was run with vitest 3.0.5 +
jsdom); the two components are upstream-owned, so this reads the patch's own
lines, as test_taxonomy_retired_value_patch.py does. Both components were
compiled with @vue/compiler-sfc after patching v4.15.1 (no earlier fork patch
touches them).
"""

from __future__ import annotations

from pathlib import Path

FORK = Path(__file__).resolve().parent.parent
P0114 = FORK / "patches" / "0114-label-picker-search-and-groups.patch"
HELPER = "app/javascript/dashboard/helper/protonLabelGroups.js"
SPEC = "app/javascript/dashboard/helper/specs/protonLabelGroups.spec.js"
MENU = "app/javascript/dashboard/components/widgets/conversation/contextMenu/Index.vue"
PICKER = "app/javascript/shared/components/ui/label/LabelDropdown.vue"


def _lines(path: str, sign: str) -> list[str]:
    out, cur = [], None
    for line in P0114.read_text().splitlines():
        if line.startswith("diff --git "):
            cur = line.split(" b/", 1)[1]
        elif cur == path and line.startswith(sign) and not line.startswith(sign * 3):
            out.append(line[1:].strip())
    return out


def test_touches_the_two_pickers_and_a_new_helper():
    files = sorted(
        l.split(" b/", 1)[1] for l in P0114.read_text().splitlines()
        if l.startswith("diff --git ")
    )
    assert files == sorted([HELPER, SPEC, MENU, PICKER])


def test_helper_groups_by_the_dept_and_dealer_convention():
    helper = "\n".join(_lines(HELPER, "+"))
    assert "prefix: 'dept_'" in helper and "prefix: 'dealer_'" in helper
    assert "export function groupLabels(" in helper
    assert "export function matchesLabelQuery(" in helper


def test_context_menu_has_a_search_box_that_does_not_close_the_menu():
    added = _lines(MENU, "+")
    assert 'v-model="labelQuery"' in added
    assert "@click.stop" in added and "@keydown.stop" in added
    assert 'aria-label="Search labels"' in added
    assert "return groupLabels(this.labels, this.labelQuery);" in added
    assert 'v-for="label in group.labels"' in added
    # The assign/remove behaviour is carried over unchanged.
    assert "? $emit('removeLabel', label)" in added
    assert ": $emit('assignLabel', label)" in added
    assert 'v-for="label in labels"' in _lines(MENU, "-")


def test_picker_keeps_fuzzy_matches_first_and_groups_the_result():
    added = _lines(PICKER, "+")
    assert "const fuzzy = picoSearch(this.accountLabels, this.search, ['title']);" in added
    assert "return [...fuzzy, ...extra];" in added
    assert "return groupLabels(this.filteredActiveLabels);" in added
    assert 'role="presentation"' in added


def test_no_markup_injection():
    for path in (MENU, PICKER):
        assert not any("v-html" in l for l in _lines(path, "+"))

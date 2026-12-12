"""Fork patch 0162: consolidate Cases page filters into one unified horizontal
toolbar and override Chatwoot's global form select width: 100% / margin-bottom.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

FORK = Path(__file__).resolve().parent.parent
PATCHES = FORK / "patches"
P0162 = PATCHES / "0162-cases-unified-toolbar-ux.patch"
PAGE = "app/javascript/dashboard/views/ProtonCasesPage.vue"
TABLE = "app/javascript/dashboard/components/widgets/ProtonCasesTable.vue"


def _files_in(patch: Path) -> list[str]:
    return [
        line.split(" b/", 1)[1]
        for line in patch.read_text().splitlines()
        if line.startswith("diff --git ")
    ]


def _rebuild(tmp_path: Path, rel: str) -> str:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for patch in sorted(PATCHES.glob("*.patch")):
        if rel in _files_in(patch):
            subprocess.run(
                ["git", "apply", "--whitespace=fix", f"--include={rel}", str(patch)],
                cwd=tmp_path,
                check=True,
            )
    return (tmp_path / rel).read_text()


def test_patch_touches_only_cases_page_and_table():
    assert sorted(_files_in(P0162)) == sorted([PAGE, TABLE])


def test_page_slots_show_and_sort_into_unified_toolbar(tmp_path):
    page = _rebuild(tmp_path, PAGE)
    assert '<template #toolbar-scope>' in page
    assert '<template #toolbar-sort>' in page
    assert 'id="proton-cases-show"' in page
    assert 'id="proton-cases-sort"' in page
    assert '!w-auto !mb-0' in page
    # Header keeps title + count pill without floating dropdowns above the search bar
    header_part = page.split("<ProtonCasesTable", 1)[0]
    assert 'id="proton-cases-show"' not in header_part
    assert 'id="proton-cases-sort"' not in header_part


def test_table_renders_unified_toolbar_chips_and_scoped_form_overrides(tmp_path):
    table = _rebuild(tmp_path, TABLE)
    assert 'data-test="cases-toolbar"' in table
    assert '<slot name="toolbar-scope" />' in table
    assert '<slot name="toolbar-sort" />' in table
    assert 'data-test="status-filter"' in table
    assert 'data-test="active-filter-chips"' in table
    assert 'data-test="more-filters-panel"' in table
    assert '.proton-cases-toolbar :deep(select)' in table
    assert 'width: auto;' in table
    assert 'margin-bottom: 0;' in table
    assert "statusBadgeClass(status)" in table
    assert "clearFilter(key)" in table
    assert "v-html" not in table

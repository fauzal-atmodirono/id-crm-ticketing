"""Fork patch 0116 (roadmap M1, MOM 10 Dec #4, #5): one search box and a
From-To date range on ProtonCasesTable.vue.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

FORK = Path(__file__).resolve().parent.parent
PATCHES = FORK / "patches"
P0116 = PATCHES / "0116-cases-search-and-date-range.patch"
TABLE = "app/javascript/dashboard/components/widgets/ProtonCasesTable.vue"


def _files_in(patch: Path) -> list[str]:
    return [
        l.split(" b/", 1)[1] for l in patch.read_text().splitlines()
        if l.startswith("diff --git ")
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


def test_touches_table_row_mapper_and_weekly_report():
    assert sorted(_files_in(P0116)) == sorted(
        [
            TABLE,
            "app/javascript/dashboard/api/protonCases.js",
            "app/javascript/dashboard/routes/dashboard/settings/reports/ProtonWeeklyReport.vue",
        ]
    )


def test_table_has_search_and_date_range_inputs(tmp_path):
    table = _rebuild(tmp_path, TABLE)
    assert 'v-model="searchQuery"' in table
    assert 'type="search"' in table
    assert 'v-model="dateFrom"' in table
    assert 'v-model="dateTo"' in table
    # 2 date inputs in the compact Cases layout (0136) + 2 in the full layout
    assert table.count('type="date"') == 4
    assert "this.searchQuery = '';" in table
    assert "this.dateFrom = '';" in table
    assert "this.dateTo = '';" in table
    assert "v-html" not in table

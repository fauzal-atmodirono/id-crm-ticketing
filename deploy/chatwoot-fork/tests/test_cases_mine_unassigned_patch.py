"""Fork patch 0115 (roadmap Q1, MOM 10 Dec #1, #3): Mine / Unassigned / All on
the Cases page, and "Case #n · <status>" with an "All cases" link in the
conversation header.

The Cases files are fork-created, so they are rebuilt through the chain.
ConversationHeader.vue is upstream-owned; its hunks were checked to apply on
v4.15.1 both without and with 0110 (the Escalate button), and the result
compiled with @vue/compiler-sfc. Here the patch's own lines are read.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

FORK = Path(__file__).resolve().parent.parent
PATCHES = FORK / "patches"
P0115 = PATCHES / "0115-cases-mine-unassigned-and-header-status.patch"
API = "app/javascript/dashboard/api/protonCases.js"
PAGE = "app/javascript/dashboard/views/ProtonCasesPage.vue"
HEADER = "app/javascript/dashboard/components/widgets/conversation/ConversationHeader.vue"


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
                cwd=tmp_path, check=True,
            )
    return (tmp_path / rel).read_text()


def _added(path: str) -> list[str]:
    out, cur = [], None
    for line in P0115.read_text().splitlines():
        if line.startswith("diff --git "):
            cur = line.split(" b/", 1)[1]
        elif cur == path and line.startswith("+") and not line.startswith("+++"):
            out.append(line[1:].strip())
    return out


def test_touches_cases_api_page_and_header_only():
    assert sorted(_files_in(P0115)) == sorted([API, PAGE, HEADER])


def test_assignee_type_goes_to_chatwoot_and_counts_follow_it(tmp_path):
    api = _rebuild(tmp_path, API)
    fetch = api.split("export async function fetchAllCases(", 1)[1]
    assert "...(assigneeType ? { assigneeType } : {})," in fetch
    # 0130 moved the key into `countKey` (all_count when a date range is set)
    assert "COUNT_KEY[assigneeType] || 'all_count'" in fetch
    assert "body.meta[countKey]" in fetch
    assert "me: 'mine_count'," in api and "unassigned: 'unassigned_count'," in api
    for label in ("'Mine'", "'Unassigned'", "'All'"):
        assert f"label: {label}" in api


def test_weekly_report_call_is_unchanged():
    weekly = (PATCHES / "0044-weekly-report.patch").read_text()
    assert "await fetchAllCases();" in weekly
    assert "ProtonWeeklyReport" not in P0115.read_text()


def test_page_defaults_agents_to_mine_and_refetches_on_change(tmp_path):
    page = _rebuild(tmp_path, PAGE)
    # 0136 defaults every login (agent and admin) to My cases and uses a Show select
    assert "assigneeType: 'me'," in page
    assert ':value="assigneeType"' in page
    assert '@change="chooseAssignee($event.target.value)"' in page
    assert page.count("await fetchAllCases(this.fetchParams(") == 2  # load() and resort()
    assert "assigneeType: this.assigneeType," in page  # now built once by fetchParams() (0130)
    choose = page.split("async chooseAssignee(value) {", 1)[1].split("},", 1)[0]
    assert "await this.resort();" in choose


def test_header_says_case_status_and_links_back():
    added = _added(HEADER)
    assert "{{ `Case #${chat.id}` }}" in added
    assert "v-tooltip=\"'Resolve closes the case'\"" in added
    assert "name: 'proton_cases'," in added
    assert ':to="protonCasesRoute"' in added
    assert "open: { text: 'Open', tone: 'text-n-teal-11' }," in added
    assert "resolved: { text: 'Resolved', tone: 'text-n-slate-11' }," in added
    # Snoozed keeps upstream's own line; no second badge.
    assert not any(l.startswith("snoozed:") for l in added)
    assert not any("v-html" in l for l in added)


def test_header_hunks_avoid_0110s_lines():
    # 0110 adds an import after ConversationCallButton and a button before
    # <MoreActions; 0115 must not edit either spot so the two stack. Its own
    # two imports go after the last upstream import (copyTextToClipboard).
    added = _added(HEADER)
    imports = [l for l in added if l.startswith("import ")]
    assert imports == [
        "import { useCustomFeatures } from 'dashboard/composables/useCustomFeatures';",
        "import { useProtonPermissions } from 'dashboard/composables/useProtonPermissions';",
    ]
    text = "\n".join(added)
    assert "MoreActions" not in text and "ConversationCallButton" not in text
    patch = P0115.read_text()
    assert " import { copyTextToClipboard } from 'shared/helpers/clipboard';" in patch


def test_all_cases_link_uses_the_sidebars_cases_check():
    added = _added(HEADER)
    assert "() => protonHasFeature('cases') && protonHasPermission('cases.view')" in added
    assert '<template v-if="showProtonCasesLink">' in added
    # the link sits inside that template
    text = "\n".join(added)
    inside = text.split('<template v-if="showProtonCasesLink">', 1)[1].split("</template>", 1)[0]
    assert ':to="protonCasesRoute"' in inside and "All cases" in inside


def test_failed_assignee_switch_restores_the_previous_choice(tmp_path):
    page = _rebuild(tmp_path, PAGE)
    choose = page.split("async chooseAssignee(value) {", 1)[1].split("    },", 1)[0]
    assert "const previous = this.assigneeType;" in choose
    assert "const ok = await this.resort();" in choose
    assert "if (!ok) this.assigneeType = previous;" in choose
    resort = page.split("async resort() {", 1)[1].split("async load()", 1)[0]
    assert "return true;" in resort and "return false;" in resort


def test_toast_wording_fits_sort_and_assignee_changes(tmp_path):
    page = _rebuild(tmp_path, PAGE)
    assert "Failed to sort cases" not in page
    assert "Failed to update the cases list: " in page

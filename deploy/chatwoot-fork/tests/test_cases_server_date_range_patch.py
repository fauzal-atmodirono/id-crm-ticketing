"""Fork patch 0130 (roadmap M1, review I9): the Cases date range is fetched
server-side from POST /conversations/filter, and phone search ignores the
0 / 60 / +60 prefix difference.

The three Cases files are fork-created (patch 0043), so the state is rebuilt
by applying every earlier patch that names them, in number order, then
checking 0130 on top. The fetch logic is run with node, with the
ConversationApi import stubbed (no Vue compiler locally).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

FORK = Path(__file__).resolve().parent.parent
PATCHES = FORK / "patches"
P0130 = PATCHES / "0130-cases-server-side-date-range.patch"
API = "app/javascript/dashboard/api/protonCases.js"
TABLE = "app/javascript/dashboard/components/widgets/ProtonCasesTable.vue"
PAGE = "app/javascript/dashboard/views/ProtonCasesPage.vue"
FILES = [API, TABLE, PAGE]

node = shutil.which("node")


def _build(root: Path, with_0130: bool) -> None:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for patch in sorted(PATCHES.glob("0*.patch")):
        if patch.name > P0130.name or (patch.name == P0130.name and not with_0130):
            continue
        text = patch.read_text()
        if any(f"\n+++ b/{f}\n" in text for f in FILES):
            subprocess.run(
                ["git", "apply", "--whitespace=fix", *[f"--include={f}" for f in FILES], str(patch)],
                cwd=root,
                check=True,
            )


@pytest.fixture(scope="module")
def before(tmp_path_factory):
    root = tmp_path_factory.mktemp("before")
    _build(root, with_0130=False)
    return root


@pytest.fixture(scope="module")
def after(tmp_path_factory):
    root = tmp_path_factory.mktemp("after")
    _build(root, with_0130=True)
    return root


def test_chain_applies_cleanly_before_0130(before):
    r = subprocess.run(
        ["git", "apply", "--check", "--whitespace=error", str(P0130)],
        cwd=before, capture_output=True, text=True,
    )
    assert r.returncode == 0, r.stderr


def test_no_later_patch_touches_the_cases_files(tmp_path):
    # Patches after 0130 (0136, 0137, 0139, 0145, 0147) extend the Cases files;
    # verify the full chain through HEAD applies cleanly and keeps 0130's wiring.
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for patch in sorted(PATCHES.glob("0*.patch")):
        text = patch.read_text()
        if any(f"\n+++ b/{f}\n" in text for f in FILES):
            r = subprocess.run(
                ["git", "apply", "--whitespace=fix", *[f"--include={f}" for f in FILES], str(patch)],
                cwd=tmp_path,
                capture_output=True,
                text=True,
            )
            assert r.returncode == 0, f"{patch.name}: {r.stderr}"
    table = (tmp_path / TABLE).read_text()
    page = (tmp_path / PAGE).read_text()
    assert "this.$emit('date-range-change'" in table
    assert "phoneMatches(q, row.contactPhone)" in table
    assert '@date-range-change="changeDateRange"' in page


def test_page_and_table_wiring(after):
    table = (after / TABLE).read_text()
    page = (after / PAGE).read_text()
    assert "emits: ['date-range-change']" in table
    assert "this.$emit('date-range-change'" in table
    assert "phoneMatches(q, row.contactPhone)" in table
    assert "v-html" not in table + page
    assert '@date-range-change="changeDateRange"' in page
    assert "dateFrom: this.dateFrom" in page
    assert "getCurrentUserID" in page


def _run(after: Path, tmp_path: Path, body: str):
    if not node:
        pytest.skip("node not available")
    pre = (
        "globalThis.__api = { calls: [],"
        " get: async (a) => { globalThis.__api.calls.push(['get', a]); return globalThis.__api.getRes(a); },"
        " filter: async (a) => { globalThis.__api.calls.push(['filter', a]); return globalThis.__api.filterRes(a); } };\n"
    )
    src = (after / API).read_text().replace(
        "import ConversationApi from 'dashboard/api/inbox/conversation';",
        "const ConversationApi = globalThis.__api;",
    )
    (tmp_path / "m.mjs").write_text(src)
    (tmp_path / "run.mjs").write_text(
        pre
        + "const m = await import('./m.mjs');\nconst api = globalThis.__api;\n"
        + "const out = await (async () => {\n" + body + "\n})();\n"
        + "console.log(JSON.stringify(out));\n"
    )
    r = subprocess.run([node, str(tmp_path / "run.mjs")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_phone_normalisation(after, tmp_path):
    out = _run(after, tmp_path, """
      const hit = (q, p) => m.phoneMatches(q, p);
      return [
        hit('012-345 6789', '+60123456789'),
        hit('60123456789', '0123456789'),
        hit('+60 12 345 6789', '+60123456789'),
        hit('0123456789', '60123456789'),
        hit('345 6789', '+60123456789'),
        hit('12', '+60123456789'),
        hit('0199999999', '+60123456789'),
        hit('0123456789', null),
      ];
    """)
    assert out == [True, True, True, True, True, False, False, False]


def test_row_carries_name_and_phone(after, tmp_path):
    out = _run(after, tmp_path, """
      return m.mapConversationToCaseRow({ id: 1, meta: { sender: { name: 'Aisyah', phone_number: '+60123456789' } } });
    """)
    assert out["contactName"] == "Aisyah"
    assert out["contactPhone"] == "+60123456789"


def test_filter_body_widens_range_and_scopes_assignee(after, tmp_path):
    out = _run(after, tmp_path, """
      return [
        m.buildCreatedAtFilter({}),
        m.buildCreatedAtFilter({ dateFrom: '2026-03-01', dateTo: '2026-03-31' }),
        m.buildCreatedAtFilter({ dateFrom: '2026-01-01', assigneeType: 'me', currentUserId: 9 }),
        m.buildCreatedAtFilter({ dateTo: '2026-12-31', assigneeType: 'unassigned' }),
      ];
    """)
    assert out[0] is None
    both = out[1]["payload"]
    assert [(c["attribute_key"], c["filter_operator"], c["values"]) for c in both] == [
        ("created_at", "is_greater_than", ["2026-02-28"]),
        ("created_at", "is_less_than", ["2026-04-02"]),
    ]
    assert [c["query_operator"] for c in both] == ["and", None]
    mine = out[2]["payload"]
    assert mine[-1] == {
        "attribute_key": "assignee_id", "filter_operator": "equal_to",
        "values": [9], "query_operator": None,
    }
    assert mine[0]["values"] == ["2025-12-31"]
    un = out[3]["payload"]
    assert un[0]["values"] == ["2027-01-02"]
    assert un[1]["filter_operator"] == "is_not_present"


def test_range_pages_the_filter_endpoint(after, tmp_path):
    out = _run(after, tmp_path, """
      const mk = (id, t) => ({ id, created_at: t, meta: {} });
      api.filterRes = async ({ page }) => ({ data: {
        meta: { all_count: 30 },
        payload: page === 1
          ? Array.from({ length: 25 }, (_, i) => mk(100 + i, 1000 + i))
          : Array.from({ length: 5 }, (_, i) => mk(200 + i, 5000 + i)),
      } });
      const r = await m.fetchAllCases({ dateFrom: '2026-03-01', dateTo: '2026-03-31', assigneeType: 'all' });
      return { n: r.rows.length, total: r.totalCount, trunc: r.truncated,
               firstId: r.rows[0].id, calls: api.calls.map(c => [c[0], c[1].page]),
               conds: api.calls[0][1].queryData.payload.length };
    """)
    assert out["n"] == 30 and out["total"] == 30 and out["trunc"] is False
    assert out["firstId"] == 204  # newest created_at first
    assert out["calls"] == [["filter", 1], ["filter", 2]]
    assert out["conds"] == 2


def test_mine_without_user_id_throws(after, tmp_path):
    out = _run(after, tmp_path, """
      try { m.buildCreatedAtFilter({ dateFrom: '2026-01-01', assigneeType: 'me' }); return 'no throw'; }
      catch (e) { return e.message; }
    """)
    assert "without a signed-in user" in out


def test_stale_flag_stops_paging(after, tmp_path):
    out = _run(after, tmp_path, """
      api.filterRes = async () => ({ data: { meta: { all_count: 500 },
        payload: Array.from({ length: 25 }, (_, i) => ({ id: i, created_at: i, meta: {} })) } });
      await m.fetchAllCases({ dateFrom: '2026-03-01', isStale: () => true });
      return api.calls.length;
    """)
    assert out == 1


def _page_run(after: Path, tmp_path: Path, body: str):
    if not node:
        pytest.skip("node not available")
    text = (after / PAGE).read_text()
    script = text.split("<script>", 1)[1].split("</script>", 1)[0]
    script = "\n".join(l for l in script.splitlines() if not l.startswith("import ") and not l.startswith("} from") and not l.startswith("  fetchAllCases,") and not l.startswith("  ASSIGNEE_TYPES,") and not l.startswith("  CASE_SORTS,") and not l.startswith("  DEFAULT_CASE_SORT,") and not l.startswith("import {") and l.strip() != "{")
    script = script.replace("export default", "const page =")
    (tmp_path / "page.js").write_text(
        "const ASSIGNEE_TYPES=[], CASE_SORTS=[], DEFAULT_CASE_SORT='created_at_desc';\n"
        "const useAlert = m => globalThis.alerts.push(m);\n"
        "const useCustomFeatures = () => ({ t: () => '' });\n"
        "const ProtonCasesTable = {}, Banner = {};\n"
        "let fetchAllCases = (...a) => globalThis.fetchImpl(...a);\n"
        + script + "\n"
        "globalThis.alerts = [];\n"
        "const ctx = { ...page.data.call({ $store: { getters: { getCurrentRole: 'administrator', getCurrentUserID: 1 } } }),\n"
        "  $store: { getters: { getCurrentRole: 'administrator', getCurrentUserID: 1 } } };\n"
        "for (const k of Object.keys(page.methods)) ctx[k] = page.methods[k].bind(ctx);\n"
        "const out = await (async () => {\n" + body + "\n})();\n"
        "console.log(JSON.stringify(out));\n"
    )
    (tmp_path / "page.mjs").write_text((tmp_path / "page.js").read_text())
    r = subprocess.run([node, str(tmp_path / "page.mjs")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_stale_failure_does_not_revert_the_range(after, tmp_path):
    out = _page_run(after, tmp_path, """
      const gates = [];
      globalThis.fetchImpl = (p) => new Promise((res, rej) => gates.push({ p, res, rej }));
      const a = ctx.changeDateRange({ dateFrom: '2026-01-01', dateTo: '' });
      const b = ctx.changeDateRange({ dateFrom: '2026-02-01', dateTo: '' });
      const staleSignal = gates[0].p.isStale();
      gates[1].res({ rows: [{ id: 2 }], truncated: false, fetchedCount: 1, totalCount: 1 });
      await b;
      gates[0].rej(new Error('boom'));
      await a;
      return { from: ctx.dateFrom, alerts: globalThis.alerts, cases: ctx.cases.length,
               staleSignal, freshSignal: gates[1].p.isStale(), sorting: ctx.sorting };
    """)
    assert out["from"] == "2026-02-01"
    assert out["alerts"] == []
    assert out["cases"] == 1
    assert out["staleSignal"] is True and out["freshSignal"] is False
    assert out["sorting"] is False


def test_latest_failure_reverts_and_toasts(after, tmp_path):
    out = _page_run(after, tmp_path, """
      globalThis.fetchImpl = async () => { throw new Error('boom'); };
      await ctx.changeDateRange({ dateFrom: '2026-02-01', dateTo: '' });
      return { from: ctx.dateFrom, alerts: globalThis.alerts.length };
    """)
    assert out == {"from": "", "alerts": 1}


def test_no_range_keeps_todays_conversations_call(after, tmp_path):
    out = _run(after, tmp_path, """
      api.getRes = async () => ({ data: { data: { meta: { all_count: 1 }, payload: [{ id: 7, created_at: 5, meta: {} }] } } });
      const r = await m.fetchAllCases({ sortBy: 'created_at_desc', assigneeType: 'all' });
      return { rows: r.rows.length, calls: api.calls.map(c => [c[0], c[1].status, c[1].assigneeType, c[1].sortBy]) };
    """)
    assert out["rows"] == 1
    assert out["calls"] == [["get", "all", "all", "created_at_desc"]]

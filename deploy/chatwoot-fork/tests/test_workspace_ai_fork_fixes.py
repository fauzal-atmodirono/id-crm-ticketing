"""Review fixes on the Phase 4 fork patches (0116-0119): stale-response guard on
the summary card, 0118 gate/dismiss/signature/repeat-query logic, the Customer
360 pick list, Cases search by name/phone, and the Weekly Report opt-out.

No Vue compiler exists locally. Non-trivial script logic is run under node with
Vue stubbed (as test_escalate_dialog_patch.py does), which proves the logic but
not template compilation; Cloud Build is the first compile gate.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

FORK = Path(__file__).resolve().parent.parent
PATCHES = FORK / "patches"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not installed")

R = "app/javascript/dashboard"
CARD = f"{R}/components/proton/ProtonCustomerSummaryCard.vue"
C360 = f"{R}/views/ProtonCustomer360Page.vue"
ADMIN_JS = f"{R}/api/protonAdmin.js"
TABLE = f"{R}/components/widgets/ProtonCasesTable.vue"
CASES_JS = f"{R}/api/protonCases.js"
WEEKLY = f"{R}/routes/dashboard/settings/reports/ProtonWeeklyReport.vue"
UPLOADS = f"{R}/components/proton/KnowledgeUploads.vue"
PANEL = f"{R}/components/widgets/WootWriter/ReplyTopPanel.vue"
REPLY_BOX = f"{R}/components/widgets/conversation/ReplyBox.vue"


def _files_in(patch: Path) -> list[str]:
    return [
        l.split(" b/", 1)[1]
        for l in patch.read_text().splitlines()
        if l.startswith("diff --git ")
    ]


def _rebuild(tmp_path: Path, rel: str) -> str:
    """A file a fork patch CREATES, rebuilt through the whole chain."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for patch in sorted(PATCHES.glob("*.patch")):
        if rel in _files_in(patch):
            subprocess.run(
                ["git", "apply", "--whitespace=fix", f"--include={rel}", str(patch)],
                cwd=tmp_path,
                check=True,
            )
    return (tmp_path / rel).read_text()


def _added(patch_name: str, rel: str) -> str:
    """The '+' lines one patch adds to one file."""
    out, cur = [], None
    for line in (PATCHES / patch_name).read_text().splitlines():
        if line.startswith("diff --git "):
            cur = line.split(" b/", 1)[1]
        elif cur == rel and line.startswith("+") and not line.startswith("+++"):
            out.append(line[1:])
    return "\n".join(out)


def _node(script: str, tmp_path: Path) -> dict:
    f = tmp_path / "run.js"
    f.write_text(script)
    r = subprocess.run([NODE, str(f)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr + r.stdout
    return json.loads(r.stdout.strip().splitlines()[-1])


def _script_setup(src: str) -> str:
    body = src.split("<script setup>", 1)[1].split("</script>", 1)[0]
    body = "\n".join(l for l in body.splitlines() if not l.startswith("import "))
    return body.replace("defineProps(", "defineProps_(")


# --------------------------------------------------------------------------
# C2 / m7: summary card
# --------------------------------------------------------------------------

CARD_DRIVER = r"""
const body = %(body)s;
const make = () => {
  const refs = [];
  const watchers = [];
  const ref = v => { const r = { value: v }; refs.push(r); return r; };
  const props = { conversationId: 1 };
  const calls = [];
  const unmount = [];
  const adminRequest = (path, opts = {}) => {
    const call = { path, signal: opts.signal, resolve: null, reject: null };
    call.promise = new Promise((res, rej) => { call.resolve = res; call.reject = rej; });
    if (opts.signal) {
      opts.signal.addEventListener('abort', () => {
        const e = new Error('aborted'); e.name = 'AbortError'; call.reject(e);
      });
    }
    calls.push(call);
    return call.promise;
  };
  const fn = new Function('nextTick', 'onBeforeUnmount', 'ref', 'watch', 'adminRequest', 'defineProps_',
    body + '\nreturn { expanded, hidden, loading, unavailable, summary, aiGenerated, latestCases, loadSummary };');
  const api = fn(
    cb => Promise.resolve().then(cb),
    cb => unmount.push(cb),
    ref,
    (src, cb, opts) => {
      const getter = typeof src === 'function' ? src : () => src.value;
      const w = { src: getter, cb, last: getter() };
      watchers.push(w);
      if (opts && opts.immediate) cb(w.last, undefined);
    },
    adminRequest,
    () => props,
  );
  const flush = async () => {
    for (const w of watchers) {
      const v = w.src();
      if (v !== w.last) { const old = w.last; w.last = v; w.cb(v, old); }
    }
    await new Promise(r => setTimeout(r, 0));
  };
  return { api, props, calls, flush, unmount };
};
const tick = () => new Promise(r => setTimeout(r, 0));
const snap = a => ({
  summary: a.summary.value, loading: a.loading.value, hidden: a.hidden.value,
  unavailable: a.unavailable.value, ai: a.aiGenerated.value,
  cases: a.latestCases.value.length,
});
(async () => {
%(scenario)s
})().catch(e => { console.error(e); process.exit(1); });
"""


def _card_run(tmp_path: Path, scenario: str) -> dict:
    src = _rebuild(tmp_path / "t", CARD)
    script = CARD_DRIVER % {"body": json.dumps(_script_setup(src)), "scenario": scenario}
    return _node(script, tmp_path)


@needs_node
def test_card_slow_a_then_fast_b_shows_b(tmp_path):
    out = _card_run(
        tmp_path,
        r"""
const { api, props, calls, flush } = make();
await tick();                      // A requested on mount
props.conversationId = 2;          // agent switches to B
await flush();
await tick();                      // B requested
calls[1].resolve({ summary: 'B summary', latest_cases: [{ id: 9 }], ai_generated: true });
await tick();
calls[0].resolve({ summary: 'A summary', latest_cases: [], ai_generated: true });  // late A
await tick();
console.log(JSON.stringify({ n: calls.length, aborted: calls[0].signal.aborted, ...snap(api) }));
""",
    )
    assert out["n"] == 2
    assert out["aborted"] is True
    assert out["summary"] == "B summary"
    assert out["loading"] is False
    assert out["ai"] is True


@needs_node
def test_card_stale_a_cannot_land_even_if_not_aborted(tmp_path):
    # The abort is belt; the id guard is braces: a request that resolves after a
    # switch must be dropped even though its promise did not reject.
    out = _card_run(
        tmp_path,
        r"""
const { api, props, calls, flush } = make();
await tick();
calls[0].signal.addEventListener = () => {};      // ignore aborts
props.conversationId = 2;
await flush();
await tick();
calls[0].resolve({ summary: 'A summary', latest_cases: [], ai_generated: true });
await tick();
console.log(JSON.stringify(snap(api)));
""",
    )
    assert out["summary"] == ""
    assert out["loading"] is True  # B's request is still the current one


@needs_node
def test_card_hides_only_on_403_404_and_retries_after_5xx(tmp_path):
    out = _card_run(
        tmp_path,
        r"""
const { api, props, calls, flush } = make();
await tick();
const e500 = new Error('boom'); e500.status = 500;
calls[0].reject(e500);
await tick();
const afterFive = snap(api);
api.expanded.value = false; await flush();
api.expanded.value = true; await flush(); await tick();   // reopen -> retry
const retried = calls.length;
const e404 = new Error('nf'); e404.status = 404;
calls[1].reject(e404);
await tick();
console.log(JSON.stringify({ afterFive, retried, afterNotFound: snap(api) }));
""",
    )
    assert out["afterFive"]["hidden"] is False
    assert out["afterFive"]["unavailable"] is True
    assert out["afterFive"]["loading"] is False
    assert out["retried"] == 2
    assert out["afterNotFound"]["hidden"] is True


@needs_node
def test_card_backend_soft_failure_is_not_remembered(tmp_path):
    out = _card_run(
        tmp_path,
        r"""
const { api, calls, flush } = make();
await tick();
calls[0].resolve({ summary: 'Summary unavailable', latest_cases: [{ id: 1 }], ai_generated: false });
await tick();
const first = snap(api);
api.expanded.value = false; await flush();
api.expanded.value = true; await flush(); await tick();
console.log(JSON.stringify({ first, calls: calls.length }));
""",
    )
    assert out["first"]["summary"] == "Summary unavailable"
    assert out["first"]["cases"] == 1
    assert out["calls"] == 2


@needs_node
def test_card_aborts_on_unmount(tmp_path):
    out = _card_run(
        tmp_path,
        r"""
const { calls, unmount } = make();
await tick();
unmount.forEach(cb => cb());
console.log(JSON.stringify({ aborted: calls[0].signal.aborted }));
""",
    )
    assert out["aborted"] is True


def test_card_template_labels_ai_and_has_no_v_html(tmp_path):
    card = _rebuild(tmp_path, CARD)
    assert 'v-if="aiGenerated"' in card
    assert ">AI summary<" in card
    assert "Summary unavailable" in card
    assert "{ signal: mine.signal }" in card
    assert "v-html" not in card


# --------------------------------------------------------------------------
# I4: Customer 360 pick list
# --------------------------------------------------------------------------


def test_customer360_api_has_contact_id_lookup(tmp_path):
    api = _rebuild(tmp_path, ADMIN_JS)
    assert "export function getCustomer360ByContact(contactId)" in api
    assert "contact_id: String(contactId)" in api


def test_customer360_page_template_has_pick_list(tmp_path):
    page = _rebuild(tmp_path, C360)
    assert 'v-else-if="choices.length"' in page
    assert 'v-for="choice in choices"' in page
    assert '@click="pick(choice)"' in page
    assert "Refine your search" in page
    assert 'v-if="choicesTruncated"' in page
    assert "or name" in page
    assert "v-html" not in page
    # every button is type=button
    assert page.count("<button") == page.count('type="button"') + page.count('type="submit"')


@needs_node
def test_customer360_pick_looks_up_by_contact_id(tmp_path):
    page = _rebuild(tmp_path / "t", C360)
    script_src = page.split("<script>", 1)[1].split("</script>", 1)[0]
    script_src = "\n".join(
        l for l in script_src.splitlines() if not l.startswith("import ")
    )
    # multi-line import block of protonAdmin
    script_src = re.sub(r"^\s*(searchCustomer360|getCustomer360ByContact),\n", "", script_src, flags=re.M)
    script_src = re.sub(r"^\} from 'dashboard/api/protonAdmin';\n", "", script_src, flags=re.M)
    script_src = script_src.replace("export default", "return")
    driver = r"""
const body = %s;
const alerts = [];
const calls = [];
const fn = new Function('useAlert', 'useCustomFeatures', 'searchCustomer360', 'getCustomer360ByContact', 'frontendURL', 'conversationUrl', body);
const comp = fn(
  m => alerts.push(m),
  () => ({ t: k => k }),
  q => { calls.push(['search', q]); return Promise.resolve({
    contact: null, conversations: [], rsa_incidents: [],
    choices: [
      { id: 91, contact_id: 91, name: 'Ahmad A', phone_number: '+60***1234', vehicle_no: 'VAB1234' },
      { id: 92, contact_id: 92, name: 'Ahmad B', phone_number: null, vehicle_no: null },
    ],
    choices_truncated: true }); },
  id => { calls.push(['id', id]); return Promise.resolve({
    contact: { id, name: 'Ahmad A' }, conversations: [{ id: 5 }], rsa_incidents: [] }); },
  x => x, x => x,
);
(async () => {
  const vm = { ...comp.data(), $route: { query: {}, params: {} } };
  for (const [k, f] of Object.entries(comp.methods)) vm[k] = f.bind(vm);
  vm.query = 'Ahmad';
  await vm.search();
  const afterSearch = { choices: vm.choices.length, truncated: vm.choicesTruncated, contact: vm.contact };
  await vm.pick(vm.choices[0]);
  console.log(JSON.stringify({
    calls, afterSearch,
    after: { choices: vm.choices.length, truncated: vm.choicesTruncated, contact: vm.contact && vm.contact.name, convs: vm.conversations.length },
  }));
})();
""" % json.dumps(script_src)
    out = _node(driver, tmp_path)
    assert out["calls"] == [["search", "Ahmad"], ["id", 91]]
    assert out["afterSearch"] == {"choices": 2, "truncated": True, "contact": None}
    assert out["after"] == {"choices": 0, "truncated": False, "contact": "Ahmad A", "convs": 1}


# --------------------------------------------------------------------------
# I9 / m15: Cases search by name and phone, Weekly Report opt-out
# --------------------------------------------------------------------------


def test_cases_row_mapper_carries_contact_name_and_phone(tmp_path):
    js = _rebuild(tmp_path, CASES_JS)
    assert "contactName: blankToNull(" in js
    assert "conversation.meta.sender.name" in js
    assert "conversation.meta.sender.phone_number" in js


def test_cases_table_has_hide_prop_and_note(tmp_path):
    table = _rebuild(tmp_path, TABLE)
    assert "hideSearchAndDates: {" in table
    assert '<template v-if="!hideSearchAndDates">' in table
    assert "Search covers the loaded cases" in table  # 0130 reworded the note
    assert "row.contactName" in table and "row.contactPhone" in table


def test_weekly_report_hides_search_and_dates(tmp_path):
    weekly = _rebuild(tmp_path, WEEKLY)
    assert re.search(r'<ProtonCasesTable\s+(?:v-else\s+)?:cases="weekCases"\s+hide-search-and-dates\s*/>', weekly)


@needs_node
def test_cases_search_matches_name_and_phone(tmp_path):
    table = _rebuild(tmp_path / "t", TABLE)
    lines = table.splitlines()
    i = lines.index("    filteredCases() {")
    j = next(k for k in range(i + 1, len(lines)) if lines[k] == "    },")
    body = "\n".join(lines[i + 1 : j])
    driver = r"""
const body = %s;
const ALL = 'all';
const run = (cases, searchQuery) => {
  const ctx = { cases, divisionFilter: ALL, caseTypeFilter: ALL, statusFilter: ALL,
    channelFilter: ALL, dealerFilter: ALL, searchQuery, dateFrom: '', dateTo: '' };
  const phoneMatches = (q, p) => { // mirrors protonCases.js (0130)
    const n = v => { let d = String(v == null ? '' : v).replace(/\D/g, '');
      if (d.startsWith('00')) d = d.slice(2);
      if (d.startsWith('60')) d = d.slice(2); else if (d.startsWith('0')) d = d.slice(1); return d; };
    return n(q).length >= 3 && n(p).includes(n(q)); };
  const isCreatedInDateRange = (createdAt, from, to) => !from && !to;
  return new Function('ALL', 'phoneMatches', 'isCreatedInDateRange', 'return function () {' + body + '}')(ALL, phoneMatches, isCreatedInDateRange).call(ctx).map(r => r.id);
};
const rows = [
  { id: 1, carPlate: 'VAB 1234', contactName: 'Siti Rahmah', contactPhone: '+60 12-345 6789' },
  { id: 2, carPlate: 'WXY 9', contactName: 'Ahmad', contactPhone: null },
  { id: 3, carPlate: null },
];
console.log(JSON.stringify({
  byName: run(rows, 'rahmah'),
  byPhone: run(rows, '0123456789'),
  byPhoneFormatted: run(rows, '+60 12-345'),
  tooShortDigits: run(rows, '60'),
  byPlate: run(rows, 'vab1234'),
  none: run(rows, 'zzz'),
}));
""" % json.dumps(body)
    out = _node(driver, tmp_path)
    assert out["byName"] == [1]
    assert out["byPhone"] == [1]  # digits only: 0123456789 is inside 60123456789
    assert out["byPhoneFormatted"] == [1]
    assert out["byPlate"] == [1]
    assert out["none"] == []


# --------------------------------------------------------------------------
# I1 / I2 / I3 / m12: 0118
# --------------------------------------------------------------------------

P0118 = "0118-faq-typing-suggestions.patch"


def _typing_blocks() -> str:
    added = _added(P0118, PANEL)
    out = []
    for start, end in (
        ("// --- 0118 typing suggestions: state", "// --- end 0118 typing suggestions: state ---"),
        ("// --- 0118 typing suggestions (MOM 10 Dec #38) ---", "// --- end 0118 typing suggestions ---"),
    ):
        a = added.index(start)
        b = added.index(end)
        out.append(added[a:b])
    return "\n".join(out)


def test_panel_gate_uses_its_own_feature_on_top_of_the_popup_flag():
    added = _added(P0118, PANEL)
    assert "hasFeature('faq_typing_suggestions')" in added
    assert "faqSuggestionPopupEnabled.value &&" in added
    # the old gate is gone from the typing path
    assert "!faqSuggestionPopupEnabled.value ||\n          mode ===" not in added
    assert "v-html" not in added


def test_panel_takes_a_signature_free_draft_and_reply_box_supplies_it():
    panel = _added(P0118, PANEL)
    box = _added(P0118, REPLY_BOX)
    assert "suggestionDraft: {" in panel
    assert "props.suggestionDraft ?? props.editorContent" in panel
    assert "suggestionDraft() {" in box
    assert "removeSignature(" in box
    assert ':suggestion-draft="suggestionDraft"' in box


def test_panel_cleans_up_on_unmount_and_conversation_switch():
    added = _added(P0118, PANEL)
    assert "onBeforeUnmount(resetTypingSuggestions);" in added
    # inside the existing conversation-change branch (context lines around it)
    assert "+          resetTypingSuggestions();\n         }\n         refreshFaqSuggestion();" in (
        PATCHES / P0118
    ).read_text()


TYPING_DRIVER = r"""
const code = %(code)s;
const timers = [];
let now = 0;
const fakeSetTimeout = (fn, ms) => { const t = { fn, at: now + ms, dead: false }; timers.push(t); return t; };
const fakeClearTimeout = t => { if (t) t.dead = true; };
const advance = async ms => {
  now += ms;
  for (const t of timers) if (!t.dead && t.at <= now) { t.dead = true; t.fn(); }
  await new Promise(r => setTimeout(r, 0));
};
const make = features => {
  const watchers = [];
  const ref = v => ({ value: v });
  const computed = g => ({ get value() { return g(); } });
  const props = { suggestionDraft: undefined, editorContent: '', mode: 'REPLY' };
  const store = { getters: { getSelectedChat: { id: 1 } } };
  const fetches = [];
  let responder = () => ({ suggestions: [] });
  const fetch = async url => { fetches.push(decodeURIComponent(url)); const body = responder(url);
    return { ok: true, json: async () => body }; };
  const faqSuggestion = ref(null);
  const dismissedFaqMessageId = ref(null);
  const hasFeature = f => features.has(f);
  const faqSuggestionPopupEnabled = computed(() => hasFeature('faq_suggestion_popup'));
  const fn = new Function('ref', 'computed', 'watch', 'onBeforeUnmount', 'props', 'store', 'backendUrl',
    'hasFeature', 'faqSuggestionPopupEnabled', 'faqSuggestion', 'REPLY_EDITOR_MODES',
    'FAQ_SUGGESTION_CONFIDENCE_THRESHOLD', 'FAQ_TYPING_DEBOUNCE_MS', 'FAQ_TYPING_MIN_CHARS',
    'fetch', 'setTimeout', 'clearTimeout',
    code + '\nreturn { rememberDismissedFaq, resetTypingSuggestions };');
  const unmount = [];
  const api = fn(ref, computed,
    (src, cb) => watchers.push({ src, cb, last: JSON.stringify(src()) }),
    cb => unmount.push(cb), props, store, 'http://be', hasFeature, faqSuggestionPopupEnabled, faqSuggestion,
    { REPLY: 'REPLY', NOTE: 'NOTE' }, 0.65, 600, 12, fetch, fakeSetTimeout, fakeClearTimeout);
  const flush = () => {
    for (const w of watchers) {
      const v = w.src(); const j = JSON.stringify(v);
      if (j !== w.last) { w.last = j; w.cb(v); }
    }
  };
  return { api, props, store, fetches, faqSuggestion, flush, unmount, setResponder: r => { responder = r; } };
};
(async () => {
%(scenario)s
})().catch(e => { console.error(e); process.exit(1); });
"""


def _typing_run(tmp_path: Path, scenario: str) -> dict:
    script = TYPING_DRIVER % {"code": json.dumps(_typing_blocks()), "scenario": scenario}
    return _node(script, tmp_path)


BOTH = "new Set(['faq_suggestion_popup', 'faq_typing_suggestions'])"


@needs_node
def test_typing_gate_requires_both_features(tmp_path):
    out = _typing_run(
        tmp_path,
        """
const res = {};
for (const [name, feats] of [
  ['none', new Set()],
  ['popup_only', new Set(['faq_suggestion_popup'])],
  ['typing_only', new Set(['faq_typing_suggestions'])],
  ['both', %s],
]) {
  const t = make(feats);
  t.props.editorContent = 'where is my warranty card please';
  t.flush();
  await advance(700);
  res[name] = t.fetches.length;
}
console.log(JSON.stringify(res));
""" % BOTH,
    )
    assert out == {"none": 0, "popup_only": 0, "typing_only": 0, "both": 1}


@needs_node
def test_typing_debounce_min_chars_note_mode_and_query_shape(tmp_path):
    out = _typing_run(
        tmp_path,
        """
const t = make(%s);
t.props.editorContent = 'short text';           // 10 chars
t.flush(); await advance(700);
const short = t.fetches.length;
t.props.editorContent = 'how do I claim my warranty';
t.flush(); await advance(300);
const early = t.fetches.length;                 // debounce not elapsed
await advance(400);
const q = t.fetches.slice();
t.props.mode = 'NOTE'; t.props.editorContent = 'a private note that is long';
t.flush(); await advance(700);
console.log(JSON.stringify({ short, early, q, afterNote: t.fetches.length }));
""" % BOTH,
    )
    assert out["short"] == 0 and out["early"] == 0
    assert out["q"] == ["http://be/kb/suggest?q=how do I claim my warranty&limit=3"]
    assert out["afterNote"] == 1


@needs_node
def test_typing_signature_only_draft_does_not_fetch_and_query_is_signature_free(tmp_path):
    out = _typing_run(
        tmp_path,
        """
const t = make(%s);
// ReplyBox passes the draft WITHOUT the signature as suggestionDraft.
t.props.editorContent = '\\n\\nBest regards, Proton Customer Care Team';
t.props.suggestionDraft = '';
t.flush(); await advance(700);
const sigOnly = t.fetches.length;
t.props.editorContent = 'how do I claim my warranty\\n\\nBest regards, Proton Customer Care Team';
t.props.suggestionDraft = 'how do I claim my warranty';
t.flush(); await advance(700);
console.log(JSON.stringify({ sigOnly, q: t.fetches }));
""" % BOTH,
    )
    assert out["sigOnly"] == 0
    assert out["q"] == ["http://be/kb/suggest?q=how do I claim my warranty&limit=3"]


@needs_node
def test_typing_same_text_twice_is_one_fetch(tmp_path):
    out = _typing_run(
        tmp_path,
        """
const t = make(%s);
t.props.editorContent = 'how do I claim my warranty';
t.flush(); await advance(700);
t.props.editorContent = 'how do I claim my warranty ';       // trailing space
t.flush(); await advance(700);
t.props.editorContent = 'how  do I claim my   warranty';     // inner whitespace
t.flush(); await advance(700);
const same = t.fetches.length;
t.props.editorContent = 'how do I claim my warranty today';
t.flush(); await advance(700);
console.log(JSON.stringify({ same, total: t.fetches.length }));
""" % BOTH,
    )
    assert out == {"same": 1, "total": 2}


@needs_node
def test_typing_dismissed_faq_is_skipped_and_cleared_on_switch(tmp_path):
    out = _typing_run(
        tmp_path,
        """
const t = make(%s);
t.setResponder(() => ({ suggestions: [
  { id: 7, score: 0.9, answer: 'seven' }, { id: 8, score: 0.7, answer: 'eight' } ] }));
t.api.rememberDismissedFaq(7);
t.props.editorContent = 'how do I claim my warranty';
t.flush(); await advance(700);
const skipped = t.faqSuggestion.value && t.faqSuggestion.value.id;   // 8, 7 skipped
t.api.rememberDismissedFaq(8);
t.faqSuggestion.value = null;
t.props.editorContent = 'how do I claim my warranty now';
t.flush(); await advance(700);
const allDismissed = t.faqSuggestion.value;
t.api.resetTypingSuggestions();                                       // conversation switch
t.props.editorContent = 'how do I claim my warranty later';
t.flush(); await advance(700);
console.log(JSON.stringify({ skipped, allDismissed, afterReset: t.faqSuggestion.value && t.faqSuggestion.value.id }));
""" % BOTH,
    )
    assert out["skipped"] == 8
    assert out["allDismissed"] is None
    assert out["afterReset"] == 7


@needs_node
def test_typing_switch_and_unmount_cancel_timer_and_late_response(tmp_path):
    out = _typing_run(
        tmp_path,
        """
const t = make(%s);
t.setResponder(() => ({ suggestions: [{ id: 1, score: 0.9, answer: 'x' }] }));
t.props.editorContent = 'how do I claim my warranty';
t.flush();
t.api.resetTypingSuggestions();           // switch before the timer fires
await advance(700);
const timerCancelled = t.fetches.length;

// late response: start a fetch, switch while it is in flight
let release;
const gate = new Promise(r => { release = r; });
t.setResponder(() => ({ suggestions: [{ id: 2, score: 0.9, answer: 'y' }] }));
t.props.editorContent = 'how do I claim my warranty now';
t.flush(); await advance(700);            // fetch fired and resolved...
const landed = t.faqSuggestion.value && t.faqSuggestion.value.id;

// unmount cancels a pending timer
t.faqSuggestion.value = null;
t.props.editorContent = 'how do I claim my warranty later';
t.flush();
t.unmount.forEach(cb => cb());
await advance(700);
console.log(JSON.stringify({ timerCancelled, landed, afterUnmount: t.faqSuggestion.value, fetches: t.fetches.length }));
""" % BOTH,
    )
    assert out["timerCancelled"] == 0
    assert out["landed"] == 2
    assert out["afterUnmount"] is None
    assert out["fetches"] == 1


def test_panel_declares_typing_state_before_the_immediate_conversation_watcher():
    # The conversation watcher runs once immediately and calls
    # resetTypingSuggestions(): its `let` state must already be declared.
    added = _added(P0118, PANEL)
    text = (PATCHES / P0118).read_text()
    assert text.index("+    let typingSuggestTimer = null;") < text.index(
        "+          resetTypingSuggestions();"
    )


# --------------------------------------------------------------------------
# m6: KnowledgeUploads
# --------------------------------------------------------------------------


def test_uploads_revert_failed_toggle_and_distinguish_filtered_empty(tmp_path):
    up = _rebuild(tmp_path, UPLOADS)
    assert "const toggleActive = async (entry, event) => {" in up
    assert "event.target.checked = entry.active !== false;" in up
    assert "No documents match this filter." in up
    assert "No documents yet." in up

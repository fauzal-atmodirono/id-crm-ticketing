"""Fork patch 0106: L1 -> L2 team transfer on the softphone panel.

The transfer picker grouped by Chatwoot team (ring the whole team, ring one
member, or escalate a member / the team for a callback), and the panel polling
`call/state` every 2 s while a transfer rings or the caller is held. Behind the
backend's `capabilities.team_transfer` (absent = off): with it off the picker,
every request body and the absence of any poll are exactly today's (0069).

The three softphone files are fork-created (0069; later edited by 0091 and
0104), so the tree is rebuilt from the patch chain with no upstream checkout.
The JS is exercised under node with stubbed imports. Cannot prove the vite
build; only Cloud Build does.
"""
import json
import re
import shutil
import subprocess
import tempfile
import textwrap
from pathlib import Path

import pytest

FORK = Path(__file__).resolve().parent.parent
PATCHES = FORK / "patches"
P0106 = PATCHES / "0106-l2-team-transfer.patch"
API = "app/javascript/dashboard/api/protonVoice.js"
SP = "app/javascript/dashboard/composables/useProtonSoftphone.js"
PANEL = "app/javascript/dashboard/components-next/softphone/ProtonSoftphonePanel.vue"
FILES = (API, SP, PANEL)
BEFORE = ("0069-agent-softphone", "0091-phone-caller-context", "0104-customer-popup-card")
SID = "CA" + "1" * 32
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not installed")

UNANSWERED = (
    "L2 didn't answer — you're back with the caller. Case assigned to L2 for a callback."
)
NOBODY_ANSWERED = "Nobody answered — you're back with the caller."


def _build(patches: list[Path]) -> Path:
    d = Path(tempfile.mkdtemp())
    subprocess.run(["git", "init", "-q", str(d)], check=True)
    for p in patches:
        subprocess.run(
            ["git", "apply", *[f"--include={f}" for f in FILES], str(p)], cwd=d, check=True
        )
    return d


@pytest.fixture(scope="module")
def before():
    d = _build([PATCHES / f"{n}.patch" for n in BEFORE])
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture(scope="module")
def tree():
    d = _build([*(PATCHES / f"{n}.patch" for n in BEFORE), P0106])
    yield d
    shutil.rmtree(d, ignore_errors=True)


def _ws(s: str) -> str:
    """Whitespace-insensitive form: Vue condenses template whitespace."""
    return " ".join(s.split())


# --- static shape ----------------------------------------------------------


def test_patch_touches_only_the_three_softphone_files():
    files = sorted(
        ln.split(" b/", 1)[1]
        for ln in P0106.read_text().splitlines()
        if ln.startswith("diff --git ")
    )
    assert files == sorted(FILES)


def test_api_exports_state_and_escalate(tree):
    src = (tree / API).read_text()
    assert "export const fetchCallState = " in src
    assert "export const escalateCallback = " in src
    assert "'/voice/agent/call/state'" in src
    assert "'/voice/agent/call/escalate-callback'" in src
    # 0069's endpoints are all still there.
    for path in ("capabilities", "hold", "resume", "transfer-targets", "transfer"):
        assert f"'/voice/agent/call/{path}'" in src


def test_poll_interval_is_2000_and_cleared(tree):
    src = (tree / SP).read_text()
    assert re.search(r"STATE_POLL_MS\s*=\s*2000\b", src)
    assert "window.setInterval(pollCallState, STATE_POLL_MS)" in src
    assert "window.clearInterval(statePollTimer)" in src
    # Call end and unmount both stop it.
    end_with = src[src.index("function endWith(") : src.index("function reset()")]
    assert "stopStatePoll();" in end_with
    assert "onBeforeUnmount(stopStatePoll);" in src


def test_poll_and_team_ui_gated_on_team_transfer(tree):
    src = (tree / SP).read_text()
    assert "caps?.team_transfer === true" in src
    start = src[src.index("function startStatePoll(") :]
    start = start[: start.index("\n  }\n")]
    assert "!callExtras.teamTransfer.value" in start
    panel = (tree / PANEL).read_text()
    assert '<template v-if="teamTransfer">' in panel


def test_exact_copy(tree):
    sp = (tree / SP).read_text()
    panel = (tree / PANEL).read_text()
    assert "Ring whole team ({{ team.ringable_count }} online)" in panel
    assert ':disabled="!team.ringable_count"' in panel
    assert "● online" in panel and "○ offline" in panel
    assert panel.count("Escalate for callback") >= 2  # team row + member row
    assert "member.status === 'callback_only'" in panel
    assert "Other colleagues" in panel
    assert 'placeholder="Reason (optional)"' in panel
    assert "`Escalated to ${name} for a callback`" in sp
    assert "`Ringing ${name} (${count})…`" in sp
    assert "`Ringing ${name}…`" in sp
    assert UNANSWERED in sp
    assert NOBODY_ANSWERED in sp
    # Final review I2: "assigned to L2" only when the backend made the job.
    assert "res.last_transfer.callback === true" in sp
    assert "v-html" not in panel


def test_flag_off_picker_is_todays_select_verbatim(before, tree):
    """The flat list is kept byte-for-byte (bar indentation, which Vue
    condenses) as the v-else of the team picker."""
    old = (before / PANEL).read_text()
    new = (tree / PANEL).read_text()
    start = old.index("          <select\n")
    end = old.index("          </p>\n", start) + len("          </p>\n")
    flat = old[start:end]
    assert "Pick an online agent" in flat and "No other agent is online" in flat
    gate = new.index('<template v-if="teamTransfer">')
    else_at = new.index("<template v-else>", gate)
    close = new.index("</template>", else_at)
    assert _ws(new[else_at + len("<template v-else>") : close]) == _ws(flat)
    # Everything outside the gated picker is unchanged apart from additions
    # that render nothing with the flag off.
    assert "Ring agent" in new
    assert "Stay on the line after they answer (warm)" in new
    assert _ws(
        "Ringing your colleague; the caller is on hold. When they answer the "
        "caller joins them. Press Resume to cancel the transfer."
    ) in _ws(new)


@needs_node
def test_js_parses(tree, tmp_path):
    (tmp_path / "a.mjs").write_text((tree / SP).read_text())
    (tmp_path / "b.mjs").write_text((tree / API).read_text())
    panel = (tree / PANEL).read_text()
    script = panel.split("<script setup>", 1)[1].split("</script>", 1)[0]
    (tmp_path / "c.mjs").write_text(script)
    for f in ("a.mjs", "b.mjs", "c.mjs"):
        subprocess.run([NODE, "--check", str(tmp_path / f)], check=True)


# --- protonVoice.js under node: request bodies ----------------------------

_API_STUBS = """
const useProtonConfig = () => ({ backendUrl: 'http://b', backendKey: '' });
const Auth = { hasAuthCookie: () => false, getAuthData: () => null };
const sent = [];
let reply = { ok: true, status: 200, json: async () => ({}) };
globalThis.fetch = async (url, opts) => { sent.push([url, opts.body ?? null]); return reply; };
"""


def _strip_imports(src: str) -> str:
    src = re.sub(r"^import[\s\S]*?from '[^']+';\n", "", src, flags=re.M)
    return re.sub(r"^export ", "", src, flags=re.M)


def _run_node(tmp_path: Path, name: str, script: str) -> str:
    path = tmp_path / name
    path.write_text(script)
    r = subprocess.run([NODE, str(path)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr + r.stdout
    return r.stdout


def _bodies(tmp_path, tree_dir: Path, calls: str, name: str) -> list:
    script = (
        _API_STUBS
        + _strip_imports((tree_dir / API).read_text())
        + f"\n(async () => {{\n{calls}\nconsole.log(JSON.stringify(sent));\n}})();\n"
    )
    return json.loads(_run_node(tmp_path, name, script))


@needs_node
def test_flag_off_request_bodies_are_byte_identical(before, tree, tmp_path):
    old = _bodies(
        tmp_path,
        before,
        f"""
        await fetchCallCapabilities(); await holdCall('{SID}'); await resumeCall('{SID}');
        await fetchTransferTargets(); await transferCall('{SID}', 5, 'cold');
        await transferCall('{SID}', 6, 'warm');
        """,
        "old.mjs",
    )
    new = _bodies(
        tmp_path,
        tree,
        f"""
        await fetchCallCapabilities(); await holdCall('{SID}'); await resumeCall('{SID}');
        await fetchTransferTargets();
        await transferCall('{SID}', {{ targetAgentId: 5, targetTeamId: undefined }}, 'cold');
        await transferCall('{SID}', 6, 'warm');
        """,
        "new.mjs",
    )
    assert new == old
    assert old[4][1] == f'{{"call_sid":"{SID}","target_agent_id":5,"mode":"cold"}}'


@needs_node
def test_new_request_bodies(tree, tmp_path):
    sent = _bodies(
        tmp_path,
        tree,
        f"""
        await transferCall('{SID}', {{ targetTeamId: 7 }}, 'warm');
        await escalateCallback('{SID}', {{ targetAgentId: 9 }}, 'needs a refund');
        await escalateCallback('{SID}', {{ targetTeamId: 7 }});
        await fetchCallState('{SID}');
        """,
        "new2.mjs",
    )
    assert sent == [
        ["http://b/voice/agent/call/transfer", f'{{"call_sid":"{SID}","target_team_id":7,"mode":"warm"}}'],
        [
            "http://b/voice/agent/call/escalate-callback",
            f'{{"call_sid":"{SID}","target_agent_id":9,"reason":"needs a refund"}}',
        ],
        [
            "http://b/voice/agent/call/escalate-callback",
            f'{{"call_sid":"{SID}","target_team_id":7,"reason":""}}',
        ],
        ["http://b/voice/agent/call/state", f'{{"call_sid":"{SID}"}}'],
    ]


@needs_node
def test_error_carries_backend_detail(tree, tmp_path):
    out = _run_node(
        tmp_path,
        "err.mjs",
        _API_STUBS
        + _strip_imports((tree / API).read_text())
        + f"""
reply = {{ ok: false, status: 409,
  json: async () => ({{ detail: 'No conversation is linked to this call' }}) }};
(async () => {{
  try {{ await escalateCallback('{SID}', {{ targetTeamId: 7 }}, ''); }}
  catch (e) {{ console.log(JSON.stringify([e.message, e.status, e.detail])); }}
  reply = {{ ok: false, status: 502, json: async () => {{ throw new Error('not json'); }} }};
  try {{ await holdCall('{SID}'); }}
  catch (e) {{ console.log(JSON.stringify([e.message, e.status, e.detail ?? null])); }}
}})();
""",
    )
    first, second = (json.loads(ln) for ln in out.strip().splitlines())
    assert first == [
        "/voice/agent/call/escalate-callback failed: 409",
        409,
        "No conversation is linked to this call",
    ]
    assert second == ["/voice/agent/call/hold failed: 502", 502, None]


# --- useProtonSoftphone.js under node: poll lifecycle ---------------------

_SP_STUBS = f"""
const timers = new Map(); const timeouts = new Map(); let nextTimer = 1;
globalThis.window = {{
  setInterval: (fn, ms) => {{ const id = nextTimer++; timers.set(id, {{ fn, ms }}); return id; }},
  clearInterval: id => {{ timers.delete(id); }},
  // Recorded, never fired on their own: a test fires them with fire(ms).
  setTimeout: (fn, ms) => {{ const id = nextTimer++; timeouts.set(id, {{ fn, ms }}); return id; }},
  clearTimeout: id => {{ timeouts.delete(id); }},
}};
const fire = ms => {{
  for (const [id, t] of [...timeouts]) if (t.ms === ms) {{ timeouts.delete(id); t.fn(); }}
}};
let hangState = false;
const ref = v => ({{ value: v }});
const watch = () => {{}};
const unmounts = [];
const onBeforeUnmount = fn => unmounts.push(fn);
let deviceHandlers = {{}};
class Device {{
  constructor() {{}}
  on(ev, fn) {{ deviceHandlers[ev] = fn; }}
  async register() {{}}
  destroy() {{}}
  updateToken() {{}}
}}
const calls = [];
let caps = {{}}; let targetsReply = {{ agents: [] }}; let transferReply = {{}};
let stateReplies = []; let escalateError = null; let transferError = null;
const fetchAgentVoiceToken = async () => ({{ token: 't' }});
const sendSoftphoneHeartbeat = async () => ({{}});
const unregisterSoftphone = async () => ({{}});
const fetchCallCapabilities = async () => caps;
const holdCall = async sid => {{ calls.push(['hold', sid]); return {{ state: 'held' }}; }};
const resumeCall = async sid => {{ calls.push(['resume', sid]); return {{ state: 'connected' }}; }};
const fetchTransferTargets = async () => targetsReply;
const transferCall = async (...a) => {{
  calls.push(['transfer', ...a]);
  if (transferError) throw transferError;
  return transferReply;
}};
const escalateCallback = async (...a) => {{
  calls.push(['escalate', ...a]);
  if (escalateError) throw escalateError;
  return {{ state: 'escalated' }};
}};
const fetchCallState = (...a) => {{
  calls.push(['state', ...a]);
  return hangState ? new Promise(() => {{}}) : Promise.resolve(stateReplies.shift());
}};
const showCustomerPopCard = () => {{}};
const SID = '{SID}';
const flush = () => new Promise(r => setTimeout(r, 0));
const polls = () => [...timers.values()].filter(t => t.ms === 2000);
const tick = async () => {{ for (const t of polls()) await t.fn(); await flush(); }};
const eq = (a, b, msg) => {{
  const x = JSON.stringify(a), y = JSON.stringify(b);
  if (x !== y) {{ console.error(`${{msg}}: ${{x}} !== ${{y}}`); process.exit(1); }}
}};
"""

_SP_START = """
async function start(capsValue) {
  caps = capsValue;
  const sp = useProtonSoftphone();
  await sp.register();
  await flush();
  const handlers = {};
  const call = {
    parameters: { CallSid: SID, From: '+60123456789' },
    customParameters: new Map(),
    on: (ev, fn) => { handlers[ev] = fn; },
    accept() {}, reject() {}, mute() {},
    disconnect() { handlers.disconnect?.(); },
  };
  deviceHandlers.incoming(call);
  handlers.accept();
  return { sp, call, handlers, ctl: useProtonSoftphoneCallControls() };
}
"""

ON = "{ hold_transfer: true, team_transfer: true }"
OFF = "{ hold_transfer: true }"

SCENARIOS = {
    "flag_off_no_poll_and_todays_calls": f"""
const {{ ctl }} = await start({OFF});
eq(ctl.teamTransfer.value, false, 'team transfer off');
targetsReply = {{ agents: [{{ id: 5, name: 'Komang' }}] }};
await ctl.loadTargets();
eq(ctl.targets.value, [{{ id: 5, name: 'Komang' }}], 'flat targets');
eq(ctl.teams.value, [], 'no teams');
await ctl.hold();
eq(polls().length, 0, 'hold: no poll');
await ctl.resume();
transferReply = {{ state: 'transferring', target_agent_id: 5, mode: 'cold' }};
await ctl.transfer(5, 'cold');
eq(ctl.transferring.value, true, 'transferring');
eq(polls().length, 0, 'transfer: no poll');
eq(ctl.ringingLabel.value, '', 'no ringing label');
eq(calls.filter(c => c[0] === 'state').length, 0, 'never asked for state');
eq(calls.find(c => c[0] === 'transfer'), ['transfer', SID, {{ targetAgentId: 5 }}, 'cold'], 'transfer args');
""",
    "flag_on_teams_loaded": f"""
const {{ ctl }} = await start({ON});
eq(ctl.teamTransfer.value, true, 'team transfer on');
targetsReply = {{ teams: [{{ id: 7, name: 'L2 Support', ringable_count: 1,
  members: [{{ id: 3, name: 'Ravi', status: 'ringable' }}] }}],
  agents: [{{ id: 5, name: 'Komang' }}] }};
await ctl.loadTargets();
eq(ctl.teams.value.length, 1, 'teams');
eq(ctl.targets.value, [{{ id: 5, name: 'Komang' }}], 'other colleagues');
""",
    "team_unanswered_back_to_l1": f"""
const {{ ctl }} = await start({ON});
transferReply = {{ state: 'transferring', mode: 'cold', target_agent_ids: [3, 4, 5], team_id: 7 }};
await ctl.transfer({{ targetTeamId: 7, name: 'L2 Support' }}, 'cold');
eq(calls.find(c => c[0] === 'transfer'), ['transfer', SID, {{ targetTeamId: 7 }}, 'cold'], 'args');
eq(ctl.ringingLabel.value, 'Ringing L2 Support (3)…', 'label');
eq(polls().length, 1, 'one poll');
stateReplies = [
  {{ state: 'transferring', ringing_agent_ids: [3, 4], team_id: 7, last_transfer: null }},
  {{ state: 'in_room', ringing_agent_ids: [], team_id: null,
     last_transfer: {{ outcome: 'unanswered', agent_id: null, at: 1, callback: true }} }},
];
await tick();
eq(ctl.ringingLabel.value, 'Ringing L2 Support (2)…', 'live count');
eq(ctl.transferring.value, true, 'still ringing');
await tick();
eq(ctl.notice.value, {json.dumps(UNANSWERED)}, 'unanswered copy');
eq([ctl.held.value, ctl.transferring.value], [false, false], 'cleared');
eq(polls().length, 0, 'poll stopped');
eq(calls.filter(c => c[0] === 'state').map(c => c[1]), [SID, SID], 'state asked with own sid');
""",
    "unanswered_without_callback_says_nobody_answered": f"""
const {{ ctl }} = await start({ON});
transferReply = {{ state: 'transferring', mode: 'cold', target_agent_ids: [31], team_id: null, target_agent_id: 31 }};
await ctl.transfer({{ targetAgentId: 31, name: 'Chong' }}, 'cold');
stateReplies = [{{ state: 'in_room', ringing_agent_ids: [], team_id: null,
  last_transfer: {{ outcome: 'unanswered', agent_id: null, at: 1, callback: false }} }}];
await tick();
eq(ctl.notice.value, {json.dumps(NOBODY_ANSWERED)}, 'no job: no L2 claim');
eq([ctl.held.value, ctl.transferring.value], [false, false], 'cleared');
// A backend that does not report `callback` never claims an assignment.
transferReply = {{ state: 'transferring', mode: 'cold', target_agent_ids: [3], team_id: 7 }};
await ctl.transfer({{ targetTeamId: 7, name: 'L2 Support' }}, 'cold');
stateReplies = [{{ state: 'in_room', ringing_agent_ids: [], team_id: null,
  last_transfer: {{ outcome: 'unanswered', agent_id: null, at: 2 }} }}];
await tick();
eq(ctl.notice.value, {json.dumps(NOBODY_ANSWERED)}, 'missing callback key');
""",
    "transfer_error_syncs_from_call_state": f"""
const {{ ctl }} = await start({ON});
transferError = Object.assign(new Error('x'), {{ status: 502, detail: 'Could not ring that team' }});
stateReplies = [{{ state: 'in_room', ringing_agent_ids: [], team_id: null, last_transfer: null }}];
await ctl.transfer({{ targetTeamId: 7, name: 'L2 Support' }}, 'cold');
eq(calls.filter(c => c[0] === 'state').length, 1, 'asked once');
eq([ctl.held.value, ctl.transferring.value], [false, false], 'back with the caller');
eq(ctl.error.value, 'That did not work. Please try again.', 'error kept');
eq(polls().length, 0, 'no poll');
// The caller stayed on hold: the panel shows held (so Resume), and polls.
stateReplies = [{{ state: 'held', ringing_agent_ids: [], team_id: null, last_transfer: null }}];
await ctl.transfer({{ targetTeamId: 7, name: 'L2 Support' }}, 'cold');
eq(calls.filter(c => c[0] === 'state').length, 2, 'asked once more');
eq([ctl.held.value, ctl.transferring.value], [true, false], 'held, Resume offered');
eq(polls().length, 1, 'polling while held');
""",
    "flag_off_transfer_error_asks_nothing": f"""
const {{ ctl }} = await start({OFF});
transferError = new Error('x');
await ctl.transfer(5, 'cold');
eq(calls.filter(c => c[0] === 'state').length, 0, 'no state request');
eq([ctl.held.value, ctl.transferring.value], [false, false], 'today');
eq(polls().length, 0, 'no poll');
""",
    "person_warm_answered_stays_connected": f"""
const {{ ctl }} = await start({ON});
transferReply = {{ state: 'transferring', mode: 'warm', target_agent_ids: [9], team_id: null, target_agent_id: 9 }};
await ctl.transfer({{ targetAgentId: 9, name: 'Ravi' }}, 'warm');
eq(ctl.ringingLabel.value, 'Ringing Ravi…', 'label');
stateReplies = [{{ state: 'in_room', ringing_agent_ids: [], team_id: null,
  last_transfer: {{ outcome: 'answered', agent_id: 9, at: 2 }} }}];
await tick();
eq(ctl.notice.value, '', 'no notice');
eq([ctl.held.value, ctl.transferring.value], [false, false], 'connected');
eq(polls().length, 0, 'poll stopped');
""",
    "canceled_clears_silently": f"""
const {{ ctl }} = await start({ON});
transferReply = {{ state: 'transferring', mode: 'cold', target_agent_ids: [3], team_id: 7 }};
await ctl.transfer({{ targetTeamId: 7, name: 'L2 Support' }}, 'cold');
stateReplies = [{{ state: 'in_room', ringing_agent_ids: [], team_id: null,
  last_transfer: {{ outcome: 'canceled', agent_id: null, at: 3 }} }}];
await tick();
eq(ctl.notice.value, '', 'no callback copy');
eq(ctl.error.value, '', 'no error');
eq([ctl.held.value, ctl.transferring.value], [false, false], 'cleared');
eq(polls().length, 0, 'poll stopped');
""",
    "cold_answered_shows_call_transferred": f"""
const {{ ctl, call }} = await start({ON});
transferReply = {{ state: 'transferring', mode: 'cold', target_agent_ids: [3], team_id: 7 }};
await ctl.transfer({{ targetTeamId: 7, name: 'L2 Support' }}, 'cold');
stateReplies = [{{ state: 'none' }}];
await tick();
eq(polls().length, 0, 'poll stopped on none');
eq(ctl.transferring.value, true, 'kept until our leg ends');
call.disconnect();
eq(ctl.transferredAway.value, true, 'Call transferred');
""",
    "stale_unanswered_while_only_held_is_ignored": f"""
const {{ ctl }} = await start({ON});
await ctl.hold();
eq(polls().length, 1, 'held polls');
stateReplies = [
  {{ state: 'held', ringing_agent_ids: [], team_id: null,
     last_transfer: {{ outcome: 'unanswered', agent_id: null, at: 1 }} }},
  {{ state: 'in_room', ringing_agent_ids: [], team_id: null,
     last_transfer: {{ outcome: 'unanswered', agent_id: null, at: 1 }} }},
];
await tick();
eq(ctl.held.value, true, 'still held');
eq(polls().length, 1, 'still polling');
await tick();
eq(ctl.notice.value, '', 'old outcome not shown again');
eq(ctl.held.value, false, 'back in room');
eq(polls().length, 0, 'poll stopped');
""",
    "poll_stops_on_call_end": f"""
const {{ ctl, call }} = await start({ON});
await ctl.hold();
eq(polls().length, 1, 'polling');
call.disconnect();
eq(polls().length, 0, 'cleared on call end');
""",
    "poll_stops_on_unmount": f"""
const {{ ctl }} = await start({ON});
await ctl.hold();
eq(polls().length, 1, 'polling');
unmounts.forEach(fn => fn());
eq(polls().length, 0, 'cleared on unmount');
""",
    "poll_stops_on_resume": f"""
const {{ ctl }} = await start({ON});
await ctl.hold();
await ctl.hold();
eq(polls().length, 1, 'never two polls');
await ctl.resume();
eq(polls().length, 0, 'cleared on resume');
""",
    "hung_poll_times_out_after_5s": f"""
const {{ ctl }} = await start({ON});
await ctl.hold();
hangState = true;
polls()[0].fn();  // never answers; not awaited
await flush();
eq(calls.filter(c => c[0] === 'state').length, 1, 'one request in flight');
await tick();
eq(calls.filter(c => c[0] === 'state').length, 1, 'no second request while in flight');
fire(5000);
await flush();
hangState = false;
stateReplies = [{{ state: 'held', ringing_agent_ids: [], team_id: null, last_transfer: null }}];
await tick();
eq(calls.filter(c => c[0] === 'state').length, 2, 'asked again after the timeout');
eq(ctl.held.value, true, 'still held');
""",
    "hung_poll_does_not_carry_past_a_stop": f"""
const {{ ctl }} = await start({ON});
await ctl.hold();
hangState = true;
polls()[0].fn();  // never answers; not awaited
await flush();
await ctl.resume();  // stops the poll
hangState = false;
await ctl.hold();    // a new poll
stateReplies = [{{ state: 'held', ringing_agent_ids: [], team_id: null, last_transfer: null }}];
await tick();
eq(calls.filter(c => c[0] === 'state').length, 2, 'the new poll is not blocked');
""",
    "poll_failure_keeps_polling": f"""
const {{ ctl }} = await start({ON});
await ctl.hold();
stateReplies = [];
await tick();
eq(polls().length, 1, 'a missed poll is retried next tick');
eq(ctl.held.value, true, 'state untouched');
""",
    "escalate_shows_detail_then_success": f"""
const {{ ctl }} = await start({ON});
escalateError = Object.assign(new Error('x'), {{ status: 409, detail: 'No conversation is linked to this call' }});
eq(await ctl.escalateCallback({{ targetTeamId: 7, name: 'L2 Support' }}, 'r'), false, 'failed');
eq(ctl.error.value, 'No conversation is linked to this call', 'backend detail shown');
escalateError = Object.assign(new Error('x'), {{ status: 422, detail: [{{ msg: 'bad' }}] }});
await ctl.escalateCallback({{ targetTeamId: 7, name: 'L2 Support' }}, 'r');
eq(ctl.error.value, 'That did not work. Please try again.', 'non-text detail -> generic');
escalateError = null;
eq(await ctl.escalateCallback({{ targetAgentId: 4, name: 'Daniel' }}, 'refund'), true, 'ok');
eq(ctl.error.value, '', 'error cleared');
eq(ctl.notice.value, 'Escalated to Daniel for a callback', 'success copy');
eq(calls.filter(c => c[0] === 'escalate').at(-1), ['escalate', SID, {{ targetAgentId: 4 }}, 'refund'], 'args');
eq(polls().length, 0, 'escalate never polls');
eq([ctl.held.value, ctl.transferring.value], [false, false], 'call untouched');
""",
}


@needs_node
@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_softphone_scenario(tree, tmp_path, name):
    src = _strip_imports((tree / SP).read_text())
    script = (
        _SP_STUBS
        + src
        + _SP_START
        + "(async () => {\n"
        + textwrap.dedent(SCENARIOS[name])
        + "\nconsole.log('ok');\n})().catch(e => { console.error(e); process.exit(1); });\n"
    )
    assert _run_node(tmp_path, f"{name}.mjs", script).strip() == "ok"

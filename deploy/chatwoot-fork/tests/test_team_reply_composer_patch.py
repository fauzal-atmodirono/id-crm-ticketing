"""Fork patch 0120: the "Reply to dealer & team" composer mode.

Four files are created by the patch (rebuilt here from the patch alone) and
two upstream ones are edited (ReplyTopPanel.vue, ReplyBox.vue); those are
checked from the hunk text and, when the Chatwoot reference checkout is on
this machine, against the rebuilt chain state. The script blocks run under
node with Vue and the imports stubbed: that proves the logic, not the
template compile (only Cloud Build's vite build does that).
"""
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

import _patch_chain

FORK = Path(__file__).resolve().parent.parent
PATCHES = FORK / "patches"
P0120 = PATCHES / "0120-team-reply-composer.patch"
API = "app/javascript/dashboard/api/protonTeamReply.js"
COMPOSABLE = "app/javascript/dashboard/composables/useProtonTeamReply.js"
TOGGLE = "app/javascript/dashboard/components-next/teamReply/ProtonReplyModeToggle.vue"
PANEL = "app/javascript/dashboard/components-next/teamReply/ProtonTeamReplyPanel.vue"
TOP = "app/javascript/dashboard/components/widgets/WootWriter/ReplyTopPanel.vue"
BOX = "app/javascript/dashboard/components/widgets/conversation/ReplyBox.vue"
NEW_FILES = (API, COMPOSABLE, TOGGLE, PANEL)
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not installed")

# Every import the new files may use (upstream ones checked against v4.15.1;
# protonAdmin.js is fork-created by 0025 and exports adminRequest).
ALLOWED_IMPORTS = {
    "vue",
    "dashboard/composables",
    "dashboard/components-next/button/Button.vue",
    "dashboard/api/protonAdmin",
    "dashboard/api/protonTeamReply",
    "dashboard/composables/useProtonTeamReply",
}


def _patch() -> str:
    return P0120.read_text()


def _section(path: str) -> str:
    text = _patch()
    start = text.index(f"diff --git a/{path} b/{path}")
    nxt = text.find("\ndiff --git ", start + 1)
    return text[start : nxt if nxt != -1 else len(text)]


def _body(path: str) -> list[str]:
    """The hunk lines of one file's section (no headers)."""
    return [
        ln
        for ln in _section(path).splitlines()
        if ln[:1] in (" ", "+", "-") and not ln.startswith(("+++", "---"))
    ]


@pytest.fixture(scope="module")
def tree():
    d = Path(tempfile.mkdtemp())
    subprocess.run(["git", "init", "-q", str(d)], check=True)
    subprocess.run(
        ["git", "apply", *[f"--include={f}" for f in NEW_FILES], str(P0120)],
        cwd=d,
        check=True,
    )
    yield d
    shutil.rmtree(d, ignore_errors=True)


def _script(src: str) -> str:
    return src.split("<script setup>", 1)[1].split("</script>", 1)[0]


def _template(src: str) -> str:
    start = src.index("<template>")
    end = src.rindex("</template>") + len("</template>")
    return src[start:end]


# --- static shape ----------------------------------------------------------


def test_patch_header():
    head = _patch().split("\ndiff --git ", 1)[0]
    assert head.startswith("From: Proton CRM <noreply@proton.local>\n")
    assert "\nSubject: [PATCH] " in head


def test_patch_touches_exactly_the_six_files():
    files = sorted(
        ln.split(" b/", 1)[1] for ln in _patch().splitlines() if ln.startswith("diff --git ")
    )
    assert files == sorted([*NEW_FILES, TOP, BOX])


def test_mode_label_present(tree):
    tpl = _template((tree / TOGGLE).read_text()) + _script((tree / TOGGLE).read_text())
    labels = re.findall(r"label: '([^']+)'", tpl)
    assert labels == ["Reply", "Reply to dealer & team", "Private note"]


def test_toggle_shape(tree):
    src = (tree / TOGGLE).read_text()
    tpl = _template(src)
    assert 'type="button"' in tpl
    assert ":aria-pressed=" in tpl
    assert "defineEmits(['setMode'])" in src
    for key in ("'reply'", "'team'", "'note'"):
        assert key in src
    # only "Reply" is tied to the closed reply window; the team mode is email.
    assert re.search(r"key: 'reply',\s*label: 'Reply',\s*disabled: props\.disabled \|\| props\.isReplyRestricted", src)
    assert "label: 'Reply to dealer & team', disabled: props.disabled }" in src
    assert "label: 'Private note', disabled: props.disabled }" in src


def test_send_reply_is_blocked_in_team_mode():
    body = _body(BOX)
    added = [ln[1:] for ln in body if ln.startswith("+")]
    i = next(
        i for i, ln in enumerate(body) if ln[1:].strip() == "if (this.protonTeamReply.state.active) return;"
    )
    assert body[i].startswith("+")
    assert body[i - 1][1:].strip() == "async onSendReply() {"
    assert "      this.protonTeamReply.deactivate();" in added
    j = next(i for i, ln in enumerate(body) if "this.protonTeamReply.deactivate();" in ln)
    assert body[j - 1][1:].strip().startswith("setReplyMode(mode = REPLY_EDITOR_MODES.REPLY)")
    assert '    <template v-if="!protonTeamReply.state.active">' in added
    assert "    </template>" in added
    open_i = next(i for i, ln in enumerate(body) if "<template v-if=\"!protonTeamReply.state.active\">" in ln)
    close_i = next(i for i, ln in enumerate(body) if ln == "+    </template>")
    assert body[open_i - 1][1:].strip() == "/>"
    assert body[open_i - 2][1:].strip() == ':conversation-id="conversationIdByRoute"'
    assert body[close_i - 1][1:].strip() == "</Transition>"
    assert body[close_i + 1][1:].strip() == ""
    assert body[close_i + 2][1:].strip().startswith("<WhatsappTemplates")
    panel_i = next(i for i, ln in enumerate(body) if "<ProtonTeamReplyPanel" in ln)
    assert panel_i < open_i


def test_editor_and_bottom_panel_sit_inside_the_wrapper():
    """Against the real chain state: every sibling between the panel and the
    ReplyBottomPanel (inclusive) is inside the v-if wrapper."""
    root = _patch_chain.rebuild([BOX], P0120.name)
    if root is None:
        pytest.skip("Chatwoot reference checkout not available")
    try:
        subprocess.run(
            ["git", "apply", f"--include={BOX}", str(P0120)], cwd=root, check=True
        )
        lines = (root / BOX).read_text().splitlines()
        tpl = lines[lines.index("<template>") :]
        wrapper = next(i for i, ln in enumerate(tpl) if "<template v-if=\"!protonTeamReply.state.active\">" in ln)
        end = next(i for i, ln in enumerate(tpl) if ln == "    </template>" and i > wrapper)
        inside = "\n".join(tpl[wrapper:end])
        for needle in ("<ReplyBottomPanel", "<WootMessageEditor", "<ArticleSearchPopover"):
            assert needle in inside, needle
        outside = "\n".join(tpl[:wrapper] + tpl[end:])
        for needle in ("<ReplyBottomPanel", "<WootMessageEditor"):
            assert needle not in outside, needle
        assert "<ReplyTopPanel" in "\n".join(tpl[:wrapper])
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_top_panel_hunks():
    body = _body(TOP)
    added = [ln[1:] for ln in body if ln.startswith("+")]
    assert "const protonTeamReply = useProtonTeamReply();" in "\n".join(added)
    assert "protonTeamReply.load(id)," in "\n".join(added)
    assert "{ immediate: true }" in "\n".join(added)
    assert '      v-if="protonTeamReply.state.available"' in added
    assert '      @set-mode="onProtonMode"' in added
    assert "      v-else" in added
    i = next(i for i, ln in enumerate(body) if ln == "+      v-else")
    assert body[i - 1][1:].strip() == "<EditorModeToggle"
    assert body[i - 1].startswith(" ")
    text = "\n".join(added)
    assert "protonTeamReply.activate();" in text
    assert "protonTeamReply.deactivate();" in text
    assert "REPLY_EDITOR_MODES.NOTE" in text and "REPLY_EDITOR_MODES.REPLY" in text


def test_hunks_only_add_lines():
    """No line of an upstream file is removed or rewritten (the v-else goes on
    its own added line, so even the one allowed exception is not needed)."""
    for path in (BOX, TOP):
        removed = [ln for ln in _body(path) if ln.startswith("-")]
        assert removed == [], path


def test_panel_never_calls_chatwoot_send(tree):
    for path in NEW_FILES:
        src = (tree / path).read_text()
        assert "sendMessage" not in src, path
        assert "conversations/" not in src, path
        assert "messages/" not in src, path
        assert "/api/v1/" not in src, path
        assert "$store" not in src and "useStore" not in src and "dispatch(" not in src, path
    panel = (tree / PANEL).read_text()
    assert len(re.findall(r"sendTeamReply\(", panel)) == 1
    assert "import { sendTeamReply } from 'dashboard/api/protonTeamReply';" in panel


def test_no_v_html():
    added = [ln for ln in _patch().splitlines() if ln.startswith("+")]
    assert added
    assert not [ln for ln in added if "v-html" in ln or "innerHTML" in ln]


def test_imports_are_known(tree):
    for path in (COMPOSABLE, API, PANEL, TOGGLE):
        src = (tree / path).read_text()
        found = set(re.findall(r"^import [\s\S]*? from '([^']+)';", src, flags=re.M))
        assert found or path == TOGGLE, path
        assert found <= ALLOWED_IMPORTS | {"vue"}, (path, found - ALLOWED_IMPORTS)
    top_added = [ln[1:] for ln in _body(TOP) if ln.startswith("+import")]
    assert top_added == [
        "import ProtonReplyModeToggle from 'dashboard/components-next/teamReply/ProtonReplyModeToggle.vue';",
        "import { useProtonTeamReply } from 'dashboard/composables/useProtonTeamReply';",
    ]
    box_added = [ln[1:] for ln in _body(BOX) if ln.startswith("+import")]
    assert box_added == [
        "import ProtonTeamReplyPanel from 'dashboard/components-next/teamReply/ProtonTeamReplyPanel.vue';",
        "import { useProtonTeamReply } from 'dashboard/composables/useProtonTeamReply';",
    ]


def test_protonadmin_is_created_by_an_earlier_patch():
    creators = [
        p.name
        for p in sorted(PATCHES.glob("*.patch"))
        if p.name < P0120.name
        and re.search(
            r"diff --git a/app/javascript/dashboard/api/protonAdmin.js .*\nnew file mode",
            p.read_text(),
        )
    ]
    assert creators == ["0025-sla-policies-admin.patch"]


def test_panel_copy(tree):
    src = (tree / PANEL).read_text()
    for text in (
        'maxlength="5000"',
        "Include case history",
        "Dealers must reply all so everyone keeps the same history. Nothing here is sent to the customer.",
        'label="Send to dealer & team"',
        "+ Add",
        "Sent to dealer & team. Added to case #",
        "{{ subject }}",
    ):
        assert text in src, text
    assert "const includeHistory = ref(true);" in src


def test_every_button_is_type_button(tree):
    for path in (PANEL, TOGGLE):
        tpl = _template((tree / path).read_text())
        tags = re.findall(r"<(?:button|NextButton)\b[^>]*>", tpl)
        assert tags
        for tag in tags:
            assert 'type="button"' in tag, (path, tag)


@needs_node
def test_js_parses(tree, tmp_path):
    (tmp_path / "a.mjs").write_text((tree / API).read_text())
    (tmp_path / "b.mjs").write_text((tree / COMPOSABLE).read_text().replace("from 'vue'", "from 'node:fs'"))
    (tmp_path / "c.mjs").write_text(_script((tree / PANEL).read_text()))
    (tmp_path / "d.mjs").write_text(_script((tree / TOGGLE).read_text()))
    for f in ("a.mjs", "c.mjs", "d.mjs"):
        subprocess.run([NODE, "--check", str(tmp_path / f)], check=True)


# --- under node: imports stripped, Vue stubbed ------------------------------


def _strip_imports(src: str) -> str:
    src = re.sub(r"^import[\s\S]*?from '[^']+';\n", "", src, flags=re.M)
    return re.sub(r"^export ", "", src, flags=re.M)


def _run_node(tmp_path: Path, name: str, script: str) -> dict:
    path = tmp_path / name
    path.write_text(script)
    r = subprocess.run(
        [NODE, str(path)],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert r.returncode == 0, r.stderr + r.stdout
    return json.loads(r.stdout.strip().splitlines()[-1])


_COMPOSABLE_PRELUDE = """
const reactive = o => o;
const calls = [];
const pending = {};
const fetchTeamReplyRecipients = id => new Promise((resolve, reject) => {
  calls.push(id);
  (pending[id] ||= []).push({ resolve, reject });
});
"""


@needs_node
def test_late_answer_for_previous_conversation_is_dropped(tree, tmp_path):
    script = (
        _COMPOSABLE_PRELUDE
        + _strip_imports((tree / COMPOSABLE).read_text())
        + """
(async () => {
  const { state, load, activate } = useProtonTeamReply();
  const first = load(1);
  const second = load(2);
  pending[2][0].resolve({ case_no: '2' });
  await second;
  pending[1][0].resolve({ case_no: '1' });
  await first;
  console.log(JSON.stringify({ conversationId: state.conversationId, available: state.available, data: state.data }));
})();
"""
    )
    out = _run_node(tmp_path, "late.mjs", script)
    assert out == {"conversationId": 2, "available": True, "data": {"case_no": "2"}}


@needs_node
def test_late_failure_for_previous_conversation_is_dropped(tree, tmp_path):
    script = (
        _COMPOSABLE_PRELUDE
        + _strip_imports((tree / COMPOSABLE).read_text())
        + """
(async () => {
  const { state, load } = useProtonTeamReply();
  const first = load(1);
  const second = load(2);
  pending[2][0].resolve({ case_no: '2' });
  await second;
  pending[1][0].reject(new Error('404'));
  await first;
  console.log(JSON.stringify({ available: state.available, data: state.data }));
})();
"""
    )
    assert _run_node(tmp_path, "latefail.mjs", script) == {"available": True, "data": {"case_no": "2"}}


@needs_node
def test_error_hides_the_mode(tree, tmp_path):
    script = (
        _COMPOSABLE_PRELUDE
        + _strip_imports((tree / COMPOSABLE).read_text())
        + """
(async () => {
  const { state, load, activate, deactivate } = useProtonTeamReply();
  const log = [];
  activate();
  log.push(['before load', state.active]);
  const p = load(7);
  pending[7][0].resolve({ case_no: '7' });
  await p;
  log.push(['loaded', state.available, state.active]);
  activate();
  log.push(['activated', state.active]);
  // a conversation change leaves the team mode before the answer arrives
  const q = load(8);
  log.push(['switched', state.active, state.available, state.data]);
  pending[8][0].reject(Object.assign(new Error('403'), { status: 403 }));
  await q;
  log.push(['error', state.available, state.active, state.data]);
  activate();
  log.push(['activate after error', state.active]);
  // same conversation reloaded after a success keeps the mode on
  const r = load(9); pending[9][0].resolve({ case_no: '9' }); await r;
  activate();
  const s = load(9); pending[9][1].resolve({ case_no: '9' }); await s;
  log.push(['same conversation', state.active]);
  deactivate();
  log.push(['deactivated', state.active]);
  console.log(JSON.stringify(log));
})();
"""
    )
    path = tmp_path / "err.mjs"
    path.write_text(script)
    r = subprocess.run([NODE, str(path)], capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
    assert r.returncode == 0, r.stderr
    log = json.loads(r.stdout.strip().splitlines()[-1])
    assert log == [
        ["before load", False],
        ["loaded", True, False],
        ["activated", True],
        ["switched", False, False, None],
        ["error", False, False, None],
        ["activate after error", False],
        ["same conversation", True],
        ["deactivated", False],
    ]


_ALLOWED = [
    {"email": "pj@dealer.example", "name": "Petaling Jaya", "kind": "dealer"},
    {"email": "pic@proton.example", "name": "Aftersales PIC", "kind": "pic"},
    {"email": "komang@proton.example", "name": "Komang", "kind": "staff"},
    {"email": "yuda@proton.example", "name": "Yuda", "kind": "staff"},
]
_DATA = {
    "case_no": "335",
    "subject": "Re: Brake noise [Case #335]",
    "suggested_to": [_ALLOWED[0]],
    "suggested_cc": [_ALLOWED[1]],
    "allowed": _ALLOWED,
}


def _panel(tmp_path: Path, tree: Path, name: str, body: str) -> dict:
    script = (
        "const ref = v => ({ value: v });\n"
        "const computed = fn => ({ get value() { return fn(); } });\n"
        "const watch = () => {};\n"
        "const alerts = [];\n"
        "const useAlert = m => alerts.push(m);\n"
        f"const __state = {json.dumps({'data': _DATA})};\n"
        "const useProtonTeamReply = () => ({ state: __state });\n"
        "const defineProps = () => ({ conversationId: 335 });\n"
        "let exposed;\n"
        "const defineExpose = x => { exposed = x; };\n"
        "const sent = [];\n"
        "let reply = async () => ({ sent: true });\n"
        "const sendTeamReply = (id, body) => { sent.push([id, body]); return reply(); };\n"
        + _strip_imports(_script((tree / PANEL).read_text()))
        + f"\n(async () => {{ const out = {{}};\n{body}\nconsole.log(JSON.stringify(out)); }})();\n"
    )
    return _run_node(tmp_path, name, script)


@needs_node
def test_picker_offers_only_allowed(tree, tmp_path):
    out = _panel(
        tmp_path,
        tree,
        "picker.mjs",
        """
  const { add, remove, to, cc, options, query, message, send } = exposed;
  const emails = () => options.value.map(r => r.email);
  out.initial = emails();                       // chosen ones are not offered
  query.value = 'KOMANG';
  out.byName = emails();
  query.value = 'proton.example';
  out.byEmail = emails();
  query.value = 'nobody@evil.example';
  out.stranger = emails();
  query.value = '';
  add('to', { email: 'nobody@evil.example', name: 'Nobody' });   // not in allowed: ignored
  add('cc', { email: 'pj@dealer.example', name: 'PJ' });          // already chosen: ignored
  add('cc', _ALLOWED_KOMANG);
  add('to', _ALLOWED_YUDA);
  out.to = to.value.map(r => r.email);
  out.cc = cc.value.map(r => r.email);
  remove('to', 'yuda@proton.example');
  message.value = 'Please confirm the ETA.';
  await send();
  out.sent = sent;
""".replace("_ALLOWED_KOMANG", json.dumps(_ALLOWED[2])).replace("_ALLOWED_YUDA", json.dumps(_ALLOWED[3])),
    )
    assert out["initial"] == ["komang@proton.example", "yuda@proton.example"]
    assert out["byName"] == ["komang@proton.example"]
    assert out["byEmail"] == ["komang@proton.example", "yuda@proton.example"]
    assert out["stranger"] == []
    assert out["to"] == ["pj@dealer.example", "yuda@proton.example"]
    assert out["cc"] == ["pic@proton.example", "komang@proton.example"]
    assert out["sent"] == [
        [
            335,
            {
                "to": ["pj@dealer.example"],
                "cc": ["pic@proton.example", "komang@proton.example"],
                "message": "Please confirm the ETA.",
                "includeHistory": True,
            },
        ]
    ]


@needs_node
def test_double_click_sends_once(tree, tmp_path):
    out = _panel(
        tmp_path,
        tree,
        "double.mjs",
        """
  const { message, send, sending } = exposed;
  message.value = 'hello';
  const a = send();
  const b = send();            // same tick: sending was set before the first await
  out.sendingDuring = sending.value;
  await Promise.all([a, b]);
  out.calls = sent.length;
  out.sendingAfter = sending.value;
  out.cleared = message.value;
  out.alerts = alerts;
""",
    )
    assert out["calls"] == 1
    assert out["sendingDuring"] is True and out["sendingAfter"] is False
    assert out["cleared"] == ""
    assert out["alerts"] == ["Sent to dealer & team. Added to case #335 as a note."]


@needs_node
def test_send_needs_a_recipient_and_a_message_and_shows_the_error(tree, tmp_path):
    out = _panel(
        tmp_path,
        tree,
        "guards.mjs",
        """
  const { message, send, to, remove } = exposed;
  await send();                                   // blank message
  message.value = '   ';
  await send();                                   // whitespace only
  message.value = 'hi';
  remove('to', 'pj@dealer.example');
  await send();                                   // no To chip
  out.blocked = sent.length;
  exposed.add('to', _PJ);
  reply = async () => { throw Object.assign(new Error('422: Not an Escalation Routing contact'), { status: 422 }); };
  await send();
  out.attempts = sent.length;
  out.keptMessage = message.value;
  out.to = to.value.map(r => r.email);
  out.alerts = alerts.length;
  out.error = exposed.error.value;
""".replace("_PJ", json.dumps(_ALLOWED[0])),
    )
    assert out["error"] == "422: Not an Escalation Routing contact"
    assert out["blocked"] == 0
    assert out["attempts"] == 1
    assert out["keptMessage"] == "hi"
    assert out["to"] == ["pj@dealer.example"]
    assert out["alerts"] == 0

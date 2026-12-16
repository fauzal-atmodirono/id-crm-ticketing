"""Fork patch 0110: the Escalate button and dialog in the conversation header.

The button probes the backend's GET /escalation/dialog/:id
(features/chat/escalate_dialog_router.py) and renders nothing on any error,
so ESCALATE_DIALOG_ENABLED (404 when off) and cases.manage (403) are the only
switches. The dialog picks departments and dealers, shows who was already
notified (never emailed again) and who will be emailed now, and POSTs one
round.

Three of the four files are created by this patch, so the tree is rebuilt
from the patch alone; ConversationHeader.vue is pristine upstream (no earlier
patch touches it) and is checked from the hunk text. The script blocks run
under node with Vue and the imports stubbed, which proves the logic but not
the template compile: only Cloud Build's vite build does that.
"""
import json
import re
import shutil
import subprocess
import tempfile
from html.parser import HTMLParser
from pathlib import Path

import pytest

FORK = Path(__file__).resolve().parent.parent
PATCHES = FORK / "patches"
P0110 = PATCHES / "0110-escalate-dialog.patch"
API = "app/javascript/dashboard/api/protonEscalation.js"
BUTTON = "app/javascript/dashboard/components-next/escalation/ProtonEscalateButton.vue"
DIALOG = "app/javascript/dashboard/components-next/escalation/ProtonEscalateDialog.vue"
HEADER = "app/javascript/dashboard/components/widgets/conversation/ConversationHeader.vue"
NEW_FILES = (API, BUTTON, DIALOG)
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not installed")

# Every import the new files may use. The upstream ones were checked against
# the v4.15.1 checkout (components-next/dialog/Dialog.vue,
# components-next/button/Button.vue, composables/index.js's useAlert);
# protonAdmin.js is fork-created (0025) and exports adminRequest.
ALLOWED_IMPORTS = {
    "vue",
    "dashboard/composables",
    "dashboard/components-next/dialog/Dialog.vue",
    "dashboard/components-next/button/Button.vue",
    "dashboard/api/protonAdmin",
    "dashboard/api/protonEscalation",
    "./ProtonEscalateDialog.vue",
}


def _patch() -> str:
    return P0110.read_text()


def _section(path: str) -> str:
    """The patch's diff section for one file."""
    text = _patch()
    start = text.index(f"diff --git a/{path} b/{path}")
    nxt = text.find("\ndiff --git ", start + 1)
    return text[start : nxt if nxt != -1 else len(text)]


@pytest.fixture(scope="module")
def tree():
    d = Path(tempfile.mkdtemp())
    subprocess.run(["git", "init", "-q", str(d)], check=True)
    subprocess.run(
        ["git", "apply", *[f"--include={f}" for f in NEW_FILES], str(P0110)],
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


def test_patch_touches_exactly_the_four_files():
    files = sorted(
        ln.split(" b/", 1)[1] for ln in _patch().splitlines() if ln.startswith("diff --git ")
    )
    assert files == sorted([*NEW_FILES, HEADER])


def test_three_files_are_new_and_the_header_is_edited():
    for path in NEW_FILES:
        assert "\nnew file mode 100644\n" in _section(path), path
    assert "new file mode" not in _section(HEADER)


def test_api_exports_and_path(tree):
    src = (tree / API).read_text()
    assert "export function fetchEscalationDialog(" in src
    assert "export function submitEscalation(" in src
    assert "export function warnIfMisrouted(" in src
    assert "/escalation/dialog/" in src
    assert "import { adminRequest } from 'dashboard/api/protonAdmin';" in src


def test_header_adds_the_button_right_before_more_actions():
    lines = _section(HEADER).splitlines()
    body = [ln for ln in lines if ln[:1] in (" ", "+", "-") and not ln.startswith(("+++", "---"))]
    assert not [ln for ln in body if ln.startswith("-")], "the header hunk only adds lines"
    added = [i for i, ln in enumerate(body) if ln.startswith("+") and "<ProtonEscalateButton" in ln]
    assert len(added) == 1
    nxt = body[added[0] + 1]
    assert nxt.startswith(" ") and nxt.strip().startswith("<MoreActions")
    assert body[added[0]][1:].strip() == '<ProtonEscalateButton :conversation-id="currentChat.id" />'
    assert (
        "+import ProtonEscalateButton from "
        "'dashboard/components-next/escalation/ProtonEscalateButton.vue';"
    ) in body


def test_no_v_html_anywhere():
    added = [ln for ln in _patch().splitlines() if ln.startswith("+")]
    assert added
    assert not [ln for ln in added if "v-html" in ln]


def test_imports_are_known(tree):
    for path in NEW_FILES:
        src = (tree / path).read_text()
        found = set(re.findall(r"^import [\s\S]*? from '([^']+)';", src, flags=re.M))
        assert found, path
        assert found <= ALLOWED_IMPORTS, (path, found - ALLOWED_IMPORTS)


def test_protonadmin_is_created_by_an_earlier_patch():
    creators = [
        p.name
        for p in sorted(PATCHES.glob("*.patch"))
        if p.name < P0110.name
        and re.search(
            r"diff --git a/app/javascript/dashboard/api/protonAdmin.js .*\nnew file mode",
            p.read_text(),
        )
    ]
    assert creators == ["0025-sla-policies-admin.patch"]


def test_dialog_copy(tree):
    src = (tree / DIALOG).read_text()
    for text in (
        "aria-pressed",
        'maxlength="2000"',
        "Send to",
        "Already notified, won't be emailed again",
        "Will be emailed now",
        "AI suggests",
        "Customer's dealer",
        "No dealer matches “{{ query.trim() }}”.",
        "Message to the dealer and PIC",
        "`Attach ${noun} (${parts.join('; ')})`",
        '"the customer\'s photo"',
        "also gets a short update that the case was escalated.",
        "Escalate case #",
        "Add people to case #",
        "Not sent to: ",
        "Try again.",
        "Escalation sent to ",
        "Pick a department or dealer that hasn't been notified yet.",
        "import Dialog from 'dashboard/components-next/dialog/Dialog.vue';",
        "import { useAlert } from 'dashboard/composables';",
    ):
        assert text in src, text


def test_every_dialog_button_is_type_button(tree):
    """The Dialog wraps its slot in a <form @submit>: a button without
    type="button" would submit it (and Enter in the search box must not
    escalate)."""
    tpl = _template((tree / DIALOG).read_text())
    tags = re.findall(r"<(?:button|NextButton)\b[^>]*>", tpl)
    assert tags
    for tag in tags:
        assert 'type="button"' in tag, tag


def test_button_shape(tree):
    src = (tree / BUTTON).read_text()
    for text in (
        "i-lucide-arrow-up-right",
        "'Escalated'",
        "'Escalate'",
        "fetchEscalationDialog(",
        "warnIfMisrouted(err);",
        "onMounted(",
        "watch(",
        "props.conversationId",
        '<ProtonEscalateDialog',
        '@refresh="load({ refresh: true })"',
        'v-if="state"',
    ):
        assert text in src, text


class _Balance(HTMLParser):
    VOID = {"input", "br", "img", "hr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        """`<NextButton ... />`, `<input ... />`: opens and closes itself."""

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            self.errors.append(f"</{tag}> closes {self.stack[-1:] or 'nothing'}")
            return
        self.stack.pop()


@pytest.mark.parametrize("path", [BUTTON, DIALOG])
def test_template_tags_balance(tree, path):
    parser = _Balance()
    parser.feed(_template((tree / path).read_text()))
    parser.close()
    assert parser.errors == []
    assert parser.stack == []


@needs_node
def test_js_parses(tree, tmp_path):
    (tmp_path / "a.mjs").write_text((tree / API).read_text())
    (tmp_path / "b.mjs").write_text(_script((tree / BUTTON).read_text()))
    (tmp_path / "c.mjs").write_text(_script((tree / DIALOG).read_text()))
    for f in ("a.mjs", "b.mjs", "c.mjs"):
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
        env={"TZ": "Asia/Kuala_Lumpur", "PATH": "/usr/bin:/bin"},
    )
    assert r.returncode == 0, r.stderr + r.stdout
    return json.loads(r.stdout.strip().splitlines()[-1])


_VUE_STUBS = """
const ref = v => ({ value: v });
const computed = fn => ({ get value() { return fn(); } });
const mounted = [];
const watchers = [];
const onMounted = fn => mounted.push(fn);
const watch = (source, cb) => watchers.push([source, cb]);
const emitted = [];
const defineEmits = () => (...args) => emitted.push(args);
const defineExpose = () => {};
const alerts = [];
const useAlert = message => alerts.push(message);
const out = {};
"""


@needs_node
def test_api_request_bodies(tree, tmp_path):
    script = (
        "const sent = [];\n"
        "const adminRequest = async (path, opts) => { sent.push([path, opts ?? null]); return {}; };\n"
        + _strip_imports((tree / API).read_text())
        + """
(async () => {
  await fetchEscalationDialog(335);
  await submitEscalation(335, {
    departments: ['aftersales'], dealers: ['petaling_jaya'],
    message: 'Please call him today', attachFiles: false, notifyCustomer: true,
  });
  await submitEscalation('336', { departments: ['pre_sales'] });
  console.log(JSON.stringify({ sent }));
})();
"""
    )
    sent = _run_node(tmp_path, "api.mjs", script)["sent"]
    assert sent[0][0] == "/escalation/dialog/335"
    assert (sent[0][1] or {}).get("method", "GET") == "GET"
    assert sent[1] == [
        "/escalation/dialog/335",
        {
            "method": "POST",
            "body": {
                "departments": ["aftersales"],
                "dealers": ["petaling_jaya"],
                "message": "Please call him today",
                "attach_files": False,
                "notify_customer": True,
            },
        },
    ]
    # Defaults: nothing picked is an empty list, files attached, customer told.
    assert sent[2][1]["body"] == {
        "departments": ["pre_sales"],
        "dealers": [],
        "message": "",
        "attach_files": True,
        "notify_customer": True,
    }


@needs_node
def test_misrouted_html_answer_warns_once(tree, tmp_path):
    """A vhost that does not route /escalation/dialog/* to the backend gets
    Chatwoot's HTML 404. The button hides on any error, so the only trace is
    one console warning: status and the fix, never the body or a header."""
    script = (
        "const adminRequest = async () => ({});\n"
        "const warns = [];\n"
        "console.warn = (...args) => warns.push(args.map(String).join(' '));\n"
        + _strip_imports((tree / API).read_text())
        + """
const html = Object.assign(new Error('x'), {
  status: 404, detail: '\\n  <!DOCTYPE html><html><body>secret-page</body></html>',
});
const json = Object.assign(new Error('x'), {
  status: 404, detail: '{"detail":"Escalate dialog is disabled"}',
});
const results = [
  warnIfMisrouted(json),
  warnIfMisrouted(new Error('network')),
  warnIfMisrouted(undefined),
  warnIfMisrouted(html),
  warnIfMisrouted(html),
];
console.log(JSON.stringify({ results, warns }));
"""
    )
    out = _run_node(tmp_path, "misroute.mjs", script)
    assert out["results"] == [False, False, False, True, False]
    assert len(out["warns"]) == 1
    warning = out["warns"][0]
    assert "/escalation/dialog/*" in warning and "404" in warning
    assert "<" not in warning and "secret-page" not in warning


_FIRST_STATE = {
    "case_no": "335",
    "customer": {"name": "Ahmad", "vehicle": "Proton X50 · DMO 1101", "channel": "WhatsApp"},
    "departments": [
        {"key": "aftersales", "name": "Aftersales"},
        {"key": "pre_sales", "name": "Pre-sales"},
    ],
    "dealers": [
        {"key": "bangsar", "name": "Bangsar"},
        {"key": "petaling_jaya", "name": "Petaling Jaya"},
        {"key": "shah_alam", "name": "Shah Alam"},
    ],
    "suggested_department": "aftersales",
    "customer_dealer": "petaling_jaya",
    "notified": [],
    "attachments": [{"name": "dashboard.jpg", "size": 1200000}],
    "first_escalation": True,
}


def _dialog(tmp_path, tree, name: str, state: dict, body: str) -> dict:
    """Run the dialog's script with `state` as its prop, then `body`; `body`
    fills `out` and the harness prints it."""
    script = (
        _VUE_STUBS
        + f"const __props = {{ conversationId: 335, state: {json.dumps(state)} }};\n"
        + "const defineProps = () => __props;\n"
        + "const calls = [];\n"
        + "let reply = async () => ({ sent: [], already: [] });\n"
        + "const submitEscalation = (id, opts) => { calls.push([id, opts]); return reply(); };\n"
        + _strip_imports(_script((tree / DIALOG).read_text()))
        + "\nconst dialogLog = [];\n"
        + "dialogRef.value = { open: () => dialogLog.push('open'), close: () => dialogLog.push('close') };\n"
        + "const names = rows => rows.map(r => r.name);\n"
        + f"(async () => {{\n{body}\nconsole.log(JSON.stringify(out));\n}})();\n"
    )
    return _run_node(tmp_path, name, script)


@needs_node
def test_first_escalation_opens_preselected(tree, tmp_path):
    out = _dialog(
        tmp_path,
        tree,
        "first.mjs",
        _FIRST_STATE,
        """
        open();
        out.log = dialogLog;
        out.title = title.value;
        out.subtitle = subtitle.value;
        out.departments = pickedDepartments.value;
        out.dealers = pickedDealers.value;
        out.attach = attachFiles.value;
        out.attachLabel = attachmentLabel.value;
        out.firstRow = dealerRows.value[0];
        out.suggested = departmentChips.value.filter(d => d.suggested).map(d => d.key);
        out.fresh = names(fresh.value);
        out.already = already.value;
        out.confirm = confirmLabel.value;
        out.canSend = canSend.value;
        out.update = showCustomerUpdate.value ? customerUpdateLine.value : null;
        """,
    )
    assert out["log"] == ["open"]
    assert out["title"] == "Escalate case #335"
    assert out["subtitle"] == "Ahmad · Proton X50 · DMO 1101 · WhatsApp"
    assert out["departments"] == ["aftersales"]
    assert out["dealers"] == ["petaling_jaya"]
    assert out["attach"] is True
    assert out["attachLabel"] == "Attach the customer's photo (dashboard.jpg, 1.2 MB)"
    assert out["firstRow"]["key"] == "petaling_jaya"
    assert out["firstRow"]["tag"] == "Customer's dealer"
    assert out["suggested"] == ["aftersales"]
    assert out["fresh"] == ["Aftersales PIC", "Petaling Jaya dealer"]
    assert out["already"] == []
    assert out["confirm"] == "Escalate"
    assert out["canSend"] is True
    assert out["update"] == "Ahmad also gets a short update that the case was escalated."


@needs_node
def test_no_customer_update_line_on_a_phone_case_or_a_later_round(tree, tmp_path):
    phone = {**_FIRST_STATE, "customer": {**_FIRST_STATE["customer"], "channel": "Phone"}}
    out = _dialog(
        tmp_path, tree, "phone.mjs", phone, "open(); out.update = showCustomerUpdate.value;"
    )
    assert out["update"] is False
    later = {**_FIRST_STATE, "first_escalation": False}
    out = _dialog(
        tmp_path, tree, "later.mjs", later, "open(); out.update = showCustomerUpdate.value;"
    )
    assert out["update"] is False


@needs_node
def test_dealer_search_filters_by_name(tree, tmp_path):
    out = _dialog(
        tmp_path,
        tree,
        "search.mjs",
        _FIRST_STATE,
        """
        open();
        query.value = '  PETAL ';
        out.petal = names(dealerRows.value);
        out.petalEmpty = noDealerMatch.value;
        query.value = 'alam';
        out.alam = names(dealerRows.value);
        query.value = 'xyz';
        out.none = names(dealerRows.value);
        out.noneEmpty = noDealerMatch.value;
        // A picked dealer the search hides is still emailed.
        out.fresh = names(fresh.value);
        """,
    )
    assert out["petal"] == ["Petaling Jaya"]
    assert out["petalEmpty"] is False
    assert out["alam"] == ["Shah Alam"]
    assert out["none"] == []
    assert out["noneEmpty"] is True
    assert out["fresh"] == ["Aftersales PIC", "Petaling Jaya dealer"]


@needs_node
def test_add_people_round(tree, tmp_path):
    state = {
        **_FIRST_STATE,
        "suggested_department": "aftersales",
        "first_escalation": False,
        "notified": [
            {"key": "dept:aftersales", "name": "Aftersales PIC", "at": "2026-01-05T01:12:00+00:00"},
            {"key": "dealer:petaling_jaya", "name": "Petaling Jaya dealer", "at": "__TODAY__"},
        ],
    }
    out = _dialog(
        tmp_path,
        tree,
        "add.mjs",
        state,
        """
        const today = new Date();
        today.setHours(9, 12, 0, 0);
        props.state.notified[1].at = today.toISOString();
        open();
        out.title = title.value;
        out.departments = pickedDepartments.value;
        out.dealers = pickedDealers.value;
        out.attach = attachFiles.value;
        out.confirm0 = confirmLabel.value;
        out.canSend0 = canSend.value;
        out.already = already.value.map(r => [r.name, r.at]);
        const chip = departmentChips.value.find(d => d.key === 'aftersales');
        out.chip = { on: chip.on, locked: chip.locked, suggested: chip.suggested };
        toggleDepartment(chip);
        out.afterLockedToggle = pickedDepartments.value;
        const row = dealerRows.value.find(d => d.key === 'petaling_jaya');
        out.row = { on: row.on, locked: row.locked, tag: row.tag };
        toggleDealer(row);
        out.afterLockedDealer = pickedDealers.value;
        toggleDepartment(departmentChips.value.find(d => d.key === 'pre_sales'));
        out.fresh = names(fresh.value);
        out.confirm1 = confirmLabel.value;
        out.canSend1 = canSend.value;
        toggleDepartment(departmentChips.value.find(d => d.key === 'pre_sales'));
        out.afterUntoggle = pickedDepartments.value;
        """,
    )
    assert out["title"] == "Add people to case #335"
    assert out["departments"] == [] and out["dealers"] == []
    assert out["attach"] is False
    assert out["confirm0"] == "Send to 0 new"
    assert out["canSend0"] is False
    assert out["already"] == [["Aftersales PIC", "5 Jan 09:12"], ["Petaling Jaya dealer", "09:12"]]
    assert out["chip"] == {"on": True, "locked": True, "suggested": False}
    assert out["afterLockedToggle"] == []
    assert out["row"] == {"on": True, "locked": True, "tag": "Notified 09:12"}
    assert out["afterLockedDealer"] == []
    assert out["fresh"] == ["Pre-sales PIC"]
    assert out["confirm1"] == "Send to 1 new"
    assert out["canSend1"] is True
    assert out["afterUntoggle"] == []


@needs_node
def test_submit_success_sends_once_alerts_closes_and_refreshes(tree, tmp_path):
    out = _dialog(
        tmp_path,
        tree,
        "ok.mjs",
        _FIRST_STATE,
        """
        open();
        message.value = '  Please call him today  ';
        let release;
        reply = () => new Promise(resolve => { release = resolve; });
        const first = submit();
        out.sendingWhileInFlight = sending.value;
        out.canSendWhileInFlight = canSend.value;
        const second = submit();  // double click
        release({ sent: [
          { key: 'dept:aftersales', name: 'Aftersales PIC', ok: true },
          { key: 'dealer:petaling_jaya', name: 'Petaling Jaya dealer', ok: true },
        ], already: [] });
        await first; await second;
        out.calls = calls;
        out.alerts = alerts;
        out.emitted = emitted;
        out.log = dialogLog;
        out.error = error.value;
        out.sending = sending.value;
        """,
    )
    assert out["sendingWhileInFlight"] is True
    assert out["canSendWhileInFlight"] is False
    assert out["calls"] == [
        [
            335,
            {
                "departments": ["aftersales"],
                "dealers": ["petaling_jaya"],
                "message": "Please call him today",
                "attachFiles": True,
                "notifyCustomer": True,
            },
        ]
    ]
    assert out["alerts"] == ["Escalation sent to Aftersales PIC and Petaling Jaya dealer."]
    assert out["emitted"] == [["refresh"]]
    assert out["log"] == ["open", "close"]
    assert out["error"] == ""
    assert out["sending"] is False


@needs_node
def test_submit_with_a_failed_leg_keeps_the_dialog_open(tree, tmp_path):
    out = _dialog(
        tmp_path,
        tree,
        "partial.mjs",
        _FIRST_STATE,
        """
        open();
        attachFiles.value = false;
        reply = async () => ({ sent: [
          { key: 'dept:aftersales', name: 'Aftersales PIC', ok: true },
          { key: 'dealer:petaling_jaya', name: 'Petaling Jaya dealer', ok: false },
        ], already: [] });
        await submit();
        out.attachFiles = calls[0][1].attachFiles;
        out.alerts = alerts;
        out.emitted = emitted;
        out.log = dialogLog;
        out.error = error.value;
        out.sending = sending.value;
        """,
    )
    assert out["attachFiles"] is False
    assert out["alerts"] == ["Escalation sent to Aftersales PIC."]
    assert out["emitted"] == [["refresh"]]
    assert out["log"] == ["open"]
    assert out["error"] == "Not sent to: Petaling Jaya dealer. Try again."
    assert out["sending"] is False


@needs_node
def test_a_failure_after_the_agent_closed_the_dialog_is_still_shown(tree, tmp_path):
    """Escape while a round is in flight: the request goes on, and a failed
    leg (or a refused request) is a toast, since the dialog is gone."""
    out = _dialog(
        tmp_path,
        tree,
        "closed.mjs",
        _FIRST_STATE,
        """
        open();
        let release;
        reply = () => new Promise(resolve => { release = resolve; });
        const pending = submit();
        onDialogClosed();
        release({ sent: [
          { key: 'dept:aftersales', name: 'Aftersales PIC', ok: true },
          { key: 'dealer:petaling_jaya', name: 'Petaling Jaya dealer', ok: false },
        ], already: [] });
        await pending;
        out.partial = [...alerts];
        alerts.length = 0;
        open();
        reply = async () => { throw new Error('The Proton backend failed (HTTP 502).'); };
        const refused = submit();
        onDialogClosed();
        await refused;
        out.refused = [...alerts];
        out.error = error.value;
        """,
    )
    assert out["partial"] == [
        "Escalation sent to Aftersales PIC.",
        "Not sent to: Petaling Jaya dealer. Try again.",
    ]
    assert out["refused"] == ["The Proton backend failed (HTTP 502)."]
    assert out["error"] == ""


@needs_node
def test_submit_error_shows_the_backend_reason(tree, tmp_path):
    out = _dialog(
        tmp_path,
        tree,
        "err.mjs",
        _FIRST_STATE,
        """
        open();
        reply = async () => {
          const err = new Error("Nobody to email for dealer 'petaling_jaya'");
          err.status = 422;
          throw err;
        };
        await submit();
        out.alerts = alerts;
        out.emitted = emitted;
        out.log = dialogLog;
        out.error = error.value;
        out.sending = sending.value;
        // Nothing new picked: submit does nothing.
        pickedDepartments.value = []; pickedDealers.value = [];
        await submit();
        out.calls = calls.length;
        """,
    )
    assert out["alerts"] == []
    assert out["emitted"] == []
    assert out["log"] == ["open"]
    assert out["error"] == "Nobody to email for dealer 'petaling_jaya'"
    assert out["sending"] is False
    assert out["calls"] == 1


@needs_node
def test_no_attachment_means_no_checkbox_and_no_files(tree, tmp_path):
    state = {**_FIRST_STATE, "attachments": []}
    out = _dialog(
        tmp_path,
        tree,
        "noatt.mjs",
        state,
        """
        open();
        out.show = attachments.value.length;
        await submit();
        out.attachFiles = calls[0][1].attachFiles;
        """,
    )
    assert out["show"] == 0
    assert out["attachFiles"] is False


def _button(tmp_path, tree, name: str, body: str) -> dict:
    script = (
        _VUE_STUBS
        + "const __props = { conversationId: 1 };\n"
        + "const defineProps = () => __props;\n"
        + "const fetches = [];\n"
        + "const pending = [];\n"
        + "const fetchEscalationDialog = id => { fetches.push(id); "
        + "return new Promise((resolve, reject) => pending.push({ id, resolve, reject })); };\n"
        + "const misrouteChecks = [];\n"
        + "const warnIfMisrouted = err => { misrouteChecks.push(err && err.status); return false; };\n"
        + _strip_imports(_script((tree / BUTTON).read_text()))
        + "\nconst dialogLog = [];\n"
        + "dialogRef.value = { open: () => dialogLog.push('open'), close: () => dialogLog.push('close') };\n"
        + "const tick = () => new Promise(r => setTimeout(r, 0));\n"
        + f"(async () => {{\n{body}\nconsole.log(JSON.stringify(out));\n}})();\n"
    )
    return _run_node(tmp_path, name, script)


@needs_node
def test_button_probes_and_hides_on_any_error(tree, tmp_path):
    out = _button(
        tmp_path,
        tree,
        "btn.mjs",
        """
        mounted.forEach(fn => fn());
        out.fetches = [...fetches];
        out.before = state.value;
        pending[0].resolve({ case_no: '1', notified: [] });
        await tick();
        out.label = label.value;
        // Conversation 2: flag off (404) -> nothing rendered.
        props.conversationId = 2;
        watchers[0][1](2, 1);
        out.closedOnSwitch = [...dialogLog];
        out.during = state.value;
        const e = new Error('off'); e.status = 404;
        pending[1].reject(e);
        await tick();
        out.off = state.value;
        // Conversation 3 already escalated.
        props.conversationId = 3;
        watchers[0][1](3, 2);
        pending[2].resolve({ case_no: '3', notified: [{ key: 'dept:aftersales' }] });
        await tick();
        out.label3 = label.value;
        out.watchSource = watchers[0][0]();
        out.misrouteChecks = misrouteChecks;
        """,
    )
    # Every GET failure goes past the misroute check (it decides whether
    # the answer was Chatwoot's HTML); the button still hides.
    assert out["misrouteChecks"] == [404]
    assert out["fetches"] == [1]
    assert out["before"] is None
    assert out["label"] == "Escalate"
    assert out["closedOnSwitch"] == ["close"]
    assert out["during"] is None
    assert out["off"] is None
    assert out["label3"] == "Escalated"
    assert out["watchSource"] == 3


@needs_node
def test_button_ignores_a_stale_answer(tree, tmp_path):
    out = _button(
        tmp_path,
        tree,
        "stale.mjs",
        """
        mounted.forEach(fn => fn());
        props.conversationId = 2;
        watchers[0][1](2, 1);
        pending[1].resolve({ case_no: '2', notified: [] });
        await tick();
        pending[0].resolve({ case_no: '1', notified: [] });
        await tick();
        out.case = state.value.case_no;
        """,
    )
    assert out["case"] == "2"


@needs_node
def test_button_refresh_keeps_state_on_error_and_open_refetches(tree, tmp_path):
    out = _button(
        tmp_path,
        tree,
        "refresh.mjs",
        """
        mounted.forEach(fn => fn());
        pending[0].resolve({ case_no: '1', notified: [] });
        await tick();
        openDialog();
        out.log = [...dialogLog];
        out.fetches = [...fetches];
        pending[1].resolve({ case_no: '1', notified: [{ key: 'dept:aftersales' }] });
        await tick();
        out.label = label.value;
        load({ refresh: true });
        out.kept = state.value && state.value.case_no;
        const bad = new Error('502'); bad.status = 502;
        pending[2].reject(bad);
        await tick();
        out.afterError = state.value && state.value.case_no;
        out.misrouteChecks = misrouteChecks;
        """,
    )
    assert out["misrouteChecks"] == [502]
    assert out["log"] == ["open"]
    assert out["fetches"] == [1, 1]
    assert out["label"] == "Escalated"
    assert out["kept"] == "1"
    assert out["afterError"] == "1"

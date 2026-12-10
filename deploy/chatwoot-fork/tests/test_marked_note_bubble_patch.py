"""Fork patch 0121: marked case notes render as purple notes.

The helper and the bubble are created by the patch (rebuilt here from the
patch alone); Message.vue is upstream + 0095, checked from the hunk text and,
when the Chatwoot reference checkout is on this machine, against the rebuilt
chain state. The parser runs under node over the golden file shared with the
backend and the agent (contracts/case_note_markers.json).
"""
import copy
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
P0121 = PATCHES / "0121-marked-note-bubble.patch"
GOLDEN = FORK.parent.parent / "contracts" / "case_note_markers.json"
HELPER = "app/javascript/dashboard/helper/protonNoteMarker.js"
BUBBLE = "app/javascript/dashboard/components/proton/ProtonMarkedNoteBubble.vue"
MESSAGE = "app/javascript/dashboard/components-next/message/Message.vue"
NEW_FILES = (HELPER, BUBBLE)
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not installed")

# next/message/bubbles/Base.vue is what ProtonCallNoteBubble (0095) imports;
# useMessageContext lives in components-next/message/provider.js.
ALLOWED_IMPORTS = {
    "vue",
    "next/message/bubbles/Base.vue",
    "dashboard/components-next/message/provider.js",
    "dashboard/helper/protonNoteMarker",
}


def _patch() -> str:
    return P0121.read_text()


def _section(path: str) -> str:
    text = _patch()
    start = text.index(f"diff --git a/{path} b/{path}")
    nxt = text.find("\ndiff --git ", start + 1)
    return text[start : nxt if nxt != -1 else len(text)]


def _body(path: str) -> list[str]:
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
        ["git", "apply", *[f"--include={f}" for f in NEW_FILES], str(P0121)],
        cwd=d,
        check=True,
    )
    yield d
    shutil.rmtree(d, ignore_errors=True)


def _strip_imports(src: str) -> str:
    src = re.sub(r"^import[\s\S]*?from '[^']+';\n", "", src, flags=re.M)
    return re.sub(r"^export ", "", src, flags=re.M)


def _run_node(tmp_path: Path, name: str, script: str):
    path = tmp_path / name
    path.write_text(script)
    r = subprocess.run([NODE, str(path)], capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
    assert r.returncode == 0, r.stderr + r.stdout
    return json.loads(r.stdout.strip().splitlines()[-1])


def _camel(attrs):
    if not isinstance(attrs, dict):
        return attrs
    out = {}
    for key, value in attrs.items():
        parts = key.split("_")
        out[parts[0] + "".join(p.title() for p in parts[1:])] = value
    return out


# --- static shape ----------------------------------------------------------


def test_patch_header():
    head = _patch().split("\ndiff --git ", 1)[0]
    assert head.startswith("From: Proton CRM <noreply@proton.local>\n")
    assert "\nSubject: [PATCH] " in head


def test_patch_touches_exactly_the_three_files():
    files = sorted(
        ln.split(" b/", 1)[1] for ln in _patch().splitlines() if ln.startswith("diff --git ")
    )
    assert files == sorted([*NEW_FILES, MESSAGE])


def test_message_hunk_returns_bubble_only_for_private_marked_notes():
    body = _body(MESSAGE)
    assert not [ln for ln in body if ln.startswith("-")]
    added = "\n".join(ln[1:] for ln in body if ln.startswith("+"))
    flat = re.sub(r"\s+", " ", added)
    assert (
        "if ( props.private && parseProtonNote(props.content, props.contentAttributes) ) { "
        "return ProtonMarkedNoteBubble; }"
    ) in flat
    assert "import ProtonMarkedNoteBubble from 'dashboard/components/proton/ProtonMarkedNoteBubble.vue';" in added
    assert "import { parseProtonNote } from 'dashboard/helper/protonNoteMarker';" in added
    # right after 0095's call-note check, before the email branch
    i = next(i for i, ln in enumerate(body) if "return ProtonMarkedNoteBubble;" in ln)
    before = "\n".join(body[max(0, i - 12) : i])
    assert "return ProtonCallNoteBubble;" in before
    after = "\n".join(body[i : i + 6])
    assert "props.isEmailInbox && !props.private" in after


def test_hunks_only_add_lines():
    assert not [ln for ln in _body(MESSAGE) if ln.startswith("-")]


def test_message_chain_state_accepts_the_hunk():
    root = _patch_chain.rebuild([MESSAGE], P0121.name)
    if root is None:
        pytest.skip("Chatwoot reference checkout not available")
    try:
        r = _patch_chain.apply_check(root, P0121, [MESSAGE])
        assert r.returncode == 0, r.stderr
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_no_v_html():
    added = [ln for ln in _patch().splitlines() if ln.startswith("+")]
    assert added
    assert not [ln for ln in added if "v-html" in ln or "innerHTML" in ln]


def test_imports_are_known(tree):
    for path in NEW_FILES:
        src = (tree / path).read_text()
        found = set(re.findall(r"^import [\s\S]*? from '([^']+)';", src, flags=re.M))
        assert found <= ALLOWED_IMPORTS, (path, found - ALLOWED_IMPORTS)


def test_bubble_is_plain_text_violet(tree):
    src = (tree / BUBBLE).read_text()
    assert "whitespace-pre-wrap" in src
    assert "{{ note ? note.body : '' }}" in src
    assert "{{ label }}" in src
    assert "n-violet-3" in src
    # tokens already in use upstream (ReplyTopPanel / theme colors)
    assert "n-violet-9" in src


@needs_node
def test_js_parses(tree, tmp_path):
    (tmp_path / "a.mjs").write_text((tree / HELPER).read_text())
    subprocess.run([NODE, "--check", str(tmp_path / "a.mjs")], check=True)
    script = (tree / BUBBLE).read_text().split("<script setup>", 1)[1].split("</script>", 1)[0]
    (tmp_path / "b.mjs").write_text(script)
    subprocess.run([NODE, "--check", str(tmp_path / "b.mjs")], check=True)


# --- the parser against the golden file -------------------------------------


def _golden_read_cases():
    return [c for c in json.loads(GOLDEN.read_text())["read"] if c["message"].get("private") is True]


@needs_node
@pytest.mark.parametrize("camel", [False, True], ids=["as_given", "camel_cased_keys"])
def test_parser_matches_golden(tree, tmp_path, camel):
    cases = _golden_read_cases()
    assert cases
    inputs = []
    for case in cases:
        attrs = copy.deepcopy(case["message"].get("content_attributes"))
        inputs.append([case["message"].get("content"), _camel(attrs) if camel else attrs])
    script = (
        _strip_imports((tree / HELPER).read_text())
        + f"\nconst cases = {json.dumps(inputs)};\n"
        + "console.log(JSON.stringify(cases.map(([c, a]) => parseProtonNote(c, a))));\n"
    )
    results = _run_node(tmp_path, "golden.mjs", script)
    for case, got in zip(cases, results):
        expected = case["expected"]
        if expected is None:
            assert got is None, case["name"]
            continue
        assert got is not None, case["name"]
        assert {k: got[k] for k in ("kind", "sender", "groups", "body")} == expected, case["name"]
        union = list(dict.fromkeys(a for g in expected["groups"] for a in g))
        assert got["recipients"] == union, case["name"]


@needs_node
def test_parser_never_throws_on_odd_input(tree, tmp_path):
    script = (
        _strip_imports((tree / HELPER).read_text())
        + """
const odd = [[undefined, undefined], [null, null], [42, {}], ['', null], ['[Dealer reply]', 'x'],
             ['[Dealer reply]\\r\\nFrom: A\\r\\n\\r\\nbody', {}]];
console.log(JSON.stringify(odd.map(([c, a]) => parseProtonNote(c, a))));
"""
    )
    out = _run_node(tmp_path, "odd.mjs", script)
    assert out[:4] == [None, None, None, None]
    assert out[4]["kind"] == "dealer_reply" and out[4]["body"] == ""
    assert out[5]["sender"] == "A" and out[5]["body"] == "body"


@needs_node
def test_labels_per_kind(tree, tmp_path):
    script = (
        _strip_imports((tree / HELPER).read_text())
        + """
const note = (kind, sender, recipients) => ({ kind, sender, recipients, groups: [], body: '' });
console.log(JSON.stringify([
  protonNoteLabel(note('dealer_reply', 'Komang <komang@dealer.example>', [])),
  protonNoteLabel(note('dealer_reply', 'Siti Aminah', [])),
  protonNoteLabel(note('dealer_reply', 'komang@dealer.example', [])),
  protonNoteLabel(note('dealer_reply', null, [])),
  protonNoteLabel(note('team_message', 'Yuda', ['pj@dealer.example', 'pic@proton.example'])),
  protonNoteLabel(note('escalation_sent', 'Yuda', ['pic@p.example', 'pj@d.example'])),
  protonNoteLabel(note('team_message', 'Yuda', [])),
]));
"""
    )
    assert _run_node(tmp_path, "labels.mjs", script) == [
        "Reply from Komang · not sent to the customer",
        "Reply from Siti Aminah · not sent to the customer",
        "Reply from komang@dealer.example · not sent to the customer",
        "Reply from dealer · not sent to the customer",
        "To dealer & team · pj@dealer.example, pic@proton.example",
        "Escalation email · pic@p.example, pj@d.example",
        "To dealer & team",
    ]

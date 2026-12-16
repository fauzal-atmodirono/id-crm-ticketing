"""Fork patch 0122: email thread clean-up (quoted reply off, trails collapsed).

Behind EMAIL_THREAD_CLEANUP_ENABLED. helper/protonQuotedTrail.js is created
by the patch (rebuilt from the patch alone and run under node over the golden
file shared with the agent); vueapp.html.erb, ReplyBox.vue and
Email/Index.vue are upstream files, checked from the hunk text and, when the
Chatwoot reference checkout is on this machine, against the rebuilt chain
state (ReplyBox.vue includes 0120).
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
DEPLOY = FORK.parent
PATCHES = FORK / "patches"
P0122 = PATCHES / "0122-email-thread-cleanup.patch"
GOLDEN = DEPLOY.parent / "contracts" / "quoted_trail.json"
COMPOSE = DEPLOY / "docker-compose.tenant.yml"
EXAMPLE_ENV = DEPLOY / "tenants" / "example.env"
HELPER = "app/javascript/dashboard/helper/protonQuotedTrail.js"
VUEAPP = "app/views/layouts/vueapp.html.erb"
BOX = "app/javascript/dashboard/components/widgets/conversation/ReplyBox.vue"
EMAIL = "app/javascript/dashboard/components-next/message/bubbles/Email/Index.vue"
UPSTREAM = (VUEAPP, BOX, EMAIL)
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not installed")

# useProtonConfig is fork-created (0001) and exports hasFeature.
ALLOWED_ADDED_IMPORTS = {
    "dashboard/composables/useProtonConfig",
    "dashboard/helper/protonQuotedTrail",
}


def _patch() -> str:
    return P0122.read_text()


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


def _new_side(path: str) -> str:
    """The hunks' text after the patch: context and added lines."""
    return "\n".join(ln[1:] for ln in _body(path) if ln[:1] in (" ", "+"))


@pytest.fixture(scope="module")
def tree():
    d = Path(tempfile.mkdtemp())
    subprocess.run(["git", "init", "-q", str(d)], check=True)
    subprocess.run(["git", "apply", f"--include={HELPER}", str(P0122)], cwd=d, check=True)
    yield d
    shutil.rmtree(d, ignore_errors=True)


def _run_node(tmp_path: Path, name: str, script: str):
    path = tmp_path / name
    path.write_text(script)
    r = subprocess.run([NODE, str(path)], capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
    assert r.returncode == 0, r.stderr + r.stdout
    return json.loads(r.stdout.strip().splitlines()[-1])


def _strip_exports(src: str) -> str:
    return re.sub(r"^export ", "", src, flags=re.M)


# --- static shape ----------------------------------------------------------


def test_patch_header():
    head = _patch().split("\ndiff --git ", 1)[0]
    assert head.startswith("From: Proton CRM <noreply@proton.local>\n")
    assert "\nSubject: [PATCH] " in head


def test_patch_touches_exactly_the_four_files():
    files = sorted(
        ln.split(" b/", 1)[1] for ln in _patch().splitlines() if ln.startswith("diff --git ")
    )
    assert files == sorted([HELPER, *UPSTREAM])


def test_vueapp_maps_the_flag():
    body = _body(VUEAPP)
    assert [ln for ln in body if ln.startswith("-")] == []
    added = [ln for ln in body if ln.startswith("+")]
    assert added == ["+        'EMAIL_THREAD_CLEANUP_ENABLED' => 'email_thread_cleanup',"]
    i = body.index(added[0])
    assert body[i - 1] == "         'PHONE_AGENT_SOFTPHONE_ENABLED' => 'agent_softphone',"
    assert body[i + 1] == "       }"
    # inside the 0058 hash, after every entry
    root = _patch_chain.rebuild([VUEAPP], P0122.name)
    if root is None:
        return
    try:
        r = _patch_chain.apply_check(root, P0122, [VUEAPP])
        assert r.returncode == 0, r.stderr
        subprocess.run(["git", "apply", f"--include={VUEAPP}", str(P0122)], cwd=root, check=True)
        src = (root / VUEAPP).read_text()
        hash_text = src.split("proton_flag_features = {", 1)[1].split("}", 1)[0]
        assert "'EMAIL_THREAD_CLEANUP_ENABLED' => 'email_thread_cleanup'," in hash_text
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_compose_passes_the_flag_to_rails():
    text = COMPOSE.read_text()
    block = text.split("x-chatwoot-env: &chatwoot-env", 1)[1]
    block = re.split(r"\n\S", block, maxsplit=1)[0]
    line = "  EMAIL_THREAD_CLEANUP_ENABLED: ${EMAIL_THREAD_CLEANUP_ENABLED:-false}"
    assert line in block.splitlines()
    lines = block.splitlines()
    assert lines.index(line) > lines.index(
        "  PHONE_AGENT_SOFTPHONE_ENABLED: ${PHONE_AGENT_SOFTPHONE_ENABLED:-false}"
    )


def test_example_env_documents_the_flag():
    text = EXAMPLE_ENV.read_text()
    assert re.search(r"^EMAIL_THREAD_CLEANUP_ENABLED=false$", text, flags=re.M)
    i = text.index("EMAIL_THREAD_CLEANUP_ENABLED=false")
    comment = text[max(0, i - 900) : i]
    assert "Rails" in comment and "quoted reply" in comment.lower() and "plain-text" in comment


def test_quoted_reply_forced_off_only_with_the_feature():
    body = _body(BOX)
    assert [ln for ln in body if ln.startswith("-")] == []
    guard = "+      if (this.hasFeature('email_thread_cleanup')) return false;"
    assert body.count(guard) == 2
    for name in ("quotedReplyPreference() {", "shouldShowQuotedReplyToggle() {"):
        i = next(i for i, ln in enumerate(body) if ln.strip() == name)
        # the guard is the first statement (a comment may sit between)
        following = [ln for ln in body[i + 1 : i + 4] if not ln.strip().lstrip("+").strip().startswith("//")]
        assert following[0] == guard, name
    added = "\n".join(ln[1:] for ln in body if ln.startswith("+"))
    assert "import { useProtonConfig } from 'dashboard/composables/useProtonConfig';" in added
    assert "const { hasFeature } = useProtonConfig();" in added
    assert "      hasFeature," in added


def test_no_v_html_added():
    added = [ln for ln in _patch().splitlines() if ln.startswith("+")]
    assert added
    assert not [ln for ln in added if "v-html" in ln or "innerHTML" in ln]


def test_imports_are_known(tree):
    added = {}
    for path in (BOX, EMAIL):
        added[path] = set(
            re.findall(r"^\+import [\s\S]*?from '([^']+)';", _section(path), flags=re.M)
        )
        assert added[path] <= ALLOWED_ADDED_IMPORTS, (path, added[path])
    assert added[EMAIL] == ALLOWED_ADDED_IMPORTS  # the bubble adds both
    # the helper is a leaf module
    assert not re.search(r"^import ", (tree / HELPER).read_text(), flags=re.M)


def test_upstream_hunks_apply_to_the_rebuilt_chain():
    root = _patch_chain.rebuild([BOX, EMAIL], P0122.name)
    if root is None:
        pytest.skip("Chatwoot reference checkout not available")
    try:
        r = _patch_chain.apply_check(root, P0122, [BOX, EMAIL])
        assert r.returncode == 0, r.stderr
    finally:
        shutil.rmtree(root, ignore_errors=True)


@needs_node
def test_js_parses(tree, tmp_path):
    (tmp_path / "a.mjs").write_text((tree / HELPER).read_text())
    subprocess.run([NODE, "--check", str(tmp_path / "a.mjs")], check=True)


# --- the port against the golden file ---------------------------------------


@needs_node
def test_strip_matches_golden(tree, tmp_path):
    cases = json.loads(GOLDEN.read_text())["cases"]
    assert len(cases) >= 15
    script = (
        _strip_exports((tree / HELPER).read_text())
        + f"\nconst cases = {json.dumps([c['input'] for c in cases])};\n"
        + "console.log(JSON.stringify(cases.map(c => stripQuotedTrail(c))));\n"
    )
    got = _run_node(tmp_path, "golden.mjs", script)
    for case, value in zip(cases, got):
        assert value == case["expected"], case["name"]


@needs_node
def test_strip_tolerates_non_strings(tree, tmp_path):
    script = (
        _strip_exports((tree / HELPER).read_text())
        + "\nconsole.log(JSON.stringify([stripQuotedTrail(undefined), stripQuotedTrail(null), stripQuotedTrail(42)]));\n"
    )
    assert _run_node(tmp_path, "odd.mjs", script) == ["", "", "42"]


# --- the email bubble logic -------------------------------------------------


def _bubble_logic() -> str:
    """The new computed block of Email/Index.vue, from the hunk's new side."""
    side = _new_side(EMAIL)
    start = side.index("const { hasFeature } = useProtonConfig();")
    end = side.index("EmailQuoteExtractor.hasQuotes(fullHTML.value)", side.index("const hasQuotedMessage"))
    end = side.index(");", end) + 2
    return side[start:end]


@needs_node
def test_email_bubble_strips_plain_text_only(tree, tmp_path):
    logic = _bubble_logic()
    assert "trailCleanup" in logic
    harness = (
        "const computed = fn => ({ get value() { return fn(); } });\n"
        "const state = { features: [], email: undefined, content: '', translated: false, original: false };\n"
        "const useProtonConfig = () => ({ hasFeature: name => state.features.includes(name) });\n"
        "const sanitizeTextForRender = s => `S[${s}]`;\n"
        "const EmailQuoteExtractor = {\n"
        "  extractQuotes: h => `X[${h}]`,\n"
        "  hasQuotes: h => String(h).includes('QUOTE'),\n"
        "};\n"
        "const contentAttributes = { get value() { return state.email ? { email: state.email } : {}; } };\n"
        "const content = { get value() { return state.content; } };\n"
        "const hasTranslations = { get value() { return state.translated; } };\n"
        "const renderOriginal = { get value() { return state.original; } };\n"
        "const fullHTML = computed(() => (state.email?.htmlContent?.full || `T[${state.email?.textContent?.full ?? state.content}]`) + ' QUOTE?');\n"
        + _strip_exports((tree / HELPER).read_text())
        + "\n"
        + logic
        + """
const trail = 'We fixed it.\\n\\nOn Thu, 6 Aug 2026 at 10:00, Support <s@t> wrote:\\n> original';
const run = patch => {
  Object.assign(state, { features: ['email_thread_cleanup'], email: undefined, content: '', translated: false, original: false }, patch);
  return { html: unquotedHTML.value, quoted: hasQuotedMessage.value };
};
console.log(JSON.stringify({
  textOnly: run({ email: { textContent: { full: trail } } }),
  textFallsBackToContent: run({ content: trail }),
  cleanText: run({ email: { textContent: { full: 'Just a reply.' } } }),
  onlyATrail: run({ email: { textContent: { full: 'On Thu, 6 Aug 2026 at 10:00, S <s@t> wrote:\\n> x' } } }),
  html: run({ email: { htmlContent: { full: '<p>hi</p>' }, textContent: { full: trail } } }),
  off: run({ features: [], email: { textContent: { full: trail } } }),
  translated: run({ translated: true, email: { textContent: { full: trail } } }),
  translatedShowingOriginal: run({ translated: true, original: true, email: { textContent: { full: trail } } }),
}));
"""
    )
    out = _run_node(tmp_path, "bubble.mjs", harness)
    assert out["textOnly"] == {"html": "S[We fixed it.]", "quoted": True}
    assert out["textFallsBackToContent"] == {"html": "S[We fixed it.]", "quoted": True}
    assert out["cleanText"] == {"html": "S[Just a reply.]", "quoted": False}
    # nothing left once stripped: the original stays and there is nothing to hide
    assert out["onlyATrail"]["quoted"] is False
    assert out["onlyATrail"]["html"].startswith("S[On Thu")
    # HTML email, feature off and a translated view: upstream's extractor output
    upstream_html = {"html": "X[<p>hi</p> QUOTE?]", "quoted": True}
    assert out["html"] == upstream_html
    assert out["off"]["html"].startswith("X[T[We fixed it.") and out["off"]["quoted"] is True
    assert out["translated"]["html"].startswith("X[") and out["translated"]["quoted"] is True
    assert out["translatedShowingOriginal"]["html"] == "S[We fixed it.]"

"""Fork patch 0132: the ladder's step timers accept a duration (MOM #18).

Proton found "30 minutes = 0.5" awkward and suggested DD/HH/MM. The fields
now take `30m`, `1h 30m`, `1d 4h`, `HH:MM`, `DD:HH:MM` or a plain number of
hours (the old input, still valid). The page still sends hours to the same
API, so the backend and every stored value are unchanged.

The parser is a plain ES module, so these tests run it under Node.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

FORK = Path(__file__).resolve().parent.parent
PATCHES = FORK / "patches"
P0132 = PATCHES / "0132-ladder-duration-input.patch"
D = "app/javascript/dashboard/views/escalationRouting"
LADDER = f"{D}/LadderTab.vue"
PARSER = f"{D}/ladderDuration.js"

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _chain(tmp: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp)], check=True)
    for patch in sorted(PATCHES.glob("*.patch")):
        if patch.name > P0132.name:
            break
        text = patch.read_text(errors="ignore")
        for path in (LADDER, PARSER):
            if f"\n+++ b/{path}\n" in text:
                done = subprocess.run(
                    ["git", "apply", f"--include={path}", str(patch)],
                    cwd=tmp, capture_output=True, text=True,
                )
                assert done.returncode == 0, f"{patch.name} on {path}: {done.stderr}"
    return tmp


def test_patch_touches_the_ladder_tab_and_adds_the_parser():
    touched = sorted(re.findall(r"^diff --git a/\S+ b/(\S+)", P0132.read_text(), re.M))
    assert touched == sorted([LADDER, PARSER])


CASES = {
    "": None,
    "   ": None,
    "4": 4,
    "0.5": 0.5,
    "1,5": 1.5,
    "30m": 0.5,
    "30 min": 0.5,
    "90 minutes": 1.5,
    "2h": 2,
    "1h 30m": 1.5,
    "1h30m": 1.5,
    "1 hour 15 mins": 1.25,
    "1d": 24,
    "1d 4h": 28,
    "2 days": 48,
    "01:30": 1.5,
    "1:04:30": 28.5,
    "00:00:45": 0.75,
    "4 jam": 4,
    "45 minit": 0.75,
}
BAD = ["abc", "1x", "h", "1:2:3:4", "-2", "1h -30m", "01:75"]


@needs_git
@needs_node
def test_parser_cases(tmp_path):
    tree = _chain(tmp_path)
    script = (
        f"import {{ parseDuration, formatHours }} from '{(tree / PARSER).as_posix()}';\n"
        f"const cases = {json.dumps(CASES)};\n"
        f"const bad = {json.dumps(BAD)};\n"
        "const out = { ok: {}, bad: {}, fmt: {} };\n"
        "for (const [k] of Object.entries(cases)) out.ok[k] = parseDuration(k);\n"
        "for (const k of bad) out.bad[k] = parseDuration(k);\n"
        "for (const h of [0.5, 1.5, 4, 28, 0.25, null, '']) out.fmt[String(h)] = formatHours(h);\n"
        "console.log(JSON.stringify(out));\n"
    )
    mjs = tmp_path / "run.mjs"
    mjs.write_text(script)
    done = subprocess.run(["node", str(mjs)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    for text, hours in CASES.items():
        assert out["ok"][text] == hours, (text, out["ok"][text])
    for text in BAD:
        assert out["bad"][text] == "invalid", (text, out["bad"][text])
    assert out["fmt"] == {
        "0.5": "30m", "1.5": "1h 30m", "4": "4h", "28": "28h", "0.25": "15m", "null": "", "": "",
    }


@needs_git
def test_ladder_tab_uses_the_parser(tmp_path):
    page = (_chain(tmp_path) / LADDER).read_text()
    assert "import { formatHours, parseDuration } from './ladderDuration';" in page
    # free-text field, no number spinner, labelled for screen readers
    assert 'type="number" min="0" step="0.5"' not in page
    assert ':aria-label="`Step ${s.no} duration`"' in page
    # an invalid field blocks the save instead of sending null
    assert "if (invalidSteps.value.length)" in page and "return;" in page
    # still sends hours under the same keys
    for key in ("step2_hours", "step3_hours", "step4_hours", "step5_hours"):
        assert f"{key}: hoursFor('{key}')" in page
    assert "v-html" not in page


def test_patch_has_no_v_html():
    added = [l for l in P0132.read_text().splitlines() if l.startswith("+")]
    assert not any("v-html" in l for l in added)

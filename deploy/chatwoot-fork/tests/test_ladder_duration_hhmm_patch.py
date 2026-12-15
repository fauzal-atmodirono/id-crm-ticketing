"""Fork patch 0174: format and prompt escalation ladder timers in hh:mm (A23/Q3)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

FORK = Path(__file__).resolve().parent.parent
PATCHES = FORK / "patches"
P0003 = PATCHES / "0003-proton-fork-features.patch"
P0174 = PATCHES / "0174-ladder-duration-hhmm-format.patch"
D = "app/javascript/dashboard/views/escalationRouting"
LADDER = f"{D}/LadderTab.vue"
PARSER = f"{D}/ladderDuration.js"


def _apply_chain(tmp: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp)], check=True)
    for patch in (P0003, P0174):
        subprocess.run(
            ["git", "apply", "--whitespace=fix", f"--include={LADDER}", f"--include={PARSER}", str(patch)],
            cwd=tmp,
            check=True,
        )
    return tmp


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_format_hours_outputs_hhmm_and_roundtrips(tmp_path):
    tree = _apply_chain(tmp_path)
    mjs = tmp_path / "run.mjs"
    mjs.write_text(
        f"import {{ parseDuration, formatHours }} from '{(tree / PARSER).as_posix()}';\n"
        "const vals = [0.5, 1.5, 2, 4, 8, 28, 48, 0.25, null, ''];\n"
        "const fmt = Object.fromEntries(vals.map(v => [String(v), formatHours(v)]));\n"
        "const rt = Object.fromEntries([0.5, 1.5, 2, 4, 8, 28, 48].map(v => [String(v), parseDuration(formatHours(v))]));\n"
        "console.log(JSON.stringify({ fmt, rt }));\n"
    )
    done = subprocess.run(["node", str(mjs)], capture_output=True, text=True, check=True)
    out = json.loads(done.stdout)
    assert out["fmt"] == {
        "0.5": "00:30",
        "1.5": "01:30",
        "2": "02:00",
        "4": "04:00",
        "8": "08:00",
        "28": "28:00",
        "48": "48:00",
        "0.25": "00:15",
        "null": "",
        "": "",
    }
    for k, v in out["rt"].items():
        assert v == float(k)


def test_ladder_tab_prompts_hhmm(tmp_path):
    page = (_apply_chain(tmp_path) / LADDER).read_text()
    assert 'placeholder="hh:mm"' in page
    assert "Format: hh:mm" in page
    assert "Use hh:mm" in page

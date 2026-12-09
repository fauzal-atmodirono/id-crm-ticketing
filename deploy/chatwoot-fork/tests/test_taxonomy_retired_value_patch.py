"""Fork patch 0109 (FIX-76 / TAX-002): once the taxonomy -> Chatwoot picker sync
is on, a category retired in the Case Taxonomy admin drops out of the list
values. Upstream's CustomAttribute.vue renders a value missing from its options
as the empty placeholder, so 0109 keeps a conversation's own stored value in its
options. The cascade filter (0036/0050) moves into a helper unchanged.

The helper and its spec are new files, so they are rebuilt from the patch and
the spec is run under node with a minimal vitest stand-in (no node_modules
offline). Cannot prove the vite build; only Cloud Build does.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

FORK = Path(__file__).resolve().parent.parent
P0109 = FORK / "patches" / "0109-taxonomy-retired-value-display.patch"
HELPER = "app/javascript/dashboard/helper/protonCaseCascade.js"
SPEC = "app/javascript/dashboard/helper/specs/protonCaseCascade.spec.js"
SIDEBAR = (
    "app/javascript/dashboard/routes/dashboard/conversation/customAttributes/"
    "CustomAttributes.vue"
)


def _lines(path: str, sign: str) -> list[str]:
    out, cur = [], None
    for line in P0109.read_text().splitlines():
        if line.startswith("diff --git "):
            cur = line.split(" b/", 1)[1]
        elif cur == path and line.startswith(sign) and not line.startswith(sign * 3):
            out.append(line[1:])
    return out


def test_touches_only_the_sidebar_and_its_new_helper():
    files = sorted(
        l.split(" b/", 1)[1] for l in P0109.read_text().splitlines()
        if l.startswith("diff --git ")
    )
    assert files == sorted([HELPER, SPEC, SIDEBAR])


def test_the_sidebar_uses_the_helper_for_list_attributes_only():
    added = "\n".join(_lines(SIDEBAR, "+"))
    assert "from 'dashboard/helper/protonCaseCascade'" in added
    assert "attribute.attribute_display_type !== 'list'" in added
    # Patch 0085: a masked attribute must not leak its raw value into the
    # open dropdown.
    assert "piiLocked(attribute) ? '' : attribute.value" in added


def test_on_update_cascade_clearing_is_untouched():
    removed = "\n".join(_lines(SIDEBAR, "-"))
    assert "onUpdate" not in removed
    assert "updatedAttributes" not in removed


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_helper_spec_passes_under_node(tmp_path):
    (tmp_path / "specs").mkdir()
    (tmp_path / "protonCaseCascade.mjs").write_text("\n".join(_lines(HELPER, "+")) + "\n")
    spec = "\n".join(_lines(SPEC, "+")).replace(
        "from '../protonCaseCascade'", "from '../protonCaseCascade.mjs'"
    )
    (tmp_path / "specs" / "spec.mjs").write_text(spec + "\n")
    runner = tmp_path / "run.mjs"
    runner.write_text(
        """
import assert from 'node:assert/strict';
const tests = [];
globalThis.describe = (name, fn) => fn();
globalThis.it = (name, fn) => tests.push([name, fn]);
globalThis.expect = actual => ({
  toEqual: expected => assert.deepStrictEqual(actual, expected),
});
await import('./specs/spec.mjs');
let failed = 0;
for (const [name, fn] of tests) {
  try { await fn(); } catch (e) { failed += 1; console.log(`FAIL ${name}: ${e.message}`); }
}
console.log(`${tests.length - failed}/${tests.length}`);
process.exit(failed || tests.length === 0 ? 1 : 0);
"""
    )
    result = subprocess.run(
        ["node", str(runner)], capture_output=True, text=True, cwd=tmp_path
    )
    assert result.returncode == 0, result.stdout + result.stderr

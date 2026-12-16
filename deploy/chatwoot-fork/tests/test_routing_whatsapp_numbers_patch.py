"""Fork patch 0129: several WhatsApp numbers per PIC and per dealer role in the
Escalation Routing drawers. Every file it touches was created by 0101 (0105
only edits OverviewTab), so the chain is provable without an upstream tree.
The pure helpers run for real under Node, against the golden file the backend
tests also read (contracts/whatsapp_numbers.json).
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

FORK = Path(__file__).resolve().parent.parent
PATCHES = FORK / "patches"
P0129 = PATCHES / "0129-escalation-routing-whatsapp-numbers.patch"
GOLDEN = FORK.parent.parent / "contracts" / "whatsapp_numbers.json"
DIR = "app/javascript/dashboard/views/escalationRouting"
FILES = [f"{DIR}/{n}" for n in ("PhoneChips.vue", "routingHelpers.js", "PicDrawer.vue", "DealerDrawer.vue")]


def _chain(tmp: Path, upto_inclusive: bool = True) -> Path:
    """The four files after every patch that names them, in number order."""
    subprocess.run(["git", "init", "-q", str(tmp)], check=True)
    for patch in sorted(PATCHES.glob("*.patch")):
        text = patch.read_text(errors="ignore")
        if patch.name > P0129.name and not upto_inclusive:
            break
        for path in FILES:
            if f"\n+++ b/{path}\n" in text:
                done = subprocess.run(
                    ["git", "apply", f"--include={path}", str(patch)],
                    cwd=tmp, capture_output=True, text=True,
                )
                assert done.returncode == 0, f"{patch.name} on {path}: {done.stderr}"
    return tmp


def _file(tmp_path: Path, name: str) -> str:
    return (_chain(tmp_path) / DIR / name).read_text()


def test_patch_exists_and_touches_only_the_routing_folder():
    text = P0129.read_text()
    touched = [l.split(" b/", 1)[1] for l in text.splitlines() if l.startswith("diff --git ")]
    assert sorted(touched) == sorted(FILES)


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_chain_applies(tmp_path):
    for name in ("PhoneChips.vue", "routingHelpers.js", "PicDrawer.vue", "DealerDrawer.vue"):
        assert (_chain(tmp_path / name.replace(".", "_")) / DIR / name).is_file()


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_no_v_html_and_known_imports_only(tmp_path):
    root = _chain(tmp_path)
    for path in FILES:
        body = (root / path).read_text()
        assert "v-html" not in body, path
        for src in re.findall(r"from '([^']+)'", body):
            assert (
                src in ("vue", "dashboard/composables", "dashboard/api/protonAdmin")
                or src.startswith("./")
            ), (path, src)


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_pic_drawer_posts_array(tmp_path):
    d = _file(tmp_path, "PicDrawer.vue")
    assert '<input v-model="form.pic_whatsapp"' not in d
    assert "pic_whatsapp: splitNumbers(form.value.pic_whatsapp)," in d
    assert "pic_whatsapp: splitNumbers(p.pic_whatsapp)" in d
    assert '<PhoneChips v-model="form.pic_whatsapp" label="Add a WhatsApp number" @invalid="waInvalid = $event" />' in d
    assert "WhatsApp numbers" in d
    assert "Each number gets the escalation alert on WhatsApp when WhatsApp alerts are switched on." in d
    assert "!ccInvalid.value &&\n    !waInvalid.value" in d


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_dealer_drawer_posts_whatsapp(tmp_path):
    d = _file(tmp_path, "DealerDrawer.vue")
    assert "whatsapp: whatsappFrom(form.value)," in d
    assert d.count("<PhoneChips") == 1 and 'v-for="role in roles"' in d
    assert 'v-model="form[`${role.key}_wa`]"' in d
    assert ":label=\"`${role.label} WhatsApp`\"" in d
    assert "d.whatsapp?.cre" in d and "d.whatsapp?.owner" in d
    # numbers alone never make a dealer valid: the email leg is the record
    assert "form.value.emails.length > 0 || Object.keys(contactsFrom(form.value)).length > 0" in d
    assert "waBad" in d


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_phone_chips_behaviour(tmp_path):
    c = _file(tmp_path, "PhoneChips.vue")
    assert "default: 'Type a number, press Enter'" in c
    assert "split(/[,;\\n]+/)" in c
    assert "is not a WhatsApp number in international format (e.g. +60123456789). Fix or remove it to save." in c
    assert "emit('invalid'" in c and "update:modelValue" in c


HELPER_TEST = r"""
import assert from 'node:assert/strict';
import fs from 'node:fs';
import * as h from './routingHelpers.mjs';

const golden = JSON.parse(fs.readFileSync('./golden.json', 'utf8'));
for (const { raw, e164 } of golden.cases) {
  assert.equal(h.normalizeE164(raw), e164, JSON.stringify(raw));
  assert.equal(h.isE164(raw), e164 !== null, JSON.stringify(raw));
}

// old comma string, list, empty
assert.deepEqual(h.splitNumbers('+601, +602'), ['+601', '+602']);
assert.deepEqual(h.splitNumbers('+601;+602\n+603'), ['+601', '+602', '+603']);
assert.deepEqual(h.splitNumbers(['+601']), ['+601']);
assert.deepEqual(h.splitNumbers([' +601 ', '', '  ']), ['+601']);
assert.deepEqual(h.splitNumbers(''), []);
assert.deepEqual(h.splitNumbers(null), []);
assert.deepEqual(h.splitNumbers(undefined), []);

assert.deepEqual(
  h.whatsappFrom({ principal_wa: ['+60 11-111 1111'], owner_wa: [], cre_wa: ['abc'] }),
  { principal: ['+60111111111'] },
);
assert.deepEqual(h.whatsappFrom({}), {});
assert.deepEqual(
  h.whatsappFrom({ cre_wa: ['+60111111111', 'whatsapp:+60111111111'] }),
  { cre: ['+60111111111'] },
);
console.log('ok');
"""


@pytest.mark.skipif(shutil.which("node") is None or shutil.which("git") is None, reason="node/git not installed")
def test_helpers_match_golden_and_behave(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "routingHelpers.mjs").write_text(_file(tmp_path / "tree", "routingHelpers.js"))
    (work / "golden.json").write_text(GOLDEN.read_text())
    (work / "t.mjs").write_text(HELPER_TEST)
    res = subprocess.run(["node", "t.mjs"], cwd=work, capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "ok"


def test_golden_has_the_ascii_digit_case():
    cases = json.loads(GOLDEN.read_text())["cases"]
    assert any(c["raw"].startswith("+60") and not c["raw"][1:].isascii() and c["e164"] is None for c in cases)

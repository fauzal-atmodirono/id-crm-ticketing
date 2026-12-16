"""Fork patch 0164: recognize Twilio voice conversations on the API inbox
(external_id/session_id starting with `phone-` or recording metadata) as
"Phone Call" in protonCases.js instead of falling back to "Api".
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

FORK = Path(__file__).resolve().parent.parent
PATCHES = FORK / "patches"
P0164 = PATCHES / "0164-phone-call-channel-label.patch"
API = "app/javascript/dashboard/api/protonCases.js"


def _files_in(patch: Path) -> list[str]:
    return [
        line.split(" b/", 1)[1]
        for line in patch.read_text().splitlines()
        if line.startswith("diff --git ")
    ]


def _rebuild(tmp_path: Path) -> str:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for patch in sorted(PATCHES.glob("*.patch")):
        if API in _files_in(patch):
            subprocess.run(
                ["git", "apply", "--whitespace=fix", f"--include={API}", str(patch)],
                cwd=tmp_path,
                check=True,
            )
    return (tmp_path / API).read_text()


def test_patch_touches_only_proton_cases_api():
    assert _files_in(P0164) == [API]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_phone_conversations_map_to_phone_call_not_api(tmp_path):
    js = _rebuild(tmp_path)
    # Strip single- and multi-line ES imports/exports for direct Node evaluation.
    stripped = re.sub(r"^import\b[\s\S]*?;\n", "", js, flags=re.M)
    stripped = re.sub(r"^export\s+(?=(?:async\s+)?function\b|const\b)", "", stripped, flags=re.M)
    driver = "const parseCaseNumber = () => null;\n" + stripped + """
const assert = require('node:assert/strict');
const byExternalId = mapConversationToCaseRow({
  id: 336,
  status: 'open',
  meta: { channel: 'Channel::Api', sender: { name: '[DEMO] Ahmad' } },
  custom_attributes: { external_id: 'phone-CA113a9eb9' },
});
assert.equal(byExternalId.channel, 'Phone Call');

const bySessionId = mapConversationToCaseRow({
  id: 337,
  status: 'open',
  meta: { channel: 'Channel::Api' },
  additional_attributes: { session_id: 'phone-CA999' },
});
assert.equal(bySessionId.channel, 'Phone Call');

const explicitWins = mapConversationToCaseRow({
  id: 338,
  status: 'open',
  meta: { channel: 'Channel::Api' },
  custom_attributes: { channel: 'WhatsApp', external_id: 'phone-CA000' },
});
assert.equal(explicitWins.channel, 'WhatsApp');

const plainApiUnchanged = mapConversationToCaseRow({
  id: 339,
  status: 'open',
  meta: { channel: 'Channel::Api' },
  custom_attributes: {},
});
assert.equal(plainApiUnchanged.channel, 'Api');

const emailUnchanged = mapConversationToCaseRow({
  id: 340,
  status: 'open',
  meta: { channel: 'Channel::Email' },
  custom_attributes: {},
});
assert.equal(emailUnchanged.channel, 'Email');
console.log('NODE_OK');
"""
    res = subprocess.run(["node", "-e", driver], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert "NODE_OK" in res.stdout

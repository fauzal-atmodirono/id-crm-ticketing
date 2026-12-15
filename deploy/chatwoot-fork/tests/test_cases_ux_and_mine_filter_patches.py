"""Fork patches 0166, 0167, 0168:
- 0166: Keep Conversations filtered to Mine ("Assignee name = me") even when
  opening a case directly by URL from Cases.
- 0167: Add a Created Date column between Customer and Concern on the compact
  Cases table.
- 0168: Map Channel::TwilioSms and Channel::Whatsapp to "WhatsApp" in
  protonCases.js.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

FORK = Path(__file__).resolve().parent.parent
PATCHES = FORK / "patches"

P0166 = PATCHES / "0166-keep-mine-filter-on-case-open.patch"
P0167 = PATCHES / "0167-cases-created-date-column.patch"
P0168 = PATCHES / "0168-whatsapp-channel-label.patch"

FILTER_JS = "app/javascript/dashboard/helper/myConversationsFilter.js"
FILTER_SPEC = "app/javascript/dashboard/helper/specs/myConversationsFilter.spec.js"
TABLE_VUE = "app/javascript/dashboard/components/widgets/ProtonCasesTable.vue"
CASES_API = "app/javascript/dashboard/api/protonCases.js"


def _files_in(patch: Path) -> list[str]:
    return [
        line.split(" b/", 1)[1]
        for line in patch.read_text().splitlines()
        if line.startswith("diff --git ")
    ]


def _rebuild(tmp_path: Path, target: str) -> str:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for patch in sorted(PATCHES.glob("*.patch")):
        if target in _files_in(patch):
            subprocess.run(
                ["git", "apply", "--whitespace=fix", f"--include={target}", str(patch)],
                cwd=tmp_path,
                check=True,
            )
    return (tmp_path / target).read_text()


def test_patch_file_scopes():
    assert _files_in(P0166) == [FILTER_JS, FILTER_SPEC]
    assert _files_in(P0167) == [TABLE_VUE]
    assert _files_in(P0168) == [CASES_API]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_0166_my_conversations_filter_stays_active_on_case_open(tmp_path):
    js = _rebuild(tmp_path, FILTER_JS)
    stripped = re.sub(r"^export\s+(?=const\b)", "", js, flags=re.M)
    driver = stripped + """
const assert = require('node:assert/strict');
const user = { id: 10, name: 'Chetying' };
const plain = { conversationInbox: 0, label: '', teamId: '', foldersId: 0, conversationType: '' };

const onCaseOpen = myConversationsFilter(user, { ...plain, conversationId: '301', isInitialLoad: true });
assert.equal(Array.isArray(onCaseOpen), true);
assert.equal(onCaseOpen[0].attribute_key, 'assignee_id');
assert.equal(onCaseOpen[0].values.id, 10);

assert.equal(myConversationsFilter(user, { ...plain, conversationInbox: 3 }), null);
assert.equal(myConversationsFilter(user, { ...plain, label: 'escalate' }), null);
assert.equal(myConversationsFilter({}, plain), null);
console.log('NODE_0166_OK');
"""
    res = subprocess.run(["node", "-e", driver], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert "NODE_0166_OK" in res.stdout


def test_0167_compact_cases_table_has_created_date_between_customer_and_concern(tmp_path):
    vue = _rebuild(tmp_path, TABLE_VUE)
    customer_idx = vue.index(">Customer</th>")
    created_idx = vue.index("Created Date")
    concern_idx = vue.index(">Concern</th>")
    assert customer_idx < created_idx < concern_idx
    assert 'data-test="created-date"' in vue
    assert "{{ formatCreated(row.createdAt) }}" in vue


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_0168_twilio_sms_and_whatsapp_map_to_whatsapp(tmp_path):
    js = _rebuild(tmp_path, CASES_API)
    stripped = re.sub(r"^import\b[\s\S]*?;\n", "", js, flags=re.M)
    stripped = re.sub(r"^export\s+(?=(?:async\s+)?function\b|const\b)", "", stripped, flags=re.M)
    driver = "const parseCaseNumber = () => null;\n" + stripped + """
const assert = require('node:assert/strict');

const twilioWa = mapConversationToCaseRow({
  id: 301,
  status: 'resolved',
  meta: { channel: 'Channel::TwilioSms', sender: { name: 'Jinny' } },
  custom_attributes: {},
});
assert.equal(twilioWa.channel, 'WhatsApp');

const cloudWa = mapConversationToCaseRow({
  id: 302,
  status: 'open',
  meta: { channel: 'Channel::Whatsapp', sender: { name: 'Jinny' } },
  custom_attributes: {},
});
assert.equal(cloudWa.channel, 'WhatsApp');

const phoneStillWins = mapConversationToCaseRow({
  id: 336,
  status: 'open',
  meta: { channel: 'Channel::Api' },
  custom_attributes: { external_id: 'phone-CA113a9eb9' },
});
assert.equal(phoneStillWins.channel, 'Phone Call');

const emailUnchanged = mapConversationToCaseRow({
  id: 340,
  status: 'open',
  meta: { channel: 'Channel::Email' },
  custom_attributes: {},
});
assert.equal(emailUnchanged.channel, 'Email');
console.log('NODE_0168_OK');
"""
    res = subprocess.run(["node", "-e", driver], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert "NODE_0168_OK" in res.stdout

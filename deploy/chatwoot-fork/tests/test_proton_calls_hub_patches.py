"""Fork patches 0169, 0170, 0171:
- 0169: Server-side Call sync API (POST /api/v1/accounts/:id/calls/sync),
  API-inbox safety in Call#from_number/to_number and CallAssignmentHold,
  agent visibility for assigned AI/voicemail calls in CallFinder, and
  unlocking /app/accounts/:id/calls when Proton voice backend is configured.
- 0170: Lazy RBAC-gated GCS recording & transcript player in CallListItem.
- 0171: Embedded Proton softphone status/controls + 7-day Call Queue KPI bar
  in CallsIndex without creating a duplicate Twilio Device.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

FORK = Path(__file__).resolve().parent.parent
PATCHES = FORK / "patches"

P0169 = PATCHES / "0169-proton-calls-sync-and-unlock.patch"
P0170 = PATCHES / "0170-proton-calls-recording-player.patch"
P0171 = PATCHES / "0171-proton-calls-hub-controls.patch"
P0172 = PATCHES / "0172-calls-default-to-current-user.patch"


def _files_in(patch: Path) -> list[str]:
    return [
        line.split(" b/", 1)[1]
        for line in patch.read_text().splitlines()
        if line.startswith("diff --git ")
    ]


def test_0169_scope_and_guards():
    files = _files_in(P0169)
    assert files == [
        "app/javascript/dashboard/components-next/Calls/CallListItem.vue",
        "app/javascript/dashboard/routes/dashboard/calls/pages/CallsIndex.vue",
        "config/routes.rb",
        "enterprise/app/controllers/api/v1/accounts/calls_controller.rb",
        "enterprise/app/finders/call_finder.rb",
        "enterprise/app/models/call.rb",
        "enterprise/app/models/concerns/call_assignment_hold.rb",
        "enterprise/app/views/api/v1/models/_call.json.jbuilder",
    ]
    text = P0169.read_text()
    assert "post :sync" in text
    assert "Current.account_user&.administrator?" in text
    assert "inbox.channel.try(:phone_number)" in text
    assert "meta&.dig('source') != 'proton_voice_bridge'" in text
    assert "has_proton_recording" in text
    assert "hasProtonVoice" in text


def test_0170_scope_and_lazy_rbac_player():
    files = _files_in(P0170)
    assert files == [
        "app/javascript/dashboard/components-next/Calls/CallListItem.vue",
        "app/javascript/dashboard/components-next/Calls/ProtonCallRowPlayer.vue",
    ]
    text = P0170.read_text()
    assert "call_recording.listen" in text
    assert "useProtonCallRecording" in text
    assert "ProtonCallRowPlayer" in text
    assert 'data-test="proton-play-recording"' in text


def test_0171_scope_and_singleton_softphone_view(tmp_path):
    files = _files_in(P0171)
    assert files == [
        "app/javascript/dashboard/components-next/Calls/ProtonCallsHubBar.vue",
        "app/javascript/dashboard/composables/useProtonSoftphone.js",
        "app/javascript/dashboard/routes/dashboard/calls/pages/CallsIndex.vue",
    ]
    # Rebuild useProtonSoftphone.js across all patches to confirm 0171 applies cleanly
    target = "app/javascript/dashboard/composables/useProtonSoftphone.js"
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for patch in sorted(PATCHES.glob("*.patch")):
        if target in _files_in(patch):
            subprocess.run(
                ["git", "apply", "--whitespace=fix", f"--include={target}", str(patch)],
                cwd=tmp_path,
                check=True,
            )
    rebuilt = (tmp_path / target).read_text()
    assert "export function useProtonSoftphoneView()" in rebuilt
    assert "const status = softphoneShared.status;" in rebuilt
    assert "ProtonCallsHubBar" in P0171.read_text()


def test_0172_defaults_calls_to_signed_in_user():
    files = _files_in(P0172)
    assert files == [
        "app/javascript/dashboard/routes/dashboard/calls/pages/CallsIndex.vue",
    ]
    text = P0172.read_text()
    assert "\r" not in text
    assert "resolveInitialAssigneeId" in text
    assert "route.query.assignee_id === 'all'" in text
    assert "Number(route.query.assignee_id) || currentUserId.value || null" in text
    assert "assignee_id: assigneeId.value || 'all'" in text

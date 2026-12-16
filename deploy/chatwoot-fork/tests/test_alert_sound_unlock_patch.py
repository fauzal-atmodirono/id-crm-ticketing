"""Fork patch 0112 (roadmap Q4, MOM 10 Dec #10): inbound alert sound plays
before the agent's first click, and a one-time banner asks for desktop
notification permission.

The helper and composable are fork-created files (0057), so they are rebuilt
by applying every patch that touches them in order. The vitest spec ships in
the patch; it was run with vitest 3.0.5 + jsdom (Chatwoot's pins) against the
patched helper. This test cannot prove the vite build; only Cloud Build does.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

FORK = Path(__file__).resolve().parent.parent
PATCHES = FORK / "patches"
P0112 = PATCHES / "0112-alert-sound-unlock-and-setup.patch"
HELPER = "app/javascript/dashboard/helper/protonAlerts.js"
COMPOSABLE = "app/javascript/dashboard/composables/useProtonInboundAlerts.js"
SPEC = "app/javascript/dashboard/helper/specs/protonAlertsSetup.spec.js"


def _files_in(patch: Path) -> list[str]:
    return [
        line.split(" b/", 1)[1]
        for line in patch.read_text().splitlines()
        if line.startswith("diff --git ")
    ]


def _rebuild(tmp_path: Path, rel: str) -> str:
    """Apply, in order, every patch whose diff touches `rel`, to an empty repo."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for patch in sorted(PATCHES.glob("*.patch")):
        if rel not in _files_in(patch):
            continue
        subprocess.run(
            ["git", "apply", "--whitespace=fix", f"--include={rel}", str(patch)],
            cwd=tmp_path,
            check=True,
        )
    return (tmp_path / rel).read_text()


def test_touches_only_the_alert_helper_composable_and_spec():
    assert sorted(_files_in(P0112)) == sorted([HELPER, COMPOSABLE, SPEC])


def test_beep_uses_one_shared_context_and_resumes_it(tmp_path):
    helper = _rebuild(tmp_path, HELPER)
    beep = helper[helper.index("export function beep(") :]
    beep = beep[: beep.index("\n}\n")]
    # One shared context, never one per alert.
    assert "new (window.AudioContext" not in helper
    assert "audioContext()" in beep
    assert "ctx.resume()" in beep
    # A late resume must not play a stale beep.
    assert "AUDIO_RESUME_GRACE_MS" in beep


def test_unlock_listens_for_the_first_click_and_key_press(tmp_path):
    helper = _rebuild(tmp_path, HELPER)
    unlock = helper[helper.index("export function installAudioUnlock(") :]
    unlock = unlock[: unlock.index("\n}\n")]
    for event in ("pointerdown", "keydown"):
        assert f"addEventListener('{event}'" in unlock
        assert f"removeEventListener('{event}'" in unlock


def test_setup_banner_asks_permission_only_from_a_click(tmp_path):
    helper = _rebuild(tmp_path, HELPER)
    show = helper[helper.index("export function showAlertSetup(") :]
    show = show[: show.index("\n}\n")]
    assert "Turn on sound and desktop alerts" in show
    assert "Not now" in show
    # requestNotificationPermission only inside the click handler.
    click = show[show.index("enable.addEventListener('click'") :]
    assert "requestNotificationPermission()" in click
    assert show.count("requestNotificationPermission()") == 1
    # Text only, never markup.
    assert "innerHTML" not in show
    # Its own element, so paintIndicator's hideAlertStatus() cannot remove it.
    assert "SETUP_BANNER_ID" in show and "STATUS_STRIP_ID" not in show


def test_offer_requires_default_permission_and_a_desktop_rule(tmp_path):
    helper = _rebuild(tmp_path, HELPER)
    fn = helper[helper.index("export function shouldOfferAlertSetup(") :]
    fn = fn[: fn.index("\n}\n")]
    assert "permission !== 'default'" in fn
    assert "includes('desktop')" in fn


def test_composable_installs_and_disposes_both(tmp_path):
    composable = _rebuild(tmp_path, COMPOSABLE)
    install = composable[composable.index("const install = () => {") :]
    install = install[: install.index("\n  };\n")]
    assert "loadRules().then(() => maybeOfferAlertSetup(rules.value));" in install
    assert "removeAudioUnlock = installAudioUnlock();" in install
    dispose = composable[composable.index("onScopeDispose(() => {") :]
    dispose = dispose[: dispose.index("\n  });\n")]
    assert "removeAudioUnlock()" in dispose
    assert "hideAlertSetup();" in dispose
    # Still gated on the feature flag via install().
    assert re.search(r"if \(isOn\) install\(\);", composable)


def test_new_inbound_built_in_default_is_still_toast_only(tmp_path):
    helper = _rebuild(tmp_path, HELPER)
    assert re.search(r"new_inbound:\s*\{[^}]*modalities:\s*\['toast'\]", helper)

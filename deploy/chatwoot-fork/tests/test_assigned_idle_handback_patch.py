"""Fork patch 0107: Inbox → Business Hours gets a "Return chat to AI after
agent idle" field, the per-inbox `assigned_idle_resolve_minutes` the agent's
lifecycle scanner reads (stale-handoff resolve). It rides on 0023's timing
form: one more INACTIVITY_FIELDS entry, loaded and saved with the other four.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

FORK = Path(__file__).resolve().parent.parent
P0107 = FORK / "patches" / "0107-inbox-assigned-idle-handback.patch"
TARGET = (
    "app/javascript/dashboard/routes/dashboard/settings/inbox/components/"
    "WeeklyAvailability.vue"
)
PRE_IMAGE = FORK / "fixtures" / "WeeklyAvailability.post-0023.vue"
KEY = "assigned_idle_resolve_minutes"


def _added() -> str:
    return "\n".join(
        l[1:] for l in P0107.read_text().splitlines()
        if l.startswith("+") and not l.startswith("+++")
    )


def test_touches_only_the_business_hours_form():
    files = [
        l.split(" b/", 1)[1] for l in P0107.read_text().splitlines()
        if l.startswith("diff --git ")
    ]
    assert files == [TARGET]


def test_no_later_patch_touches_the_same_file():
    later = [
        p.name for p in sorted((FORK / "patches").glob("*.patch"))
        if p.name > P0107.name and f"b/{TARGET}" in p.read_text(errors="ignore")
    ]
    assert later == []


def test_label_is_plain_language_and_explains_zero():
    added = _added()
    assert "Return chat to AI after agent idle (min)" in added
    assert "0 = never" in added
    assert "v-html" not in added


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_applies_to_the_real_post_0023_file_and_wires_load_and_save(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    dest = tmp_path / TARGET
    dest.parent.mkdir(parents=True)
    shutil.copy(PRE_IMAGE, dest)
    subprocess.run(
        ["git", "apply", "--whitespace=fix", str(P0107)], cwd=tmp_path, check=True
    )
    page = dest.read_text()
    # One form field, one data slot, read on load, sent on save.
    assert f"key: '{KEY}'" in page
    assert f"{KEY}: null," in page
    assert f"t.{KEY} ?? null" in page
    assert f"this.timing.{KEY}" in page
    # The four existing timers are untouched.
    for k in (
        "idle_warn_minutes",
        "idle_close_grace_minutes",
        "idle_close_out_of_hours_grace_minutes",
        "confirm_grace_minutes",
    ):
        assert f"this.timing.{k}" in page

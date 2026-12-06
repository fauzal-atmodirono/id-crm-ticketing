"""Fork patch 0105: the Escalation Routing Overview flags escalation email that
was not delivered. It rides on rows the page already loads (`delivery_problem`
from the in-flight endpoint), so the patch must touch only OverviewTab.vue and
must never render server text as HTML.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

FORK = Path(__file__).resolve().parent.parent
P0105 = FORK / "patches" / "0105-escalation-delivery-warning.patch"
OVERVIEW = "app/javascript/dashboard/views/escalationRouting/OverviewTab.vue"


def _added() -> str:
    return "\n".join(
        l[1:] for l in P0105.read_text().splitlines() if l.startswith("+") and not l.startswith("+++")
    )


def test_touches_only_the_overview_tab():
    files = [l.split(" b/", 1)[1] for l in P0105.read_text().splitlines() if l.startswith("diff --git ")]
    assert files == [OVERVIEW]


def test_badge_text_and_reasons_are_plain_language():
    added = _added()
    assert "Email not delivered" in added
    assert "sent back by the recipient" in added
    assert "could not be sent" in added
    assert "row.delivery_problem" in added
    for jargon in ("SMTP", "webhook", "API", "bounce_handler"):
        assert jargon not in added


def test_no_v_html():
    assert "v-html" not in _added()


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_applies_after_0101_and_overview_keeps_the_count(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for patch in sorted((FORK / "patches").glob("*.patch")):
        if f"b/{OVERVIEW}" in patch.read_text(errors="ignore"):
            subprocess.run(["git", "apply", f"--include={OVERVIEW}", str(patch)], cwd=tmp_path, check=True)
    page = (tmp_path / OVERVIEW).read_text()
    assert "Email not delivered" in page
    assert "cases have" in page and "email not delivered" in page

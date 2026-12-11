"""Fork patch 0133: the Escalate dialog marks the AI's suggested dealer (MOM #20).

With AI_ASK_DEALER_ENABLED the WhatsApp AI asks a low/medium-priority customer
which Proton dealer they use and stores the match as the conversation's
``suggested_dealer`` attribute; GET /escalation/dialog/:id returns it as
``suggested_dealer`` only when it is one of the dealer options. The dialog
shows that row with the same "AI suggests" badge the department chip uses and
pre-ticks it on a first escalation -- but only when nothing else is ticked
(the customer's confirmed dealer, ``customer_dealer``, still wins).

ProtonEscalateDialog.vue is created by 0110 and touched by no other patch
before this one, so the chain is provable anywhere git is installed.
"""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

FORK = Path(__file__).resolve().parent.parent
PATCHES = FORK / "patches"
P0133 = PATCHES / "0133-escalate-dialog-suggested-dealer.patch"
DIALOG = "app/javascript/dashboard/components-next/escalation/ProtonEscalateDialog.vue"
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def _fork_chain(tmp: Path) -> Path:
    """The dialog after every patch that names it, 0133 included."""
    subprocess.run(["git", "init", "-q", str(tmp)], check=True)
    for patch in sorted(PATCHES.glob("*.patch")):
        if patch.name > P0133.name:
            break
        text = patch.read_text(errors="ignore")
        if f"\n+++ b/{DIALOG}\n" in text:
            done = subprocess.run(
                ["git", "apply", f"--include={DIALOG}", str(patch)],
                cwd=tmp, capture_output=True, text=True,
            )
            assert done.returncode == 0, f"{patch.name}: {done.stderr}"
    return tmp


def _added() -> str:
    return "\n".join(
        line[1:] for line in P0133.read_text().splitlines()
        if line.startswith("+") and not line.startswith("+++")
    )


def test_patch_has_the_fork_header_and_touches_only_the_dialog():
    text = P0133.read_text()
    assert text.startswith("From: Proton CRM <noreply@proton.local>\nSubject: [PATCH] ")
    assert "\n---\n" in text
    touched = re.findall(r"^diff --git a/\S+ b/(\S+)", text, re.M)
    assert touched == [DIALOG]


@needs_git
def test_chain_applies_and_the_dealer_row_gets_the_ai_badge(tmp_path):
    page = (_fork_chain(tmp_path) / DIALOG).read_text()
    # The row knows it is the suggestion, gated like the department chip.
    assert "dealer.key === props.state.suggested_dealer" in page
    # Same badge markup as the department's.
    badge = (
        'class="px-1.5 text-xs font-medium rounded-full bg-n-iris-3 text-n-iris-11"'
    )
    assert page.count(badge) == 2
    assert 'v-if="dealer.suggested"' in page
    template = page[page.index("<template>"):]
    assert template.count("AI suggests") == 2


@needs_git
def test_suggested_dealer_is_pre_ticked_only_when_nothing_else_is(tmp_path):
    page = (_fork_chain(tmp_path) / DIALOG).read_text()
    body = page[page.index("function open()"):page.index("function close()")]
    assert "props.state.suggested_dealer" in body
    # The customer's own dealer is tried first; the suggestion only fills an
    # empty pick list.
    assert body.index("own") < body.index("suggestedDealer")
    assert "!pickedDealers.value.length" in body


def test_no_v_html_added():
    assert "v-html" not in _added()

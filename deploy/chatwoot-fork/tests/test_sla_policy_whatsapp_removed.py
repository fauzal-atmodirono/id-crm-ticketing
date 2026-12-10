"""Fork patch 0111: SLA Policies no longer shows a PIC WhatsApp number input.

The PIC WhatsApp number lives in Escalation Routing; the SLA field was unused by
the backend. ProtonSlaPoliciesPage.vue is created by patch 0025 and edited by
later ones, so we replay the chain (same approach as simulate_patch_chain.sh) in
a throwaway git repo and inspect the resulting file. The form default
`pic_whatsapp: null` stays so old rows keep loading and saving.
"""
import subprocess
import tempfile
from pathlib import Path

FORK = Path(__file__).resolve().parent.parent
PATCHES = sorted((FORK / "patches").glob("*.patch"))
NAME = "ProtonSlaPoliciesPage.vue"
VUE = "app/javascript/dashboard/views/ProtonSlaPoliciesPage.vue"


def _chain_file() -> str:
    with tempfile.TemporaryDirectory() as d:
        subprocess.run(["git", "init", "-q", "."], cwd=d, check=True)
        for p in PATCHES:
            if NAME not in p.read_text():
                continue
            r = subprocess.run(
                ["git", "apply", f"--include=*{NAME}", str(p)],
                cwd=d, capture_output=True, text=True,
            )
            assert r.returncode == 0, f"{p.name}: {r.stderr}"
        return (Path(d) / VUE).read_text()


def test_whatsapp_input_is_gone():
    src = _chain_file()
    assert "PIC WhatsApp number" not in src
    assert not [l for l in src.splitlines() if "v-model" in l and "pic_whatsapp" in l]


def test_neighbouring_fields_remain():
    # The page has no PIC email input (the brief assumed one); check the fields
    # either side of the removed block survive instead.
    src = _chain_file()
    assert "form.ack_minutes_by_channel_json" in src
    assert "form.engine_enabled" in src


def test_form_default_kept_so_old_rows_still_save():
    assert "pic_whatsapp: null" in _chain_file()

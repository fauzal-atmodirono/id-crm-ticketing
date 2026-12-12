"""Fork patch 0160: #proton-alert-setup sits bottom-left so it never overlaps
composer Send buttons (found in live Playwright RM-X05)."""

from __future__ import annotations

import subprocess
from pathlib import Path

FORK = Path(__file__).resolve().parent.parent
PATCHES = FORK / "patches"
P0160 = PATCHES / "0160-alert-setup-banner-position.patch"
HELPER = "app/javascript/dashboard/helper/protonAlerts.js"


def _rebuild(tmp_path: Path, rel: str) -> str:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for patch in sorted(PATCHES.glob("*.patch")):
        if f"\n+++ b/{rel}\n" in patch.read_text():
            subprocess.run(
                ["git", "apply", "--whitespace=fix", f"--include={rel}", str(patch)],
                cwd=tmp_path,
                check=True,
            )
    return (tmp_path / rel).read_text()


def test_patch_0160_applies_and_moves_banner_to_bottom_left(tmp_path):
    assert P0160.is_file()
    src = _rebuild(tmp_path, HELPER)
    setup_fn = src.split("export function showAlertSetup()", 1)[1].split("export function ", 1)[0]
    assert "bottom:12px;left:12px;" in setup_fn
    assert "bottom:12px;right:12px;" not in setup_fn
    assert "flex-wrap:wrap;" in setup_fn

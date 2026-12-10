"""Rebuild an upstream file's state after the fork patches before a given one.

For the patches that edit an UPSTREAM file the only honest check is against
that file as it stands after every earlier patch that names it. This helper
reads the pristine file from the reference checkout of Chatwoot (read-only
`git show 97bb8ec:<path>`), then applies each earlier patch that touches the
path, in number order, with `git apply --include=<path>` (as
simulate_patch_chain.sh does for fork-created files).

When the reference checkout is not on this machine (CI, another laptop) the
helper returns None and the caller skips: the hunk-text tests still run.
"""
import shutil
import subprocess
import tempfile
from pathlib import Path

PATCHES = Path(__file__).resolve().parent.parent / "patches"
REFERENCE = Path("/Users/yudaadipratama/Archive/chatwoot-fork-work/chatwoot")
UPSTREAM_REV = "97bb8ec"


def reference_available() -> bool:
    return REFERENCE.is_dir() and shutil.which("git") is not None


def rebuild(paths: list[str], before: str) -> Path | None:
    """A temp tree holding `paths` after every patch numbered below `before`
    (a patch file name such as '0120-team-reply-composer.patch'). None when the
    reference checkout is missing."""
    if not reference_available():
        return None
    root = Path(tempfile.mkdtemp())
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for path in paths:
        shown = subprocess.run(
            ["git", "-C", str(REFERENCE), "show", f"{UPSTREAM_REV}:{path}"],
            capture_output=True,
        )
        if shown.returncode != 0:
            shutil.rmtree(root, ignore_errors=True)
            return None
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(shown.stdout)
    for patch in sorted(PATCHES.glob("*.patch")):
        if patch.name >= before:
            continue
        text = patch.read_text()
        for path in paths:
            if f"\n+++ b/{path}\n" in text:
                subprocess.run(
                    ["git", "apply", f"--include={path}", str(patch)],
                    cwd=root,
                    check=True,
                )
    return root


def apply_check(root: Path, patch: Path, paths: list[str]) -> subprocess.CompletedProcess:
    """`git apply --check` of `patch` limited to `paths` on the rebuilt tree."""
    return subprocess.run(
        ["git", "apply", "--check", *[f"--include={p}" for p in paths], str(patch)],
        cwd=root,
        capture_output=True,
        text=True,
    )

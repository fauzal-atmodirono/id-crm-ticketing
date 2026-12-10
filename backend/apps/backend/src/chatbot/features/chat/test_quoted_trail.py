"""The backend port of the agent's strip_quoted_trail, pinned by the shared golden file."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from chatbot.features.chat.quoted_trail import strip_quoted_trail

_ROOT = Path(__file__).resolve().parents[7]
GOLDEN = json.loads((_ROOT / "contracts" / "quoted_trail.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", GOLDEN["cases"], ids=lambda c: c["name"])
def test_matches_golden(case: dict[str, Any]) -> None:
    assert strip_quoted_trail(case["input"]) == case["expected"]

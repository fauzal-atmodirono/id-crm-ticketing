from __future__ import annotations

import json
from pathlib import Path

import pytest

from chatbot.features.chat.whatsapp_numbers import (
    invalid_numbers,
    normalize_e164,
    split_numbers,
    valid_numbers,
)

# .../<repo>/backend/apps/backend/src/chatbot/features/chat/<this file>
_CONTRACT = Path(__file__).resolve().parents[7] / "contracts" / "whatsapp_numbers.json"
_CASES = json.loads(_CONTRACT.read_text())["cases"]


@pytest.mark.parametrize("case", _CASES, ids=[repr(c["raw"]) for c in _CASES])
def test_normalize_matches_golden(case: dict) -> None:
    assert normalize_e164(case["raw"]) == case["e164"]


def test_split_numbers_shapes() -> None:
    assert split_numbers(None) == []
    assert split_numbers("") == []
    assert split_numbers("+601, +602;+603\n+601") == ["+601", "+602", "+603"]
    assert split_numbers(["+601", "", " +602 "]) == ["+601", "+602"]


def test_valid_and_invalid_partition() -> None:
    values = ["+60123456789", "012-345 6789", "whatsapp:+60123456789"]
    assert valid_numbers(values) == ["+60123456789"]
    assert invalid_numbers(values) == ["012-345 6789"]

"""Schema check for the Tamil reply evaluation set (Task 10).

Only the shape is tested: the quality of the machine Tamil is scored by a
Tamil-speaking Proton reviewer via scripts/translation_ta_eval.py.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

_PATH = Path(__file__).parent / "fixtures" / "calibration_sets" / "translation_ta.json"


def _rows() -> list[dict]:
    return json.loads(_PATH.read_text(encoding="utf-8"))["cases"]


def test_set_has_thirty_rows_with_unique_ids() -> None:
    rows = _rows()
    assert len(rows) == 30
    assert len({r["id"] for r in rows}) == 30


def test_rows_have_the_expected_shape() -> None:
    for r in _rows():
        assert set(r) == {"id", "source_lang", "text", "reference_ta"}
        assert r["source_lang"] in {"en", "ms"}
        assert r["text"].strip()
        assert r["reference_ta"] == ""


def test_both_languages_are_represented_roughly_evenly() -> None:
    langs = [r["source_lang"] for r in _rows()]
    assert 12 <= langs.count("en") <= 18


def test_no_real_looking_pii() -> None:
    for r in _rows():
        assert not re.search(r"\+?60\d{8,}|\b0\d{2}-?\d{7,8}\b", r["text"])
        text = r["text"].replace("RM ", "RM")  # currency is not a plate
        assert not re.search(r"\b(?!RM)[A-Z]{1,3}\s?\d{3,4}\s?[A-Z]?\b", text), r["id"]

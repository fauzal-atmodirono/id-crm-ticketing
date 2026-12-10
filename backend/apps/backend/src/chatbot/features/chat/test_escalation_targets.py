"""The notified-targets record: who on a case has already been emailed.

Keys are stable strings ("dept:aftersales", "dealer:petaling_jaya") because
they are stored in a Chatwoot custom attribute and compared across requests;
a key that changed shape between two clicks would email the same person twice.
"""

from __future__ import annotations

from chatbot.features.chat.escalation_targets import (
    TARGETS_ATTR,
    display_name,
    join_names,
    keys_for,
    parse_targets,
    split_new,
    target_key,
    target_name,
)


def test_target_key_format() -> None:
    assert target_key("dept", "aftersales") == "dept:aftersales"
    assert target_key("dealer", "petaling_jaya") == "dealer:petaling_jaya"
    assert TARGETS_ATTR == "escalation_notified_targets"


def test_keys_for_strips_prefixes_and_dedupes() -> None:
    assert keys_for(["dept_Aftersales", "aftersales"], ["dealer_petaling_jaya"]) == [
        "dept:aftersales",
        "dealer:petaling_jaya",
    ]


def test_keys_for_keeps_order_departments_first_and_drops_blanks() -> None:
    assert keys_for(["cs", " ", "pre_sales"], ["kl_pj", "", "DEALER_kl_pj"]) == [
        "dept:cs",
        "dept:pre_sales",
        "dealer:kl_pj",
    ]


def test_parse_targets_tolerates_garbage() -> None:
    assert parse_targets(None) == {}
    assert parse_targets("x") == {}  # type: ignore[arg-type]
    assert parse_targets({"bad": 1}) == {}


def test_parse_targets_keeps_valid_keys_and_drops_bad_ones() -> None:
    raw = {
        "dept:aftersales": "2026-12-10T01:12:00+00:00",
        "dealer:petaling_jaya": "2026-12-10T01:13:00+00:00",
        "dept:": "t",
        "team:x": "t",
        3: "t",
    }
    assert parse_targets(raw) == {
        "dept:aftersales": "2026-12-10T01:12:00+00:00",
        "dealer:petaling_jaya": "2026-12-10T01:13:00+00:00",
    }


def test_parse_targets_keeps_a_notified_key_whose_timestamp_is_odd() -> None:
    # Dropping the key would email that person again; an odd timestamp only
    # costs the dialog its "at" text.
    assert parse_targets({"dept:aftersales": None}) == {"dept:aftersales": ""}


def test_split_new() -> None:
    assert split_new(["dept:a", "dealer:b"], {"dept:a": "t"}) == (["dealer:b"], ["dept:a"])


def test_display_names() -> None:
    assert display_name("dept:aftersales") == "Aftersales PIC"
    assert display_name("dept:cs") == "Customer Service PIC"
    assert display_name("dept:pre_sales") == "Pre-sales PIC"
    assert display_name("dealer:petaling_jaya") == "Petaling Jaya dealer"


def test_target_names() -> None:
    assert target_name("dept:aftersales") == "Aftersales"
    assert target_name("dept:cs") == "Customer Service"
    assert target_name("dept:pre_sales") == "Pre-sales"
    assert target_name("dealer:petaling_jaya") == "Petaling Jaya"


def test_join_names() -> None:
    assert join_names([]) == ""
    assert join_names(["A"]) == "A"
    assert join_names(["A", "B"]) == "A and B"
    assert join_names(["A", "B", "C"]) == "A, B and C"

"""The notified-targets record: who on a case has already been emailed.

Keys are stable strings ("dept:aftersales", "dealer:petaling_jaya") because
they are stored in a Chatwoot custom attribute and compared across requests;
a key that changed shape between two clicks would email the same person twice.
"""

from __future__ import annotations

from chatbot.features.chat.escalation_targets import (
    ACK_ATTR,
    NOTIFIED_ATTR,
    TARGETS_ATTR,
    acknowledges,
    display_name,
    is_first_escalation,
    join_names,
    keys_for,
    notified_targets,
    parse_targets,
    round_landed,
    round_update,
    split_new,
    split_sent,
    target_key,
    target_name,
    target_slugs,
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


# --- one round's rules, shared by the Escalate dialog and the label path -----

_AT = "2026-12-10T01:12:00+00:00"
_NOW = "2026-12-10T02:00:00+00:00"


def test_attribute_names() -> None:
    assert NOTIFIED_ATTR == "escalation_notified_at"
    assert ACK_ATTR == "escalation_customer_ack_at"


def test_target_slugs_by_kind_in_key_order() -> None:
    keys = ["dept:aftersales", "dealer:petaling_jaya", "dept:cs"]
    assert target_slugs(keys, "dept") == ["aftersales", "cs"]
    assert target_slugs(keys, "dealer") == ["petaling_jaya"]


def test_first_escalation_needs_no_record_no_stamp_and_no_ack() -> None:
    """R20: the customer is acknowledged once. A round that acknowledged the
    customer but reached nobody leaves only the ack stamp; the retry is
    still a first escalation for the targets, never for the customer."""
    assert is_first_escalation({}, {})
    assert not is_first_escalation({}, {"dept:aftersales": _AT})
    assert not is_first_escalation({NOTIFIED_ATTR: _AT}, {})
    assert not is_first_escalation({ACK_ATTR: _AT}, {})


def test_acknowledges_only_a_real_transport() -> None:
    assert acknowledges("email")
    assert acknowledges("conversation")
    assert not acknowledges(None)  # no acknowledgement requested
    assert not acknowledges("none")  # a phone call: the caller was spoken to


def test_split_sent_counts_only_true_as_sent() -> None:
    new = ["dept:aftersales", "dealer:petaling_jaya", "dealer:shah_alam"]
    results = {"dept:aftersales": True, "dealer:petaling_jaya": False}
    assert split_sent(new, results) == (
        ["dept:aftersales"],
        ["dealer:petaling_jaya", "dealer:shah_alam"],
    )
    assert split_sent(new, {}) == ([], new)


def test_round_update_first_round_writes_targets_stamp_and_ack() -> None:
    update = round_update({}, {}, ["dept:aftersales"], acked=True, now=_NOW)
    assert update == {
        TARGETS_ATTR: {"dept:aftersales": _NOW},
        NOTIFIED_ATTR: _NOW,
        ACK_ATTR: _NOW,
    }


def test_round_update_keeps_earlier_targets_and_the_stamp() -> None:
    attrs = {NOTIFIED_ATTR: _AT}
    update = round_update(
        attrs, {"dept:aftersales": _AT}, ["dealer:petaling_jaya"], acked=False, now=_NOW
    )
    assert update == {
        TARGETS_ATTR: {"dept:aftersales": _AT, "dealer:petaling_jaya": _NOW},
    }


def test_round_update_never_records_a_failed_leg() -> None:
    assert round_update({}, {}, [], acked=True, now=_NOW) == {ACK_ATTR: _NOW}
    assert round_update({}, {}, [], acked=False, now=_NOW) == {}


# --- R29: escalations that wrote no record -----------------------------------
#
# A case escalated before the record existed, by `escalate` added alone (the
# legacy path) or by the AI (notify()) has no record. Its dept_/dealer_ labels
# then count as notified -- but only when something says the case WAS
# escalated: the stamp or the `escalate` label. Otherwise a label is just a
# category and nobody was told.

_LABELS = ["vip", "dept_aftersales", "dealer_petaling_jaya"]


def test_labels_count_as_notified_on_a_stamped_case_without_a_record() -> None:
    assert notified_targets({NOTIFIED_ATTR: _AT}, _LABELS) == {
        "dept:aftersales": _AT,
        "dealer:petaling_jaya": _AT,
    }


def test_labels_count_as_notified_on_an_escalate_labelled_case_without_a_stamp() -> None:
    # No stamp, so no time: the entry carries none.
    assert notified_targets({}, ["Escalate", *_LABELS]) == {
        "dept:aftersales": "",
        "dealer:petaling_jaya": "",
    }


def test_labels_alone_are_not_notified() -> None:
    assert notified_targets({}, _LABELS) == {}
    # The acknowledgement stamp alone is a round that reached nobody.
    assert notified_targets({ACK_ATTR: _AT}, _LABELS) == {}
    assert notified_targets({NOTIFIED_ATTR: _AT}, None) == {}


def test_the_record_wins_over_the_labels() -> None:
    attrs = {TARGETS_ATTR: {"dept:aftersales": _AT}, NOTIFIED_ATTR: _AT}
    assert notified_targets(attrs, ["escalate", *_LABELS]) == {"dept:aftersales": _AT}


def test_the_label_path_does_not_count_the_escalate_label() -> None:
    """/escalation/notify's label path is called BECAUSE `escalate` is on the
    case, so there that label is no evidence of an earlier escalation; the
    stamp still is."""
    assert notified_targets({}, ["escalate", *_LABELS], escalate_label_counts=False) == {}
    assert notified_targets(
        {NOTIFIED_ATTR: _AT}, ["escalate", *_LABELS], escalate_label_counts=False
    ) == {"dept:aftersales": _AT, "dealer:petaling_jaya": _AT}


def test_an_escalate_label_makes_it_no_first_escalation() -> None:
    assert not is_first_escalation({}, {}, labels=["escalate"])
    assert is_first_escalation({}, {}, labels=["dept_aftersales"])
    assert is_first_escalation({}, {})


def test_round_update_seeds_label_targets_without_a_time_with_now() -> None:
    update = round_update(
        {}, {"dept:aftersales": ""}, ["dealer:petaling_jaya"], acked=False, now=_NOW
    )
    assert update == {
        TARGETS_ATTR: {"dept:aftersales": _NOW, "dealer:petaling_jaya": _NOW},
        NOTIFIED_ATTR: _NOW,
    }


def test_round_landed_needs_every_sent_target_and_the_stamp() -> None:
    stored = {TARGETS_ATTR: {"dept:aftersales": _AT, "dealer:petaling_jaya": _AT}}
    ok = ["dept:aftersales", "dealer:petaling_jaya"]
    assert round_landed({**stored, NOTIFIED_ATTR: _AT}, ok)
    assert not round_landed(stored, ok)  # no stamp
    assert not round_landed({NOTIFIED_ATTR: _AT, TARGETS_ATTR: {"dept:aftersales": _AT}}, ok)
    assert not round_landed({}, ok)

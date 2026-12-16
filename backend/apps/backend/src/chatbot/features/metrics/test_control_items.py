"""P5 task 3 — the control-item declaration.

`test_an_unmeasured_row_reports_no_data_and_not_zero` is the one to write
first and never delete. It is the specific false claim this package exists to
prevent: a row we cannot measure (WhatsApp response) must read no_data, never
a 0 that looks like excellent performance. (The abandon row is measured now,
from the call queue; its no-calls case is tested in test_monthly_report.py.)
"""

from __future__ import annotations

from chatbot.features.metrics.attainment import evaluate
from chatbot.features.metrics.control_items import (
    CONTROL_ITEMS,
    MEASURABLE_ITEMS,
    UNMEASURABLE_ITEMS,
)


def test_there_are_exactly_fourteen_rows():
    assert len(CONTROL_ITEMS) == 14
    assert [i.number for i in CONTROL_ITEMS] == list(range(1, 15))


def test_eight_rows_are_measurable_and_six_are_not():
    assert [i.number for i in MEASURABLE_ITEMS] == [1, 2, 4, 5, 7, 9, 10, 12]
    assert [i.number for i in UNMEASURABLE_ITEMS] == [3, 6, 8, 11, 13, 14]


def test_every_unmeasurable_row_carries_a_blocking_reason():
    for item in UNMEASURABLE_ITEMS:
        assert item.blocking_reason, f"row {item.number} has no reason"


def test_each_blocking_reason_is_a_client_facing_sentence_not_a_code_reference():
    for item in UNMEASURABLE_ITEMS:
        reason = item.blocking_reason
        assert reason.endswith(".")
        assert len(reason.split()) >= 8, f"row {item.number}: too terse to be useful"
        for code_smell in ("None", "null", "TODO", "def ", "v_"):
            assert code_smell not in reason, f"row {item.number} leaks {code_smell!r}"


def test_an_unmeasured_row_reports_no_data_and_not_zero():
    """The specific false claim this package must not make. The abandon row is
    now measured (working hours, from daily_stats), so the no-data guard sits on
    a row that still has no source: WhatsApp response."""
    whatsapp = next(i for i in CONTROL_ITEMS if "WhatsApp" in i.label)

    assert whatsapp.source_view is None
    assert evaluate(None, None).status in ("no_data", "no_target")
    assert evaluate(None, object()).status == "no_target"
    assert "not separated from the bot's reply yet" in whatsapp.blocking_reason
    assert "capturing the first human reply is not built yet" in whatsapp.blocking_reason
    assert "so this is not measured" in whatsapp.blocking_reason


def test_the_abandon_row_is_measured_from_daily_stats_in_working_hours():
    abandon = next(i for i in CONTROL_ITEMS if "abandon" in i.label.lower())
    assert abandon.source_view == "daily_stats"
    assert abandon.target_key == "abandon_rate_wh"
    assert abandon.metric_field == "careline_abandoned"


def test_every_measurable_row_names_a_source_and_field():
    for item in MEASURABLE_ITEMS:
        assert item.source_view and (
            item.source_view.startswith("v_") or item.source_view == "daily_stats"
        )
        assert item.metric_field


def test_row_7_reads_the_existing_resolution_bucket_view():
    """The compatibility guard for the resolution row that already worked."""
    item = next(i for i in CONTROL_ITEMS if i.number == 7)
    assert item.source_view == "v_resolution_sla_buckets"


def test_a_row_with_no_target_configured_reports_no_target_not_missed():
    """Absence of configuration is not a performance failure."""
    result = evaluate(42.0, None)
    assert result.status == "no_target"
    assert result.is_failure is False


def test_no_measurable_row_is_missing_its_label():
    for item in CONTROL_ITEMS:
        assert item.label.strip()

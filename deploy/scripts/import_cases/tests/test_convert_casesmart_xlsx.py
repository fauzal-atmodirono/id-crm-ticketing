"""Unit tests for the CaseSmart / Carfix Excel-to-JSONL converter and
importer.py extensions (private notes, email-only customers, metadata).
"""

from __future__ import annotations

import json
from pathlib import Path

import openpyxl
import pytest

import convert_casesmart_xlsx as conv
import importer
from test_import_cases import FakeApi, FakeBackdater, make_case, parse, run


def _make_workbook(path: Path, *, cases, phones=(), emails=(), was=()) -> Path:
    wb = openpyxl.Workbook()
    ws_cases = wb.active
    ws_cases.title = "Case List"
    ws_cases.append(
        [
            "No",
            "Reference No",
            "Status",
            "Escalated Level",
            "Car Number",
            "Complainant Name",
            "Complainant Phone",
            "Channel Source",
            "Smart Case Classification L1 Name",
            "Smart Case Classification L2 Name",
            "Aging",
            "Modified By Name",
            "Modified Date",
            "Next Alert",
        ]
    )
    for row in cases:
        ws_cases.append(row)

    ws_phone = wb.create_sheet("Phone Logs")
    ws_phone.append(
        ["ReferenceNo", "Initiator", "CallDate", "CallFrom", "CallTo", "CallType", "ChannelSource", "CaseStatusID", "PICName", "Remarks"]
    )
    for row in phones:
        ws_phone.append(row)

    ws_email = wb.create_sheet("Email Logs")
    ws_email.append(["ReferenceNo", "Sender", "Email", "Subject", "Message", "CreatedDate", "Attachments"])
    for row in emails:
        ws_email.append(row)

    ws_wa = wb.create_sheet("Whatsapp Logs")
    ws_wa.append(["ReferenceNo", "Direction", "CustomerName", "PhoneNo", "Message", "CreatedDate", "Attachments"])
    for row in was:
        ws_wa.append(row)

    wb.save(path)
    return path


def test_normalize_phone_handles_local_malaysian_and_na():
    assert conv.normalize_phone("601120191202") == "+601120191202"
    assert conv.normalize_phone("0163409979") == "+60163409979"
    assert conv.normalize_phone("+60 12-345 6789") == "+60123456789"
    assert conv.normalize_phone("NA") == ""
    assert conv.normalize_phone("na") == ""
    assert conv.normalize_phone(None) == ""


def test_convert_mixed_date_formats_private_notes_and_email_only_case(tmp_path: Path):
    xlsx = _make_workbook(
        tmp_path / "sample.xlsx",
        cases=[
            # 1. WhatsApp case with local 01... phone, all 3 log types, and attachments
            [1, "030626-PROEV-00001", "Closed", None, "VRB8239", "Aina", "0163409979", "Whatsapp", "Complaint", "Charging", 2, "Amir", "06/05/2026 17:30:00", "06/05/2026 18:00:00"],
            # 2. Email-only case with NA phone -> extracts customer email from Email Logs
            [2, "030626-PROEV-00002", "WIP", None, "NA", "Nor Hazlinah", "NA", "Email", "Inquiry", "Sales", 1, "Amir", "06/03/2026 16:58:44", "06/04/2026 10:00:00"],
            # 3. Anonymous case (Na / na) -> skipped by default
            [3, "030626-PROEV-00003", "Closed", None, "na", "Na", "na", "Phone Call", "Inquiry", "Sales", "", "Azhar", "06/03/2026 15:31:42", "06/03/2026 17:30:00"],
        ],
        phones=[
            # MM/DD/YYYY -> June 3, 2026
            ["030626-PROEV-00001", None, "06/03/2026 17:30:52", None, None, "Inbound", "Whatsapp", "Open", "Fizi", "Operator note"],
            ["030626-PROEV-00002", None, "06/03/2026 16:51:36", None, None, "Inbound", "Email", "Open", None, "Email inquiry logged"],
            ["030626-PROEV-00003", None, "06/03/2026 15:31:42", None, None, "Inbound", "Phone Call", "Closed", None, "Anonymous trade-in inquiry"],
        ],
        emails=[
            # DD/MM/YYYY -> June 5, 2026 (escalation email -> private)
            ["030626-PROEV-00001", "customersupport@cc.pronet.my", "dealer@example.com;pic@proton.com", "Case ID: [030626-PROEV-00001]", "Escalated to dealer.", "05/06/2026 14:29:30", "https://img.carfix.my/a.jpeg"],
            # DD/MM/YYYY -> June 3, 2026 (direct customer email -> public)
            ["030626-PROEV-00002", "hazlinah@drb-hicom.com", "customersupport@cc.pronet.my", "Check order status", "Hi, checking order.", "03/06/2026 16:45:43", ""],
            ["030626-PROEV-00002", "customersupport@cc.pronet.my", "hazlinah@drb-hicom.com", "Re: Check order status", "Please share receipt.", "03/06/2026 16:53:41", ""],
        ],
        was=[
            # DD/MM/YYYY -> June 3, 2026 (earliest timestamp!)
            ["030626-PROEV-00001", "Inbound", "Aina", "60163409979", "Charger error", "03/06/2026 17:20:00", "https://img.carfix.my/wa.jpeg"],
            ["030626-PROEV-00001", "Outbound", "Aina", "60163409979", "Checking now", "03/06/2026 17:25:00", ""],
        ],
    )

    out_path = tmp_path / "cases.jsonl"
    rc = conv.main([str(xlsx), "-o", str(out_path)])
    assert rc == 0

    lines = out_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2

    parsed, errors = importer.parse_cases(lines)
    assert errors == []
    assert len(parsed) == 2

    c1, c2 = parsed
    # Case 1: normalized phone, June 3 earliest timestamp, 4 messages in chronological order
    assert c1.case_id == "030626-PROEV-00001"
    assert c1.case_ref == "030626-PROEV-00001"
    assert c1.phone == "+60163409979"
    assert c1.plate == "VRB8239"
    assert c1.status == "resolved"
    assert c1.case_type == "Complaint"
    assert c1.division == "Charging"
    assert c1.created_at.isoformat() == "2026-06-03T17:20:00+08:00"
    assert [(m.role, m.private, m.at.isoformat()) for m in c1.messages] == [
        ("incoming", False, "2026-06-03T17:20:00+08:00"),
        ("outgoing", False, "2026-06-03T17:25:00+08:00"),
        ("outgoing", True, "2026-06-03T17:30:52+08:00"),
        ("outgoing", True, "2026-06-05T14:29:30+08:00"),
    ]
    assert "https://img.carfix.my/wa.jpeg" in c1.messages[0].text
    assert "https://img.carfix.my/a.jpeg" in c1.messages[3].text

    # Case 2: email-only customer, NA plate stripped, direct emails public, phone log private
    assert c2.case_id == "030626-PROEV-00002"
    assert c2.phone == ""
    assert c2.email == "hazlinah@drb-hicom.com"
    assert c2.plate == ""
    assert c2.status == "open"
    assert [(m.role, m.private) for m in c2.messages] == [
        ("incoming", False),  # 16:45 customer email
        ("outgoing", True),   # 16:51 phone log note
        ("outgoing", False),  # 16:53 support reply to customer
    ]


class ExtendedFakeApi(FakeApi):
    async def find_contact_by_email(self, email):
        return 42 if email in self.existing else None

    async def create_contact(self, name, phone, plate, *, email=""):
        self.writes.append(("create_contact", phone, email))
        return 44

    async def post_message(self, display_id, role, text, *, private=False):
        self.writes.append(("post_message", display_id, role, text, private))
        self._next_msg += 1
        return self._next_msg


async def test_importer_posts_private_notes_and_email_only_contact():
    raw = make_case("030626-PROEV-99999", n=1, status="open")
    raw["case_ref"] = "030626-PROEV-99999"
    raw["channel"] = "Email"
    raw["case_type"] = "Inquiry"
    raw["division"] = "Sales"
    raw["customer"] = {"name": "Email Customer", "email": "cust@example.com", "plate": ""}
    raw["messages"].append(
        {
            "at": "2025-03-01T09:15:00+08:00",
            "from": "agent",
            "text": "[Phone Log] Internal note",
            "attachments": [],
            "private": True,
        }
    )

    api, bd = ExtendedFakeApi(), FakeBackdater()
    report = await run(parse(raw), api, bd, apply=True)
    assert report.imported == 1
    assert ("create_contact", "", "cust@example.com") in api.writes

    posted = [w for w in api.writes if w[0] == "post_message"]
    assert [(w[2], w[4]) for w in posted] == [("incoming", False), ("outgoing", True)]

    attrs = [w[2] for w in api.writes if w[0] == "set_attributes"][0]
    assert attrs["case_ref"] == "030626-PROEV-99999"
    assert attrs["case_type"] == "Inquiry"
    assert attrs["division"] == "Sales"
    assert attrs["case_category"] == "Sales"
    assert attrs["channel"] == "Email"
    assert attrs["imported_channel"] == "Email"


async def test_pg_backdater_sets_resolved_status_without_calling_toggle_status():
    raw = make_case("030626-PROEV-88888", n=2, status="resolved")
    api = ExtendedFakeApi()

    class StatusFakeBackdater(FakeBackdater):
        supports_status_write = True

        def backdate(self, *, display_id, case_id, created_at, stamps, last_activity_at, status=None):
            self.calls.append(dict(display_id=display_id, case_id=case_id, status=status))

    bd = StatusFakeBackdater()
    report = await run(parse(raw), api, bd, apply=True)
    assert report.imported == 1
    assert not any(w[0] == "resolve" for w in api.writes)
    assert bd.calls == [{"display_id": 501, "case_id": "030626-PROEV-88888", "status": "resolved"}]


def test_mirror_attachments_dedupes_caches_and_rewrites_urls():
    import mirror_attachments

    uploads = []

    class FakeUploader:
        def upload(self, object_path, data, content_type):
            uploads.append((object_path, data, content_type))

    fetched = []

    def fake_fetch(url):
        fetched.append(url)
        return (b"img-bytes", "image/jpeg")

    records = [
        {
            "case_id": "030626-PROEV-1",
            "messages": [
                {"at": "2026-06-03T10:00:00+08:00", "from": "customer", "text": "a", "attachments": ["https://img.carfix.my/Data/p1.jpeg"]},
                {"at": "2026-06-03T10:05:00+08:00", "from": "agent", "text": "b", "attachments": ["https://img.carfix.my/Data/p1.jpeg"]},
            ],
        }
    ]
    rewritten, manifest, stats = mirror_attachments.mirror_records(
        records,
        bucket="pronet-hist",
        prefix="hist",
        fetcher=fake_fetch,
        uploader=FakeUploader(),
    )
    assert stats.total_links == 2
    assert stats.unique_urls == 1
    assert stats.mirrored == 1
    assert len(fetched) == 1 and len(uploads) == 1
    new_url = rewritten[0]["messages"][0]["attachments"][0]
    assert new_url.startswith("https://storage.googleapis.com/pronet-hist/hist/")
    assert new_url.endswith("/p1.jpeg")
    assert rewritten[0]["messages"][1]["attachments"][0] == new_url

    # Re-run with saved manifest skips download & upload completely
    rewritten2, _, stats2 = mirror_attachments.mirror_records(
        records,
        bucket="pronet-hist",
        prefix="hist",
        manifest=manifest,
        fetcher=fake_fetch,
        uploader=FakeUploader(),
    )
    assert stats2.reused_from_manifest == 1
    assert stats2.mirrored == 0
    assert len(fetched) == 1
    assert rewritten2[0]["messages"][0]["attachments"][0] == new_url


def test_multi_workbook_dedup_and_agent_map(tmp_path: Path):
    row_wip = [1, "030626-PROEV-10001", "WIP", None, "WAA1234", "Aina", "60123456789", "Whatsapp", "Inquiry", "Sales", 1, "Joel Lee Kwan Teng", "06/03/2026 10:00:00", None]
    row_closed = [1, "030626-PROEV-10001", "Closed", None, "WAA1234", "Aina", "60123456789", "Whatsapp", "Inquiry", "Sales", 1, "Joel Lee Kwan Teng", "06/04/2026 10:00:00", None]
    wa_msg = ["030626-PROEV-10001", "Inbound", "Aina", "60123456789", "Hi", "03/06/2026 09:00:00", ""]

    d = tmp_path / "exports"
    d.mkdir()
    _make_workbook(d / "2026-05.xlsx", cases=[row_wip], was=[wa_msg])
    _make_workbook(d / "2026-06.xlsx", cases=[row_closed], was=[wa_msg])

    agent_csv = tmp_path / "agents.csv"
    agent_csv.write_text("name,email\nJoel Lee Kwan Teng,joel@proton.com\n", encoding="utf-8")

    out_jsonl = tmp_path / "merged.jsonl"
    rc = conv.main([str(d), "-o", str(out_jsonl), "--agent-map", str(agent_csv)])
    assert rc == 0
    recs = [json.loads(l) for l in out_jsonl.read_text(encoding="utf-8").splitlines()]
    assert len(recs) == 1
    assert recs[0]["status"] == "resolved"  # later export wins
    assert len(recs[0]["messages"]) == 1    # duplicate message deduped
    assert recs[0]["agent_email"] == "joel@proton.com"


async def test_checkpoint_and_concurrency_resume(tmp_path: Path):
    ckpt = tmp_path / "import.ckpt"
    ckpt.write_text("C-1\n", encoding="utf-8")
    api, bd = ExtendedFakeApi(), FakeBackdater()
    cases = parse(make_case("C-1", phone="+60000000001"), make_case("C-2", phone="+60000000002"), make_case("C-3", phone="+60000000003"))
    report = await importer.run_import(
        cases, api=api, backdater=bd, inbox_id=7, apply=True, out=lambda *_: None, checkpoint_path=ckpt, concurrency=2
    )
    assert report.skipped == 1 and report.imported == 2
    saved = set(ckpt.read_text(encoding="utf-8").splitlines())
    assert saved == {"C-1", "C-2", "C-3"}

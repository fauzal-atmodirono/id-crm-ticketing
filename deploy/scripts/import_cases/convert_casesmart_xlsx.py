"""Convert PRONET's legacy CaseSmart / Carfix Excel export into JSONL for `importer.py`.

Expected workbook sheets (from `CRMReport_20260605 Sample migration data.xlsx`):
  - `Case List`     (dates: MM/DD/YYYY HH:MM:SS)
  - `Phone Logs`    (dates: MM/DD/YYYY HH:MM:SS) -> imported as agent private notes
  - `Email Logs`    (dates: DD/MM/YYYY HH:MM:SS) -> dealer/team emails as private notes;
                                                    direct customer emails on Email cases as public messages
  - `Whatsapp Logs` (dates: DD/MM/YYYY HH:MM:SS) -> Inbound=customer, Outbound=agent (public)

Usage:
    python3 deploy/scripts/import_cases/convert_casesmart_xlsx.py \
        CRMReport_20260605_Sample_migration_data.xlsx \
        -o cases.jsonl [--limit 2] [--refs 030626-PROEV-31724,030626-PROEV-31691]
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import openpyxl

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import importer  # noqa: E402
import mirror_attachments  # noqa: E402

NA_VALUES = {"", "na", "n/a", "-", "none", "nil", "null"}
INTERNAL_EMAIL_DOMAINS = ("@cc.pronet.my", "@proton.com", "@acotech.my")
SUPPORT_EMAIL = "customersupport@cc.pronet.my"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
URL_RE = re.compile(r"^https?://\S+$")

MYT = timezone(timedelta(hours=8))


@dataclass
class ConversionStats:
    total_rows: int = 0
    converted: int = 0
    skipped: list[tuple[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    whatsapp_messages: int = 0
    phone_log_notes: int = 0
    email_messages: int = 0
    attachments: int = 0


def _clean(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _is_na(value: Any) -> bool:
    return _clean(value).lower() in NA_VALUES


def normalize_phone(raw: Any, default_cc: str = "60") -> str:
    """Normalize Malaysian / international phone strings to E.164 (`+60...`).

    Returns `""` for NA/blank or non-phone text.
    """
    text = _clean(raw)
    if text.lower() in NA_VALUES:
        return ""
    # Strip trailing ".0" from Excel numeric cells if any
    if re.fullmatch(r"\d+\.0", text):
        text = text[:-2]
    digits = re.sub(r"\D+", "", text)
    if not digits:
        return ""
    if digits.startswith("00"):
        digits = digits[2:]
    elif digits.startswith("0"):
        digits = default_cc + digits[1:]
    candidate = f"+{digits}"
    if not importer.PHONE_RE.match(candidate):
        return ""
    return candidate


def parse_timestamp(raw: Any, fmt: str, tz: timezone = MYT) -> datetime:
    """Parse a CaseSmart timestamp string (or Excel datetime) with explicit timezone."""
    if isinstance(raw, datetime):
        return raw.replace(tzinfo=tz) if raw.tzinfo is None else raw
    text = _clean(raw)
    if not text:
        raise ValueError("empty timestamp")
    return datetime.strptime(text, fmt).replace(tzinfo=tz)


def map_status(raw: Any) -> str:
    val = _clean(raw).lower()
    if val in ("closed", "resolved", "complete", "completed"):
        return "resolved"
    return "open"


def _load_sheet(wb: openpyxl.Workbook, name: str) -> list[dict[str, Any]]:
    if name not in wb.sheetnames:
        return []
    ws = wb[name]
    rows = [r for r in ws.iter_rows(values_only=True) if any(c is not None and str(c).strip() != "" for c in r)]
    if not rows:
        return []
    headers = [_clean(h) for h in rows[0]]
    return [dict(zip(headers, r)) for r in rows[1:]]


def _extract_customer_email(email_rows: list[dict[str, Any]]) -> str:
    """For Email-channel cases without a phone number, find the customer's email address."""
    for row in email_rows:
        sender = _clean(row.get("Sender")).lower()
        if EMAIL_RE.match(sender) and not any(sender.endswith(d) for d in INTERNAL_EMAIL_DOMAINS):
            return sender
    for row in email_rows:
        for addr in re.split(r"[;,]", _clean(row.get("Email"))):
            addr = addr.strip().lower()
            if EMAIL_RE.match(addr) and not any(addr.endswith(d) for d in INTERNAL_EMAIL_DOMAINS):
                return addr
    return ""


def _parse_attachments(raw: Any) -> list[str]:
    text = _clean(raw)
    if not text or text.lower() in NA_VALUES:
        return []
    urls = []
    for part in re.split(r"[\s,;]+", text):
        part = part.strip()
        if part and URL_RE.match(part):
            urls.append(part)
    return urls


def _format_phone_log(row: dict[str, Any]) -> str:
    parts = [p for p in (_clean(row.get("ChannelSource")), _clean(row.get("CallType")), _clean(row.get("CaseStatusID"))) if p]
    header = f"[Phone Log · {' · '.join(parts)}]" if parts else "[Phone Log]"
    meta_bits = []
    pic = _clean(row.get("PICName"))
    if pic and not _is_na(pic):
        meta_bits.append(f"PIC: {pic}")
    initiator = _clean(row.get("Initiator"))
    if initiator and not _is_na(initiator):
        meta_bits.append(f"Initiator: {initiator}")
    remarks = _clean(row.get("Remarks"))
    lines = [header]
    if meta_bits:
        lines.append(" | ".join(meta_bits))
    if remarks:
        lines.append(remarks)
    return "\n".join(lines).strip()


def _format_email_log(row: dict[str, Any], *, is_private: bool) -> str:
    sender = _clean(row.get("Sender"))
    recipients = _clean(row.get("Email"))
    subject = _clean(row.get("Subject"))
    body = _clean(row.get("Message"))
    prefix = "[Email Escalation Log]" if is_private else "[Email]"
    header_lines = [prefix]
    if sender:
        header_lines.append(f"From: {sender}")
    if recipients:
        header_lines.append(f"To: {recipients}")
    if subject:
        header_lines.append(f"Subject: {subject}")
    if body:
        return "\n".join(header_lines) + "\n\n" + body
    return "\n".join(header_lines)


def load_agent_map(path: Path | None) -> dict[str, str]:
    """Load optional CSV mapping CaseSmart operator `Modified By Name` -> email."""
    if path is None:
        return {}
    mapping: dict[str, str] = {}
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            name = _clean(row.get("name") or row.get("operator_name") or row.get("modified_by")).lower()
            email = _clean(row.get("email") or row.get("agent_email")).lower()
            if name and email and EMAIL_RE.match(email):
                mapping[name] = email
    return mapping


def expand_input_paths(inputs: list[Path]) -> list[Path]:
    """Accept one or more `.xlsx` files or directories containing `.xlsx` files."""
    files: list[Path] = []
    for p in inputs:
        if p.is_dir():
            files.extend(sorted(f for f in p.glob("*.xlsx") if not f.name.startswith("~$")))
        else:
            files.append(p)
    return files


def convert_workbooks(
    xlsx_paths: list[Path],
    *,
    tz: timezone = MYT,
    refs: set[str] | None = None,
    limit: int | None = None,
    allow_anonymous: bool = False,
    agent_map: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], ConversionStats]:
    """Convert one or more CaseSmart Excel workbooks into deduplicated JSONL-ready
    case dicts (safe across overlapping monthly 2024-2026 exports)."""
    case_rows_by_ref: dict[str, dict[str, Any]] = {}
    case_ref_order: list[str] = []
    phones_by_ref: dict[str, list[dict[str, Any]]] = defaultdict(list)
    emails_by_ref: dict[str, list[dict[str, Any]]] = defaultdict(list)
    wa_by_ref: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen_phone: set[tuple] = set()
    seen_email: set[tuple] = set()
    seen_wa: set[tuple] = set()
    total_rows = 0

    for xlsx_path in xlsx_paths:
        wb = openpyxl.load_workbook(xlsx_path, data_only=True)
        for r in _load_sheet(wb, "Case List"):
            total_rows += 1
            ref = _clean(r.get("Reference No"))
            if not ref:
                continue
            if ref not in case_rows_by_ref:
                case_ref_order.append(ref)
            case_rows_by_ref[ref] = r  # later export wins for latest status
        for r in _load_sheet(wb, "Phone Logs"):
            ref = _clean(r.get("ReferenceNo"))
            key = (ref, _clean(r.get("CallDate")), _clean(r.get("CallType")), _clean(r.get("Remarks")))
            if ref and key not in seen_phone:
                seen_phone.add(key)
                phones_by_ref[ref].append(r)
        for r in _load_sheet(wb, "Email Logs"):
            ref = _clean(r.get("ReferenceNo"))
            key = (ref, _clean(r.get("CreatedDate")), _clean(r.get("Sender")), _clean(r.get("Subject")), _clean(r.get("Message"))[:120])
            if ref and key not in seen_email:
                seen_email.add(key)
                emails_by_ref[ref].append(r)
        for r in _load_sheet(wb, "Whatsapp Logs"):
            ref = _clean(r.get("ReferenceNo"))
            key = (ref, _clean(r.get("CreatedDate")), _clean(r.get("Direction")), _clean(r.get("Message"))[:120], _clean(r.get("Attachments")))
            if ref and key not in seen_wa:
                seen_wa.add(key)
                wa_by_ref[ref].append(r)

    return _build_records(
        [case_rows_by_ref[r] for r in case_ref_order],
        phones_by_ref=phones_by_ref,
        emails_by_ref=emails_by_ref,
        wa_by_ref=wa_by_ref,
        total_rows=total_rows,
        tz=tz,
        refs=refs,
        limit=limit,
        allow_anonymous=allow_anonymous,
        agent_map=agent_map or {},
    )


def convert_workbook(
    xlsx_path: Path,
    *,
    tz: timezone = MYT,
    refs: set[str] | None = None,
    limit: int | None = None,
    allow_anonymous: bool = False,
    agent_map: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], ConversionStats]:
    """Convert a single CaseSmart Excel workbook into validated JSONL-ready case dicts."""
    return convert_workbooks(
        [xlsx_path],
        tz=tz,
        refs=refs,
        limit=limit,
        allow_anonymous=allow_anonymous,
        agent_map=agent_map,
    )


def _build_records(
    case_rows: list[dict[str, Any]],
    *,
    phones_by_ref: dict[str, list[dict[str, Any]]],
    emails_by_ref: dict[str, list[dict[str, Any]]],
    wa_by_ref: dict[str, list[dict[str, Any]]],
    total_rows: int,
    tz: timezone,
    refs: set[str] | None,
    limit: int | None,
    allow_anonymous: bool,
    agent_map: dict[str, str],
) -> tuple[list[dict[str, Any]], ConversionStats]:
    stats = ConversionStats(total_rows=total_rows)
    records: list[dict[str, Any]] = []

    for row in case_rows:
        ref = _clean(row.get("Reference No"))
        if not ref:
            stats.skipped.append(("<missing>", "missing Reference No"))
            continue
        if refs is not None and ref not in refs:
            continue

        c_phones = phones_by_ref.get(ref, [])
        c_emails = emails_by_ref.get(ref, [])
        c_was = wa_by_ref.get(ref, [])

        channel = _clean(row.get("Channel Source"))
        name = _clean(row.get("Complainant Name"))
        if _is_na(name):
            name = ""
            for w in c_was:
                wn = _clean(w.get("CustomerName"))
                if wn and not _is_na(wn):
                    name = wn
                    break

        phone = normalize_phone(row.get("Complainant Phone"))
        if not phone:
            for w in c_was:
                phone = normalize_phone(w.get("PhoneNo"))
                if phone:
                    break
        if not phone:
            for p in c_phones:
                phone = normalize_phone(p.get("CallFrom")) or normalize_phone(p.get("CallTo"))
                if phone:
                    break

        customer_email = ""
        if channel.lower() == "email" or not phone:
            customer_email = _extract_customer_email(c_emails)

        if not phone and not customer_email:
            if allow_anonymous:
                customer_email = f"anonymous+{re.sub(r'[^A-Za-z0-9_.-]+', '-', ref).lower()}@imported.invalid"
                if not name:
                    name = f"Anonymous ({ref})"
                stats.warnings.append(f"{ref}: no phone or email; used synthetic address {customer_email}")
            else:
                stats.skipped.append((ref, "missing both customer phone and customer email"))
                continue

        if not name:
            name = customer_email.split("@")[0] if customer_email else phone

        plate = _clean(row.get("Car Number"))
        if _is_na(plate):
            plate = ""

        messages: list[dict[str, Any]] = []

        # 1. WhatsApp turns (customer-facing public messages)
        for w in c_was:
            ts = parse_timestamp(w.get("CreatedDate"), "%d/%m/%Y %H:%M:%S", tz)
            direction = _clean(w.get("Direction")).lower()
            sender_role = "customer" if direction == "inbound" else "agent"
            text = _clean(w.get("Message"))
            atts = _parse_attachments(w.get("Attachments"))
            if not text and not atts:
                continue
            messages.append(
                {
                    "at": ts.isoformat(),
                    "from": sender_role,
                    "text": text,
                    "attachments": atts,
                    "private": False,
                }
            )
            stats.whatsapp_messages += 1
            stats.attachments += len(atts)

        # 2. Phone / Operator Logs (internal private notes)
        for p in c_phones:
            ts = parse_timestamp(p.get("CallDate"), "%m/%d/%Y %H:%M:%S", tz)
            text = _format_phone_log(p)
            if not text:
                continue
            messages.append(
                {
                    "at": ts.isoformat(),
                    "from": "agent",
                    "text": text,
                    "attachments": [],
                    "private": True,
                }
            )
            stats.phone_log_notes += 1

        # 3. Email Logs (dealer/internal escalations = private notes;
        #    direct customer emails on Email-channel cases = public)
        for e in c_emails:
            ts = parse_timestamp(e.get("CreatedDate"), "%d/%m/%Y %H:%M:%S", tz)
            sender = _clean(e.get("Sender")).lower()
            recip_list = [a.strip().lower() for a in re.split(r"[;,]", _clean(e.get("Email"))) if a.strip()]
            is_direct_customer = (
                channel.lower() == "email"
                and bool(customer_email)
                and (
                    sender == customer_email
                    or (sender == SUPPORT_EMAIL and customer_email in recip_list)
                )
            )
            is_private = not is_direct_customer
            sender_role = "customer" if (is_direct_customer and sender == customer_email) else "agent"
            text = _format_email_log(e, is_private=is_private)
            atts = _parse_attachments(e.get("Attachments"))
            if not text and not atts:
                continue
            messages.append(
                {
                    "at": ts.isoformat(),
                    "from": sender_role,
                    "text": text,
                    "attachments": atts,
                    "private": is_private,
                }
            )
            stats.email_messages += 1
            stats.attachments += len(atts)

        if not messages:
            stats.skipped.append((ref, "no log messages across Phone/Email/Whatsapp sheets"))
            continue

        messages.sort(key=lambda m: m["at"])

        # Earliest log timestamp is the true case creation time; fall back to Modified Date
        created_at = messages[0]["at"]
        if not created_at:
            created_at = parse_timestamp(row.get("Modified Date"), "%m/%d/%Y %H:%M:%S", tz).isoformat()

        customer_obj: dict[str, str] = {"name": name, "plate": plate}
        if phone:
            customer_obj["phone"] = phone
        if customer_email:
            customer_obj["email"] = customer_email

        modified_by = _clean(row.get("Modified By Name"))
        clean_mod = "" if _is_na(modified_by) else modified_by
        mapped_email = agent_map.get(clean_mod.lower(), "") if clean_mod else ""
        record: dict[str, Any] = {
            "case_id": ref,
            "case_ref": ref,
            "created_at": created_at,
            "customer": customer_obj,
            "messages": messages,
            "status": map_status(row.get("Status")),
            "channel": channel,
            "case_type": _clean(row.get("Smart Case Classification L1 Name")),
            "division": _clean(row.get("Smart Case Classification L2 Name")),
            "modified_by": clean_mod,
            **({"agent_email": mapped_email} if mapped_email else {}),
        }
        records.append(record)
        stats.converted += 1

        if limit is not None and len(records) >= limit:
            break

    return records, stats


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Convert one or more PRONET CaseSmart Excel exports (.xlsx or directory) into JSONL for importer.py."
    )
    p.add_argument("xlsx", type=Path, nargs="+", help="Path(s) to CaseSmart .xlsx file(s) or a directory of .xlsx files")
    p.add_argument("-o", "--out", type=Path, required=True, help="Output JSONL path")
    p.add_argument("--limit", type=int, help="Convert only the first N valid cases (e.g. 2 for pilot)")
    p.add_argument("--refs", help="Comma-separated Reference No list to extract specifically")
    p.add_argument(
        "--allow-anonymous",
        action="store_true",
        help="Include cases with neither phone nor email using a deterministic synthetic @imported.invalid email",
    )
    p.add_argument("--agent-map", type=Path, help="Optional CSV (name,email) mapping Modified By Name -> agent_email")
    p.add_argument("--mirror-gcs-bucket", help="Optional GCS bucket to mirror attachment URLs into (Phase 2B)")
    p.add_argument("--mirror-gcs-prefix", default="historical-attachments", help="Object prefix inside GCS bucket")
    p.add_argument("--mirror-base-url", help="Optional base URL for rewritten mirrored attachment links")
    p.add_argument("--mirror-manifest", type=Path, help="Resumable JSON manifest for GCS attachment mirroring")
    p.add_argument("--mirror-dry-run", action="store_true", help="Compute GCS URLs without uploading")
    p.add_argument("--tz-offset", type=int, default=8, help="UTC offset in hours for naive Excel dates (default: 8 for MYT)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    tz = timezone(timedelta(hours=args.tz_offset))
    refs = {r.strip() for r in args.refs.split(",") if r.strip()} if args.refs else None
    input_files = expand_input_paths(args.xlsx)
    if not input_files:
        print("ERROR: no .xlsx files found", file=sys.stderr)
        return 1

    records, stats = convert_workbooks(
        input_files,
        tz=tz,
        refs=refs,
        limit=args.limit,
        allow_anonymous=args.allow_anonymous,
        agent_map=load_agent_map(args.agent_map),
    )

    if args.mirror_gcs_bucket:
        manifest = mirror_attachments.load_manifest(args.mirror_manifest)
        records, updated, mstats = mirror_attachments.mirror_records(
            records,
            bucket=args.mirror_gcs_bucket,
            prefix=args.mirror_gcs_prefix,
            base_url=args.mirror_base_url,
            manifest=manifest,
            dry_run=args.mirror_dry_run,
        )
        mirror_attachments.save_manifest(args.mirror_manifest, updated)
        print(
            f"Attachment mirror ({args.mirror_gcs_bucket}): {mstats.mirrored} mirrored, "
            f"{mstats.reused_from_manifest} cached, {len(mstats.failed)} failed"
        )

    lines = [json.dumps(r, ensure_ascii=False) for r in records]
    # Validate every generated line against importer.parse_cases before writing
    parsed, errors = importer.parse_cases(lines)
    if errors:
        print(f"ERROR: {len(errors)} generated line(s) failed importer.parse_cases validation:", file=sys.stderr)
        for err in errors[:20]:
            print(f"  {err}", file=sys.stderr)
        return 1

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")

    src_label = input_files[0].name if len(input_files) == 1 else f"{len(input_files)} workbooks"
    print(
        f"Converted {len(parsed)} case(s) from {src_label} -> {args.out}\n"
        f"  WhatsApp turns : {stats.whatsapp_messages}\n"
        f"  Phone log notes: {stats.phone_log_notes} (private)\n"
        f"  Email logs     : {stats.email_messages}\n"
        f"  Attachment URLs: {stats.attachments}\n"
        f"  Skipped        : {len(stats.skipped)}"
    )
    for ref, reason in stats.skipped:
        print(f"    skip {ref}: {reason}")
    for warn in stats.warnings:
        print(f"    warn {warn}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

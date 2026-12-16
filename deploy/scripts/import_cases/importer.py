"""Historical case importer (Task 18, MOM #29): bring Proton's past cases into
the CRM as Chatwoot conversations that carry their ORIGINAL timestamps.

    python3 deploy/scripts/import_cases/importer.py cases.jsonl --inbox-id N            # dry run (default)
    python3 deploy/scripts/import_cases/importer.py cases.jsonl --inbox-id N --apply \\
        --database-url-env CHATWOOT_DATABASE_URL

Input format: `format.md` next to this file. Runbook:
`docs/runbooks/proton-historical-import.md`.

**This script must never message a customer.** Three independent things hold
that line, in this order:

1. The target inbox is checked BEFORE any write (dry run included) with the
   seeder's `inbox_seeding_refusal_reason`: it must be a `Channel::Api` inbox
   (WhatsApp, email, SMS, Facebook, phone... are refused: they are wired to a
   real transport) and must have no agent bot (a bot-enabled inbox forces
   conversations to `pending`, which the AI orchestrator answers).
2. Messages are created exactly the way the seeder creates them on an API
   inbox: `incoming` for the customer, `outgoing` + `private: false` for the
   agent. An API channel has no outbound transport, so nothing leaves the
   building. Conversations are created `open` (never `pending`) and the status
   Chatwoot reports back is verified with the seeder's layer-3 check.
3. Everything that reacts to a new conversation or message *inside* our stack
   (bot, SLA, duplicate detection, categorisation, lifecycle...) is a tenant
   env flag this script cannot switch. It prints a pre-flight checklist naming
   the flags; the runbook makes the operator confirm them.

**Idempotency.** Each conversation is stamped with the custom attribute
`imported_case_id` (the very first write after create, so the orphan window is
one request) and `import_complete=false`; `import_complete=true` is stamped
only after every message is posted and the timestamps are rewritten. A re-run
finds the customer's contact by phone, lists its conversations and skips any
case whose id is already there. A case found with `import_complete=false` (a
crash mid-case) is NOT retried -- it is reported, so an operator deletes the
half-imported conversation and re-runs rather than ending up with a duplicate
thread.

**Timestamps.** Chatwoot always stamps "now". After the API writes, the
seeder's `backdate.py` rewrites them in Postgres: `backdate_conversation`
(guarded on `imported_case_id`, not `demo_seed` -- imported cases must NOT
carry the demo marker or the metrics sync would exclude them) and
`set_message_timestamps` (each message pinned to its own exact time).

Unlike the agent service's background tasks, this is an operator script: an
HTTP/DB failure stops the run loudly (cases already done are safe to skip on
re-run).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

_HERE = Path(__file__).resolve().parent
_SEEDER = _HERE.parent / "seed_demo_data"
for _p in (_SEEDER,):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import client  # noqa: E402  (seeder's Chatwoot I/O layer)
from backdate import (  # noqa: E402
    backdate_conversation,
    describe_database_target,
    set_message_timestamps,
)
from client import (  # noqa: E402
    TenantConfig,
    UnsafeInboxError,
    created_conversation_status_refusal_reason,
    inbox_seeding_refusal_reason,
)

PHONE_RE = re.compile(r"^\+[1-9]\d{7,14}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
STATUSES = ("open", "resolved")
ROLES = {"customer": "incoming", "agent": "outgoing"}

# Tenant env flags (names verbatim from deploy/tenants/example.env) that react
# to new conversations/messages. This script cannot switch them; the operator
# must confirm each is off for the tenant before --apply.
PREFLIGHT_FLAGS = [
    ("AGENT_MODE / agent bot", "inbox must have NO agent bot attached (enforced below); AGENT_MODE is irrelevant without one"),
    ("SLA_ENGINE_ENABLED", "false  (no SLA clocks or breach alerts on 5-year-old cases)"),
    ("DUPLICATE_DETECTION_ENABLED", "false  (and DUPLICATE_DETECTION_AI_JUDGE_ENABLED=false)"),
    ("LIFECYCLE_ENABLED", "false  (no idle warnings / auto-close / survey; also LIFECYCLE_SURVEY_ENABLED=false)"),
    ("LIFECYCLE_AUTO_CATEGORIZE", "false  (categorisation would relabel history)"),
    ("DEPT_SUGGESTION_ENABLED", "false"),
    ("ROUTING_ENABLED", "false  (no auto-assignment of historical cases)"),
    ("EMAIL_ESCALATION_ENABLED / EMAIL_AUTOACK_ENABLED", "false"),
    ("BUSINESS_HOURS_STAMP_ENABLED / MEDIA_AGENT_NOTES_ENABLED", "false"),
    ("Chatwoot side", "no automation rules, CSAT survey or assignment policy on the import inbox"),
]


# --- input ---------------------------------------------------------------------


@dataclass(frozen=True)
class ImportMessage:
    at: datetime
    role: str  # "incoming" | "outgoing"
    text: str
    private: bool = False


@dataclass(frozen=True)
class ImportCase:
    case_id: str
    created_at: datetime
    name: str
    phone: str
    plate: str
    messages: list[ImportMessage]
    status: str
    agent_email: str
    email: str = ""
    case_ref: str = ""
    channel: str = ""
    case_type: str = ""
    division: str = ""
    modified_by: str = ""


def _aware(value: Any, what: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{what} must be an ISO-8601 string with a UTC offset")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{what} {value!r} is not ISO-8601") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{what} {value!r} has no UTC offset (use e.g. 2025-03-01T09:00:00+08:00 or ...Z)")
    return parsed


def _parse_case(raw: Any) -> ImportCase:
    if not isinstance(raw, dict):
        raise ValueError("each line must be a JSON object")
    case_id = raw.get("case_id")
    if not isinstance(case_id, str) or not case_id.strip():
        raise ValueError("case_id must be a non-empty string")
    created_at = _aware(raw.get("created_at"), "created_at")
    customer = raw.get("customer")
    if not isinstance(customer, dict):
        raise ValueError("customer must be an object {name, phone, plate}")
    name = customer.get("name")
    phone = customer.get("phone") or ""
    email = (customer.get("email") or "").strip().lower()
    plate = customer.get("plate") or ""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("customer.name must be a non-empty string")
    if phone and (not isinstance(phone, str) or not PHONE_RE.match(phone)):
        raise ValueError(f"customer.phone {phone!r} must be international format, e.g. +60123456789")
    if email and not EMAIL_RE.match(email):
        raise ValueError(f"customer.email {email!r} is not a valid email address")
    if not phone and not email:
        raise ValueError("customer must provide at least one of phone or email")
    status = raw.get("status")
    if status not in STATUSES:
        raise ValueError(f"status {status!r} must be one of {STATUSES}")
    agent_email = raw.get("agent_email") or ""
    case_ref = str(raw.get("case_ref") or "").strip()
    channel = str(raw.get("channel") or "").strip()
    case_type = str(raw.get("case_type") or "").strip()
    division = str(raw.get("division") or "").strip()
    modified_by = str(raw.get("modified_by") or "").strip()
    raw_messages = raw.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise ValueError("messages must be a non-empty list")
    messages: list[ImportMessage] = []
    for i, m in enumerate(raw_messages):
        if not isinstance(m, dict):
            raise ValueError(f"messages[{i}] must be an object")
        role = ROLES.get(m.get("from"))
        if role is None:
            raise ValueError(f"messages[{i}].from must be 'customer' or 'agent'")
        is_private = bool(m.get("private", False))
        if is_private and role != "outgoing":
            raise ValueError(f"messages[{i}] private notes must have from='agent'")
        text = m.get("text") or ""
        attachments = m.get("attachments") or []
        if not isinstance(text, str) or not isinstance(attachments, list):
            raise ValueError(f"messages[{i}] text must be a string and attachments a list")
        for url in attachments:
            if not isinstance(url, str) or not re.match(r"^https?://\S+$", url):
                raise ValueError(f"messages[{i}].attachments entries must be http(s) URLs, got {url!r}")
        if not text.strip() and not attachments:
            raise ValueError(f"messages[{i}] has neither text nor attachments")
        # Attachments are LINKED in the message body, never downloaded or uploaded.
        body = text + "".join(f"\n\nAttachment: {url}" for url in attachments)
        messages.append(
            ImportMessage(at=_aware(m.get("at"), f"messages[{i}].at"), role=role, text=body.strip(), private=is_private)
        )
    messages.sort(key=lambda m: m.at)  # stable: equal timestamps keep file order
    return ImportCase(
        case_id.strip(),
        created_at,
        name.strip(),
        phone,
        plate,
        messages,
        status,
        agent_email,
        email=email,
        case_ref=case_ref,
        channel=channel,
        case_type=case_type,
        division=division,
        modified_by=modified_by,
    )


def parse_cases(lines: Iterable[str]) -> tuple[list[ImportCase], list[str]]:
    """Parse JSONL. Returns `(valid_cases, errors)`; every bad line is reported
    (`line N: reason`), none aborts the scan. Blank lines are ignored. A repeated
    case_id is an error on its later occurrence."""
    cases: list[ImportCase] = []
    errors: list[str] = []
    seen: set[str] = set()
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            case = _parse_case(json.loads(line))
            if case.case_id in seen:
                raise ValueError(f"duplicate case_id {case.case_id!r} in this file")
        except json.JSONDecodeError as exc:
            errors.append(f"line {number}: not valid JSON ({exc.msg})")
            continue
        except ValueError as exc:
            errors.append(f"line {number}: {exc}")
            continue
        seen.add(case.case_id)
        cases.append(case)
    return cases, errors


# --- the import ------------------------------------------------------------------


@dataclass
class ImportReport:
    would_import: int = 0
    imported: int = 0
    skipped: int = 0
    incomplete: list[str] = field(default_factory=list)


def _source_id(case_id: str) -> str:
    return "import-" + re.sub(r"[^A-Za-z0-9_.-]+", "-", case_id).strip("-")


def _attributes(case: ImportCase, complete: bool) -> dict:
    attrs: dict[str, Any] = {
        "imported_case_id": case.case_id,
        "import_complete": complete,
        "imported_created_at": case.created_at.isoformat(),
        "imported_status": case.status,
    }
    if case.plate:
        attrs["vehicle_no"] = case.plate
        attrs["vehicle_plate"] = case.plate
    if case.agent_email:
        attrs["imported_agent_email"] = case.agent_email
    if case.case_ref:
        attrs["case_ref"] = case.case_ref
    if case.channel:
        # `channel` is read by protonCases.js so Channel::Api imports show
        # Whatsapp / Phone Call / Email instead of "Api" in the Cases table.
        attrs["channel"] = case.channel
        attrs["imported_channel"] = case.channel
    if case.case_type:
        attrs["case_type"] = case.case_type
    if case.division:
        attrs["division"] = case.division
        # `case_category` is read by metrics/mapping.py for BigQuery reports.
        attrs["case_category"] = case.division
    if case.modified_by:
        attrs["imported_modified_by"] = case.modified_by
    return attrs


def _load_checkpoint(path: Path | None) -> set[str]:
    if path is None or not path.exists():
        return set()
    return {line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}


def _append_checkpoint(path: Path | None, case_id: str) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(case_id + "\n")


async def run_import(
    cases: list[ImportCase],
    *,
    api: Any,
    backdater: Any,
    inbox_id: int,
    apply: bool,
    out: Callable[..., None] = print,
    checkpoint_path: Path | None = None,
    concurrency: int = 1,
) -> ImportReport:
    """Import `cases` into `inbox_id`. With `apply=False` nothing is written:
    the inbox is still checked and each case is classified.

    `checkpoint_path` skips already-completed `case_id`s without re-querying
    Chatwoot, allowing instant resume on 30k+ historical migrations.
    `concurrency` > 1 runs up to N cases concurrently (default 1 = sequential).
    """
    refusal = inbox_seeding_refusal_reason(inbox_id, await api.get_inbox(inbox_id), await api.get_agent_bot(inbox_id))
    if refusal is not None:
        raise UnsafeInboxError(f"Import refused: {refusal}")

    done_ids = _load_checkpoint(checkpoint_path)
    report = ImportReport()
    sem = asyncio.Semaphore(max(1, int(concurrency or 1)))
    db_lock = asyncio.Lock()

    async def _process_case(case: ImportCase) -> None:
        async with sem:
            if case.case_id in done_ids:
                report.skipped += 1
                out(f"skip     {case.case_id}: in checkpoint")
                return
            contact_id = None
            if case.phone:
                contact_id = await api.find_contact_by_phone(case.phone)
            if contact_id is None and case.email:
                contact_id = await api.find_contact_by_email(case.email)
            prior = None
            if contact_id is not None:
                for conv in await api.list_contact_conversations(contact_id):
                    attrs = conv.get("custom_attributes") or {}
                    if attrs.get("imported_case_id") == case.case_id:
                        prior = attrs
                        break
            if prior is not None:
                if prior.get("import_complete") is True:
                    report.skipped += 1
                    _append_checkpoint(checkpoint_path, case.case_id)
                    done_ids.add(case.case_id)
                    out(f"skip     {case.case_id}: already imported")
                else:
                    report.incomplete.append(case.case_id)
                    out(f"INCOMPLETE {case.case_id}: an earlier run stopped mid-case; delete that conversation, then re-run")
                return
            if not apply:
                report.would_import += 1
                out(f"would import {case.case_id}: {len(case.messages)} messages, {case.created_at.isoformat()}, {case.status}")
                return

            if contact_id is None:
                if case.email:
                    contact_id = await api.create_contact(case.name, case.phone, case.plate, email=case.email)
                else:
                    contact_id = await api.create_contact(case.name, case.phone, case.plate)
            created = await api.create_conversation(contact_id, _source_id(case.case_id), "open")
            display_id = int(created["id"])
            status_refusal = created_conversation_status_refusal_reason(display_id, "open", created.get("status"))
            if status_refusal is not None:
                raise RuntimeError(status_refusal)
            # Marker first: see module docstring.
            await api.set_attributes(display_id, _attributes(case, complete=False))
            stamps: list[tuple[int, datetime]] = []
            for message in case.messages:
                if message.private:
                    message_id = await api.post_message(display_id, message.role, message.text, private=True)
                else:
                    message_id = await api.post_message(display_id, message.role, message.text)
                stamps.append((message_id, message.at))
            if case.status == "resolved" and not getattr(backdater, "supports_status_write", False):
                await api.resolve(display_id)
            backdate_kwargs = dict(
                display_id=display_id,
                case_id=case.case_id,
                created_at=case.created_at,
                stamps=stamps,
                last_activity_at=case.messages[-1].at,
            )
            if getattr(backdater, "supports_status_write", False):
                backdate_kwargs["status"] = case.status
            async with db_lock:
                backdater.backdate(**backdate_kwargs)
            await api.set_attributes(display_id, _attributes(case, complete=True))
            _append_checkpoint(checkpoint_path, case.case_id)
            done_ids.add(case.case_id)
            report.imported += 1
            out(f"imported {case.case_id}: conversation #{display_id}, {len(case.messages)} messages")

    if int(concurrency or 1) <= 1:
        for case in cases:
            await _process_case(case)
    else:
        await asyncio.gather(*(_process_case(c) for c in cases))
    return report


# --- real I/O (thin; reviewed by inspection like the seeder's client.py) ---------


class LiveApi:
    """The Chatwoot calls `run_import` needs, over the seeder's configured
    client (`client.configure` must have been called)."""

    def __init__(self, inbox_id: int, *, max_429_retries: int = 8):
        self._inbox_id = inbox_id
        self._max_429_retries = max_429_retries
        self._phone_cache: dict[str, int] = {}
        self._email_cache: dict[str, int] = {}

    async def _request(self, method: str, path: str, *, params: dict | None = None, body: dict | None = None):
        url = client._account_path(path)
        for attempt in range(self._max_429_retries + 1):
            if method == "GET":
                response = await client._chatwoot.get(url, params=params or None)
            else:
                response = await client._chatwoot.post(url, json=body)
            if response.status_code == 429 and attempt < self._max_429_retries:
                retry_after = response.headers.get("Retry-After")
                try:
                    wait = max(1.0, float(retry_after)) if retry_after else min(60.0, 5.0 * (attempt + 1))
                except ValueError:
                    wait = min(60.0, 5.0 * (attempt + 1))
                print(f"  [rate-limit 429 on {method} {path}] sleeping {wait:.1f}s (attempt {attempt + 1}/{self._max_429_retries})...", flush=True)
                await asyncio.sleep(wait)
                continue
            response.raise_for_status()
            await client._throttle()
            return response.json()
        response.raise_for_status()
        return response.json()

    async def _get(self, path: str, **params):
        return await self._request("GET", path, params=params or None)

    async def _post(self, path: str, body: dict):
        return await self._request("POST", path, body=body)

    async def get_inbox(self, inbox_id: int) -> dict:
        data = await self._get(f"/inboxes/{inbox_id}")
        return data if isinstance(data, dict) else {}

    async def get_agent_bot(self, inbox_id: int) -> dict:
        data = await self._get(f"/inboxes/{inbox_id}/agent_bot")
        return data if isinstance(data, dict) else {}

    async def find_contact_by_phone(self, phone: str) -> int | None:
        if phone in self._phone_cache:
            return self._phone_cache[phone]
        for contact in client._payload_list(await self._get("/contacts/search", q=phone)):
            if contact.get("phone_number") == phone:
                cid = int(contact["id"])
                self._phone_cache[phone] = cid
                return cid
        return None

    async def find_contact_by_email(self, email: str) -> int | None:
        target = email.strip().lower()
        if target in self._email_cache:
            return self._email_cache[target]
        for contact in client._payload_list(await self._get("/contacts/search", q=target)):
            if (contact.get("email") or "").strip().lower() == target:
                cid = int(contact["id"])
                self._email_cache[target] = cid
                return cid
        return None

    async def list_contact_conversations(self, contact_id: int) -> list[dict]:
        return client._payload_list(await self._get(f"/contacts/{contact_id}/conversations"))

    async def create_contact(self, name: str, phone: str, plate: str, *, email: str = "") -> int:
        body: dict[str, Any] = {"inbox_id": self._inbox_id, "name": name}
        if phone:
            body["phone_number"] = phone
        if email:
            body["email"] = email
        if plate:
            body["custom_attributes"] = {"vehicle_no": plate}
        data = await self._post("/contacts", body)
        contact = data.get("payload", {}).get("contact") if isinstance(data.get("payload"), dict) else None
        contact = contact if isinstance(contact, dict) else data
        if contact.get("id") is None:
            raise RuntimeError(f"contact create returned no id: {data!r}")
        cid = int(contact["id"])
        if phone:
            self._phone_cache[phone] = cid
        if email:
            self._email_cache[email.strip().lower()] = cid
        return cid

    async def create_conversation(self, contact_id: int, source_id: str, status: str) -> dict:
        data = await self._post(
            "/conversations",
            {"contact_id": contact_id, "inbox_id": self._inbox_id, "status": status, "source_id": source_id},
        )
        if data.get("id") is None:
            raise RuntimeError(f"conversation create returned no id: {data!r}")
        return data

    async def set_attributes(self, display_id: int, attributes: dict) -> None:
        await self._post(f"/conversations/{display_id}/custom_attributes", {"custom_attributes": attributes})

    async def post_message(self, display_id: int, role: str, text: str, *, private: bool = False) -> int:
        body = {"content": text, "message_type": role}
        if role == "outgoing":
            body["private"] = bool(private)
        data = await self._post(f"/conversations/{display_id}/messages", body)
        if data.get("id") is None:
            raise RuntimeError(f"message create returned no id: {data!r}")
        return int(data["id"])

    async def resolve(self, display_id: int) -> str | None:
        data = await self._post(f"/conversations/{display_id}/toggle_status", {"status": "resolved"})
        payload = data.get("payload") if isinstance(data, dict) else None
        return payload.get("current_status") if isinstance(payload, dict) else None


class PgBackdater:
    """Rewrites one imported conversation's timestamps (and optional resolved
    status, avoiding Chatwoot CSAT / auto-summary side effects) via the
    seeder's `backdate.py`, in one transaction per case."""

    supports_status_write = True

    def __init__(self, connection: Any, account_id: int):
        self._conn = connection
        self._account_id = account_id

    def backdate(
        self,
        *,
        display_id,
        case_id,
        created_at,
        stamps,
        last_activity_at,
        status: str | None = None,
    ) -> None:
        with self._conn.cursor() as cur:
            found = backdate_conversation(
                cur, self._account_id, display_id, created_at, case_id, guard_attribute="imported_case_id"
            )
            if found is None:
                raise RuntimeError(
                    f"conversation #{display_id} (case {case_id}) not found with imported_case_id={case_id!r} "
                    f"in account {self._account_id}; timestamps NOT rewritten"
                )
            set_message_timestamps(cur, found[0], stamps, last_activity_at)
            if status == "resolved":
                # Chatwoot enum: 0=open, 1=resolved. Setting status directly in
                # the guarded transaction prevents CSAT survey templates,
                # "marked resolved by bot" activity lines, and LLM auto-summary.
                cur.execute("UPDATE conversations SET status = 1 WHERE id = %(id)s", {"id": found[0]})
        self._conn.commit()


# --- CLI -------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Import historical cases (JSONL) as Chatwoot conversations. Dry run by default.")
    p.add_argument("file", type=Path, help="JSONL file, one case per line (see format.md)")
    p.add_argument("--inbox-id", type=int, required=True, help="dedicated Channel::Api inbox id")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="(default) validate and report; write nothing")
    mode.add_argument("--apply", action="store_true", help="actually create conversations")
    p.add_argument("--chatwoot-url", help="default $CHATWOOT_URL / $CHATWOOT_PUBLIC_URL")
    p.add_argument("--chatwoot-token", help="default $CHATWOOT_API_TOKEN (never printed)")
    p.add_argument("--account-id", type=int, help="default $CHATWOOT_ACCOUNT_ID")
    p.add_argument(
        "--database-url-env",
        metavar="NAME",
        help="name of the env var holding Chatwoot's Postgres URL (required with --apply)",
    )
    p.add_argument("--yes", action="store_true", help="skip the typed confirmation before --apply")
    p.add_argument("--checkpoint", type=Path, help="resumable file recording completed case_ids (instant skip on re-run)")
    p.add_argument("--concurrency", type=int, default=1, help="concurrent case workers (default: 1; e.g. 4 for bulk runs)")
    return p


def print_preflight(out: Callable[..., None] = print) -> None:
    out("=== Pre-flight checklist (this script cannot switch these; confirm on the tenant) ===")
    for name, want in PREFLIGHT_FLAGS:
        out(f"  [ ] {name}: {want}")


async def _amain(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    cases, errors = parse_cases(args.file.read_text(encoding="utf-8").splitlines())
    print(f"Read {len(cases)} valid case(s) from {args.file}; {len(errors)} invalid line(s).")
    for error in errors:
        print(f"  {error}")
    print_preflight()
    if errors and args.apply:
        parser.error("refusing --apply while the file has invalid lines; fix them (a dry run lists them all)")

    base_url = args.chatwoot_url or os.environ.get("CHATWOOT_URL") or os.environ.get("CHATWOOT_PUBLIC_URL")
    token = args.chatwoot_token or os.environ.get("CHATWOOT_API_TOKEN")
    account = args.account_id if args.account_id is not None else os.environ.get("CHATWOOT_ACCOUNT_ID")
    if not (base_url and token and account):
        parser.error("need --chatwoot-url, --chatwoot-token and --account-id (or $CHATWOOT_URL, $CHATWOOT_API_TOKEN, $CHATWOOT_ACCOUNT_ID)")
    database_url = None
    if args.apply:
        if not args.database_url_env or not os.environ.get(args.database_url_env):
            parser.error("--apply needs --database-url-env NAME naming a set env var (timestamps are rewritten in Postgres)")
        database_url = os.environ[args.database_url_env]
        print(f"Target database: {describe_database_target(database_url)}")

    # The backend half of TenantConfig is unused here (no /rsa calls); placeholders.
    client.configure(
        TenantConfig(
            chatwoot_base_url=base_url,
            chatwoot_api_access_token=token,
            chatwoot_account_id=int(account),
            chatwoot_inbox_id=args.inbox_id,
            backend_base_url="http://unused.invalid",
            backend_api_key="unused",
        )
    )
    try:
        print(f"\nMode: {'APPLY' if args.apply else 'DRY RUN (nothing is written)'}; inbox {args.inbox_id}")
        if args.apply and not args.yes:
            if input(f"Type the inbox id ({args.inbox_id}) to import {len(cases)} case(s): ") != str(args.inbox_id):
                print("Not confirmed; nothing written.")
                return 1
        api = LiveApi(args.inbox_id)
        if args.apply:
            import psycopg  # only --apply needs a Postgres driver

            with psycopg.connect(database_url) as conn:
                report = await run_import(
                    cases,
                    api=api,
                    backdater=PgBackdater(conn, int(account)),
                    inbox_id=args.inbox_id,
                    apply=True,
                    checkpoint_path=args.checkpoint,
                    concurrency=args.concurrency,
                )
        else:
            report = await run_import(
                cases,
                api=api,
                backdater=None,
                inbox_id=args.inbox_id,
                apply=False,
                checkpoint_path=args.checkpoint,
                concurrency=args.concurrency,
            )
    except UnsafeInboxError as exc:
        print(f"\n{exc}", file=sys.stderr)
        return 2
    finally:
        await client.aclose()
    print(
        f"\nDone: imported {report.imported}, would import {report.would_import}, "
        f"skipped {report.skipped}, incomplete {len(report.incomplete)}, invalid lines {len(errors)}."
    )
    return 1 if (report.incomplete or errors) else 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    return asyncio.run(_amain(parser.parse_args(argv), parser))


if __name__ == "__main__":
    raise SystemExit(main())

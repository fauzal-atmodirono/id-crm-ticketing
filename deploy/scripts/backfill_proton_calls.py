#!/usr/bin/env python3
"""Idempotent backfill of existing Proton phone conversations into Chatwoot's
native `calls` table via POST /api/v1/accounts/:id/calls/sync (patch 0169).

Reads phone conversations (`channel = 'Phone Call'`, `external_id LIKE 'phone-%'`,
or `session_id LIKE 'phone-%'`) from Postgres (via `psql` inside the Postgres
container or JSON stdin) and upserts each one through Chatwoot's own sync API.

Usage on the VM:
    python3 backfill_proton_calls.py --dry-run
    python3 backfill_proton_calls.py --apply
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Any

QUERY_SQL = r"""
SELECT COALESCE(json_agg(row_to_json(t)), '[]'::json)::text
FROM (
  SELECT
    c.id,
    c.display_id,
    c.inbox_id,
    c.contact_id,
    c.assignee_id,
    c.status,
    EXTRACT(EPOCH FROM c.created_at)::bigint AS created_at_epoch,
    c.custom_attributes,
    c.additional_attributes,
    COALESCE(
      (SELECT array_agg(tg.name)
       FROM taggings tgs
       JOIN tags tg ON tg.id = tgs.tag_id
       WHERE tgs.taggable_type = 'Conversation'
         AND tgs.taggable_id = c.id),
      ARRAY[]::text[]
    ) AS labels
  FROM conversations c
  WHERE c.custom_attributes->>'channel' = 'Phone Call'
     OR c.custom_attributes->>'external_id' LIKE 'phone-%'
     OR c.additional_attributes->>'session_id' LIKE 'phone-%'
  ORDER BY c.id ASC
) t;
"""


def _extract_call_sid(row: dict[str, Any]) -> str:
    ca = row.get("custom_attributes") or {}
    aa = row.get("additional_attributes") or {}
    for raw in (ca.get("external_id"), aa.get("session_id")):
        if isinstance(raw, str) and raw.strip():
            s = raw.strip()
            if s.startswith("phone-"):
                return s[len("phone-") :]
            return s
    return f"conv-{row['display_id']}"


def _parse_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        n = int(float(str(value).strip()))
    except (ValueError, TypeError):
        return None
    return n if n >= 0 else None


def build_sync_payload(row: dict[str, Any], default_to_number: str = "") -> dict[str, Any]:
    ca = row.get("custom_attributes") or {}
    labels = {str(x).lower() for x in (row.get("labels") or [])}
    call_sid = _extract_call_sid(row)

    is_voicemail = "voicemail" in labels
    status = "no_answer" if is_voicemail else "completed"
    end_reason = "voicemail" if is_voicemail else None
    handled_by = "voicemail" if is_voicemail else ("human" if row.get("assignee_id") else "ai")

    meta: dict[str, str] = {"handled_by": handled_by}
    if default_to_number:
        meta["to_number"] = default_to_number
    for key in ("recording_sid", "call_recording_object", "call_recording_transcript_object"):
        val = ca.get(key)
        if isinstance(val, str) and val.strip():
            meta[key] = val.strip()

    payload: dict[str, Any] = {
        "call_sid": call_sid,
        "conversation_display_id": int(row["display_id"]),
        "direction": "incoming",
        "status": status,
        "started_at": int(row["created_at_epoch"]),
        "created_at": int(row["created_at_epoch"]),
        "meta": meta,
    }
    dur = _parse_int(ca.get("recording_duration"))
    if dur is not None:
        payload["duration_seconds"] = dur
    if end_reason:
        payload["end_reason"] = end_reason
    if row.get("assignee_id"):
        payload["accepted_by_agent_id"] = int(row["assignee_id"])
    return payload


def _fetch_rows_from_psql(pg_container: str, db_name: str) -> list[dict[str, Any]]:
    cmd = [
        "docker",
        "exec",
        pg_container,
        "psql",
        "-U",
        "postgres",
        "-d",
        db_name,
        "-t",
        "-A",
        "-c",
        QUERY_SQL,
    ]
    out = subprocess.check_output(cmd, text=True).strip()
    return json.loads(out) if out else []


def _post_sync(base_url: str, account_id: int, api_token: str, payload: dict[str, Any]) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}/api/v1/accounts/{account_id}/calls/sync"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "api_access_token": api_token,
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Backfill Proton phone calls into Chatwoot calls table")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Print planned upserts without writing")
    mode.add_argument("--apply", action="store_true", help="Execute POST /calls/sync for every phone conversation")
    parser.add_argument("--pg-container", default="platform-infra-postgres-1")
    parser.add_argument("--db", default="chatwoot_proton")
    parser.add_argument("--chatwoot-url", default=os.environ.get("CHATWOOT_URL", "https://proton.crm.34-101-129-30.nip.io"))
    parser.add_argument("--account-id", type=int, default=int(os.environ.get("CHATWOOT_ACCOUNT_ID", "1")))
    parser.add_argument("--api-token", default=os.environ.get("CHATWOOT_API_TOKEN", ""))
    parser.add_argument("--to-number", default=os.environ.get("TWILIO_PHONE_NUMBER", ""))
    args = parser.parse_args(argv)

    rows = _fetch_rows_from_psql(args.pg_container, args.db)
    payloads = [build_sync_payload(r, default_to_number=args.to_number) for r in rows]

    print(f"Found {len(payloads)} phone conversations in {args.db}.")
    if args.dry_run:
        for p in payloads[:5]:
            print("  sample:", json.dumps(p))
        if len(payloads) > 5:
            print(f"  ... and {len(payloads) - 5} more")
        return 0

    if not args.api_token:
        print("ERROR: --api-token (or CHATWOOT_API_TOKEN) is required for --apply", file=sys.stderr)
        return 2

    ok = 0
    failed = 0
    for p in payloads:
        try:
            _post_sync(args.chatwoot_url, args.account_id, args.api_token, p)
            ok += 1
        except urllib.error.HTTPError as e:
            failed += 1
            body = e.read().decode("utf-8", errors="replace")[:200]
            print(f"FAILED conv #{p['conversation_display_id']} ({p['call_sid']}): HTTP {e.code} {body}", file=sys.stderr)
        except Exception as e:
            failed += 1
            print(f"FAILED conv #{p['conversation_display_id']} ({p['call_sid']}): {e}", file=sys.stderr)

    print(f"Backfill complete: {ok} synced, {failed} failed.")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

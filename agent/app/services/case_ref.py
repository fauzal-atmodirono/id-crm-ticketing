"""Readable case reference (`PRT-2612-00042`) stamped on new conversations.

On `conversation_created` the CRM assigns a human-readable reference and
stores it as the conversation custom attribute `case_ref`; the fork UI shows
it beside `#id`. Off unless `CASE_REF_PATTERN` is set.

Pattern tokens: `{yyyy}`, `{yy}`, `{mm}`, `{dd}`, `{seq:N}` (zero-padded to N).
The sequence resets per period (`{yyyy}{mm}` when the pattern contains `{mm}`,
else `{yyyy}`), unless `CASE_REF_SEQUENCE_SCOPE=all` is set for an all-time
running total (e.g. PRONET's `{dd}{mm}{yy}-PROEV-{seq:5}`).

Concurrency: the sequence number comes from one atomic
`INSERT ... ON CONFLICT (period) DO UPDATE SET last = last + 1 RETURNING last`
(a single statement, hence a single transaction, on both postgres and sqlite),
so two simultaneous conversations can never draw the same number. A number is
consumed even if the later Chatwoot write fails: gaps are acceptable,
duplicates are not.

Time: the period comes from the conversation's own `created_at` (epoch or
ISO, read by `sync._arrival_time`), converted to `CASE_REF_TIMEZONE` (default
Asia/Kuala_Lumpur, so staff see the month they live in), not the wall clock,
so a delayed webhook still lands in the right month.

Write retries: the Chatwoot write is retried (3 attempts, 1 s then 2 s apart)
on 5xx, 408, 429 and transport errors, which can clear up. Any other 4xx,
typically a 404 for a conversation deleted after it was created, gives the
same answer every time, so it stops at once rather than spending ~3 s on
calls that cannot succeed. Either way the failure is logged once as
`case_ref_write_failed`, with `conversation_id`, `ref`, `attempts` and
`status` as record fields (never the payload or a token).

Like every background task here it never raises for expected "nothing to do"
cases; the "already has a case_ref" check also covers redelivery under a new
delivery id.
"""

import logging
import re
from asyncio import sleep as _sleep  # a module-owned name tests can patch
from datetime import datetime, timezone

from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import text

from app.clients.deps import get_chatwoot_client
from app.config import get_settings
from app.db.session import async_session_maker
from app.services.sync import _arrival_time

logger = logging.getLogger(__name__)

_ATTR = "case_ref"
_WRITE_ATTEMPTS = 3
# Request timeout and rate limit: the only 4xx a later attempt can fix.
_RETRYABLE_4XX = {408, 429}
_TOKEN = re.compile(r"\{([^{}]*)\}")
_SEQ = re.compile(r"seq:(\d+)")
_SIMPLE_TOKENS = {"yyyy", "yy", "mm", "dd"}

# Patterns already warned about, so a bad config logs once, not per webhook.
_warned_patterns: set[str] = set()
# Same for an unknown CASE_REF_TIMEZONE (separate set so names never collide).
_warned_zones: set[str] = set()

_INCREMENT_SQL = text(
    "INSERT INTO case_ref_counters (period, last) VALUES (:period, :first) "
    "ON CONFLICT (period) DO UPDATE SET last = CASE "
    "WHEN case_ref_counters.last < :floor THEN :floor + 1 "
    "ELSE case_ref_counters.last + 1 END "
    "RETURNING last"
)


def _pattern_is_valid(pattern: str) -> bool:
    """Exactly one `{seq:N}` and no unknown tokens."""
    seq_count = 0
    for token in _TOKEN.findall(pattern):
        if _SEQ.fullmatch(token):
            seq_count += 1
        elif token not in _SIMPLE_TOKENS:
            return False
    return seq_count == 1


def format_case_ref(pattern: str, seq: int, now: datetime) -> str:
    def _sub(match: re.Match) -> str:
        token = match.group(1)
        if token == "yyyy":
            return f"{now.year:04d}"
        if token == "yy":
            return f"{now.year % 100:02d}"
        if token == "mm":
            return f"{now.month:02d}"
        if token == "dd":
            return f"{now.day:02d}"
        seq_match = _SEQ.fullmatch(token)
        if seq_match:
            return str(seq).zfill(int(seq_match.group(1)))
        return match.group(0)

    return _TOKEN.sub(_sub, pattern)


def _zone() -> ZoneInfo | timezone:
    name = get_settings().case_ref_timezone or "UTC"
    try:
        return ZoneInfo(name)
    except Exception:
        if name not in _warned_zones:
            _warned_zones.add(name)
            logger.warning("assign_case_ref: unknown case_ref_timezone %r, using UTC", name)
        return timezone.utc


def _period_key(pattern: str, now: datetime) -> str:
    scope = (getattr(get_settings(), "case_ref_sequence_scope", "period") or "period").strip().lower()
    if scope in ("all", "global"):
        return "all"
    if "{mm}" in pattern:
        return f"{now.year:04d}{now.month:02d}"
    return f"{now.year:04d}"


def _http_status(exc: Exception) -> int | None:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code
    return None


def _is_retryable(status: int | None) -> bool:
    """False for a 4xx other than 408/429: retrying cannot change the answer."""
    if status is None or not 400 <= status < 500:
        return True  # transport error, 5xx, or anything else unexpected
    return status in _RETRYABLE_4XX


_CLAIM_SQL = text(
    "INSERT INTO case_ref_assignments (conversation_id) VALUES (:cid) "
    "ON CONFLICT (conversation_id) DO NOTHING RETURNING conversation_id"
)


async def _claim_and_draw(conversation_id: int, pattern: str, now: datetime) -> str | None:
    """Return the conversation's ref, drawing a number only on first claim.

    Claim, counter increment and ref storage share one transaction, so a crash
    leaves neither a claim without a ref nor a ref without a claim, and a
    concurrent delivery blocks on the primary key until this one commits and
    then reads the stored ref instead of drawing again.
    """
    async with async_session_maker() as session:
        claimed = (await session.execute(_CLAIM_SQL, {"cid": conversation_id})).first()
        if claimed is not None:
            floor = max(0, int(getattr(get_settings(), "case_ref_sequence_start", 0) or 0))
            seq = (
                await session.execute(
                    _INCREMENT_SQL,
                    {"period": _period_key(pattern, now), "first": floor + 1, "floor": floor},
                )
            ).scalar_one()
            ref = format_case_ref(pattern, int(seq), now)
            await session.execute(
                text("UPDATE case_ref_assignments SET ref = :ref WHERE conversation_id = :cid"),
                {"ref": ref, "cid": conversation_id},
            )
            await session.commit()
            return ref
        await session.rollback()
        row = (
            await session.execute(
                text("SELECT ref FROM case_ref_assignments WHERE conversation_id = :cid"),
                {"cid": conversation_id},
            )
        ).first()
        return row[0] if row else None


async def assign_case_ref(payload: dict) -> None:
    pattern = (get_settings().case_ref_pattern or "").strip()
    if not pattern:
        return
    if not _pattern_is_valid(pattern):
        if pattern not in _warned_patterns:
            _warned_patterns.add(pattern)
            logger.warning(
                "assign_case_ref: invalid case_ref_pattern %r (needs exactly one "
                "{seq:N} and only {yyyy}/{yy}/{mm}/{dd} besides); assigning nothing",
                pattern,
            )
        return

    conversation_id = payload.get("id")
    if conversation_id is None:
        return

    try:
        chatwoot = get_chatwoot_client()
        conversation = await chatwoot.get_conversation(conversation_id)
        existing = (conversation or {}).get("custom_attributes") or {}
        if existing.get(_ATTR):
            return  # never overwrite

        now = _arrival_time(payload.get("created_at")).astimezone(_zone())

        ref = await _claim_and_draw(conversation_id, pattern, now)
        if not ref:
            return

        # The claim is already committed and a 200 was returned, so Chatwoot
        # will not redeliver: retry the write here (3 attempts, 1 s then 2 s
        # apart), re-reading first each time so a ref stamped meanwhile wins.
        # A non-retryable 4xx on the re-read or the write stops at once.
        attempts, status = 0, None
        for attempts in range(1, _WRITE_ATTEMPTS + 1):
            try:
                latest = await chatwoot.get_conversation(conversation_id)
                if ((latest or {}).get("custom_attributes") or {}).get(_ATTR):
                    return
                await chatwoot.set_custom_attributes(conversation_id, {_ATTR: ref})
                return
            except Exception as exc:
                status = _http_status(exc)
                if not _is_retryable(status) or attempts == _WRITE_ATTEMPTS:
                    break
                await _sleep(attempts)
        logger.error(
            "case_ref_write_failed: conversation_id=%s ref=%s attempts=%s status=%s",
            conversation_id,
            ref,
            attempts,
            status,
            extra={
                "conversation_id": conversation_id,
                "ref": ref,
                "attempts": attempts,
                "status": status,
            },
        )
    except Exception:
        logger.exception("assign_case_ref: failed for conversation %s", conversation_id)

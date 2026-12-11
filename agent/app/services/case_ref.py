"""Readable case reference (`PRT-2612-00042`) stamped on new conversations.

On `conversation_created` the CRM assigns a human-readable reference and
stores it as the conversation custom attribute `case_ref`; the fork UI shows
it beside `#id`. Off unless `CASE_REF_PATTERN` is set.

Pattern tokens: `{yyyy}`, `{yy}`, `{mm}`, `{seq:N}` (zero-padded to N).
The sequence resets per period: `{yyyy}{mm}` when the pattern contains
`{mm}`, else `{yyyy}`.

Concurrency: the sequence number comes from one atomic
`INSERT ... ON CONFLICT (period) DO UPDATE SET last = last + 1 RETURNING last`
(a single statement, hence a single transaction, on both postgres and sqlite),
so two simultaneous conversations can never draw the same number. A number is
consumed even if the later Chatwoot write fails: gaps are acceptable,
duplicates are not.

Time: the period comes from the conversation's own `created_at` (UTC), not the
wall clock, so a delayed webhook still lands in the right month.

Like every background task here it never raises for expected "nothing to do"
cases; the "already has a case_ref" check also covers redelivery under a new
delivery id.
"""

import logging
import re
from datetime import datetime, timezone

from sqlalchemy import text

from app.clients.deps import get_chatwoot_client
from app.config import get_settings
from app.db.session import async_session_maker

logger = logging.getLogger(__name__)

_ATTR = "case_ref"
_TOKEN = re.compile(r"\{([^{}]*)\}")
_SEQ = re.compile(r"seq:(\d+)")
_SIMPLE_TOKENS = {"yyyy", "yy", "mm"}

# Patterns already warned about, so a bad config logs once, not per webhook.
_warned_patterns: set[str] = set()

_INCREMENT_SQL = text(
    "INSERT INTO case_ref_counters (period, last) VALUES (:period, 1) "
    "ON CONFLICT (period) DO UPDATE SET last = case_ref_counters.last + 1 "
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
        seq_match = _SEQ.fullmatch(token)
        if seq_match:
            return str(seq).zfill(int(seq_match.group(1)))
        return match.group(0)

    return _TOKEN.sub(_sub, pattern)


def _period_key(pattern: str, now: datetime) -> str:
    if "{mm}" in pattern:
        return f"{now.year:04d}{now.month:02d}"
    return f"{now.year:04d}"


async def _next_seq(period: str) -> int:
    async with async_session_maker() as session:
        result = await session.execute(_INCREMENT_SQL, {"period": period})
        value = result.scalar_one()
        await session.commit()
    return int(value)


async def assign_case_ref(payload: dict) -> None:
    pattern = (get_settings().case_ref_pattern or "").strip()
    if not pattern:
        return
    if not _pattern_is_valid(pattern):
        if pattern not in _warned_patterns:
            _warned_patterns.add(pattern)
            logger.warning(
                "assign_case_ref: invalid case_ref_pattern %r (needs exactly one "
                "{seq:N} and only {yyyy}/{yy}/{mm} besides); assigning nothing",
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

        created = payload.get("created_at")
        try:
            now = datetime.fromtimestamp(int(created), tz=timezone.utc)
        except (TypeError, ValueError, OverflowError, OSError):
            now = datetime.now(timezone.utc)

        seq = await _next_seq(_period_key(pattern, now))
        await chatwoot.set_custom_attributes(
            conversation_id, {_ATTR: format_case_ref(pattern, seq, now)}
        )
    except Exception:
        logger.exception("assign_case_ref: failed for conversation %s", conversation_id)

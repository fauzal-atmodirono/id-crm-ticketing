"""RFP 4.63/4.66 + B-IVR-09: the call queue's data half.

One row per handed-off call (`call_queue_visits`), keyed on CallSid so every
Twilio redelivery is idempotent. Final review C1: the row opens when the
handoff FIRST rings (`entered_at` = ring start), not when the caller is first
put on hold, so a call answered on its first ring is offered and answered
with its real wait. The row records when the ring started, how many retry
rounds ran, and how the visit ended
(`answered` / `abandoned` / `voicemail` / `timeout`). `daily_stats` turns the
rows into the queue KPIs on `/metrics/callcenter`.

Concurrency/idempotency reasoning:
- `enter` is insert-or-return-existing: the PK makes a duplicate callback a
  no-op, never a second visit.
- `bump_attempt` is debounced on `last_attempt_at` (5 s): Twilio redelivers a
  callback after a slow answer, and a redelivery must not burn a retry round.
- `close` is a conditional UPDATE (`WHERE outcome IS NULL`), so the first
  closer wins atomically; a later closer (e.g. the hang-up callback arriving
  after an agent answered) gets False and changes nothing.
- A visit still open after `max_wait + 120 s` is counted as abandoned by
  `daily_stats` WITHOUT a write: the report is correct even if the hang-up
  callback never arrived, and nothing mutates on a read.

FAIL-OPEN on every call-handling path: those methods swallow and log their
errors, because a queue-store problem must never break the TwiML a live caller
is waiting on. The ONE exception is `daily_stats`, the report read (Task 35 D):
no caller is waiting on it, and an empty list from a failed query is
indistinguishable from "no calls this period" -- which is exactly what
`/metrics/callcenter` printed over a dead store. It logs and raises
`CallQueueReadError`; its callers (the call-centre report, the scorecard's
actuals provider) already catch and report the read as failed / not measured.
Days are bucketed in the reporting timezone, like `abandon_store`.

Task 30 (call-centre report data): a visit also records WHO and HOW LONG --
`answered_at`/`agent_id`/`talk_seconds`/`hangup_at` (written by `record_talk`,
a separate conditional UPDATE so `close`'s first-closer-wins rule is intact),
whether it entered inside working hours (`in_working_hours`, NULL on old rows
= in hours), whether it was the RSA line (`is_rsa`) and whether an agent marked
it a misdial (`misdial`). Every new column is nullable / default false, so old
rows stay valid; `init()` adds them to an existing table (`create_all` never
alters one).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import Boolean, DateTime, Float, Integer, Text, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from chatbot.features.chat.phone.abandon_store import _to_async_url

_log = structlog.get_logger(__name__)

QueueOutcome = Literal["answered", "abandoned", "voicemail", "timeout"]

# Twilio redelivers a callback within seconds; a real retry round is >= the
# hold length (default 20 s), so 5 s cleanly separates the two.
_ATTEMPT_DEBOUNCE_SECONDS = 5
# Grace past the max wait before an open visit is treated as abandoned.
_STALE_GRACE_SECONDS = 120

# C1 slide 48 row 12: an RSA call counts as on target under 10 minutes handling.
_RSA_AHT_LIMIT_SECONDS = 600


class CallQueueReadError(RuntimeError):
    """`daily_stats` could not read the visits. Not "no calls": nothing was read."""


class Base(DeclarativeBase):
    pass


class CallQueueVisit(Base):
    __tablename__ = "call_queue_visits"

    call_sid: Mapped[str] = mapped_column(Text, primary_key=True)
    entered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    urgent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    outcome: Mapped[str | None] = mapped_column(Text, nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    answered_after_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Task 30. All nullable / default false: old rows stay valid.
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    hangup_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    talk_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    agent_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    in_working_hours: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    is_rsa: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    misdial: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Hold/transfer: {agent leg CallSid: epoch it joined the conference}, for
    # legs still in the room. Folded into talk_seconds when the leg leaves.
    conf_joins: Mapped[str | None] = mapped_column(Text, nullable=True)


# `create_all` skips an existing table, so the Task 30 columns are added at
# init (idempotent): Postgres `ADD COLUMN IF NOT EXISTS`; sqlite (no such
# clause) checks PRAGMA table_info first. (name, postgres type, sqlite type)
_TASK30_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("answered_at", "TIMESTAMPTZ", "TIMESTAMP"),
    ("hangup_at", "TIMESTAMPTZ", "TIMESTAMP"),
    ("talk_seconds", "INTEGER", "INTEGER"),
    ("agent_id", "INTEGER", "INTEGER"),
    ("in_working_hours", "BOOLEAN", "BOOLEAN"),
    ("is_rsa", "BOOLEAN NOT NULL DEFAULT FALSE", "BOOLEAN NOT NULL DEFAULT 0"),
    ("misdial", "BOOLEAN NOT NULL DEFAULT FALSE", "BOOLEAN NOT NULL DEFAULT 0"),
    ("conf_joins", "TEXT", "TEXT"),
)


def called_is_rsa(rsa_numbers_csv: str, called: str | None) -> bool:
    """Is `called` (Twilio `To`/`Called`) one of the comma-separated E.164
    RSA numbers? Spaces and a `whatsapp:` prefix are ignored; empty = False."""
    if not rsa_numbers_csv or not called:
        return False

    def norm(v: str) -> str:
        return v.strip().removeprefix("whatsapp:").replace(" ", "")

    wanted = {norm(n) for n in rsa_numbers_csv.split(",") if n.strip()}
    return norm(called) in wanted


@dataclass(frozen=True)
class QueueVisit:
    call_sid: str
    entered_at: datetime
    attempts: int = 0
    last_attempt_at: datetime | None = None
    urgent: bool = False
    outcome: str | None = None
    ended_at: datetime | None = None
    answered_after_seconds: float | None = None
    answered_at: datetime | None = None
    hangup_at: datetime | None = None
    talk_seconds: int | None = None
    agent_id: int | None = None
    in_working_hours: bool | None = None
    is_rsa: bool = False
    misdial: bool = False


def _utc(dt: datetime | None) -> datetime | None:
    """SQLite drops tzinfo on read; every stored value is UTC."""
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _to_visit(row: CallQueueVisit) -> QueueVisit:
    return QueueVisit(
        call_sid=row.call_sid,
        entered_at=_utc(row.entered_at),  # type: ignore[arg-type]
        attempts=row.attempts,
        last_attempt_at=_utc(row.last_attempt_at),
        urgent=bool(row.urgent),
        outcome=row.outcome,
        ended_at=_utc(row.ended_at),
        answered_after_seconds=row.answered_after_seconds,
        answered_at=_utc(row.answered_at),
        hangup_at=_utc(row.hangup_at),
        talk_seconds=row.talk_seconds,
        agent_id=row.agent_id,
        in_working_hours=row.in_working_hours,
        is_rsa=bool(row.is_rsa),
        misdial=bool(row.misdial),
    )


class CallQueueStore:
    def __init__(
        self,
        engine: AsyncEngine,
        timezone: str = "UTC",
        *,
        answer_target_seconds: int = 20,
        max_wait_seconds: int = 180,
    ) -> None:
        self.engine = engine
        self._sessions = async_sessionmaker(engine, expire_on_commit=False)
        self._target = answer_target_seconds
        self._stale_after = max_wait_seconds + _STALE_GRACE_SECONDS
        try:
            self._tz = ZoneInfo(timezone or "UTC")
        except Exception:
            self._tz = ZoneInfo("UTC")

    async def init(self) -> None:
        """Idempotent create; never raises (a missing table just means the
        queue records nothing, it must not stop backend startup)."""
        try:
            async with self.engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                await self._add_missing_columns(conn)
        except Exception as exc:
            _log.warning("call_queue_init_failed", error_type=type(exc).__name__)

    @staticmethod
    async def _add_missing_columns(conn: Any) -> None:
        """Task 30 migration for a `call_queue_visits` that predates the new
        columns (see `_TASK30_COLUMNS`)."""
        if conn.dialect.name == "sqlite":
            have = {
                r[1]
                for r in (await conn.execute(text("PRAGMA table_info(call_queue_visits)"))).all()
            }
            for name, _pg, lite in _TASK30_COLUMNS:
                if name not in have:
                    await conn.execute(
                        text(f"ALTER TABLE call_queue_visits ADD COLUMN {name} {lite}")
                    )
            return
        # Postgres: look first, so a normal boot (columns present) takes no
        # ACCESS EXCLUSIVE lock; ALTER only what is missing, and never wait
        # long for the lock on a busy table.
        have_pg = {
            r[0]
            for r in (
                await conn.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'call_queue_visits' AND table_schema = current_schema()"
                    )
                )
            ).all()
        }
        missing = [(n, pg) for n, pg, _l in _TASK30_COLUMNS if n not in have_pg]
        if not missing:
            return
        await conn.execute(text("SET LOCAL lock_timeout = '5s'"))
        for name, pg in missing:
            await conn.execute(
                text(f"ALTER TABLE call_queue_visits ADD COLUMN IF NOT EXISTS {name} {pg}")
            )

    async def enter(
        self,
        call_sid: str,
        *,
        urgent: bool,
        now: datetime | None = None,
        in_working_hours: bool | None = None,
        is_rsa: bool = False,
    ) -> QueueVisit:
        now = now or datetime.now(UTC)
        try:
            async with self._sessions() as session:
                existing = await session.get(CallQueueVisit, call_sid)
                if existing is not None:
                    return _to_visit(existing)
                row = CallQueueVisit(
                    call_sid=call_sid,
                    entered_at=now,
                    attempts=0,
                    urgent=urgent,
                    in_working_hours=in_working_hours,
                    is_rsa=is_rsa,
                    misdial=False,
                )
                session.add(row)
                try:
                    await session.commit()
                except IntegrityError:
                    await session.rollback()  # concurrent first enter won
                    existing = await session.get(CallQueueVisit, call_sid)
                    if existing is not None:
                        return _to_visit(existing)
                return _to_visit(row)
        except Exception as exc:
            _log.warning("call_queue_enter_failed", error_type=type(exc).__name__)
            return QueueVisit(call_sid=call_sid, entered_at=now, urgent=urgent)

    async def get(self, call_sid: str) -> QueueVisit | None:
        try:
            async with self._sessions() as session:
                row = await session.get(CallQueueVisit, call_sid)
                return _to_visit(row) if row is not None else None
        except Exception as exc:
            _log.warning("call_queue_get_failed", error_type=type(exc).__name__)
            return None

    async def bump_attempt(self, call_sid: str, now: datetime | None = None) -> int:
        """Count one retry round. A no-op (returns the current count) when the
        last bump is under 5 s old, i.e. a Twilio redelivery."""
        now = now or datetime.now(UTC)
        try:
            async with self._sessions() as session:
                row = await session.get(CallQueueVisit, call_sid)
                if row is None:
                    return 0
                last = _utc(row.last_attempt_at)
                if last is not None and (now - last).total_seconds() < _ATTEMPT_DEBOUNCE_SECONDS:
                    return row.attempts
                row.attempts += 1
                row.last_attempt_at = now
                await session.commit()
                return row.attempts
        except Exception as exc:
            _log.warning("call_queue_bump_failed", error_type=type(exc).__name__)
            return 0

    async def close(
        self, call_sid: str, outcome: QueueOutcome, now: datetime | None = None
    ) -> bool:
        """Close an open visit. False when it was already closed (or unknown)."""
        now = now or datetime.now(UTC)
        try:
            async with self._sessions() as session:
                row = await session.get(CallQueueVisit, call_sid)
                if row is None or row.outcome is not None:
                    return False
                waited = max(0.0, (now - _utc(row.entered_at)).total_seconds())  # type: ignore[operator]
                result = await session.execute(
                    update(CallQueueVisit)
                    .where(
                        CallQueueVisit.call_sid == call_sid,
                        CallQueueVisit.outcome.is_(None),
                    )
                    .values(
                        outcome=outcome,
                        ended_at=now,
                        answered_after_seconds=waited if outcome == "answered" else None,
                    )
                )
                await session.commit()
                return (result.rowcount or 0) > 0
        except Exception as exc:
            _log.warning("call_queue_close_failed", error_type=type(exc).__name__)
            return False

    async def record_talk(
        self,
        call_sid: str,
        *,
        talk_seconds: int | None,
        answered_at: datetime | None,
        hangup_at: datetime | None,
        agent_id: int | None = None,
    ) -> bool:
        """Task 30: who answered and how long they talked. A separate
        conditional UPDATE (NOT a re-close): only an ANSWERED visit, and only
        the first writer (`talk_seconds IS NULL`) wins, so a redelivered
        dial-status never overwrites. False when nothing was written.
        Fail-open."""
        try:
            async with self._sessions() as session:
                values: dict[str, Any] = {
                    "talk_seconds": talk_seconds,
                    "answered_at": answered_at,
                    "hangup_at": hangup_at,
                }
                if agent_id is not None:
                    values["agent_id"] = agent_id
                result = await session.execute(
                    update(CallQueueVisit)
                    .where(
                        CallQueueVisit.call_sid == call_sid,
                        CallQueueVisit.outcome == "answered",
                        CallQueueVisit.talk_seconds.is_(None),
                    )
                    .values(**values)
                )
                await session.commit()
                return (result.rowcount or 0) > 0
        except Exception as exc:
            _log.warning("call_queue_record_talk_failed", error_type=type(exc).__name__)
            return False

    async def note_conference_join(self, call_sid: str, leg_sid: str, at: datetime) -> bool:
        """An agent leg joined the hold/transfer conference at `at`. First
        write per leg wins (a redelivered join keeps the original time).
        Fail-open."""
        try:
            async with self._sessions() as session:
                # FOR UPDATE: two legs joining/leaving at once must not lose
                # one another's write (a no-op on sqlite).
                row = await session.get(CallQueueVisit, call_sid, with_for_update=True)
                if row is None:
                    return False
                joins = json.loads(row.conf_joins or "{}")
                joins.setdefault(leg_sid, at.timestamp())
                row.conf_joins = json.dumps(joins)
                await session.commit()
                return True
        except Exception as exc:
            _log.warning("call_queue_conf_join_failed", error_type=type(exc).__name__)
            return False

    async def add_conference_talk(self, call_sid: str, leg_sid: str, at: datetime) -> bool:
        """An agent leg left the conference (or the call ended) at `at`: ADD
        the time since it joined to `talk_seconds` (so the pre-hold segment the
        dial-status wrote is kept, not replaced) and stamp `hangup_at`. A leg
        is counted once (its join is consumed); a transfer therefore sums its
        agent legs. False when there is no join to close. Fail-open."""
        try:
            async with self._sessions() as session:
                row = await session.get(CallQueueVisit, call_sid, with_for_update=True)
                if row is None:
                    return False
                joins = json.loads(row.conf_joins or "{}")
                joined = joins.pop(leg_sid, None)
                if joined is None:
                    return False
                row.talk_seconds = (row.talk_seconds or 0) + int(
                    max(0.0, at.timestamp() - float(joined))
                )
                row.hangup_at = at
                row.conf_joins = json.dumps(joins)
                await session.commit()
                return True
        except Exception as exc:
            _log.warning("call_queue_conf_talk_failed", error_type=type(exc).__name__)
            return False

    async def stamp_rsa(self, call_sid: str) -> bool:
        """Mark a visit as the RSA line (set only, never cleared). Fail-open."""
        return await self._flag(call_sid, is_rsa=True)

    async def mark_misdial(self, call_sid: str) -> bool:
        """An agent marked the call a misdial. Marks the row only; the caller
        is never touched. False when there is no such visit. Fail-open."""
        return await self._flag(call_sid, misdial=True)

    async def _flag(self, call_sid: str, **values: bool) -> bool:
        try:
            async with self._sessions() as session:
                result = await session.execute(
                    update(CallQueueVisit)
                    .where(CallQueueVisit.call_sid == call_sid)
                    .values(**values)
                )
                await session.commit()
                return (result.rowcount or 0) > 0
        except Exception as exc:
            _log.warning("call_queue_flag_failed", error_type=type(exc).__name__)
            return False

    async def daily_stats(
        self, start: date, end: date, now: datetime | None = None
    ) -> list[dict[str, Any]]:
        """Per-day queue KPIs. `avg_queue_seconds` / `max_queue_seconds` cover
        ANSWERED calls only (abandoned, voicemail and open visits are not in
        them); reports should label them as answered-call waits.

        A query that ran and found nothing is `[]`. A query that FAILED raises
        `CallQueueReadError` (see the module docstring): the report must say
        the read failed, never "no calls recorded"."""
        now = now or datetime.now(UTC)
        # Over-fetch by a day each side, then bucket in the reporting tz.
        lo = datetime.combine(start - timedelta(days=1), datetime.min.time(), tzinfo=UTC)
        hi = datetime.combine(end + timedelta(days=2), datetime.min.time(), tzinfo=UTC)
        try:
            async with self._sessions() as session:
                result = await session.execute(
                    select(CallQueueVisit).where(
                        CallQueueVisit.entered_at >= lo, CallQueueVisit.entered_at < hi
                    )
                )
                rows = [_to_visit(r) for r in result.scalars().all()]
        except Exception as exc:
            _log.warning("call_queue_query_failed", error_type=type(exc).__name__)
            raise CallQueueReadError(type(exc).__name__) from exc
        days: dict[str, list[tuple[QueueVisit, str | None]]] = {}
        for v in rows:
            day = v.entered_at.astimezone(self._tz).date()
            if not (start <= day <= end):
                continue
            outcome = v.outcome
            if outcome is None and (now - v.entered_at).total_seconds() > self._stale_after:
                outcome = "abandoned"
            days.setdefault(day.isoformat(), []).append((v, outcome))
        out: list[dict[str, Any]] = []
        for day in sorted(days):
            items = days[day]
            waits = [v.answered_after_seconds or 0.0 for v, o in items if o == "answered"]
            real = [(v, o) for v, o in items if not v.misdial]
            # NULL = an old row or an unread hours lookup: counts as in hours
            # (the same fail-open answer `within_business_hours` gives).
            wh = [(v, o) for v, o in real if v.in_working_hours is not False]
            rsa = [(v, o) for v, o in real if v.is_rsa]
            rsa_wh = [(v, o) for v, o in rsa if v.in_working_hours is not False]
            row: dict[str, Any] = {
                "day": day,
                "offered": len(items),
                "answered": len(waits),
                "answered_within_target": sum(1 for w in waits if w <= self._target),
                "abandoned": sum(1 for _v, o in items if o == "abandoned"),
                "voicemail": sum(1 for _v, o in items if o == "voicemail"),
                "avg_queue_seconds": round(sum(waits) / len(waits), 1) if waits else 0.0,
                "max_queue_seconds": round(max(waits), 1) if waits else 0.0,
            }
            # Task 30 keys (only ever added; the keys above are unchanged).
            row["misdial"] = sum(1 for v, _o in items if v.misdial)
            row["aht_seconds"] = self._aht(real)
            # How many calls `aht_seconds` averaged over (additive). Months
            # must weight days by this, not by `answered`, which also counts
            # answered calls with no recorded talk time.
            row["aht_calls"] = self._aht_calls(real)
            row.update(self._kpis(wh, "wh_"))
            # C1 "careline" (slides 5/6/48): working hours, no RSA, no misdial.
            care = [(v, o) for v, o in wh if not v.is_rsa]
            care_waits = [v.answered_after_seconds or 0.0 for v, o in care if o == "answered"]
            row["careline_offered"] = len(care)
            row["careline_answered"] = len(care_waits)
            row["careline_answered_within_target"] = sum(1 for w in care_waits if w <= self._target)
            row["careline_abandoned"] = sum(1 for _v, o in care if o == "abandoned")
            row["careline_avg_queue_seconds"] = (
                round(sum(care_waits) / len(care_waits), 1) if care_waits else 0.0
            )
            row["careline_aht_seconds"] = self._aht(care)
            row["careline_aht_calls"] = self._aht_calls(care)
            row["rsa"] = {
                **self._kpis(rsa, ""),
                "aht_seconds": self._aht(rsa),
                "aht_calls": self._aht_calls(rsa),
                "within_10min": sum(
                    1
                    for v, o in rsa
                    if o == "answered"
                    and v.talk_seconds is not None
                    and v.talk_seconds < _RSA_AHT_LIMIT_SECONDS
                ),
                **self._kpis(rsa_wh, "wh_"),
            }
            out.append(row)
        return out

    @staticmethod
    def _aht(items: list[tuple[QueueVisit, str | None]]) -> float:
        """Average talk time of answered calls that recorded one (0.0 = none)."""
        talks = [v.talk_seconds for v, o in items if o == "answered" and v.talk_seconds is not None]
        return round(sum(talks) / len(talks), 1) if talks else 0.0

    @staticmethod
    def _aht_calls(items: list[tuple[QueueVisit, str | None]]) -> int:
        """The count `_aht` averages over: answered calls with a talk time."""
        return sum(1 for v, o in items if o == "answered" and v.talk_seconds is not None)

    def _kpis(self, items: list[tuple[QueueVisit, str | None]], prefix: str) -> dict[str, Any]:
        """Queue KPIs over `items` (already misdial-free).
        `answered_within_target_pct` is answered-within-target divided by
        OFFERED calls (the service-level definition; label it "of offered
        calls"), 0.0 when none were offered."""
        waits = [v.answered_after_seconds or 0.0 for v, o in items if o == "answered"]
        within = sum(1 for w in waits if w <= self._target)
        offered = len(items)
        return {
            f"{prefix}offered": offered,
            f"{prefix}answered": len(waits),
            f"{prefix}answered_within_target": within,
            f"{prefix}answered_within_target_pct": (
                round(100.0 * within / offered, 1) if offered else 0.0
            ),
            f"{prefix}abandoned": sum(1 for _v, o in items if o == "abandoned"),
            f"{prefix}avg_queue_seconds": round(sum(waits) / len(waits), 1) if waits else 0.0,
            f"{prefix}max_queue_seconds": round(max(waits), 1) if waits else 0.0,
        }


def build_call_queue_store(
    url: str,
    timezone: str = "UTC",
    *,
    answer_target_seconds: int = 20,
    max_wait_seconds: int = 180,
) -> CallQueueStore:
    return CallQueueStore(
        create_async_engine(_to_async_url(url)),
        timezone,
        answer_target_seconds=answer_target_seconds,
        max_wait_seconds=max_wait_seconds,
    )

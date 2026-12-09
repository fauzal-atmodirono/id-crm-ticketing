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

FAIL-OPEN throughout: every method swallows and logs its errors. A queue-store
problem must never break the TwiML a live caller is waiting on.
Days are bucketed in the reporting timezone, like `abandon_store`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import Boolean, DateTime, Float, Integer, Text, select, update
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
        except Exception as exc:
            _log.warning("call_queue_init_failed", error_type=type(exc).__name__)

    async def enter(
        self, call_sid: str, *, urgent: bool, now: datetime | None = None
    ) -> QueueVisit:
        now = now or datetime.now(UTC)
        try:
            async with self._sessions() as session:
                existing = await session.get(CallQueueVisit, call_sid)
                if existing is not None:
                    return _to_visit(existing)
                row = CallQueueVisit(
                    call_sid=call_sid, entered_at=now, attempts=0, urgent=urgent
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

    async def daily_stats(
        self, start: date, end: date, now: datetime | None = None
    ) -> list[dict[str, Any]]:
        """Per-day queue KPIs. `avg_queue_seconds` / `max_queue_seconds` cover
        ANSWERED calls only (abandoned, voicemail and open visits are not in
        them); reports should label them as answered-call waits."""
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
            return []
        days: dict[str, dict[str, Any]] = {}
        for v in rows:
            day = v.entered_at.astimezone(self._tz).date()
            if not (start <= day <= end):
                continue
            d = days.setdefault(
                day.isoformat(),
                {"offered": 0, "answered": 0, "within": 0, "abandoned": 0,
                 "voicemail": 0, "waits": []},
            )
            d["offered"] += 1
            outcome = v.outcome
            if outcome is None and (now - v.entered_at).total_seconds() > self._stale_after:
                outcome = "abandoned"
            if outcome == "answered":
                d["answered"] += 1
                wait = v.answered_after_seconds or 0.0
                d["waits"].append(wait)
                if wait <= self._target:
                    d["within"] += 1
            elif outcome == "abandoned":
                d["abandoned"] += 1
            elif outcome == "voicemail":
                d["voicemail"] += 1
        out: list[dict[str, Any]] = []
        for day in sorted(days):
            d = days[day]
            waits = d["waits"]
            out.append(
                {
                    "day": day,
                    "offered": d["offered"],
                    "answered": d["answered"],
                    "answered_within_target": d["within"],
                    "abandoned": d["abandoned"],
                    "voicemail": d["voicemail"],
                    "avg_queue_seconds": round(sum(waits) / len(waits), 1) if waits else 0.0,
                    "max_queue_seconds": round(max(waits), 1) if waits else 0.0,
                }
            )
        return out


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

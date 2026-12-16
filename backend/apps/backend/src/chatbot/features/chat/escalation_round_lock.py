"""One lock per conversation for every path that runs an escalation round.

An escalation round is read -> split -> send -> record: read who was already
told (``escalation_targets.TARGETS_ATTR``), email only the new targets, then
write the record back. Two rounds on the same conversation that interleave
both read "nobody notified yet", both email the same people, and the later
record write can drop the earlier one's targets (the Chatwoot merge writer is
a read-modify-write), so the next round emails them a third time.

Two paths run rounds: the Escalate dialog (``escalate_dialog_router``, a
double click is two racing POSTs) and the label path (``escalation_router``'s
``/escalation/notify`` with department/dealer lists, fired by the agent
service when a ``dept_``/``dealer_`` label is added). A dialog round and a
hand-added label can land at the same moment, so the two routers must share
ONE lock per conversation, not one each -- that is why the lock lives here
rather than in either router's closure.

One process is enough ONLY because the backend runs a single uvicorn worker
(backend/apps/backend/Dockerfile, the CMD has no ``--workers``). More workers
or replicas make this lock per-worker and the race comes back; revisit this
(a Chatwoot-side or Firestore compare-and-set) before scaling out.

The dict holds only conversations with a round in flight: each entry counts
its holder and waiters and is dropped when the last one leaves, so it never
grows with the number of conversations ever escalated, and no lock outlives
the event loop that used it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

# conv_id -> (lock, holder + waiters).
_locks: dict[str, tuple[asyncio.Lock, int]] = {}


@asynccontextmanager
async def round_lock(conv_id: str) -> AsyncIterator[None]:
    """Hold the conversation's round lock for the ``async with`` body."""
    lock, users = _locks.get(conv_id) or (asyncio.Lock(), 0)
    _locks[conv_id] = (lock, users + 1)
    try:
        async with lock:
            yield
    finally:
        lock, users = _locks[conv_id]
        if users <= 1:
            del _locks[conv_id]
        else:
            _locks[conv_id] = (lock, users - 1)


def rounds_in_flight() -> int:
    """How many conversations hold or wait on a round lock right now."""
    return len(_locks)

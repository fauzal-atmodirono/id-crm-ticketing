"""Operator-editable anomaly thresholds (Task 35 A, RFP 4.79).

Mirrors `targets_store.TargetsStore`: one Firestore document per key (here per
GRAIN, `daily` and `hourly`, in collection `anomaly_thresholds`),
`asyncio.to_thread` for I/O, fail-open on every read, validated writes.

Three behaviours are load-bearing:

**A grain with nothing stored resolves to the env values, and says so.** The
four `ANOMALY_*` settings stay the defaults; the store only ever overrides
them. `resolve()` returns the values together with `source` (`admin`/`env`),
so the anomaly endpoints can echo where a verdict's threshold came from.

**Every read path degrades to env, never to a zero.** A Firestore outage, a
missing field, a wrong type or an out-of-bounds value (a document hand-edited
in the console, or written by a newer build) are all "no admin value". A
threshold of 0 would flag every hour on the tile, and a floor of 0 would let
the 03:00 noise the floor exists for straight through -- the most alarming
possible page, produced by a broken document.

**The bounds live in ONE place** (`validate_thresholds`), used for both the
write (a 422 at the admin page) and the read (a bad stored document is
ignored), so the two can never disagree about what a valid threshold is.
k is in (0, 10]; the floor is an integer in [1, 10000]. Booleans are refused
even though Python treats them as ints, and so are non-finite numbers.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

import structlog
from google.cloud import firestore

if TYPE_CHECKING:
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

_COLLECTION = "anomaly_thresholds"

GRAIN_DAILY = "daily"
GRAIN_HOURLY = "hourly"
GRAINS: tuple[str, ...] = (GRAIN_DAILY, GRAIN_HOURLY)

SOURCE_ADMIN = "admin"
SOURCE_ENV = "env"

ZSCORE_K_MAX = 10.0
MIN_BASELINE_MIN = 1
MIN_BASELINE_MAX = 10_000

# The same bounds, in the shape the admin page renders them.
BOUNDS: dict[str, dict[str, int]] = {
    "zscore_k": {"exclusive_min": 0, "max": int(ZSCORE_K_MAX)},
    "min_baseline": {"min": MIN_BASELINE_MIN, "max": MIN_BASELINE_MAX},
}


class InvalidThresholds(ValueError):
    """A threshold pair the detector must not run with. Shown to the operator."""


@dataclass(frozen=True)
class Thresholds:
    zscore_k: float
    min_baseline: int


@dataclass(frozen=True)
class ResolvedThresholds:
    """The pair in force for one grain, and where it came from."""

    zscore_k: float
    min_baseline: int
    source: str  # SOURCE_ADMIN | SOURCE_ENV


def validate_thresholds(zscore_k: Any, min_baseline: Any) -> Thresholds:
    """The one definition of a usable threshold pair. Raises `InvalidThresholds`."""
    if isinstance(zscore_k, bool) or not isinstance(zscore_k, (int, float)):
        raise InvalidThresholds("zscore_k must be a number.")
    k = float(zscore_k)
    if not math.isfinite(k) or not 0 < k <= ZSCORE_K_MAX:
        raise InvalidThresholds(
            f"zscore_k must be greater than 0 and at most {ZSCORE_K_MAX:g}; got {zscore_k!r}."
        )
    if isinstance(min_baseline, bool) or not isinstance(min_baseline, int):
        raise InvalidThresholds("min_baseline must be a whole number.")
    if not MIN_BASELINE_MIN <= min_baseline <= MIN_BASELINE_MAX:
        raise InvalidThresholds(
            f"min_baseline must be between {MIN_BASELINE_MIN} and {MIN_BASELINE_MAX}; "
            f"got {min_baseline!r}."
        )
    return Thresholds(zscore_k=k, min_baseline=min_baseline)


def env_thresholds(settings: Settings, grain: str) -> Thresholds:
    """The deployment's own values for `grain` -- the fallback, verbatim."""
    if grain == GRAIN_HOURLY:
        return Thresholds(
            zscore_k=float(settings.anomaly_hourly_zscore_k),
            min_baseline=int(settings.anomaly_hourly_min_baseline),
        )
    return Thresholds(
        zscore_k=float(settings.anomaly_zscore_k),
        min_baseline=int(settings.anomaly_min_baseline),
    )


def _check_grain(grain: str) -> None:
    if grain not in GRAINS:
        raise InvalidThresholds(f"grain must be one of {', '.join(GRAINS)}; got {grain!r}.")


class AnomalyThresholdsStore:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def _client(self) -> firestore.Client:
        return firestore.Client(
            project=self._settings.firestore_project_id,
            database=self._settings.firestore_database_id,
        )

    def _doc(self, grain: str) -> Any:
        # `Any`, not `firestore.DocumentReference`: the client's `.document()`
        # is typed as the base reference class, which mypy rejects there.
        return self._client().collection(_COLLECTION).document(grain)

    async def get(self, grain: str) -> Thresholds | None:
        """The stored pair for `grain`, or None. Never raises: an unreadable or
        unusable document is None, i.e. "use env" (module docstring)."""
        _check_grain(grain)
        try:
            snap = await asyncio.to_thread(self._doc(grain).get)
            if not snap.exists:
                return None
            data = snap.to_dict() or {}
        except Exception as e:
            _log.error("anomaly_thresholds_get_failed", grain=grain, error=str(e))
            return None
        try:
            return validate_thresholds(data.get("zscore_k"), data.get("min_baseline"))
        except InvalidThresholds as e:
            _log.warning("anomaly_thresholds_unusable_document", grain=grain, error=str(e))
            return None

    async def resolve(self, grain: str) -> ResolvedThresholds:
        stored = await self.get(grain)
        if stored is not None:
            return ResolvedThresholds(stored.zscore_k, stored.min_baseline, SOURCE_ADMIN)
        env = env_thresholds(self._settings, grain)
        return ResolvedThresholds(env.zscore_k, env.min_baseline, SOURCE_ENV)

    async def set(self, grain: str, thresholds: Thresholds) -> bool:
        """Store `thresholds` for `grain`. Raises `InvalidThresholds` for a pair
        the detector must not run with; False when the write itself failed
        (logged, never raised)."""
        _check_grain(grain)
        valid = validate_thresholds(thresholds.zscore_k, thresholds.min_baseline)
        try:
            await asyncio.to_thread(self._doc(grain).set, asdict(valid))
            return True
        except Exception as e:
            _log.error("anomaly_thresholds_set_failed", grain=grain, error=str(e))
            return False

    async def clear(self, grain: str) -> bool:
        """Delete the stored pair, returning `grain` to its env values."""
        _check_grain(grain)
        try:
            await asyncio.to_thread(self._doc(grain).delete)
            return True
        except Exception as e:
            _log.error("anomaly_thresholds_clear_failed", grain=grain, error=str(e))
            return False


def build_anomaly_thresholds_store(settings: Settings) -> AnomalyThresholdsStore:
    return AnomalyThresholdsStore(settings)

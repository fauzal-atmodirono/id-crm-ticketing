"""GET/PUT /admin/anomaly-thresholds -- the anomaly detector's tunables, in the CRM.

Task 35 A (RFP 4.79): "thresholds editable in the admin page instead of env".
Backed by `AnomalyThresholdsStore`; the env values remain the per-grain
defaults. Both anomaly endpoints read the store per request, so a PUT here is
live on the next `/metrics/anomalies{,/hourly}` read with no view rebuild.

**Permission: `alerts.manage`, reused, not a new key.** The control-item
targets this was meant to mirror have no admin route and no permission (they
are seeded from env only; P5's planned `targets.manage` was never built), so
there was nothing there to reuse. `alerts.manage` is the existing
"account-level alert-rule defaults" permission -- these thresholds decide when
the anomaly alert fires, for the whole account -- admin-only, withheld from
`agent`, and already on the CRM's Operations admin section. With RBAC off,
`require_permission` falls back to the shared-secret x-api-key check.

**Flag off = no route.** `ANOMALY_THRESHOLDS_ADMIN_ENABLED` is checked by a
router-level dependency that runs BEFORE the permission check and before body
validation, so a tenant that has not opted in gets a 404 for every request --
including an invalid one, which would otherwise be a 422 that reveals a route.

PUT semantics, per grain: an object sets it, `null` returns it to env, and an
omitted grain is left alone. All supplied grains are validated before anything
is written. A failed Firestore write is a 503, never a 200 the page would read
as "saved".

**The PUT body is parsed by hand, not by a pydantic model** (fix round 1).
FastAPI's default 422 handler echoes the offending input back, and JSON cannot
encode NaN/Infinity (Python's parser accepts both, and `1e400` parses to inf),
so any such value ANYWHERE in the body -- a floor, an unknown key, a whole
grain -- became a 500. Here the raw body is decoded with NaN/Infinity refused,
the shape and unknown keys are checked by hand, and every type and bound goes
through `validate_thresholds`; every refusal is `HTTPException(422, <str>)`,
which never echoes input.

The same thresholds also drive the daily anomaly EMAIL
(`scheduler.run_report_job`), so the page and the email cannot disagree.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Request

from chatbot.features.alerts.rules_router import MANAGE_PERMISSION
from chatbot.features.authz.deps import require_permission
from chatbot.features.metrics.anomaly_thresholds_store import (
    BOUNDS,
    GRAINS,
    AnomalyThresholdsStore,
    InvalidThresholds,
    Thresholds,
    build_anomaly_thresholds_store,
    env_thresholds,
    validate_thresholds,
)

if TYPE_CHECKING:
    from chatbot.features.authz.identity import TokenValidator
    from chatbot.features.authz.repository import AuthzRepository
    from chatbot.platform.config import Settings

THRESHOLDS_PERMISSION = MANAGE_PERMISSION


_GRAIN_KEYS = ("zscore_k", "min_baseline")


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not accepted")


def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(status_code=422, detail=detail)


def parse_thresholds_body(raw: bytes) -> dict[str, Thresholds | None]:
    """The PUT body -> {grain: Thresholds, or None to clear}, else a 422 whose
    detail is a plain string. No value from the body ever reaches FastAPI's
    echoing validation handler."""
    try:
        data = json.loads(raw or b"{}", parse_constant=_refuse_constant)
    except (ValueError, UnicodeDecodeError) as e:
        raise _unprocessable("The body must be a JSON object without NaN or Infinity.") from e
    if not isinstance(data, dict):
        raise _unprocessable("The body must be a JSON object with daily and/or hourly.")
    unknown = sorted(str(k) for k in data if k not in GRAINS)
    if unknown:
        raise _unprocessable(
            f"Unknown key(s): {', '.join(unknown)}. Only {', '.join(GRAINS)} are accepted."
        )
    planned: dict[str, Thresholds | None] = {}
    for grain in GRAINS:
        if grain not in data:
            continue  # omitted: unchanged
        value = data[grain]
        if value is None:
            planned[grain] = None  # null: back to env
            continue
        if not isinstance(value, dict):
            raise _unprocessable(
                f"{grain}: must be an object with zscore_k and min_baseline, or null."
            )
        extra = sorted(str(k) for k in value if k not in _GRAIN_KEYS)
        if extra:
            raise _unprocessable(f"{grain}: unknown key(s): {', '.join(extra)}.")
        missing = [k for k in _GRAIN_KEYS if k not in value]
        if missing:
            raise _unprocessable(f"{grain}: missing {', '.join(missing)}.")
        try:
            planned[grain] = validate_thresholds(value["zscore_k"], value["min_baseline"])
        except InvalidThresholds as e:
            raise _unprocessable(f"{grain}: {e}") from e
    return planned


def build_anomaly_thresholds_router(
    settings: Settings,
    authz_repo: AuthzRepository | None = None,
    validator: TokenValidator | None = None,
    *,
    store: AnomalyThresholdsStore | None = None,
) -> APIRouter:
    thresholds = store or build_anomaly_thresholds_store(settings)

    async def _enabled() -> None:
        if not getattr(settings, "anomaly_thresholds_admin_enabled", False):
            raise HTTPException(status_code=404, detail="Not Found")

    manage = require_permission(
        THRESHOLDS_PERMISSION, repo=authz_repo, validator=validator, settings=settings
    )
    router = APIRouter(
        prefix="/admin/anomaly-thresholds",
        tags=["anomaly-admin"],
        dependencies=[Depends(_enabled), Depends(manage)],
    )

    async def _state() -> dict[str, Any]:
        out: dict[str, Any] = {}
        for grain in GRAINS:
            resolved = await thresholds.resolve(grain)
            env = env_thresholds(settings, grain)
            out[grain] = {
                "zscore_k": resolved.zscore_k,
                "min_baseline": resolved.min_baseline,
                "source": resolved.source,
                # So the page can say "inherited from deployment: 3.0 / 20"
                # next to an override, and what clearing it would go back to.
                "env": {"zscore_k": env.zscore_k, "min_baseline": env.min_baseline},
            }
        out["bounds"] = BOUNDS
        return out

    @router.get("")
    async def get_thresholds() -> dict[str, Any]:
        return await _state()

    @router.put("")
    async def put_thresholds(request: Request) -> dict[str, Any]:
        planned = parse_thresholds_body(await request.body())
        for grain, value in planned.items():
            ok = (
                await thresholds.clear(grain)
                if value is None
                else await thresholds.set(grain, value)
            )
            if not ok:
                raise HTTPException(
                    status_code=503,
                    detail=f"The {grain} thresholds could not be saved. Try again.",
                )
        return await _state()

    return router

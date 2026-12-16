"""GET /metrics/control-items — the fourteen-row C1 scorecard, month + YTD.

Always fourteen rows. A row with no source reports `no_data` and its reason;
it is never omitted and never rendered as zero. Omitting it would be its own
kind of dishonesty -- the client counts the rows against the printed page.
"""

from __future__ import annotations

import hmac
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, Header, HTTPException

from chatbot.features.authz.data_scope import build_unscoped_only_dependency
from chatbot.features.metrics.period_query import PeriodQuery, parse_period_or_400
from chatbot.features.metrics.scorecard import build_scorecard

if TYPE_CHECKING:
    from chatbot.features.metrics.targets_store import TargetsStore
    from chatbot.platform.config import Settings


def build_control_items_router(
    targets_store: TargetsStore,
    settings: Settings,
    actuals_provider: Any | None = None,
) -> APIRouter:
    """`actuals_provider(period, scope) -> dict[str, float | None]` supplies measured
    values keyed by control-item number. Absent, or returning None for a key,
    means "not measured" -- which is a legitimate answer here, not an error."""
    # Wave 2 Task 28: no view behind this router carries a scope dimension
    # on every block, so a data-scoped caller is refused (data_scope.py rule
    # 6). Flag off: a no-op that never reads the session.
    router = APIRouter(
        tags=["metrics"],
        dependencies=[Depends(build_unscoped_only_dependency(settings, "The control-item report"))],
    )

    def _require_key(x_api_key: str | None) -> None:
        key = settings.metrics_api_key
        if (
            not key
            or x_api_key is None
            or not hmac.compare_digest(x_api_key.encode(), key.encode())
        ):
            raise HTTPException(status_code=401, detail="Unauthorized")

    @router.get("/metrics/control-items")
    async def control_items(
        period_query: PeriodQuery,
        scope: str = "",
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_key(x_api_key)
        period = parse_period_or_400(period_query)

        rows = await build_scorecard(period, scope, targets_store, actuals_provider)

        measured = sum(1 for r in rows if r["status"] in ("met", "missed"))
        return {
            "items": rows,
            "period": {"from": str(period.start), "to": str(period.end)} if period else None,
            "note": (
                f"{measured} of {len(rows)} control items are measurable today. "
                f"Rows marked 'no_data' are NOT zero and NOT missed targets -- "
                f"they have no source yet; each carries its reason."
            ),
        }

    return router

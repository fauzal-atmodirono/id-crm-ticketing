"""Endpoints the CRM's softphone panel calls: get a token, say "still here",
say "gone".

Mounted from `main.py`. Modelled on `recording_router.py` (a `build_*_router`
factory taking settings) rather than added to `ChatRouter`, which is already
~1900 lines and has no authz collaborators.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import structlog
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from pydantic import BaseModel, Field

from chatbot.features.authz.deps import require_permission_with_identity
from chatbot.features.chat.phone.agent_token import agent_identity, mint_agent_voice_token

if TYPE_CHECKING:
    from chatbot.features.authz.identity import TokenValidator
    from chatbot.features.authz.repository import AuthzRepository
    from chatbot.features.chat.phone.call_control import CallControl
    from chatbot.features.chat.phone.call_queue import CallQueueStore
    from chatbot.features.chat.phone.hold_transfer import HoldTransferController
    from chatbot.features.chat.phone.softphone_registry import SoftphoneRegistry
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)


class CallActionRequest(BaseModel):
    """`call_sid` is the agent's OWN leg (the browser's `call.parameters.
    CallSid`). Ownership is checked server-side; see HoldTransferController.
    _authorise."""

    call_sid: str = Field(pattern=r"^CA[0-9a-fA-F]{32}$")


class TransferRequest(CallActionRequest):
    # Optional since team transfer: the controller enforces exactly one of the
    # two. With the team flag off the route still refuses (422) a request
    # without an agent, before the call is touched.
    target_agent_id: int | None = None
    target_team_id: int | None = None
    mode: str = "cold"  # cold | warm


class EscalateCallbackRequest(CallActionRequest):
    target_agent_id: int | None = None
    target_team_id: int | None = None
    # Free text typed by L1: goes to Chatwoot only, never to logs.
    reason: str = Field("", max_length=200)


def build_softphone_router(  # noqa: PLR0915 - route factory, one nested handler per route
    settings: Settings,
    registry: SoftphoneRegistry,
    repo: AuthzRepository | None = None,
    validator: TokenValidator | None = None,
    hold_transfer: HoldTransferController | None = None,
    call_queue: CallQueueStore | None = None,
    call_control: CallControl | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/voice/agent", tags=["voice-softphone"])

    identity_dep = require_permission_with_identity(
        "voice.answer", repo=repo, validator=validator, settings=settings
    )

    def _check_enabled() -> None:
        if not settings.phone_agent_softphone_enabled:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Agent softphone is disabled (PHONE_AGENT_SOFTPHONE_ENABLED=false)",
            )

    @router.post("/token")
    async def agent_token(agent_id: int = Depends(identity_dep)) -> dict[str, str]:
        """Mint a Voice token for the CALLER'S OWN identity.

        Note there is no request model: this endpoint deliberately reads
        nothing from the body. Any `identity` a client sends is ignored,
        because honouring it would let an authenticated agent register as a
        colleague and intercept their transferred calls.
        """
        _check_enabled()
        _log.info("softphone_token_issued", agent_id=agent_id)
        return {
            "token": mint_agent_voice_token(settings, agent_id),
            "identity": agent_identity(agent_id),
        }

    @router.post("/heartbeat")
    async def agent_heartbeat(agent_id: int = Depends(identity_dep)) -> dict[str, Any]:
        _check_enabled()
        await registry.heartbeat(agent_id)
        return {"status": "ok"}

    @router.post("/unregister")
    async def agent_unregister(agent_id: int = Depends(identity_dep)) -> dict[str, Any]:
        _check_enabled()
        await registry.unregister(agent_id)
        return {"status": "ok"}

    # --- FIX-15: hold / resume / transfer -------------------------------
    # Same per-agent identity gate as the token: the agent acting must be the
    # agent on the leg, so the shared-secret path is refused here too.

    def _hold_transfer() -> HoldTransferController:
        _check_enabled()
        if hold_transfer is None or not settings.phone_hold_transfer_enabled:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Hold/transfer is disabled (PHONE_HOLD_TRANSFER_ENABLED=false)",
            )
        return hold_transfer

    async def _run(coro: Any) -> dict[str, Any]:
        from chatbot.features.chat.phone.hold_transfer import HoldTransferError  # noqa: PLC0415

        try:
            return await coro
        except HoldTransferError as e:
            raise HTTPException(status_code=e.status_code, detail=e.detail) from e

    def _team_transfer_on() -> bool:
        """Flag on AND the controller was built with a team directory."""
        return bool(
            hold_transfer is not None
            and settings.phone_hold_transfer_enabled
            and settings.phone_team_transfer_enabled
            and getattr(hold_transfer, "_teams", None) is not None
        )

    @router.post("/call/capabilities")
    async def call_capabilities(_agent_id: int = Depends(identity_dep)) -> dict[str, bool]:
        """Lets the panel hide Hold/Transfer on tenants without the flag."""
        _check_enabled()
        out = {
            "hold_transfer": bool(
                hold_transfer is not None and settings.phone_hold_transfer_enabled
            )
        }
        if settings.phone_team_transfer_enabled:
            # Only reported with the flag on, so flag-off stays byte-identical.
            out["team_transfer"] = _team_transfer_on()
        return out

    @router.post("/call/hold")
    async def call_hold(
        body: CallActionRequest, agent_id: int = Depends(identity_dep)
    ) -> dict[str, Any]:
        return await _run(_hold_transfer().hold(agent_id, body.call_sid))

    @router.post("/call/resume")
    async def call_resume(
        body: CallActionRequest, agent_id: int = Depends(identity_dep)
    ) -> dict[str, Any]:
        return await _run(_hold_transfer().resume(agent_id, body.call_sid))

    @router.post("/call/transfer-targets")
    async def call_transfer_targets(agent_id: int = Depends(identity_dep)) -> dict[str, Any]:
        targets = await _hold_transfer().transfer_targets(agent_id)
        # Flag on: the controller returns {"teams", "agents"}; flag off, a list.
        return targets if isinstance(targets, dict) else {"agents": targets}

    @router.post("/call/transfer")
    async def call_transfer(
        body: TransferRequest, agent_id: int = Depends(identity_dep)
    ) -> dict[str, Any]:
        controller = _hold_transfer()
        if not _team_transfer_on() and (
            body.target_agent_id is None or body.target_team_id is not None
        ):
            # Flag off: the body must look exactly like today's (an agent, no
            # team). Refused before the call is touched.
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="target_agent_id is required",
            )
        if body.target_team_id is None:
            return await _run(
                controller.transfer(agent_id, body.call_sid, body.target_agent_id, body.mode)
            )
        return await _run(
            controller.transfer(
                agent_id,
                body.call_sid,
                body.target_agent_id,
                body.mode,
                target_team_id=body.target_team_id,
            )
        )

    @router.post("/call/escalate-callback")
    async def call_escalate_callback(
        body: EscalateCallbackRequest,
        background_tasks: BackgroundTasks,
        agent_id: int = Depends(identity_dep),
    ) -> dict[str, Any]:
        controller = _hold_transfer()
        from chatbot.features.chat.phone.hold_transfer import HoldTransferError  # noqa: PLC0415

        try:
            out, job = await controller.escalate_callback(
                agent_id,
                body.call_sid,
                target_agent_id=body.target_agent_id,
                target_team_id=body.target_team_id,
                reason=body.reason,
            )
        except HoldTransferError as e:
            raise HTTPException(status_code=e.status_code, detail=e.detail) from e
        background_tasks.add_task(controller.run_job, job)
        return out

    @router.post("/call/state")
    async def call_state(
        body: CallActionRequest,
        background_tasks: BackgroundTasks,
        agent_id: int = Depends(identity_dep),
    ) -> dict[str, Any]:
        controller = _hold_transfer()
        from chatbot.features.chat.phone.hold_transfer import HoldTransferError  # noqa: PLC0415

        try:
            state, job = await controller.call_state(agent_id, body.call_sid)
        except HoldTransferError as e:
            raise HTTPException(status_code=e.status_code, detail=e.detail) from e
        if job is not None:
            # A watchdog fired during this poll; without this the callback is lost.
            background_tasks.add_task(controller.run_job, job)
        return state

    @router.post("/call/misdial")
    async def call_misdial(
        body: CallActionRequest, agent_id: int = Depends(identity_dep)
    ) -> dict[str, Any]:
        """Task 30: the agent's "Misdial" end-of-call choice. Marks the call's
        queue visit `misdial` so the call-centre report leaves it out of AHT
        and AQT (it is still counted as a misdial). ONLY marks the row: the
        caller is never touched. `call_sid` is the agent's OWN leg, like every
        other route here; ownership is proved from Twilio (the leg's `to` must
        be this agent's identity) and the visit is keyed on the leg's parent
        (the caller's CallSid)."""
        _check_enabled()
        if call_queue is None or call_control is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Call queue is disabled (PHONE_QUEUE_ENABLED=false)",
            )
        leg = await call_control.fetch_call(body.call_sid)
        if leg is None:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY, detail="Could not look up the call"
            )
        if leg.get("to") != f"client:{agent_identity(agent_id)}":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your call")
        caller_sid = leg.get("parent_call_sid")
        marked = bool(caller_sid) and await call_queue.mark_misdial(str(caller_sid))
        _log.info("softphone_call_marked_misdial", agent_id=agent_id, marked=marked)
        return {"status": "ok", "marked": marked}

    return router

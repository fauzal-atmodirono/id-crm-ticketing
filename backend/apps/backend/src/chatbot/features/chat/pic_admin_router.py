"""Escalation Routing admin API -- CRUD for PIC (department -> contact) and
dealer (slug -> email) mappings, backing the Escalation Routing admin page.
Gated behind the `escalation.manage` permission via Phase 1's
`require_permission`, matching sla_policy_router.py's pattern exactly.
"""

from __future__ import annotations

import re
from dataclasses import asdict, is_dataclass
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator

from chatbot.features.authz.data_scope import Scope, build_scope_dependency
from chatbot.features.authz.deps import Actor, require_permission, resolve_actor
from chatbot.features.chat.audit_events import (
    EVENT_ESCALATION_ROUTING_CHANGE,
    changed_fields,
    record_event,
)
from chatbot.features.chat.pic_store import DEALER_ROLES
from chatbot.features.chat.whatsapp_numbers import (
    invalid_numbers,
    normalize_e164,
    split_numbers,
)
from chatbot.features.metrics.email_sender import blocked_recipients

if TYPE_CHECKING:
    from collections.abc import Callable

    from chatbot.features.authz.identity import TokenValidator
    from chatbot.features.authz.repository import AuthzRepository
    from chatbot.features.chat.pic_store import DealerStore, PicStore, ProtonNetStore
    from chatbot.features.chat.ports import AuditLogPort
    from chatbot.platform.config import Settings


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")


def validate_email_address(addr: str, settings: Settings | None = None) -> str | None:
    """Why this address may not be saved as an escalation recipient, or None.

    Shape check plus the tenant's `EMAIL_BLOCKED_RECIPIENTS` list (the same
    parser the SMTP transport enforces, so the two can never disagree). No DNS
    lookup and no new dependency: a well-formed address at a dead domain is
    caught later by the bounce handler.
    """
    candidate = (addr or "").strip()
    if not _EMAIL_RE.match(candidate):
        return "not a valid email address"
    if settings is not None and candidate.lower() in blocked_recipients(settings):
        return "this address is blocked and cannot receive escalations"
    return None


def _first_bad_address(addresses: list[str], settings: Settings) -> str | None:
    """`"<address>: <reason>"` for the first bad address, else None. Empty
    entries are skipped: an empty optional field is allowed, and an empty
    required field is the model's own concern, not this check's."""
    for raw in addresses:
        if not (raw or "").strip():
            continue
        reason = validate_email_address(raw, settings)
        if reason:
            return f"{raw.strip()}: {reason}"
    return None


def _reject_bad_addresses(addresses: list[str], settings: Settings) -> None:
    problem = _first_bad_address(addresses, settings)
    if problem:
        raise HTTPException(status_code=422, detail=problem)


def _reject_bad_numbers(values: list[str]) -> None:
    """422 naming the first entry that is not an international WhatsApp number."""
    bad = invalid_numbers(values)
    if bad:
        raise HTTPException(
            status_code=422,
            detail=(
                f"{bad[0]}: not a WhatsApp number in international format, "
                "e.g. +60123456789"
            ),
        )


def _as_dict(rec: Any) -> dict[str, Any] | None:
    if rec is None:
        return None
    if is_dataclass(rec) and not isinstance(rec, type):
        return asdict(rec)
    if isinstance(rec, dict):
        return dict(rec)
    return dict(vars(rec))


async def _current(store: Any, key: str) -> dict[str, Any] | None:
    """The row as it is right now, for the audit `before`. A failed read must
    never block the edit -- it only costs the diff its left-hand side."""
    try:
        return _as_dict(await store.get(key))
    except Exception:
        return None


class PicUpsertBody(BaseModel):
    pic_name: str = Field(min_length=1)
    pic_email: str = Field(min_length=1)
    # A list, or one comma-separated string: the pre-0129 drawer posts the
    # list it received back as a single string and must keep working.
    pic_whatsapp: list[str] | str = ""
    cc_emails: list[str] = Field(default_factory=list)
    # P2 task 7: who tier-2 wakes up when the first alert went unanswered.
    # Optional -- an unset manager falls back to the PIC themselves.
    escalation_manager_email: str = ""
    escalation_manager_whatsapp: str = ""

    def numbers(self) -> list[str]:
        return split_numbers(self.pic_whatsapp)


class DealerUpsertBody(BaseModel):
    """`emails` is the group's member list. `email` is accepted for
    compatibility with the pre-groups UI and is folded into `emails`.

    A dealer row must always name at least one member: before groups, `email`
    was `Field(min_length=1)`, so a body naming nobody was already a 422 and
    could never wipe a stored dealer's recipients. `DealerStore.set` does a
    bare Firestore `.set()` (no `merge=True`), so without this validator an
    empty-looking PUT (`{}` or `{"emails": []}`) would 200 and silently
    replace a working group's member list with an empty one.
    """

    emails: list[str] = Field(default_factory=list)
    email: str | None = None
    cc_emails: list[str] | None = None
    # The escalation ladder's named roles. A dealer configured purely by role
    # is valid -- that is the shape the ladder wants -- so the "name at least
    # somebody" rule below is satisfied by either the group or the roles.
    contacts: dict[str, str] | None = None
    region: str = ""
    # Role -> WhatsApp numbers. None = "not sent": the stored numbers are kept
    # (an older client that does not know this field must not wipe them).
    whatsapp: dict[str, list[str] | str] | None = None

    def members(self) -> list[str]:
        merged = [e for e in self.emails if e]
        if self.email and self.email not in merged:
            merged.append(self.email)
        return merged

    def named_contacts(self) -> dict[str, str]:
        return {k: v for k, v in (self.contacts or {}).items() if v}

    @model_validator(mode="after")
    def _require_at_least_one_recipient(self) -> DealerUpsertBody:
        if not self.members() and not self.named_contacts():
            raise ValueError(
                "at least one email (in `emails`/`email`) or one named contact is required"
            )
        return self


class ProtonNetUpsertBody(BaseModel):
    """PRO-NET's own contacts for one region. Both roles optional: a region
    with only an HOD configured is a normal intermediate state, and the
    ladder simply CCs whoever is filled in."""

    area_regional_mgr: str = ""
    hod: str = ""


def build_pic_admin_router(
    pic_store: PicStore,
    dealer_store: DealerStore,
    authz_repo: AuthzRepository,
    validator: TokenValidator,
    settings: Settings,
    pronet_store: ProtonNetStore | None = None,
    on_write: Callable[[], None] | None = None,
    audit: AuditLogPort | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/admin/escalation", tags=["escalation-admin"])

    def _changed() -> None:
        # Drops the /escalation/contacts allowlist cache so the edit is live on
        # the next reply lookup. Called on every write attempt (the stores
        # swallow their own errors, so success is not observable here).
        if on_write is not None:
            on_write()
    manage_escalation = require_permission(
        "escalation.manage", repo=authz_repo, validator=validator, settings=settings
    )

    caller = resolve_actor(validator=validator, settings=settings)
    # Wave 2 Task 28: routing records are keyed by ONE dimension each
    # (`Scope.allows`): PIC rows are listed/written only by an unrestricted
    # caller or one scoped on departments ALONE (filtered to those), dealer
    # rows only by an unrestricted caller or one scoped on dealers alone.
    # Anything else -- including DENY_ALL -- lists nothing and 403s writes.
    # PRO-NET regional rows carry no scope dimension: unrestricted only.
    data_scope = build_scope_dependency(settings, repo=authz_repo, validator=validator)

    def _require_in_scope(scope: Scope, dimension: str, key: str) -> None:
        if not scope.allows(dimension, key):
            raise HTTPException(status_code=403, detail=f"{key} is outside your data scope")

    def _require_unscoped(scope: Scope) -> None:
        if not scope.unrestricted:
            raise HTTPException(
                status_code=403, detail="PRO-NET routing is not available to a data-scoped user"
            )

    async def _audit(
        actor: Actor, kind: str, key: str, before: Any, after: Any, verb: str
    ) -> None:
        b, a = changed_fields(before, after)
        await record_event(
            audit,
            event_type=EVENT_ESCALATION_ROUTING_CHANGE,
            target=f"{kind}:{key}",
            actor_user_id=actor.user_id,
            actor_name=actor.name,
            before=b if before is not None else None,
            after=a if after is not None else None,
            remarks=f"{kind} {verb}",
        )

    @router.get("/pics", dependencies=[Depends(manage_escalation)])
    async def list_pics(scope: Scope = Depends(data_scope)) -> dict:
        records = await pic_store.list_all()
        return {
            "pics": [r.__dict__ for r in records if scope.allows("departments", r.department)]
        }

    @router.put("/pics/{department}", dependencies=[Depends(manage_escalation)])
    async def upsert_pic(
        department: str,
        body: PicUpsertBody,
        actor: Actor = Depends(caller),
        scope: Scope = Depends(data_scope),
    ) -> dict:
        _require_in_scope(scope, "departments", department)
        _reject_bad_addresses(
            [body.pic_email, *body.cc_emails, body.escalation_manager_email], settings
        )
        numbers = body.numbers()
        _reject_bad_numbers(numbers)
        before = await _current(pic_store, department)
        await pic_store.set(
            department,
            pic_name=body.pic_name,
            pic_email=body.pic_email,
            pic_whatsapp=list(
                dict.fromkeys(n for n in (normalize_e164(x) for x in numbers) if n)
            ),
            cc_emails=body.cc_emails,
            escalation_manager_email=body.escalation_manager_email,
            escalation_manager_whatsapp=body.escalation_manager_whatsapp,
        )
        _changed()
        await _audit(
            actor, "pic", department, before, await _current(pic_store, department), "saved"
        )
        return {"department": department, "status": "ok"}

    @router.delete("/pics/{department}", dependencies=[Depends(manage_escalation)])
    async def delete_pic(
        department: str, actor: Actor = Depends(caller), scope: Scope = Depends(data_scope)
    ) -> dict:
        _require_in_scope(scope, "departments", department)
        before = await _current(pic_store, department)
        await pic_store.delete(department)
        _changed()
        await _audit(actor, "pic", department, before, {}, "deleted")
        return {"department": department, "status": "ok"}

    @router.get("/dealers", dependencies=[Depends(manage_escalation)])
    async def list_dealers(scope: Scope = Depends(data_scope)) -> dict:
        records = await dealer_store.list_all()
        return {
            "dealers": [r.__dict__ for r in records if scope.allows("dealer_slugs", r.dealer)]
        }

    @router.put("/dealers/{dealer}", dependencies=[Depends(manage_escalation)])
    async def upsert_dealer(
        dealer: str,
        body: DealerUpsertBody,
        actor: Actor = Depends(caller),
        scope: Scope = Depends(data_scope),
    ) -> dict:
        _require_in_scope(scope, "dealer_slugs", dealer)
        _reject_bad_addresses(
            [
                *body.members(),
                *(body.cc_emails or []),
                *body.named_contacts().values(),
            ],
            settings,
        )
        whatsapp: dict[str, list[str]] | None = None
        if body.whatsapp is not None:
            whatsapp = {}
            for role, value in body.whatsapp.items():
                if role not in DEALER_ROLES:
                    raise HTTPException(status_code=422, detail=f"unknown role: {role}")
                raw = split_numbers(value)
                _reject_bad_numbers(raw)
                normalised = [n for n in (normalize_e164(x) for x in raw) if n]
                if normalised:
                    whatsapp[role] = list(dict.fromkeys(normalised))
        before = await _current(dealer_store, dealer)
        if whatsapp is None:
            kept = (before or {}).get("whatsapp")
            whatsapp = (
                {role: list(nums) for role, nums in kept.items()}
                if isinstance(kept, dict)
                else None
            )
        await dealer_store.set(
            dealer,
            emails=body.members(),
            cc_emails=body.cc_emails,
            contacts=body.named_contacts() if body.contacts is not None else None,
            region=body.region,
            whatsapp=whatsapp,
        )
        _changed()
        await _audit(
            actor, "dealer", dealer, before, await _current(dealer_store, dealer), "saved"
        )
        return {"dealer": dealer, "status": "ok"}

    @router.delete("/dealers/{dealer}", dependencies=[Depends(manage_escalation)])
    async def delete_dealer(
        dealer: str, actor: Actor = Depends(caller), scope: Scope = Depends(data_scope)
    ) -> dict:
        _require_in_scope(scope, "dealer_slugs", dealer)
        before = await _current(dealer_store, dealer)
        await dealer_store.delete(dealer)
        _changed()
        await _audit(actor, "dealer", dealer, before, {}, "deleted")
        return {"dealer": dealer, "status": "ok"}

    # --- PRO-NET regional contacts ------------------------------------------
    # Their own resource rather than fields on a dealer: the same Area/
    # Regional Manager and HOD are CC'd on every dealer in their region, so
    # one job change should edit one row.
    if pronet_store is not None:

        @router.get("/pronet", dependencies=[Depends(manage_escalation)])
        async def list_pronet(scope: Scope = Depends(data_scope)) -> dict:
            _require_unscoped(scope)
            records = await pronet_store.list_all()
            return {"regions": [r.__dict__ for r in records]}

        @router.put("/pronet/{region}", dependencies=[Depends(manage_escalation)])
        async def upsert_pronet(
            region: str,
            body: ProtonNetUpsertBody,
            actor: Actor = Depends(caller),
            scope: Scope = Depends(data_scope),
        ) -> dict:
            _require_unscoped(scope)
            before = await _current(pronet_store, region)
            await pronet_store.set(
                region, area_regional_mgr=body.area_regional_mgr, hod=body.hod
            )
            _changed()
            await _audit(
                actor, "pronet", region, before, await _current(pronet_store, region), "saved"
            )
            return {"region": region, "status": "ok"}

        @router.delete("/pronet/{region}", dependencies=[Depends(manage_escalation)])
        async def delete_pronet(
            region: str, actor: Actor = Depends(caller), scope: Scope = Depends(data_scope)
        ) -> dict:
            _require_unscoped(scope)
            before = await _current(pronet_store, region)
            await pronet_store.delete(region)
            _changed()
            await _audit(actor, "pronet", region, before, {}, "deleted")
            return {"region": region, "status": "ok"}

    return router

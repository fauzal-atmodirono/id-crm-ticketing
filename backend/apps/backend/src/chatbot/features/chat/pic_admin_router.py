"""Escalation Routing admin API -- CRUD for PIC (department -> contact) and
dealer (slug -> email) mappings, backing the Escalation Routing admin page.
Gated behind the `escalation.manage` permission via Phase 1's
`require_permission`, matching sla_policy_router.py's pattern exactly.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import asdict, is_dataclass
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, Field, model_validator

from chatbot.features.authz.data_scope import Scope, build_scope_dependency
from chatbot.features.authz.deps import Actor, require_permission, resolve_actor
from chatbot.features.chat.audit_events import (
    EVENT_ESCALATION_ROUTING_CHANGE,
    changed_fields,
    record_event,
)
from chatbot.features.chat.pic_store import (
    DEALER_ROLES,
    customer_phone_key,
    customer_plate_key,
)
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
    from chatbot.features.chat.pic_store import (
        CustomerDealerStore,
        DealerStore,
        PicStore,
        ProtonNetStore,
    )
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


_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def _cell(row: dict[str, str | None], key: str) -> str:
    return (row.get(key) or "").strip()


def _cell_list(row: dict[str, str | None], key: str) -> list[str]:
    """A `;`-separated cell as a list (commas and newlines also split)."""
    return [p.strip() for p in re.split(r"[;,\n]", _cell(row, key)) if p.strip()]


def _read_csv_rows(
    raw: bytes, required: tuple[str, ...], max_bytes: int
) -> list[tuple[int, dict[str, str | None]]]:
    """(sheet row number, row) pairs; row 1 is the header, so data starts at 2.

    Tolerates a UTF-8 BOM, CRLF endings and blank/all-empty rows (they are
    skipped but still counted, so reported row numbers match the spreadsheet).
    Header names are matched case-insensitively.
    """
    if len(raw) > max_bytes:
        raise HTTPException(status_code=413, detail="File too large")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=400, detail="File must be UTF-8 encoded CSV") from exc
    reader = csv.DictReader(io.StringIO(text))
    reader.fieldnames = [(h or "").strip().lower() for h in (reader.fieldnames or [])]
    missing = [c for c in required if c not in reader.fieldnames]
    if missing:
        raise HTTPException(
            status_code=422, detail=f"missing required column(s): {', '.join(missing)}"
        )
    rows: list[tuple[int, dict[str, str | None]]] = []
    for i, row in enumerate(reader, start=2):
        if not any((v or "").strip() for k, v in row.items() if k is not None):
            continue
        rows.append((i, {k: v for k, v in row.items() if k is not None}))
    return rows


def _row_problem(slug: str, addresses: list[str], numbers: list[str], settings: Settings) -> str | None:
    """First reason a CSV row cannot be saved, or None (same rules as the PUTs)."""
    if not _SLUG_RE.match(slug):
        return "slug must be lowercase letters, digits, - or _ (no spaces)"
    # The example row of docs/client-materials/templates/*.csv: an upload that
    # still carries it must not create a junk routing record.
    if slug.startswith("example-") or any(
        (a or "").strip().lower().endswith("@example.com") for a in addresses
    ):
        return "this is the template's example row; replace or delete it"
    problem = _first_bad_address(addresses, settings)
    if problem:
        return problem
    bad = invalid_numbers(numbers)
    if bad:
        return f"{bad[0]}: not a WhatsApp number in international format, e.g. +60123456789"
    return None


def _norm_numbers(values: list[str]) -> list[str]:
    return list(dict.fromkeys(n for n in (normalize_e164(x) for x in values) if n))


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
    customer_dealer_store: CustomerDealerStore | None = None,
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

    def _bulk_result(
        created: int, errors: list[dict[str, Any]], partial: bool
    ) -> dict[str, Any]:
        return {"imported": created > 0 or not errors, "created": created, "errors": errors}

    @router.post("/departments/bulk", dependencies=[Depends(manage_escalation)])
    async def bulk_import_departments(
        file: UploadFile = File(...),
        partial: bool = False,
        actor: Actor = Depends(caller),
        scope: Scope = Depends(data_scope),
    ) -> dict:
        """CSV import of PIC departments: `slug,pic_name,pic_email,
        whatsapp_numbers,cc_emails,tier2_email` (lists `;`-separated).

        UPSERT: a slug that exists is overwritten by the row, a new slug is
        created. Departments absent from the CSV are NOT deleted. An empty
        optional cell (`whatsapp_numbers`, `cc_emails`, `tier2_email`) keeps the
        current value: a row never deletes a contact. Fields with no column
        (`escalation_manager_whatsapp`) are preserved. All-or-nothing
        by default (422 listing every bad row number); `?partial=true` imports
        the valid rows and reports the rest. `tier2_email` maps to
        `escalation_manager_email`.
        """
        rows = _read_csv_rows(
            await file.read(),
            ("slug", "pic_name", "pic_email"),
            settings.kb_max_upload_bytes,
        )
        errors: list[dict[str, Any]] = []
        valid: list[tuple[str, dict[str, Any]]] = []
        for i, row in rows:
            slug = _cell(row, "slug").lower()
            name, email = _cell(row, "pic_name"), _cell(row, "pic_email")
            cc, tier2 = _cell_list(row, "cc_emails"), _cell(row, "tier2_email")
            numbers = split_numbers(_cell_list(row, "whatsapp_numbers"))
            reason = (
                "pic_name and pic_email are required"
                if not name or not email
                else _row_problem(slug, [email, *cc, tier2], numbers, settings)
            )
            if reason is None and not scope.allows("departments", slug):
                reason = f"{slug} is outside your data scope"
            if reason:
                errors.append({"row": i, "reason": reason})
                continue
            valid.append(
                (
                    slug,
                    {
                        "pic_name": name,
                        "pic_email": email,
                        "pic_whatsapp": _norm_numbers(numbers),
                        "cc_emails": cc,
                        "escalation_manager_email": tier2,
                    },
                )
            )
        if errors and not partial:
            raise HTTPException(
                status_code=422,
                detail={"message": "nothing imported: fix these rows", "errors": errors},
            )
        for slug, fields in valid:
            before = await _current(pic_store, slug)
            kept = before or {}
            # An empty cell keeps the stored value (a row never deletes a
            # contact), and PicStore.set rewrites the whole document, so every
            # field the CSV has no column for is carried over explicitly.
            for key in ("pic_whatsapp", "cc_emails", "escalation_manager_email"):
                if not fields[key]:
                    fields[key] = kept.get(key) or fields[key]
            await pic_store.set(
                slug,
                escalation_manager_whatsapp=kept.get("escalation_manager_whatsapp") or "",
                **fields,
            )
            await _audit(
                actor, "pic", slug, before, await _current(pic_store, slug), "imported"
            )
        if valid:
            _changed()
        return _bulk_result(len(valid), errors, partial)

    @router.post("/dealers/bulk", dependencies=[Depends(manage_escalation)])
    async def bulk_import_dealers(
        file: UploadFile = File(...),
        partial: bool = False,
        actor: Actor = Depends(caller),
        scope: Scope = Depends(data_scope),
    ) -> dict:
        """CSV import of dealers: `slug,name,emails,whatsapp_numbers,region`
        (lists `;`-separated).

        UPSERT: an existing slug is updated, a new one created; dealers absent
        from the CSV are NOT deleted. An existing dealer keeps the fields the
        CSV has no column for (cc_emails, named contacts, non-`cre` WhatsApp
        roles); an empty `whatsapp_numbers`/`region` cell leaves the stored
        value. `whatsapp_numbers` is stored as the `cre` role's numbers. `name`
        is accepted but not stored (dealer records have no display-name field).
        All-or-nothing by default, `?partial=true` imports the valid rows.
        """
        rows = _read_csv_rows(
            await file.read(), ("slug", "emails"), settings.kb_max_upload_bytes
        )
        errors: list[dict[str, Any]] = []
        valid: list[tuple[str, list[str], list[str], str]] = []
        for i, row in rows:
            slug = _cell(row, "slug").lower()
            emails = _cell_list(row, "emails")
            numbers = split_numbers(_cell_list(row, "whatsapp_numbers"))
            reason = (
                "at least one email is required"
                if not emails
                else _row_problem(slug, emails, numbers, settings)
            )
            if reason is None and not scope.allows("dealer_slugs", slug):
                reason = f"{slug} is outside your data scope"
            if reason:
                errors.append({"row": i, "reason": reason})
                continue
            valid.append((slug, emails, _norm_numbers(numbers), _cell(row, "region")))
        if errors and not partial:
            raise HTTPException(
                status_code=422,
                detail={"message": "nothing imported: fix these rows", "errors": errors},
            )
        for slug, emails, numbers, region in valid:
            before = await _current(dealer_store, slug) or {}
            whatsapp = {r: list(n) for r, n in (before.get("whatsapp") or {}).items()}
            if numbers:
                whatsapp["cre"] = numbers
            await dealer_store.set(
                slug,
                emails=emails,
                cc_emails=before.get("cc_emails") or [],
                contacts=before.get("contacts") or None,
                region=region or before.get("region") or "",
                whatsapp=whatsapp or None,
            )
            await _audit(
                actor,
                "dealer",
                slug,
                before or None,
                await _current(dealer_store, slug),
                "imported",
            )
        if valid:
            _changed()
        return _bulk_result(len(valid), errors, partial)

    if customer_dealer_store is not None:

        @router.post("/customer-dealers/bulk", dependencies=[Depends(manage_escalation)])
        async def bulk_import_customer_dealers(
            file: UploadFile = File(...),
            partial: bool = False,
            actor: Actor = Depends(caller),
            scope: Scope = Depends(data_scope),
        ) -> dict:
            """CSV import of the customer -> dealer mapping:
            `phone,plate,dealer_slug`. A row needs a phone or a plate (or
            both; each becomes one lookup key) and a `dealer_slug` that exists
            in the dealer list. UPSERT: a key already mapped is repointed;
            keys absent from the CSV are NOT deleted. Same all-or-nothing /
            `?partial=true` semantics and response shape as the other bulk
            imports.
            """
            rows = _read_csv_rows(
                await file.read(), ("dealer_slug",), settings.kb_max_upload_bytes
            )
            errors: list[dict[str, Any]] = []
            valid: list[tuple[str, str]] = []
            known: dict[str, bool] = {}
            accepted_rows = 0
            for i, row in rows:
                slug = _cell(row, "dealer_slug").lower()
                phone, plate = _cell(row, "phone"), _cell(row, "plate")
                reason = _row_problem(slug, [], [], settings)
                if reason is None and not phone and not plate:
                    reason = "a phone or a plate is required"
                if reason is None and phone and customer_phone_key(phone) is None:
                    reason = f"{phone}: not a valid phone number"
                if reason is None and plate and customer_plate_key(plate) is None:
                    reason = f"{plate}: not a valid plate"
                if reason is None:
                    if slug not in known:
                        known[slug] = await dealer_store.get(slug) is not None
                    if not known[slug]:
                        reason = f"unknown dealer slug '{slug}'"
                if reason is None and not scope.allows("dealer_slugs", slug):
                    reason = f"{slug} is outside your data scope"
                if reason:
                    errors.append({"row": i, "reason": reason})
                    continue
                accepted_rows += 1
                for key in (customer_phone_key(phone), customer_plate_key(plate)):
                    if key:
                        valid.append((key, slug))
            if errors and not partial:
                raise HTTPException(
                    status_code=422,
                    detail={"message": "nothing imported: fix these rows", "errors": errors},
                )
            for key, slug in valid:
                before = await _current(customer_dealer_store, key)
                await customer_dealer_store.set(key, slug)
                await _audit(
                    actor,
                    "customer-dealer",
                    key,
                    before,
                    await _current(customer_dealer_store, key),
                    "imported",
                )
            return _bulk_result(accepted_rows, errors, partial)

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

from __future__ import annotations

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from chatbot.features.authz.data_scope import (
    UNRESTRICTED,
    UNSCOPABLE_ROLE_IDS,
    Scope,
    combine_role_scopes,
)
from chatbot.features.authz.db import (
    NATIVE_BOOLEAN_KEYS,
    NATIVE_CONVERSATION_KEYS,
    Permission,
    Role,
    RolePermission,
    RoleScope,
    UserNativeRoleMirror,
    UserRole,
)


class RoleNotFoundError(LookupError):
    pass


class RoleInUseError(Exception):
    """The role still has members, so it cannot be deleted."""

    def __init__(self, members: int) -> None:
        super().__init__(f"role has {members} member(s)")
        self.members = members


class RoleNameTakenError(Exception):
    pass


class AuthzRepository:
    def __init__(self, session_maker: async_sessionmaker) -> None:
        self._sm = session_maker

    # --- role rename / delete (FIX-83) ------------------------------------

    async def get_role(self, role_id: str) -> Role | None:
        async with self._sm() as session:
            return await session.get(Role, role_id)

    async def rename_role(self, role_id: str, name: str | None, description: str | None) -> Role:
        """Set a role's display name and/or description (None = keep).

        Names are unique case- and whitespace-insensitively, checked in the
        same session as the write. The id never changes: it is what
        role_permissions/user_roles/role_scopes reference and what the audit
        trail's `role:<id>` target names.
        """
        async with self._sm() as session:
            role = await session.get(Role, role_id)
            if role is None:
                raise RoleNotFoundError(role_id)
            if name is not None:
                clash = (
                    await session.execute(
                        select(Role.id).where(
                            func.lower(func.trim(Role.name)) == name.strip().lower(),
                            Role.id != role_id,
                        )
                    )
                ).first()
                if clash is not None:
                    raise RoleNameTakenError(name)
                role.name = name
            if description is not None:
                role.description = description
            await session.commit()
            return role

    async def delete_role(self, role_id: str) -> None:
        """Delete a memberless role with its permission grants and data scope.

        The member check and the deletes share one transaction, so a role that
        gained a member after a caller's own check is still refused
        (RoleInUseError) rather than leaving user_roles rows pointing at
        nothing. A membership inserted concurrently after the count trips the
        user_roles -> roles foreign key on Postgres and is reported the same
        way.
        """
        async with self._sm() as session:
            role = await session.get(Role, role_id)
            if role is None:
                raise RoleNotFoundError(role_id)
            members = (
                await session.execute(
                    select(func.count()).select_from(UserRole).where(UserRole.role_id == role_id)
                )
            ).scalar_one()
            if members:
                raise RoleInUseError(members)
            await session.execute(delete(RolePermission).where(RolePermission.role_id == role_id))
            await session.execute(delete(RoleScope).where(RoleScope.role_id == role_id))
            await session.delete(role)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise RoleInUseError(1) from exc

    # --- data scopes (Wave 2 Task 28) -------------------------------------

    async def role_exists(self, role_id: str) -> bool:
        async with self._sm() as session:
            return await session.get(Role, role_id) is not None

    async def get_role_scope(self, role_id: str) -> Scope:
        async with self._sm() as session:
            row = await session.get(RoleScope, role_id)
            return Scope.from_json_columns(row) if row is not None else UNRESTRICTED

    async def set_role_scope(self, role_id: str, scope: Scope) -> None:
        """Upsert; an unrestricted scope deletes the row (no row = no scope)."""
        async with self._sm() as session:
            row = await session.get(RoleScope, role_id)
            if scope.unrestricted:
                if row is not None:
                    await session.delete(row)
                    await session.commit()
                return
            columns = scope.to_json_columns()
            if row is None:
                session.add(RoleScope(role_id=role_id, **columns))
            else:
                for name, value in columns.items():
                    setattr(row, name, value)
            await session.commit()

    async def effective_scope(self, chatwoot_user_id: int) -> Scope:
        """Union of the user's scoped roles (see data_scope.py rules 1-4);
        administrator -> unrestricted. Storage errors propagate: the caller
        (build_scope_dependency) fails closed on them."""
        async with self._sm() as session:
            role_ids = {
                r[0]
                for r in (
                    await session.execute(
                        select(UserRole.role_id).where(
                            UserRole.chatwoot_user_id == chatwoot_user_id
                        )
                    )
                ).all()
            }
            if not role_ids or role_ids & UNSCOPABLE_ROLE_IDS:
                return UNRESTRICTED
            rows = (
                await session.execute(select(RoleScope).where(RoleScope.role_id.in_(role_ids)))
            ).scalars().all()
            return combine_role_scopes(Scope.from_json_columns(r) for r in rows)

    async def create_role(self, role_id: str, name: str, description: str = "") -> None:
        async with self._sm() as session:
            existing = await session.get(Role, role_id)
            if existing is not None:
                return
            session.add(Role(id=role_id, name=name, description=description))
            await session.commit()

    async def create_permission(self, key: str, description: str = "") -> None:
        async with self._sm() as session:
            existing = await session.get(Permission, key)
            if existing is not None:
                return
            session.add(Permission(key=key, description=description))
            await session.commit()

    async def grant_permission(self, role_id: str, permission_key: str) -> None:
        async with self._sm() as session:
            await self.create_permission_if_absent(session, permission_key)
            existing = await session.get(RolePermission, (role_id, permission_key))
            if existing is not None:
                return
            session.add(RolePermission(role_id=role_id, permission_key=permission_key))
            await session.commit()

    async def create_permission_if_absent(self, session, key: str) -> None:
        existing = await session.get(Permission, key)
        if existing is None:
            session.add(Permission(key=key, description=""))
            await session.flush()

    async def assign_role(self, chatwoot_user_id: int, role_id: str) -> None:
        async with self._sm() as session:
            existing = await session.get(UserRole, (chatwoot_user_id, role_id))
            if existing is not None:
                return
            session.add(UserRole(chatwoot_user_id=chatwoot_user_id, role_id=role_id))
            await session.commit()

    async def permissions_for_user(self, chatwoot_user_id: int) -> set[str]:
        async with self._sm() as session:
            rows = await session.execute(
                select(RolePermission.permission_key)
                .join(UserRole, UserRole.role_id == RolePermission.role_id)
                .where(UserRole.chatwoot_user_id == chatwoot_user_id)
            )
            return {r[0] for r in rows.all()}

    async def list_roles(self) -> list[Role]:
        async with self._sm() as session:
            return list((await session.execute(select(Role))).scalars().all())

    async def list_permissions(self) -> list[Permission]:
        async with self._sm() as session:
            return list((await session.execute(select(Permission))).scalars().all())

    async def role_permissions(self, role_id: str) -> set[str]:
        async with self._sm() as session:
            rows = await session.execute(
                select(RolePermission.permission_key).where(RolePermission.role_id == role_id)
            )
            return {r[0] for r in rows.all()}

    async def revoke_permission(self, role_id: str, permission_key: str) -> None:
        async with self._sm() as session:
            existing = await session.get(RolePermission, (role_id, permission_key))
            if existing is None:
                return
            await session.delete(existing)
            await session.commit()

    async def users_for_role(self, role_id: str) -> list[int]:
        async with self._sm() as session:
            rows = await session.execute(
                select(UserRole.chatwoot_user_id).where(UserRole.role_id == role_id)
            )
            return [r[0] for r in rows.all()]

    async def unassign_role(self, chatwoot_user_id: int, role_id: str) -> None:
        async with self._sm() as session:
            existing = await session.get(UserRole, (chatwoot_user_id, role_id))
            if existing is None:
                return
            await session.delete(existing)
            await session.commit()

    async def resolve_native_permissions(self, chatwoot_user_id: int) -> list[str]:
        """Most-permissive-wins native (chatwoot.*) set for a user, across ALL
        their roles. At most one conversation_* key (highest-ranked present
        wins: manage-all > unassigned > participating-only), plus the union
        of the boolean-style keys. Order in the returned list is stable
        (conversation key first if present, then sorted booleans) so callers
        can diff/compare without re-sorting."""
        all_perms = await self.permissions_for_user(chatwoot_user_id)
        result: list[str] = []
        for key in (
            "chatwoot.conversation_manage",
            "chatwoot.conversation_unassigned_manage",
            "chatwoot.conversation_participating_manage",
        ):
            if key in all_perms:
                result.append(key)
                break
        result.extend(sorted(all_perms & NATIVE_BOOLEAN_KEYS))
        return result

    async def grant_conversation_permission_exclusive(
        self, role_id: str, permission_key: str
    ) -> None:
        """Grant one of the three conversation_* keys on a role, first
        revoking the other two on that SAME role (a role carries at most
        one). Only meaningful for permission_key in NATIVE_CONVERSATION_KEYS
        — callers (Task 5's router) are responsible for routing only those
        three keys through this method; other keys use plain grant_permission
        unchanged."""
        for other in NATIVE_CONVERSATION_KEYS - {permission_key}:
            await self.revoke_permission(role_id, other)
        await self.grant_permission(role_id, permission_key)

    async def get_native_role_mirror(self, chatwoot_user_id: int) -> int | None:
        async with self._sm() as session:
            row = await session.get(UserNativeRoleMirror, chatwoot_user_id)
            return row.chatwoot_custom_role_id if row is not None else None

    async def set_native_role_mirror(
        self, chatwoot_user_id: int, chatwoot_custom_role_id: int
    ) -> None:
        async with self._sm() as session:
            row = await session.get(UserNativeRoleMirror, chatwoot_user_id)
            if row is None:
                session.add(
                    UserNativeRoleMirror(
                        chatwoot_user_id=chatwoot_user_id,
                        chatwoot_custom_role_id=chatwoot_custom_role_id,
                    )
                )
            else:
                row.chatwoot_custom_role_id = chatwoot_custom_role_id
            await session.commit()

    async def delete_native_role_mirror(self, chatwoot_user_id: int) -> None:
        async with self._sm() as session:
            row = await session.get(UserNativeRoleMirror, chatwoot_user_id)
            if row is None:
                return
            await session.delete(row)
            await session.commit()

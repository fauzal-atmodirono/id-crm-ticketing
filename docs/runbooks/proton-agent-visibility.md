# Proton: agents see only their own and unassigned cases (MOM #1)

Applied 11 Dec 2026 on proton, in Roles & Permissions (Chrome, signed in as Yuda).

## Why a new role

The restriction is a role's **Chatwoot access** setting. A custom Chatwoot role
*replaces* `administrator`, so it can never go on a role whose members are
Chatwoot administrators. Proton Team holds three of them (Chetying, Salianams,
Raphealgp), so the restriction went on a new role instead.

## Before

| Role | Chatwoot access | Members (Chatwoot role) |
|---|---|---|
| Administrator | n/a (built-in) | Yuda, Fauzal, Komang, a deleted user #1 |
| Agent | Default access | Komang (Administrator), devotech (Agent), Widya (Agent) |
| RBAC Role 2 | Default access | Fauzal |
| Proton Team | Default access | Chetying (Administrator), Nazatulmn (Agent), Salianams (Administrator), Raphealgp (Administrator) |
| Supervisor | All conversations | none |

## Change

1. New role **Proton Agent** (`proton_agent`): Chatwoot access **Unassigned + own**,
   section **Contacts** ticked (a plain Chatwoot agent can manage contacts; the
   custom role would otherwise take that away), and the same 21 Proton
   permissions as Proton Team.
2. Members: Nazatulmn and devotech (the test agent).
3. Removed devotech from Agent and Nazatulmn from Proton Team, so no second role
   widens what they see.

Result checked in Settings → Agents: both now show a mirrored custom role
("RBAC user 6", "RBAC user 11") with exactly `conversation_unassigned_manage`
and `contact_manage`.

## Still open

- Chetying, Salianams and Raphealgp are Chatwoot administrators and still see
  everything. To restrict one: change their Chatwoot role to Agent in
  Settings → Agents, then move them from Proton Team to Proton Agent.
- Proton Agent carries `roles.manage` (copied from Proton Team), which lets a
  member edit roles, including their own. Untick it if front-line agents should
  not be able to undo the restriction.
- Acceptance: sign in as devotech; Conversations → All and Cases → All cases
  show only devotech's own and unassigned cases.

## Rollback

1. Proton Agent → Members: remove Nazatulmn and devotech; save.
2. Add Nazatulmn back to Proton Team and devotech back to Agent; save.
3. Optionally delete the Proton Agent role.

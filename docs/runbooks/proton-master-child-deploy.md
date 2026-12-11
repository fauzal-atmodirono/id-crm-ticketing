# Proton: master and child cases

Ships the proposal `docs/proposals/2026-12-11-master-child-cases.md` with
every open decision at its default. Nothing here has been deployed. Four
layers, flags **off** until the last step:

| # | Layer | What | Kit |
|---|-------|------|-----|
| 1 | backend | `GET /case-links/{id}`, `POST/DELETE /case-links/{id}/master`; SLA scan, ladder, Escalate dialog and BigQuery sync leave a child alone | `scripts/ops/patches/backend-master-child.patch` |
| 2 | agent | resolving a master resolves its children (note, optional customer message); a child gets no survey and its `escalate` label emails nobody | `scripts/ops/patches/agent-master-child.patch` |
| 3 | Caddy | `/case-links/*`, and only that, routed to `proton-backend` | edit `caddy/tenants/proton.caddy` |
| 4 | Chatwoot | fork patch `0138-master-child-cases.patch` (button, dialog, banner, Child cases card) | `scripts/ops/proton_deploy_chatwoot_image.sh` (Cloud Build, never on the VM) |

Both patches are hunks only (no tests), made from `91bfc6f9` (dec-next; its
backend and agent equal `32de0426`, the dec-all build live on proton). Apply
them with `patch -p1 -F0` to the files inside the running containers, the
same way as the Escalate dialog kit (`docs/runbooks/proton-escalate-dialog-
deploy.md`, section "Layers 1-3"). Never copy dev-yuda files wholesale to
`/opt/platform`. A failed hunk means the VM differs from what we think proton
runs: stop, do not force it.

Layers 1 and 2 can ship in either order and are inert with the flags off.
The UI (layer 4) hides itself until the backend answers, so it can ship
before or after.

## Flags

Both in `tenants/proton.env`; one line serves the backend and the agent.

| Flag | Default | On means |
|------|---------|----------|
| `MASTER_CHILD_CASES_ENABLED` | `false` | the three routes answer; a child (custom attribute `master_case_id`) gets no SLA alert, no ladder reminder, cannot be escalated (409), is left out of BigQuery; resolving the master resolves the children |
| `MASTER_CHILD_NOTIFY_CUSTOMER_ENABLED` | `false` | agent only: when the master closes, each child's customer gets ONE message "Your request has been resolved under case #N." (never on a phone call; once per link) |

Needs `RBAC_ENABLED=true` (already on for proton): the routes take the
agent's own Chatwoot session and `cases.manage`, never the shared secret.
`cases.manage` is the permission the Escalate dialog already uses: the seed
grants it to `agent`; check that proton's own roles that use Escalate have it
too (they must, or Escalate would be hidden for them).

After editing the env file recreate both containers (the env is read at
start): `docker compose -p proton -f docker-compose.tenant.yml --env-file
tenants/proton.env up -d --force-recreate backend agent` (memory: a plain
`up` of backend picks the wrong image; use the recreate form the last
deploys used).

## Caddy route

Append ` /case-links/*` to each `@proton_backend path ...` line of
`caddy/tenants/proton.caddy` (there is one per vhost; the CRM vhost is the
one that matters), then `caddy validate` and `caddy reload`. Edit the file
**in place** (`cat new > proton.caddy`), never `sed -i`: the single-file bind
mount keeps the old inode and validate/reload then read the stale copy.

Route only `/case-links/*`. The backend's `/cases/{id}/...` routes are
service-to-service on the shared secret and must stay unreachable from the
browser; that is why the API has its own prefix. `deploy/scripts/
add-tenant.sh` already carries the route for new tenants.

Check (from the VM, via the local Caddy): `GET /case-links/1` with the CRM
vhost's Host header must answer JSON (`404 ... MASTER_CHILD_CASES_ENABLED`
with the flag off, `401` with it on and no session), never Chatwoot's HTML.
Misrouted, the browser console says so once: `[Proton] Master and child
cases are hidden: GET /case-links/ was answered by the CRM itself`.

## The custom attribute

The link lives on the child as the conversation custom attribute
`master_case_id` (number). Chatwoot's conversation filter refuses an
attribute without a definition, so the backend creates the definition
itself, idempotently, the first time anyone links a case ("Master case",
type number, conversation attribute). No ops step is needed.

To create it ahead of time instead (Settings -> Custom Attributes ->
Conversation -> Add): display name `Master case`, key `master_case_id`,
type `Number`. The backend finds it and does not create a second one.

The attribute shows in the conversation sidebar like any other. Agents
should link and unlink with the buttons (which write the private notes and
the audit row), not by typing in that field.

## Switching it on

1. Layers 1-3 applied, flags off. `GET /case-links/1` answers the flag's 404.
2. Chatwoot image with patch 0138 live. Nothing new is visible yet.
3. `MASTER_CHILD_CASES_ENABLED=true`, recreate backend + agent.
4. Test on two test cases A (older) and B:
   - On B, header **Link to master**, type A's number, Link. B shows "Handled
     under master case #A"; A's sidebar shows "Child cases (1)". Both have a
     private note naming the agent; Admin -> Audit log has `case_link`.
   - Try the refusals: B under B, A under B (A is a master), a third case C
     under B (B is a child): each is refused with the reason.
   - Escalate on B: refused, "Escalate the master case instead."
   - Unlink on B, then link again.
   - Resolve A. B is resolved within seconds with "Closed with master case
     #A." and no survey.
5. Optional, only once Proton agrees to option (b):
   `MASTER_CHILD_NOTIFY_CUSTOMER_ENABLED=true`, recreate the agent, repeat the
   resolve on a test case whose customer is a test number.

## Behaviour to tell Proton

- **Reports count the master only** (decision 1). With the flag on, the
  BigQuery sync drops every child before loading, so volume, SLA,
  resolution, reopen and CSAT/NPS views count one issue once. A child
  customer's CSAT/NPS answer is therefore not in the CSAT views either.
  Unlinking a case puts it back at the next sync. Nothing is run against
  BigQuery by this deploy; the next scheduled sync applies it.
- **Children stop SLA reminders.** The SLA scan skips a child entirely
  (breaches, reminders, alerts); the ladder reports it as `child_case` on the
  Escalation monitor and never climbs. Unlinking restarts both; a child that
  was overdue while linked can alert on the first scan after the unlink.
- **Duplicates** (decision 3): a `possible_duplicate` case shows "Possible
  duplicate of case #N" with one-click "Link to master #N", pointing at the
  older open case duplicate detection matched (its master, when that case is
  itself a child). The click is the confirmation; nothing links on its own.
- **Who may link** (decision 4): anyone with `cases.manage` who can see both
  cases (data scope). Out-of-scope children are counted on the master's card,
  never named.
- **Reopening** (decision 5): a child customer who writes again after closure
  reopens the CHILD the normal Chatwoot way. Nothing else happens: the master
  stays resolved, and the agent sees the child's banner and decides. If the
  master is later resolved again, that open child is closed again with a new
  note (the customer message is not repeated).
- A resolved case cannot be linked or unlinked; it keeps its history.

## Rollback

In reverse order, each step independent:

1. Flags off (`MASTER_CHILD_CASES_ENABLED=false`), recreate backend + agent.
   This alone is a full behavioural rollback: the routes 404, the UI hides,
   and a `master_case_id` left on any conversation changes nothing (SLA,
   ladder, Escalate, reports and the cascade all ignore it with the flag
   off). Existing links stay as data and come back if the flag is turned on.
2. Chatwoot: previous image tag (`proton_deploy_chatwoot_image.sh` with the
   old tag), `pull` + `up -d --force-recreate chatwoot-rails chatwoot-sidekiq`.
3. Caddy: restore the vhost backup, `caddy validate`, `caddy reload`.
4. Agent / backend code: `patch -R -p1` with the same kit patch inside each
   container, then recreate. Only needed if the code itself misbehaves with
   the flag off.

The `Master case` attribute definition can stay; delete it in Settings ->
Custom Attributes only if the feature is abandoned (that also clears the
attribute from every conversation, i.e. removes every link).

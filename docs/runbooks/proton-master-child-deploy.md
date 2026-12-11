# Proton: master and child cases

Ships the proposal `docs/proposals/2026-12-11-master-child-cases.md` with
every open decision at its default, except decision 5 (reopening), decided on
11 Dec: a child the customer reopens is unlinked and becomes a normal case.
Nothing here has been deployed. Four layers, flags **off** until step 8:

| # | Layer | What | Kit |
|---|-------|------|-----|
| 1 | backend | `GET /case-links/{id}`, `POST/DELETE /case-links/{id}/master`; SLA scan, ladder, Escalate dialog and BigQuery sync leave a child alone | `scripts/ops/patches/backend-master-child.patch` via `scripts/ops/proton_deploy_backend_patch.sh` |
| 2 | agent | resolving a master resolves its children (note, customer message); a reopened child is unlinked; a child gets no survey and its `escalate` label emails nobody | `scripts/ops/patches/agent-master-child.patch` via `scripts/ops/proton_deploy_agent_patch.sh` |
| 3 | Caddy | `/case-links/*`, and only that, routed to `proton-backend` | edit `caddy/tenants/proton.caddy` |
| 4 | Chatwoot | fork patch `0138-master-child-cases.patch` (button, dialog, banner, Child cases card) | `scripts/ops/proton_deploy_chatwoot_image.sh` (Cloud Build, never on the VM) |

Both patches are hunks only (no tests), made from `91bfc6f9` (dec-next; its
backend and agent equal `32de0426`, the dec-all build live on proton):

```bash
rtk proxy git diff 91bfc6f9 <head> -- backend/apps/backend/src \
  ':(exclude)**/test_*.py' ':(exclude)**/conftest.py' > scripts/ops/patches/backend-master-child.patch
rtk proxy git diff 91bfc6f9 <head> -- agent/app \
  ':(exclude)**/test_*.py' ':(exclude)**/conftest.py' > scripts/ops/patches/agent-master-child.patch
```

**Every backend and agent step goes through the two wrapper scripts with
`NAME=master-child`**: deploy, env recreate and rollback alike. They patch the
files of the image proton runs today, layer them on as
`platform-{backend,agent}:proton-master-child`, keep the image that ran
before as `pre-master-child`, and put the shared `latest` tag back so aeon360
and default are untouched. A plain `docker compose ... up -d
--force-recreate backend agent` starts `platform-{backend,agent}:latest`
(default's image) and drops every proton layer: never use it for proton.
Never copy dev-yuda files wholesale to `/opt/platform` either. A hunk that
does not apply means the VM differs from what we think proton runs: stop, do
not force it.

## Flags

Both in `tenants/proton.env`; one line serves the backend and the agent.

| Flag | Default | On means |
|------|---------|----------|
| `MASTER_CHILD_CASES_ENABLED` | `false` | the three routes answer; a child (custom attribute `master_case_id`) gets no SLA alert, no ladder reminder, cannot be escalated (409), is left out of BigQuery; resolving the master resolves the children; a reopened child is unlinked |
| `MASTER_CHILD_NOTIFY_CUSTOMER_ENABLED` | `false` | agent only: when the master closes, each child's customer gets ONE message "Your request has been resolved under case #N." (never on a phone call; once per link). Turned on at go-live, step 10 |

Needs `RBAC_ENABLED=true` (already on for proton): the routes take the
agent's own Chatwoot session and `cases.manage`, never the shared secret.
`cases.manage` is the permission the Escalate dialog already uses: the seed
grants it to `agent`; check that proton's own roles that use Escalate have it
too (they must, or Escalate would be hidden for them).

## 1. Build the Chatwoot image (from your Mac, any time before step 6)

```bash
gcloud builds submit deploy/chatwoot-fork/ \
  --config deploy/chatwoot-fork/cloudbuild.yaml \
  --project lv-playground-genai \
  --substitutions _REGISTRY=asia-southeast1-docker.pkg.dev/lv-playground-genai/proton-images,_TAG_SUFFIX=-rc<N>,_BUILD_SHA=$(git rev-parse --short HEAD)
```

`<N>` is the next rc after the image proton runs now (`docker inspect -f
'{{.Config.Image}}' proton-chatwoot-rails` on the VM). The image is
`.../proton-chatwoot:v4.15.1-custom-rc<N>`; call that tag `<TAG>` below.

## 2. Copy the files to the VM

```bash
gcloud compute scp \
  scripts/ops/proton_deploy_backend_patch.sh \
  scripts/ops/proton_deploy_agent_patch.sh \
  scripts/ops/patches/backend-master-child.patch \
  scripts/ops/patches/agent-master-child.patch \
  scripts/ops/proton_deploy_chatwoot_image.sh \
  crm-ticketing:/tmp/ --project lv-playground-genai --zone asia-southeast2-a
gcloud compute ssh crm-ticketing --project lv-playground-genai --zone asia-southeast2-a
```

The wrappers read the patches as `/tmp/backend-master-child.patch` and
`/tmp/agent-master-child.patch`, which is what `NAME=master-child` points at.

## 3. Backend (layer 1)

```bash
sudo NAME=master-child bash /tmp/proton_deploy_backend_patch.sh --dry-run
sudo NAME=master-child bash /tmp/proton_deploy_backend_patch.sh --apply
sudo NAME=master-child bash /tmp/proton_deploy_backend_patch.sh --verify
```

`--dry-run` must end with `ok: patch applies to the running files`. `--apply`
tags the running image `platform-backend:pre-master-child`, builds
`platform-backend:proton-master-child`, re-creates proton-backend on it, waits
for healthz and checks every patched file and import. Backup:
`/backups/predeploy-backend-master-child/`. With the flag off the routes
answer 404 and no engine changes.

## 4. Agent (layer 2)

```bash
sudo NAME=master-child bash /tmp/proton_deploy_agent_patch.sh --dry-run
sudo NAME=master-child bash /tmp/proton_deploy_agent_patch.sh --apply
sudo NAME=master-child bash /tmp/proton_deploy_agent_patch.sh --verify
```

Same shape: `platform-agent:pre-master-child` / `proton-master-child`, backup
`/backups/predeploy-agent-master-child/`. Inert with the flag off.

Layers 1 and 2 can ship in either order. The UI (layer 4) hides itself until
the backend answers, so it can ship before or after.

## 5. Caddy route (layer 3)

Append ` /case-links/*` to each `@proton_backend path ...` line of
`caddy/tenants/proton.caddy` (there is one per vhost; the CRM vhost is the
one that matters), then `caddy validate` and `caddy reload`. Back the file up
first. Edit it **in place** (`cat new > proton.caddy`), never `sed -i`: the
single-file bind mount keeps the old inode and validate/reload then read the
stale copy.

Route only `/case-links/*`. The backend's `/cases/{id}/...` routes are
service-to-service on the shared secret and must stay unreachable from the
browser; that is why the API has its own prefix. `deploy/scripts/
add-tenant.sh` already carries the route for new tenants.

Check (from the VM, via the local Caddy): `GET /case-links/1` with the CRM
vhost's Host header must answer JSON (`404 ... MASTER_CHILD_CASES_ENABLED`
with the flag off, `401` with it on and no session), never Chatwoot's HTML.
Misrouted, the browser console says so once: `[Proton] Master and child
cases are hidden: GET /case-links/ was answered by the CRM itself`.

## 6. Chatwoot image (layer 4)

```bash
sudo TAG=<TAG> bash /tmp/proton_deploy_chatwoot_image.sh --dry-run
# (you) CHATWOOT_IMAGE=asia-southeast1-docker.pkg.dev/lv-playground-genai/proton-images/proton-chatwoot:<TAG>
sudo TAG=<TAG> bash /tmp/proton_deploy_chatwoot_image.sh --apply
sudo TAG=<TAG> bash /tmp/proton_deploy_chatwoot_image.sh --verify
```

About a minute of Chatwoot downtime. Hard-reload the CRM tab afterwards.
Nothing new is visible yet (the flag is off).

## 7. Create the `master_case_id` attribute definition (before the flag)

The link lives on the child as the conversation custom attribute
`master_case_id` (number). Chatwoot's conversation filter refuses an
attribute that has no definition, and the agent finds a master's children
with exactly that filter. The backend would create the definition on the
first link, but do it now, by hand, so the filter is valid from the first
minute the flag is on and a mistake shows here rather than mid-test.

In the CRM, signed in with your own Devoteam admin login: **Settings ->
Custom Attributes -> Conversation -> Add custom attribute**:

| Field | Value |
|-------|-------|
| Display name | `Master case` |
| Key | `master_case_id`, exactly. Chatwoot fills the key in from the display name (`master_case`): change it |
| Type | `Number` |

Check: the attribute is listed under Conversation, and in Conversations ->
filter, "Master case" is offered as a filter field. The backend finds this
definition and never creates a second one.

The attribute shows in the conversation sidebar like any other. Agents link
and unlink with the buttons (which write the private notes and the audit
row), not by typing in that field.

## 8. Flag on

You, in `tenants/proton.env` (make your own copy first, `sudo cp -p
tenants/proton.env /backups/proton.env.pre-master-child`; edit in place with
`sudo nano`, never `sed -i`):

```
MASTER_CHILD_CASES_ENABLED=true
```

Then re-create both containers on the images they run now (the env is read
at start):

```bash
sudo NAME=master-child bash /tmp/proton_deploy_backend_patch.sh --recreate
sudo NAME=master-child bash /tmp/proton_deploy_agent_patch.sh --recreate
```

Each must end with `ok: proton-<backend|agent> still on <image id>`.
`GET /case-links/1` now answers 401 without a session.

## 9. One [DEMO] master/child round trip

Two test cases on test contacts whose names start with `[DEMO]`: A (older)
and B, both on WhatsApp test numbers you hold.

- On B, header **Link to master**, type A's number, Link. B shows "Handled
  under master case #A"; A's sidebar shows "Child cases (1)". Both have a
  private note naming you; Admin -> Audit log has `case_link`.
- Refusals: B under B, A under B (A is a master), a third case C under B (B
  is a child): each is refused with the reason.
- Escalate on B: refused, "Escalate the master case instead."
- Unlink on B (both notes, `case_unlink` in the audit log), then link again.
- Resolve A. Within seconds B is resolved with the private note "Closed with
  master case #A." and no survey.
- From B's test phone, write again. B reopens and, within seconds, is
  unlinked: B gets "Reopened by the customer — now handled as its own case
  (was under master case #A).", A gets "Child case #B was reopened by the
  customer and is now handled on its own.", B's banner is gone and A's card
  shows no children. Escalate on B now opens normally (cancel it).

## 10. Go-live: the customer message on

After the round trip in step 9 has passed, in `tenants/proton.env`:

```
MASTER_CHILD_NOTIFY_CUSTOMER_ENABLED=true
```

```bash
sudo NAME=master-child bash /tmp/proton_deploy_agent_patch.sh --recreate
```

(Agent only reads it; the backend needs no recreate.) Check on one more
[DEMO] pair: link, resolve the master, and the child's test phone receives
"Your request has been resolved under case #A." exactly once, after the
"Closed with master case" note and before the child is resolved. A phone-call
child never gets it.

## Behaviour to tell Proton

- **Reports count the master only** (decision 1). With the flag on, the
  BigQuery sync drops every child before loading, so volume, SLA,
  resolution, reopen and CSAT/NPS views count one issue once. A child
  customer's CSAT/NPS answer is therefore not in the CSAT views either.
  Unlinking a case (by hand or by a reopen) puts it back at the next sync.
  Nothing is run against BigQuery by this deploy; the next scheduled sync
  applies it.
- **Children stop SLA reminders.** The SLA scan skips a child entirely
  (breaches, reminders, alerts); the ladder reports it as `child_case` on the
  Escalation monitor and never climbs. Unlinking restarts both; a child that
  was overdue while linked can alert on the first scan after the unlink.
- **Closing** (decision 2): resolving the master resolves each open, pending
  or snoozed child once, with the private note "Closed with master case #N."
  and, from go-live, one customer message. A redelivered or repeated resolve
  closes nobody twice.
- **Duplicates** (decision 3): a `possible_duplicate` case shows "Possible
  duplicate of case #N" with one-click "Link to master #N", pointing at the
  older open case duplicate detection matched (its master, when that case is
  itself a child). The click is the confirmation; nothing links on its own.
- **Who may link** (decision 4): anyone with `cases.manage` who can see both
  cases (data scope). Out-of-scope children are counted on the master's card,
  never named.
- **Reopening** (decision 5, as decided 11 Dec): a child that goes from
  resolved back to open or pending (the customer wrote again) is unlinked by
  the agent: `master_case_id` is cleared, the child gets "Reopened by the
  customer — now handled as its own case (was under master case #N).", the
  master gets "Child case #M was reopened by the customer and is now handled
  on its own.", and an `ai_actions` row `master_child_unlink` is written. From
  then on it is a normal case everywhere: SLA, ladder, Escalate, reports and
  the survey. The master stays resolved. The master's own resolve of its
  children is not a reopen and never unlinks anyone. An agent who reopens a
  resolved child by hand gets the same unlink. To put it back under the
  master, link it again (a new link: the next resolve of the master closes it
  and tells its customer again).
- A resolved case cannot be linked or unlinked by hand; it keeps its history.

## Rollback

In reverse order, each step independent:

1. Flags off (`MASTER_CHILD_CASES_ENABLED=false`, and
   `MASTER_CHILD_NOTIFY_CUSTOMER_ENABLED=false`) in `tenants/proton.env`, then
   ```bash
   sudo NAME=master-child bash /tmp/proton_deploy_backend_patch.sh --recreate
   sudo NAME=master-child bash /tmp/proton_deploy_agent_patch.sh --recreate
   ```
   This alone is a full behavioural rollback: the routes 404, the UI hides,
   and a `master_case_id` left on any conversation changes nothing (SLA,
   ladder, Escalate, reports, the cascade and the reopen unlink all ignore it
   with the flag off). Existing links stay as data and come back if the flag
   is turned on.
2. Chatwoot: put `CHATWOOT_IMAGE` back to the line step 6's `--apply`
   printed (also saved in its backup dir as `rails-image`), then
   `sudo TAG=<TAG> bash /tmp/proton_deploy_chatwoot_image.sh --rollback`.
3. Caddy: restore the vhost backup, `caddy validate`, `caddy reload`.
4. Agent and backend code, only if the code itself misbehaves with the flag
   off:
   ```bash
   sudo NAME=master-child bash /tmp/proton_deploy_agent_patch.sh --rollback
   sudo NAME=master-child bash /tmp/proton_deploy_backend_patch.sh --rollback
   ```
   Each re-creates its container on `pre-master-child`, the image that ran
   before THIS patch. If another patch was deployed with the wrappers after
   this one, roll that one back first: rollbacks go in the reverse order of
   deploys.

The `Master case` attribute definition can stay; delete it in Settings ->
Custom Attributes only if the feature is abandoned (that also clears the
attribute from every conversation, i.e. removes every link).

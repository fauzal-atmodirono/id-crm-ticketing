# Proton: reply modes (escalation rework Phase 2)

Ships "Reply to dealer & team" (the composer mode that emails the dealer and
the CRM team from a case), marked dealer and team notes, the forward of a
dealer reply that left people out, the email thread clean-up and the case
number in the customer's email to the `proton` tenant. Four layers, in this
order:

| # | Layer | What | Tool |
|---|-------|------|------|
| 1 | backend | `GET /escalation/team-reply/{id}/recipients`, `POST /escalation/team-reply/{id}`, the service-to-service `POST /escalation/forward-reply/{id}`, marked case notes, the dealer & team email | `scripts/ops/patches/backend-reply-modes.patch` |
| 2 | agent | every internal reply is linked to the case and posted as a marked note; a reply that left people out is sent to the backend's forward route | `scripts/ops/patches/agent-reply-modes.patch` |
| 3 | Caddy | `/escalation/team-reply/*`, and only that, routed to `proton-backend` (`/escalation/forward-reply` stays off the public side) | wrapper edits `caddy/tenants/proton.caddy` |
| 4 | Chatwoot | the next `proton-rcNN` = the image proton runs now + fork patches 0120 to 0123 | `scripts/ops/proton_deploy_chatwoot_image.sh` |

Layers 1-3 go out with one wrapper, `scripts/ops/proton_deploy_reply_modes.sh`,
flags **off**. You then switch the flags on, swap the Chatwoot image, run the
e2e test and rehearse.

**Layers 1 and 2 must ship together.** The backend's forward route and markers
assume the agent that links every reply. The wrapper's `--recreate` refuses to
re-create the backend while `TEAM_REPLY_ENABLED=true` and the agent is not
the patched one.

Never copy dev-yuda files to `/opt/platform` (it lags dev-yuda and crash-looped
prod once). Both patches are hunks only, without tests, made from `<base>` =
`bd530ee2` (where the `reply-modes` branch started; it already holds Phase 1
and Phases 3 to 5 with their fixes) to the branch tip, and applied with
`patch -p1 -F0` to the files inside the running containers.

**If the dry run's `--check` fails on a file that proton has not received
Phases 3 to 5 for**, the patch assumes a base proton does not run. Do not
force it. Never diff `<proton's actual base>` against the tip: that range
carries every other phase's backend and agent code too, which would ship under
the reply-modes name. Instead replay only the reply-modes commits onto a
scratch branch at proton's base, resolve, and diff that scratch range:

```bash
git branch scratch-reply-modes <branch tip>
git rebase --onto <proton-base> bd530ee2 scratch-reply-modes   # resolve conflicts
rtk proxy git diff <proton-base> scratch-reply-modes -- backend/apps/backend/src ':(exclude)**/test_*.py' ':(exclude)**/conftest.py' > scripts/ops/patches/backend-reply-modes.patch
rtk proxy git diff <proton-base> scratch-reply-modes -- agent/app ':(exclude)**/test_*.py' ':(exclude)**/conftest.py' > scripts/ops/patches/agent-reply-modes.patch
```

(drop `rtk proxy` where `rtk` is not installed; delete the scratch branch
afterwards). Check that neither patch carries a test file
(`grep -c '^+++ b/.*test_' <patch>` prints 0) and that no file outside the
reply-modes work appears in `git diff --stat`.

**The Chatwoot image is your decision.** Which `rcNN` it is called, and which
other phases' fork patches (0112 to 0119, 0128) ride in the same image, is
yours to choose; this runbook only needs 0120 to 0123 in it. Patch 0123's
commit also changed `deploy/chatwoot-fork/Dockerfile`: it added two `COPY`
lines for `conversation_reply_mailer.rb` and its `email_reply.html.erb` view,
because the customer mail is built in sidekiq and the image stage only keeps
files it lists. Build from a checkout that has that Dockerfile.

## 0. Before you start

- Phase 1 (the Escalate dialog) is live: `proton_deploy_escalate_dialog.sh --verify`
  gives `VERIFY OK`. The routes below sit next to `/escalation/dialog/*` in the
  same matchers.
- The **R1 address is chosen** (step 1 of "What the kit leaves to you"): the
  inbox that dealer replies come back to, with plus addressing
  (`<local>+case{conv_id}@<domain>`), proven with a test reply.
- Pick a quiet hour. The e2e send and the rehearsal email real addresses.
- In Escalation Routing, `dealer_testing` must route only to the Devoteam test
  mailbox. Never use one of the four Proton staff accounts for any check: sign
  in with your own Devoteam admin login.
- `RBAC_ENABLED=true` and a role with `cases.manage`.

## 1. Copy the files to the VM

From the repo root on your Mac, on the branch that carries this kit:

```bash
gcloud compute scp \
  scripts/ops/proton_deploy_reply_modes.sh \
  scripts/ops/proton_deploy_backend_patch.sh \
  scripts/ops/proton_deploy_agent_patch.sh \
  scripts/ops/patches/backend-reply-modes.patch \
  scripts/ops/patches/agent-reply-modes.patch \
  scripts/ops/proton_deploy_chatwoot_image.sh \
  crm-ticketing:/tmp/ --project lv-playground-genai --zone asia-southeast2-a
gcloud compute ssh crm-ticketing --project lv-playground-genai --zone asia-southeast2-a
```

The five reply-modes files must stay side by side in `/tmp`: the wrapper finds
the others next to itself.

## 2. Pre-flight: the dry run (changes nothing)

```bash
sudo bash /tmp/proton_deploy_reply_modes.sh --dry-run
```

It prints, in order:

1. **The env report.** Flags as `true`/`false`/`unset`, never a secret. The
   non-secret values are shown: `CASE_NOTE_MARKER` and
   `ESCALATION_REPLY_TO_TEMPLATE`.
2. **`WARN`/`NOTE` lines.** With `TEAM_REPLY_ENABLED=true` it warns when
   `ESCALATION_REPLY_TO_TEMPLATE` is unset (every call answers 409), when
   `ESCALATION_REPLY_LINKING_ENABLED` is not true (replies never come back) and
   when `RBAC_ENABLED` is not true (every call answers 401).
3. **The compose passthrough check** (read-only). It looks in the
   `x-chatwoot-env` block of `/opt/platform/deploy/docker-compose.tenant.yml`
   for `EMAIL_THREAD_CLEANUP_ENABLED`, `CUSTOMER_EMAIL_CASE_FOOTER_ENABLED` and
   `CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED`, and prints any `MISSING:` one with the
   exact line to add. The script never edits the compose file (see step 6).
4. **The backend dry run** and 5. **the agent dry run**: GNU patch prints
   `patching file ...`, then `ok: patch applies to the running files`.
6. **The Caddy diff.** ` /escalation/team-reply/*` is appended to each
   `@proton_backend path ...` line (after `/escalation/dialog/*`), password
   hashes shown as `<redacted>`, then `ok: the edited config validates`.
7. **Who answers today.** `today: GET .../escalation/team-reply/1/recipients ->
   HTTP 404 HTML from Rails (expected until the Caddy step)`, and
   `ok: .../escalation/forward-reply/1 is not answered by the backend`.
8. The env lines to add later, then `==> dry-run complete: all three layers
   would apply`.

**Stop and send the output** if a hunk fails (`FAILED`, `Hunk`, `fuzz`; see the
regenerate note above), the wrapper says `found N problem(s)`, or the Caddy
step refuses (a matcher not on one line, or one that already routes all of
`/escalation`).

## 3. Apply layers 1-3 (flags still off)

```bash
sudo bash /tmp/proton_deploy_reply_modes.sh --apply
```

Pre-flight first (the agent patch dry run, the Caddy edit on a scratch copy,
nothing changes), then:

- **Backend**: `platform-backend:pre-reply-modes` tagged, build, `ok: backend
  healthz`, `ok : <file>` per file, `tracebacks since start: 0`, then
  `ok: backend serves /escalation/team-reply/{conversation_id}`.
- **Agent**: the same with `platform-agent:pre-reply-modes`, then four `ok :`
  lines (marked notes, the three Settings fields, `forward_reply`, the forward
  step).
- **Caddy**: vhost backed up to `/backups/predeploy-caddy-reply-modes/proton.caddy`,
  written in place (inode kept), container sees the same bytes, `caddy
  validate`, `caddy reload`.
- **Public check**: `GET .../escalation/team-reply/1/recipients -> HTTP 404,
  detail: Team reply is disabled (TEAM_REPLY_ENABLED=false)`, then `ok: the
  backend answers and team reply is off`. Then `forward-reply` is confirmed
  **not** answered by the backend. If the VM cannot reach its public URL the
  check asks the local Caddy over http with the vhost's `Host` header; run the
  same `curl` from your Mac afterwards to cover the load balancer.
- `==> APPLY DONE`, then the env lines to add.

A failure part-way prints `==> APPLY FAILED` and the layers marked `applied`.
Either `sudo bash /tmp/proton_deploy_reply_modes.sh --rollback` now (never
leave the backend without the agent), or fix the cause and re-run `--apply`
(layers with a marker are skipped). The Caddy step writes into the vhost's
inode (`cat tmp > vhost`, never `sed -i`: a single-file bind mount never sees
a new inode) and compares the container's sha256 before validate and reload.

### Confirm

```bash
sudo bash /tmp/proton_deploy_reply_modes.sh --verify
```

Expect `==> VERIFY OK`. Before the flags are on, `/escalation/team-reply/1/recipients`
in a browser must show the JSON `{"detail":"Team reply is disabled (TEAM_REPLY_ENABLED=false)"}`,
not Chatwoot's HTML 404, and `/escalation/forward-reply/1` must still be
Rails' HTML 404. Nothing is visible to users yet; notes and emails are
byte-identical to today.

## 4. You: add the env lines

```bash
cd /opt/platform/deploy
sudo mkdir -p /backups/predeploy-env-reply-modes
sudo cp -p tenants/proton.env /backups/predeploy-env-reply-modes/proton.env
sudo nano tenants/proton.env       # edits in place
```

Before `TEAM_REPLY_FORWARD_ENABLED=true`: a forged From of an allowed dealer or
staff address makes the CRM re-send the attacker's text to that sender's group
under the CRM's identity (the banner and the group limit bound it). Check
that DMARC is enforced (`p=quarantine` or `reject`) on the dealer domains first.

Add (placeholders only; use the address you chose in R1):

```
ESCALATION_REPLY_TO_TEMPLATE=<local>+case{conv_id}@<domain>   # if not already set
ESCALATION_REPLY_LINKING_ENABLED=true                          # if not already true
TEAM_REPLY_ENABLED=true
# TEAM_REPLY_FORWARD_ENABLED=true     only after the first round trip works, and DMARC is checked (see below)
# CASE_NOTE_MARKER=content_attributes only if the R2 probe kept the attribute; leave first_line otherwise
```

The backend and the agent read the **same** env file, so one line serves both.
The Rails flags (`EMAIL_THREAD_CLEANUP_ENABLED`, `CUSTOMER_EMAIL_CASE_FOOTER_ENABLED`,
`CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED`) are added only after the image swap in
step 6.

## 5. Re-create backend and agent

```bash
sudo bash /tmp/proton_deploy_reply_modes.sh --recreate                 # backend
sudo NAME=reply-modes bash /tmp/proton_deploy_agent_patch.sh --recreate   # agent
```

**Never** `docker compose ... up -d agent` or a plain `compose up backend`:
they start `platform-agent:latest` / `platform-backend:latest`, which are
default's images, without these patches. The wrapper's `--recreate` first runs
the agent check and, if `TEAM_REPLY_ENABLED=true` is in `proton.env` and the
check fails, stops with `FAIL: TEAM_REPLY_ENABLED is true ... proton-agent does
not run the reply-modes agent. Nothing changed.` and prints how to put the
agent back. With the flag off a failed check is only a `NOTE`.

After it: the env report, then the public check must read `ok: the backend
answers, team reply is on (no session -> 401)` (or `403`).

## 6. Chatwoot image (fork patches 0120 to 0123)

First, the **stale-compose trap**: a flag in `proton.env` reaches the Rails
containers only if the VM's `docker-compose.tenant.yml` passes it through.
The dry run's compose check lists what is missing. Add the missing lines under
`x-chatwoot-env` **by hand, in place** (this script never edits it), from the
repo's `deploy/docker-compose.tenant.yml`:

```
  EMAIL_THREAD_CLEANUP_ENABLED: ${EMAIL_THREAD_CLEANUP_ENABLED:-false}
  CUSTOMER_EMAIL_CASE_FOOTER_ENABLED: ${CUSTOMER_EMAIL_CASE_FOOTER_ENABLED:-false}
  CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED: ${CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED:-false}
```

Re-run `--dry-run` (or `--verify`) and expect `ok:` for all three. Chatwoot
sidekiq builds the customer mail from the same anchor as rails, so one block
serves both.

Build the image off the VM with Cloud Build (amd64), from a **clean** checkout
of the branch (it uploads all of `deploy/chatwoot-fork/`). The tag
`proton-rcNN` and any extra patches (0112 to 0119, 0128) are your decision:

```bash
git status --short deploy/chatwoot-fork/     # must print nothing
gcloud builds submit deploy/chatwoot-fork/ \
  --config deploy/chatwoot-fork/cloudbuild.yaml \
  --project lv-playground-genai \
  --substitutions _REGISTRY=asia-southeast1-docker.pkg.dev/lv-playground-genai/proton-images,_TAG_SUFFIX=-rcNN,_BUILD_SHA=$(git rev-parse --short HEAD)
```

On the VM (replace `<TAG>` with the built tag, for example `v4.15.1-custom-rcNN`):

```bash
sudo TAG=<TAG> bash /tmp/proton_deploy_chatwoot_image.sh --dry-run
# you: set CHATWOOT_IMAGE=<registry>/proton-chatwoot:<TAG> in tenants/proton.env (sudo nano, in place)
sudo TAG=<TAG> bash /tmp/proton_deploy_chatwoot_image.sh --apply
sudo TAG=<TAG> bash /tmp/proton_deploy_chatwoot_image.sh --verify
```

`--apply` prints the previous `CHATWOOT_IMAGE` and saves it in
`/backups/predeploy-chatwoot-<TAG>-<ts>/rails-image`. Chatwoot is down for about
a minute while rails restarts (pull, then `up -d --force-recreate
chatwoot-rails chatwoot-sidekiq`).

Then switch the Rails flags on one at a time, each with a hard refresh and a
check (add to `proton.env`, then re-create rails and sidekiq):

- `CUSTOMER_EMAIL_CASE_FOOTER_ENABLED=true` (exactly `true`; `1`, `yes` and
  `on` do nothing in Rails): footer on a test email case.
- `EMAIL_THREAD_CLEANUP_ENABLED=true`: the quoted-reply toggle is gone, plain
  text trails collapse.
- `CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED=true` (exactly `true`) only after Gmail and Outlook both
  keep the customer's thread (R7).

### Confirm in the CRM (hard refresh)

- A WhatsApp case's composer offers **Reply to dealer & team**.
- A dealer reply and a team message render as purple notes with recipients.

## 7. E2E

From `e2e/` on your Mac, signed in with your own Devoteam admin login (never
a Proton staff account). `specs/reply-modes.spec.ts` is not in this kit: write
it as part of this step, following `specs/escalate-dialog.spec.ts`. Then:

```bash
npm run e2e -- specs/reply-modes.spec.ts                           # open, pick, Cancel: sends nothing
npm run e2e -- specs/reply-modes.spec.ts --allow-escalation-send   # sends
```

On a WhatsApp test case: choose "Reply to dealer & team", keep
`dealer_testing`, send; the note renders purple with the recipients. Reply from
`dealer_testing` to the sender only: the other recipient receives the
forward (needs `TEAM_REPLY_FORWARD_ENABLED=true`). Reply all: no forward.
Check the test mailbox by hand.

## 8. Rehearsal (with the user, on fresh `[TEST]` cases)

- A case escalated to `dealer_testing`, reply from that mailbox: the reply
  lands on the case, linked, with the case-number marker.
- Forward: reply to the sender only; the other recipient gets one forward,
  never two (cap: 5 per hour per case).
- A 6-email exchange on a test email case: record the order the CRM shows
  against each mail's `Date` header (R8).
- Agent logs: `sudo docker logs proton-agent --since 10m 2>&1 | grep -i reply`.

Never reuse a rehearsal case or use a real customer's case.

## 9. Rollback

Roll back in **reverse order of deploys**: Chatwoot image, Caddy, agent,
backend, with the flags off first. If another backend or agent patch was
deployed after this one, roll that back first: `pre-reply-modes` predates it.

| Step | Rollback | Confirm |
|------|----------|---------|
| Flags (soft) | Set `TEAM_REPLY_FORWARD_ENABLED=false`, `TEAM_REPLY_ENABLED=false` (and the three Rails flags to `false`) in `proton.env`; `sudo bash /tmp/proton_deploy_reply_modes.sh --recreate`; `sudo NAME=reply-modes bash /tmp/proton_deploy_agent_patch.sh --recreate`; re-create rails and sidekiq | The public check gives the disabled detail; the composer mode hides (it hides on the 404). |
| Chatwoot image | Put `CHATWOOT_IMAGE` back to the line `--apply` printed (also in `/backups/predeploy-chatwoot-<TAG>-<ts>/rails-image`), then `sudo TAG=<TAG> bash /tmp/proton_deploy_chatwoot_image.sh --rollback` | No "Reply to dealer & team" mode. |
| Layers 1-3 | `sudo bash /tmp/proton_deploy_reply_modes.sh --rollback` runs Caddy, then agent, then backend. A layer without an `applied` marker is skipped. | `ok: vhost restored in place, validated and reloaded`, both layer scripts report the `pre-reply-modes` image, `==> ROLLBACK DONE`. `/escalation/team-reply/1/recipients` is Rails' HTML 404 again. |
| `proton.env` | `sudo cp -p /backups/predeploy-env-reply-modes/proton.env tenants/proton.env`, then both `--recreate`s | `--dry-run` env report. |

If the Caddy rollback fails at compare, validate or reload it keeps the backup
and marker and stops before the agent and backend; fix the cause and re-run.
If the vhost was hand-edited after `--apply` it refuses (`the vhost changed
since --apply`): remove ` /escalation/team-reply/*` by hand with an editor that
writes in place (`sudo nano`, never `sed -i`), then compare the container's
and host's `sha256sum`, `caddy validate` and `caddy reload`.

Notes already written stay valid after a rollback: a marked note is read
whichever `CASE_NOTE_MARKER` is set.

## 10. Backups and markers

| What | Where |
|------|-------|
| Backend | `/backups/predeploy-backend-reply-modes/`: the patch, the script, `applied`. Image `platform-backend:pre-reply-modes`. |
| Agent | `/backups/predeploy-agent-reply-modes/`: the patch, the script, `applied`. Image `platform-agent:pre-reply-modes`. |
| Caddy | `/backups/predeploy-caddy-reply-modes/proton.caddy` (the original vhost), the wrapper, `applied`. After a rollback the backup is renamed `proton.caddy.rolled-back-<ts>`. |
| `proton.env` | `/backups/predeploy-env-reply-modes/proton.env` (your copy, step 4). |
| Chatwoot | `/backups/predeploy-chatwoot-<TAG>-<ts>/` (`rails-image` = the previous line). |

## What the kit leaves to you

1. **R1, the Reply-To address.** Pick `ESCALATION_REPLY_TO_TEMPLATE` = the
   E.Mas Centre inbox with plus addressing (`<local>+case{conv_id}@<domain>`).
   Escalate a test case to `dealer_testing`, reply from that mailbox, and check
   the reply's To still holds `+case<n>`. If the relay strips it, use the bare
   inbox address: the `[CASE-n]` subject fallback links it. Confirm the reply
   lands, links to the case, and the inbox auto-ack does not answer it.
2. **R2, content_attributes.** On a test conversation post a private note
   through the API with `content_attributes: {"proton_kind": "probe"}` and read
   it back. Kept: you may set `CASE_NOTE_MARKER=content_attributes` (both
   services, recreate both). Dropped: leave `first_line`.
3. Copying the files, running every command above, every `proton.env` edit and
   the compose passthrough lines.
4. **The Chatwoot image**: the `rcNN` number, which other phases' patches
   (0112 to 0119, 0128) ride in it, and the Cloud Build.
5. **R7, threading**: footer first, subject tag only after Gmail and Outlook
   both keep one thread. **R8, reproduction** of the 6-email ordering.
6. Recording the deploy, flags and rollback paths in memory and in the
   tracker's Fix plan tab.

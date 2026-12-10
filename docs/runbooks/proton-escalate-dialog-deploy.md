# Proton: the Escalate dialog (escalation rework Phase 1)

Ships the conversation header's **Escalate** button and dialog (PRONET
showcase option A) to the `proton` tenant. Four layers, in this order:

| # | Layer | What | Tool |
|---|-------|------|------|
| 1 | backend | `GET/POST /escalation/dialog/{id}`, the notified-targets record, the HTML escalation email | `scripts/ops/patches/backend-escalate-dialog.patch` |
| 2 | agent | the label path reads the record, so the dialog's own label echoes email nobody twice (ruling R25); the AI's suggested department is stored for the "AI suggests" badge | `scripts/ops/patches/agent-escalate-dialog.patch` |
| 3 | Caddy | `/escalation/dialog/*`, and only that, routed to `proton-backend` | wrapper edits `caddy/tenants/proton.caddy` |
| 4 | Chatwoot | `v4.15.1-custom-rc29` = rc28 + fork patches 0110 (the button and dialog) and 0111 (drops the unused WhatsApp field from SLA Policies) | `scripts/ops/proton_deploy_chatwoot_image.sh` |

Layers 1-3 go out with one wrapper, `scripts/ops/proton_deploy_escalate_dialog.sh`,
flags **off**. You then switch the backend flags on, swap the Chatwoot image,
run the e2e test and rehearse.

**Layers 1 and 2 must ship together.** With today's agent, the dialog's first
round is emailed a second time by the agent when the `escalate` label echo
arrives. Never run the backend layer without the agent layer.

Never copy dev-yuda files to `/opt/platform` (it lags dev-yuda and crash-looped
prod once). Both patches are hunks only, made from `d2c668e2` (the proton
base) to `48aed7b2`, without tests, and applied with `patch -p1 -F0` to the
files inside the running containers.

## 0. Before you start

- Pick a quiet hour. The e2e send and the rehearsal email real addresses.
- Proton staff should be Offline in Chatwoot if
  `ESCALATION_PRESENCE_CHECK_ENABLED` is on: a department leg then also mails
  that PIC's **online** colleagues.
- In Escalation Routing, `dealer_testing` and at least one department must
  route only to the Devoteam test mailbox (devotech29). The e2e test refuses
  to send otherwise.
- Sign in to the CRM with **your own Devoteam admin login** for every check
  below. Never use one of the four Proton staff accounts (the `proton_team`
  role). The e2e test fails if you are signed in as one of them.
- The dialog needs `RBAC_ENABLED=true` and a role with `cases.manage`.

## 1. Copy the files to the VM

From the repo root on your Mac, on the branch that carries this kit:

```bash
gcloud compute scp \
  scripts/ops/proton_deploy_escalate_dialog.sh \
  scripts/ops/proton_deploy_backend_patch.sh \
  scripts/ops/proton_deploy_agent_patch.sh \
  scripts/ops/patches/backend-escalate-dialog.patch \
  scripts/ops/patches/agent-escalate-dialog.patch \
  scripts/ops/proton_deploy_chatwoot_image.sh \
  crm-ticketing:/tmp/ --project lv-playground-genai --zone asia-southeast2-a
gcloud compute ssh crm-ticketing --project lv-playground-genai --zone asia-southeast2-a
```

The five escalate-dialog files must stay side by side in `/tmp`: the wrapper
finds the others next to itself.

## 2. Pre-flight: the dry run (changes nothing)

```bash
sudo bash /tmp/proton_deploy_escalate_dialog.sh --dry-run
```

It prints, in order:

1. **The env report.** Each setting is shown as `true`/`false`/`set`/`unset`,
   never its value. The exceptions are the non-secret values you need to see:
   `CRM_PUBLIC_URL`, `REPORTING_TIMEZONE`, `SMTP_FROM`,
   `ESCALATION_REPLY_TO_TEMPLATE` and `ESCALATION_ATTACHMENT_BUDGET_BYTES`.
2. **`WARN`/`NOTE` lines.** See the checklist below.
3. **The backend dry run.** GNU patch prints `patching file ...` for 13 files
   under `backend/apps/backend/src/chatbot/` (6 of them new), then
   `ok: patch applies to the running files`.
4. **The agent dry run.** 3 files: `clients/proton.py`,
   `services/dept_suggestion.py` and `services/sync.py`, then
   `ok: patch applies to the running files (/app/app)`.
5. **The Caddy diff.** ` /escalation/dialog/*` is appended to each
   `@proton_backend path ...` line, with password hashes shown as
   `<redacted>`. Then `ok: the edited config validates (scratch copy ...)`.
6. **Who answers today.** `today: GET .../escalation/dialog/1 -> HTTP 404 HTML
   from Rails (expected until the Caddy step)`.
7. The env lines you will add later, then `==> dry-run complete: all three
   layers would apply`.

**Stop and send the output** if any of these happen:

- a hunk fails (`FAILED`, `Hunk`, `fuzz`)
- the wrapper says `found N problem(s)`
- the Caddy step refuses (a matcher not on one line, or one that already
  routes all of `/escalation`)

A failed hunk means the VM's copy differs from what we think proton runs. Do
not force it.

### Env checklist

Set these in `tenants/proton.env` **before** `--recreate` in step 5. The
backend reads them only when it is re-created.

| Setting | Want | Why |
|---------|------|-----|
| `CRM_PUBLIC_URL` | `https://proton.crm.34-50-103-151.nip.io` | The email's "Open case" link. If unset, the email has no link. The wrapper prints the derived line when it is missing. |
| `REPORTING_TIMEZONE` | `Asia/Kuala_Lumpur` | Times in the email. **Changing it also re-buckets every report chart**: run `scripts/compare-reporting-timezone.py` first and keep the output. If it is not already set, decide this separately; do not flip it as a side effect of this deploy. |
| `ESCALATION_EMAIL_ENABLED` | `true` | If off, every department (PIC) leg fails with "PIC escalation email is switched off". Dealer legs still send. |
| `EMAIL_ESCALATION_ACK_ENABLED` | your call | Controls the acknowledgement email to Email-channel customers. WhatsApp and web customers instead get the in-thread message from `ESCALATION_ACK_CHAT_TEMPLATE` (if that is empty, nothing is posted). |
| `ESCALATION_FAILURE_NOTE_ENABLED` | `true` | A failed leg also leaves a private "could not be delivered" note. The dialog's own note and error line name it either way. |
| `SMTP_FROM` | the sender address | Without a Reply-To, a dealer's or PIC's reply goes here. See "Reply footer". |
| `ESCALATION_REPLY_TO_TEMPLATE` | empty or `...+case{conv_id}@...` | See "Reply footer". |
| `ESCALATION_ATTACHMENT_BUDGET_BYTES` | e.g. `10000000` | The default `0` means no customer photo is offered in the dialog or attached to the email. |
| `RBAC_ENABLED` | `true` | If off, every dialog call answers 401 and the button never shows. |

### Reply footer

The HTML email (`ESCALATION_HTML_EMAIL_ENABLED=true`) always ends with:

> Reply to this email to update the case. Your reply is added to case #n for
> the agent. Please keep [CASE-n] in the subject.

That is true only if **both** of these hold:

- the reply reaches the Chatwoot email inbox, through
  `ESCALATION_REPLY_TO_TEMPLATE` or because `SMTP_FROM` is that inbox's
  address; and
- the agent's `ESCALATION_REPLY_LINKING_ENABLED` is on.

Proton's E.Mas Centre email inbox was reported dead (SMTP off), so today it is
probably **not** true. To soften it, pick one:

1. **Make it true** (Phase 2, R1): a working Chatwoot email inbox, the
   Reply-To template pointing at it, and the agent's
   `ESCALATION_REPLY_LINKING_ENABLED=true`.
2. **Keep `ESCALATION_HTML_EMAIL_ENABLED=false`** for now. The mail stays
   plain text, with the agent's message on top, no footer, no photo box and no
   link button. The dialog works the same.
3. **A small code follow-up**: show the footer only when `_reply_to_for(conv)`
   returns an address (that is, when the Reply-To template is set). This is not
   in this kit.

Tell the PRONET people which one applies before the first real use.

## 3. Apply layers 1-3 (flags still off)

```bash
sudo bash /tmp/proton_deploy_escalate_dialog.sh --apply
```

What you should see:

- **Pre-flight** (nothing changes yet): the agent patch dry run, then
  `ok: the edited config validates (scratch copy ...)` and
  `ok: the Caddy edit can be made (vhost unchanged so far)`.
- **Backend**:
  - `ok: running image tagged platform-backend:pre-escalate-dialog` and `ok: built ...`
  - `ok: backend healthz`, then `ok : <file>` for each file and an `imports:` line per module
  - `tracebacks since start: 0`
  - then `ok: backend serves /escalation/dialog/{conversation_id}`
- **Agent**: the same pattern, with `platform-agent:pre-escalate-dialog`, then five `ok :` lines:
  - `sync reads escalation_notified_targets ...`
  - `sync acts only on labels THIS event added`
  - `dept_suggestion stores suggested_department`
  - `notify_email_escalation sends departments/dealers lists`
  - `no stamp write over a round the backend recorded (R30)`
- **Caddy**:
  - `ok: vhost backed up to /backups/predeploy-caddy-escalate-dialog/proton.caddy`
  - `ok: written in place (inode N kept)`
  - `ok: platform-infra-caddy-1 sees the new vhost (same bytes as the host)`
  - `ok: caddy validate`
  - `ok: caddy reloaded with /escalation/dialog/* routed to proton-backend`
- **Public check**:
  - `GET https://<crm>/escalation/dialog/1 -> HTTP 404, detail: Escalate dialog is disabled (ESCALATE_DIALOG_ENABLED=false)`
  - then `ok: the backend answers and the dialog is off`
  - If the VM cannot reach its own public URL, the check says so and asks
    the local Caddy instead, over plain http with the vhost's `Host` header
    (the vhosts are `http://` sites; TLS ends at the load balancer). The line
    then ends `(via local Caddy over http ...)`: run the same `curl` from
    your Mac afterwards to cover the load balancer.
- `==> APPLY DONE`, followed by the env lines to add.

**Before anything changes**, `--apply` runs a pre-flight:

- the agent patch dry run (skipped if the agent is already applied);
- the host/container compare of the vhost;
- the Caddy edit on a scratch copy.

If any of these fails, nothing has changed. The backend's own `--apply` also
checks its patch before it touches the container.

**After that, a failure stops the run part-way.** On any failure `--apply`
prints `==> APPLY FAILED`, the layers marked `applied` (with the image each
container runs), and the next step. Each layer behaves differently:

- **Backend or agent.** The layer script writes its `applied` marker
  **before** it re-creates the container. If the health check or verify then
  fails, the container **stays on the new image**: the script only puts the
  shared `latest` tag back, it does not undo the re-create.
- **Caddy, validate fails.** The backup goes back in place and Caddy is never
  reloaded, so the live config never changed. No Caddy marker is written.
- **Caddy, reload fails.** The backup goes back in place and is reloaded. No
  Caddy marker is written.

**What to do next.** Either run
`sudo bash /tmp/proton_deploy_escalate_dialog.sh --rollback` now, or fix the
cause and re-run `--apply`. Rollback follows the markers (Caddy, then agent,
then backend). A re-run skips any layer that has an `applied` marker. Do not
leave the backend marked without the agent: that is the state that emails a
dialog round twice.

**Why the Caddy step writes in place.** `sed -i` creates a new file (a new
inode). A bind mount of a single file keeps showing the old one, while
`caddy validate` and `caddy reload` read that stale copy and report success.
The wrapper therefore:

1. writes the new text into the same inode (`cat tmp > vhost`);
2. checks the inode is unchanged;
3. compares the host's and the container's sha256;
4. only then runs validate and reload.

Rollback does the same.

### Confirm

```bash
sudo bash /tmp/proton_deploy_escalate_dialog.sh --verify
```

Expect `==> VERIFY OK`. Before the flags are on, the public check must give the
disabled detail. In a browser, `https://proton.crm.34-50-103-151.nip.io/escalation/dialog/1`
must show the JSON
`{"detail":"Escalate dialog is disabled (ESCALATE_DIALOG_ENABLED=false)"}`,
not Chatwoot's HTML 404 page.

Nothing is visible to users yet: rc28 has no Escalate button. Escalation by
label (the AI, or a hand-added `escalate`) behaves as before. The agent's new
rule, "act only on the labels an event **added**", applies only to a case that
has an `escalation_notified_targets` record, and nothing writes that record
while `ESCALATE_DIALOG_ENABLED` is off.

## 4. You: add the env lines

Back up the env file, then edit it in place with `sudo nano`, which writes in
place:

```bash
cd /opt/platform/deploy
sudo mkdir -p /backups/predeploy-env-escalate-dialog
sudo cp -p tenants/proton.env /backups/predeploy-env-escalate-dialog/proton.env
sudo nano tenants/proton.env
```

Add the lines `--apply` printed:

```
ESCALATE_DIALOG_ENABLED=true
ESCALATION_HTML_EMAIL_ENABLED=true          # or false, see "Reply footer"
CRM_PUBLIC_URL=https://proton.crm.34-50-103-151.nip.io   # only if it was missing
```

Also add anything else from the checklist you decided on, such as
`ESCALATION_ATTACHMENT_BUDGET_BYTES` or `ESCALATION_FAILURE_NOTE_ENABLED`.

All of these are **backend** settings; step 5 re-creates the backend. If you
also change an **agent** setting (`EMAIL_ESCALATION_ENABLED`,
`ESCALATION_ALL_CHANNELS_ENABLED`, `ESCALATION_REPLY_LINKING_ENABLED`,
`DEPT_SUGGESTION_ENABLED`, ...), re-create the agent with its own script:

```bash
sudo NAME=escalate-dialog bash /tmp/proton_deploy_agent_patch.sh --recreate
```

**Never** `docker compose ... up -d agent`. `proton-agent` does not run
`platform-agent:latest`; that tag is default's image, without this patch. A
plain `compose up` starts it, and from then on every dialog round is emailed a
second time by the agent's label echo (ruling R25). The agent script
re-creates the container on the image it runs now. If it ever happened, step
5's `--recreate` refuses to switch the dialog on and prints how to put the
agent back.

## 5. Re-create the backend on its new image

```bash
sudo bash /tmp/proton_deploy_escalate_dialog.sh --recreate
```

It first runs the agent check (the five `ok :` lines from step 3). If
`ESCALATE_DIALOG_ENABLED=true` is in `proton.env` and the check fails, it
stops with `FAIL: ... proton-agent does not run the escalate-dialog agent.
Nothing changed.` and prints how to put the agent back
(`sudo NAME=escalate-dialog bash /tmp/proton_deploy_agent_patch.sh --rollback`,
then `--apply`). Only the flag is read from the env file. With the flag off, a
failed check is only a `NOTE`.

It then re-creates `proton-backend` on the image it runs now
(`platform-backend:proton-escalate-dialog`, never `latest`), then:

- prints `ok: proton-backend still on <id>`;
- prints the env report again;
- runs the public check: expect `ok: the backend answers, the dialog is on
  (no session -> 401)` (or `403`).

In a browser while signed in, `/escalation/dialog/1` now answers JSON (an
error detail or the dialog state), never HTML.

The agent is not re-created: none of the new lines are agent settings (for
one that is, see step 4).

From now on, two things write the notified-targets record:

- every dialog round;
- an escalation by label that carries at least one `dept_`/`dealer_` label,
  on a case the agent escalates (`EMAIL_ESCALATION_ENABLED`, plus
  `ESCALATION_ALL_CHANNELS_ENABLED` for a non-Email case).

On a case with a record, a department or dealer label added later by hand
emails only that new person.

AI escalations, `escalate` added alone, and every case escalated before this
deploy write **no** record. On such a case the dialog cannot tell who was
emailed. So, when the case carries `escalate` or `escalation_notified_at`, it
shows the `dept_`/`dealer_` labels already on the case as **already notified**
(locked; with the stamp's time when there is one) and never emails them again.
The first dialog round on the case then writes them into the record. A
`dept_`/`dealer_` label on a case with neither `escalate` nor the stamp is
treated as a category: it is not shown as notified. Such a case is also not a
first escalation for the customer: a case carrying `escalate` or the stamp
gets no second acknowledgement from the dialog.

## 6. Chatwoot rc29 (fork patches 0110 + 0111)

Build it off the VM with Cloud Build (amd64). Never build on the VM, and never
`docker build` on the Mac. Run this from a **clean** checkout of the branch
that carries patches 0110 and 0111. Cloud Build uploads all of
`deploy/chatwoot-fork/`, so a stray local patch file would ship.

```bash
git status --short deploy/chatwoot-fork/     # must print nothing
gcloud builds submit deploy/chatwoot-fork/ \
  --config deploy/chatwoot-fork/cloudbuild.yaml \
  --project lv-playground-genai \
  --substitutions _REGISTRY=asia-southeast1-docker.pkg.dev/lv-playground-genai/proton-images,_TAG_SUFFIX=-rc29,_BUILD_SHA=$(git rev-parse --short HEAD)
```

Image: `asia-southeast1-docker.pkg.dev/lv-playground-genai/proton-images/proton-chatwoot:v4.15.1-custom-rc29`.

On the VM:

```bash
sudo TAG=v4.15.1-custom-rc29 bash /tmp/proton_deploy_chatwoot_image.sh --dry-run
# you: set CHATWOOT_IMAGE=asia-southeast1-docker.pkg.dev/lv-playground-genai/proton-images/proton-chatwoot:v4.15.1-custom-rc29
#      in tenants/proton.env (sudo nano, in place)
sudo TAG=v4.15.1-custom-rc29 bash /tmp/proton_deploy_chatwoot_image.sh --apply
sudo TAG=v4.15.1-custom-rc29 bash /tmp/proton_deploy_chatwoot_image.sh --verify
```

Chatwoot is down for about a minute while rails restarts. `--apply` prints the
previous `CHATWOOT_IMAGE` (rc28) and saves it as `rails-image` in
`/backups/predeploy-chatwoot-v4.15.1-custom-rc29-<timestamp>/`.

### Confirm in the CRM (hard refresh)

- An open conversation's header shows an **Escalate** button.
- A user without `cases.manage` sees no button. That is by design: the button
  hides on any error.
- Settings, SLA Policies no longer shows the WhatsApp field (patch 0111).

## 7. E2E

From `e2e/` on your Mac, signed in with your own Devoteam admin login (see
`e2e/README.md`):

```bash
npm run e2e -- specs/escalate-dialog.spec.ts                           # open, pick, Cancel: sends nothing
npm run e2e -- specs/escalate-dialog.spec.ts --allow-escalation-send   # sends one round
```

ESC-X01 works on a `[TEST]` case on the API inbox with its own `[TEST]`
contact. It:

- refuses to run as a Proton staff account;
- refuses to send unless `dealer_testing` and the chosen department route only
  to the test mailbox.

With `--allow-escalation-send` it checks:

- the "Escalation sent to ..." alert;
- the private note;
- the header now reading **Escalated**;
- the record `{dept:..., dealer:testing}` and the labels;
- at most one in-thread acknowledgement, with no CRM link;
- reopening shows "Add people to case #n" with both targets under "Already
  notified" and the button "Send to 0 new" disabled;
- **exactly two** `escalation_notify` audit rows after the label echoes settle.

It then deletes the case. Overrides: `E2E_ESCALATE_DEALER`,
`E2E_ESCALATE_DEPARTMENT`, `E2E_ESCALATION_TEST_MAILBOX` and `E2E_STAFF_ROLE`.

Then check the test mailbox by hand. Expect exactly one HTML mail per target,
with:

- the subject `[CASE-n] Escalation: ...`;
- an "Open case" link to the CRM;
- the message in its box;
- the photo, if the budget is above 0.

## 8. Rehearsal (with the user, on test cases)

On the agent's logs: `sudo docker logs proton-agent --since 10m 2>&1 | grep maybe_escalate`.
To read a case's attributes without the UI, take the account id and
conversation number from the CRM URL, `/app/accounts/<acct>/conversations/<n>`:

```bash
sudo docker exec proton-chatwoot-rails bundle exec rails runner \
  'p Conversation.find_by(account_id: <acct>, display_id: <n>).custom_attributes'
```

Use the Audit log page (event `escalation_notify`, target `case:<n>`) to
count the emails that actually left.

The agent acts on a label only when its `EMAIL_ESCALATION_ENABLED` is on, and
for a non-Email case only when `ESCALATION_ALL_CHANNELS_ENABLED` is on too (the
dry-run report shows both). With those off, there are no `maybe_escalate`
lines and a hand-added label emails nobody. That is today's behaviour, not a
fault, and checks 1 and 2 still hold.

**To switch either of them on for the rehearsal**, edit `proton.env` in place
(`sudo nano`), then re-create the agent with its own script and check it:

```bash
sudo NAME=escalate-dialog bash /tmp/proton_deploy_agent_patch.sh --recreate
sudo bash /tmp/proton_deploy_escalate_dialog.sh --verify     # the agent check must print its five ok lines
```

**Never** `docker compose ... up -d agent`: it starts `platform-agent:latest`
(default's image, without this patch), and every dialog round is then emailed
twice (step 4).

**Checks 2 and 4 are mandatory.** Do not tell PRONET that hand-added
department or dealer labels work until both have passed on proton. If either
fails, tell them to use the dialog's "Add people" only.

1. **The `escalate` echo sends nothing.** Escalate a test case from the dialog
   (one department plus `dealer_testing`). The backend adds `escalate`,
   `dept_<x>` and `dealer_testing`. Within a minute, expect:
   - exactly 2 audit rows;
   - one mail per target;
   - when the agent handles the channel, an agent log saying `no
     department/dealer label added on conversation N that was not already
     notified, skipping` (or `already notified`).

   A third mail means the agent layer is not live: roll back (section 9).
2. **Mandatory: the nested `escalation_notified_targets` round-trips.** The
   `rails runner` line shows
   `"escalation_notified_targets"=>{"dept:<x>"=>"2026-...", "dealer:testing"=>"2026-..."}`
   as a **hash**, not a string. Then edit another attribute of the same case
   in the sidebar (a case field, or the priority) and read it again: still the
   same hash with both keys. Reopen the dialog: both are listed under "Already
   notified".
3. **A second department emails only that PIC.** On the same case, click
   **Escalated**, pick a second test department and click "Send to 1 new".
   Expect:
   - one mail, to that PIC only;
   - one new audit row;
   - a private note naming only the new PIC;
   - **no** second customer acknowledgement.

   Repeat it by hand: add `dept_<y>` in the label sidebar on an escalated case.
   That PIC alone is emailed.
4. **Mandatory: `changed_attributes` carries `label_list`.** Step 3's hand-added label
   proves the add side: the agent saw which label was added. If instead the
   log says `no department/dealer label added ... skipping` while `dept_<y>`
   had not been notified, then Chatwoot's webhook did not carry `label_list`
   in `changed_attributes`. Stop and report it; operators can still use the
   dialog's "Add people". For the remove side, remove `dept_<y>`: nothing is
   sent, and the record keeps `dept:<y>`.

   **Do not remove `escalate` itself** unless you mean it. That re-arms the
   case and clears the record, so the next `escalate` is a fresh escalation
   that emails everyone again.
5. **`meta.channel` and the Twilio inbox `medium`.** Escalate a WhatsApp
   conversation from a Devoteam test handset, inside the 24 h window. The
   email's case line must read `#n · WhatsApp`.
   - `WhatsApp / SMS` means the Twilio inbox `medium` was not found.
   - No channel at all means `meta.channel` is missing from the conversation
     payload.

   The handset gets the in-thread acknowledgement only if
   `ESCALATION_ACK_CHAT_TEMPLATE` is set.
6. **Time one two-target round with a photo.** On a fresh test case with a
   customer photo (and `ESCALATION_ATTACHMENT_BUDGET_BYTES` above 0), pick
   one department plus `dealer_testing`, keep "Attach" ticked, and time from
   the click to the "Escalation sent to ..." alert.
   - Under about 30 s: nothing to do.
   - Over about 30 s, the load balancer gives the browser a 5xx (an error
     toast) while the round **still completes** on the backend: both mails,
     the record and the private note. A retry then shows both targets as
     "Already notified" and sends nothing. Tell PRONET: after an error,
     reopen the case and read the private note before clicking again.

Afterwards, resolve the test cases. Remove their labels only if you want them
re-armed.

**Monday's run-through (14 Dec) uses fresh `[TEST]` cases**, created that
morning. Never reuse a rehearsal case (its record and labels show everyone as
already notified, so nothing would be sent) and never use a real customer's
case.

## 9. Rollback

Roll back in **reverse order of deploys**. If another backend or agent patch
has been deployed after this one, roll that back first: `pre-escalate-dialog`
predates it.

| Step | Rollback | Confirm |
|------|----------|---------|
| Flags (soft) | Set `ESCALATE_DIALOG_ENABLED=false` (and `ESCALATION_HTML_EMAIL_ENABLED=false` if wanted) in `proton.env`, then `sudo bash /tmp/proton_deploy_escalate_dialog.sh --recreate` | The public check gives the disabled detail. The button disappears, since it hides on the 404. |
| Chatwoot rc29 | Put `CHATWOOT_IMAGE` back to the rc28 line `--apply` printed (also in `/backups/predeploy-chatwoot-v4.15.1-custom-rc29-<ts>/rails-image`), then `sudo TAG=v4.15.1-custom-rc29 bash /tmp/proton_deploy_chatwoot_image.sh --rollback` | No Escalate button; SLA Policies shows the WhatsApp field again. |
| Layers 1-3 | `sudo bash /tmp/proton_deploy_escalate_dialog.sh --rollback` runs Caddy, then agent, then backend. A layer without an `applied` marker is skipped. Then set the two flags to `false` in `proton.env` so a later redeploy starts off. | `ok: vhost restored in place, validated and reloaded`, both layer scripts report the `pre-escalate-dialog` image, then `==> ROLLBACK DONE`. `/escalation/dialog/1` is Rails' HTML 404 again. |
| `proton.env` | `sudo cp -p /backups/predeploy-env-escalate-dialog/proton.env tenants/proton.env`, then `--recreate` | `--dry-run` env report. |

If the Caddy rollback fails at the compare, validate or reload, it keeps the
backup and the marker and stops before the agent and backend. Fix the cause
and run `--rollback` again. The vhost on disk is then already the backup, but
because the marker is still there the rollback compares, validates and
reloads it again, so the live config stops routing `/escalation/dialog/*`.
Only then does it retire the backup and go on to the agent and backend.

If the vhost was edited by hand after `--apply`, the Caddy rollback refuses:
`the vhost changed since --apply`. Remove ` /escalation/dialog/*` by hand
with an editor that writes in place (`sudo nano`, never `sed -i`). Then:

```bash
sudo docker exec platform-infra-caddy-1 sha256sum /etc/caddy/tenants/proton.caddy   # must match the host's sha256sum
sudo docker exec platform-infra-caddy-1 caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
sudo docker exec platform-infra-caddy-1 caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile
```

**Caveat: turning `ESCALATE_DIALOG_ENABLED` off after it has been used.**
Cases escalated from the dialog keep their record, but the backend no longer
reads it. The next department or dealer label added to such a case takes the
old label path. The agent sends only the new label, so the email goes to the
**right new person**, but the old path also acknowledges the customer, so the
customer gets a **second acknowledgement**. Prefer leaving the flag on and
rolling back only the Chatwoot image if the dialog UI itself is the problem.

## 10. Backups and markers

| What | Where |
|------|-------|
| Backend | `/backups/predeploy-backend-escalate-dialog/`: the patch, the script, `applied`. Image `platform-backend:pre-escalate-dialog`. |
| Agent | `/backups/predeploy-agent-escalate-dialog/`: the patch, the script, `applied`. Image `platform-agent:pre-escalate-dialog`. |
| Caddy | `/backups/predeploy-caddy-escalate-dialog/proton.caddy` (the original vhost), the wrapper, `applied`. After a rollback the backup is renamed `proton.caddy.rolled-back-<ts>`. |
| `proton.env` | `/backups/predeploy-env-escalate-dialog/proton.env` (your copy, step 4). |
| Chatwoot | `/backups/predeploy-chatwoot-v4.15.1-custom-rc29-<ts>/` (`rails-image` = the rc28 line). |

## What the kit leaves to you

- Copying the files to the VM and running every command above.
- Every `proton.env` edit: the flags, `CHATWOOT_IMAGE`, and the checklist values.
- The Cloud Build of rc29.
- The choice of reply footer (section 2).
- Whether to set `REPORTING_TIMEZONE`.
- Checking the test mailbox, and the WhatsApp rehearsal from a test handset.

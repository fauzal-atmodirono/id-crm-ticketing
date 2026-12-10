# Proton: WhatsApp ladder reminders (E1)

Adds WhatsApp to the escalation ladder and to the PIC round: ladder steps can
declare `channels` (`email`, `whatsapp`, `phone`), a rung with `whatsapp` sends
the `ladder_reminder` template to the step's recipients, the PIC round sends
`pic_alert`, and Escalation Routing takes several WhatsApp numbers per PIC and
per dealer role. Nothing sends until the flag is on **and** both template SIDs
are set; with no SID and no numbers it logs and sends nothing.

| # | Layer | What | Tool |
|---|-------|------|------|
| 1 | backend | ladder `channels`, the guarded template sender, number lists per PIC and dealer role, PIC round WhatsApp | `scripts/ops/patches/backend-whatsapp-ladder.patch` via `scripts/ops/proton_deploy_whatsapp_ladder.sh` |
| 2 | Chatwoot | the next `proton-rcNN` = the image proton runs now + fork patch 0129 (the Escalation Routing drawers with several numbers per PIC and dealer role) | `scripts/ops/proton_deploy_chatwoot_image.sh` |

No agent layer and no Caddy route (`/admin/escalation/*` is already routed).

Never copy dev-yuda files to `/opt/platform` (it lags dev-yuda and crash-looped
prod once). The patch is hunks only, without tests, made from `97dcacbe` (the
commit before E1's first backend commit) to the E1 tip, and applied with
`patch -p1 -F0` to the files inside the running backend.

**If the dry run's `--check` fails** because proton lacks an earlier phase the
patch assumes, do not force it. Replay only the E1 commits onto a scratch
branch at proton's actual base, resolve, and diff that range (never diff
proton's base against the tip: that carries other work too):

```bash
git branch scratch-wl <E1 tip>
git rebase --onto <proton-base> 97dcacbe scratch-wl     # resolve conflicts
rtk proxy git diff <proton-base> scratch-wl -- backend/apps/backend/src ':(exclude)**/test_*.py' ':(exclude)**/conftest.py' > scripts/ops/patches/backend-whatsapp-ladder.patch
```

(drop `rtk proxy` where `rtk` is not installed; delete the scratch branch
afterwards). Check `grep -c '^+++ b/.*test_' <patch>` prints 0, then re-run the
dry run.

**The Chatwoot image is your decision.** Which `rcNN` it is called, and which
other fork patches ride in the same image (0120 to 0123 from reply modes, 0130
cases search), is yours to choose; this runbook only needs 0129 in it.

## 0. Before you start

- [ ] **Templates approved by Meta (Devoteam).** Both created in the Twilio
  Content Template Builder (type Text, category **Utility**) and approved:
  - `pic_alert`: the draft in `deploy/twilio/whatsapp-templates.md` section 1
    (`{{1}}` case, `{{2}}` category, `{{3}}` dealer, `{{4}}` CRM link).
  - `ladder_reminder` (new): `{{1}}` stage (e.g. `1ST REMINDER`), `{{2}}` case
    number, `{{3}}` dealer, `{{4}}` working hours unanswered (e.g. `4.5`),
    `{{5}}` CRM link.
    - English: `Proton CRM {{1}}: case {{2}} escalated to {{3}} has not been answered for {{4}} working hours. Please review and respond here: {{5}} Thank you.`
    - Bahasa Melayu: `Proton CRM {{1}}: kes {{2}} yang dieskalasikan kepada {{3}} belum dijawab selama {{4}} jam bekerja. Sila semak dan balas di sini: {{5}} Terima kasih.`
    - Samples for Meta: `1ST REMINDER`, `12345`, `Proton Kuala Lumpur`, `4.5`, `https://crm.example.com/app/accounts/1/conversations/12345`.
    - The stage label stays English in the Malay body; Proton picks one language per key at sign-off.
- [ ] **Numbers from Proton (action A20).** PIC and dealer-role WhatsApp numbers
  in international format (`+60...`). Entered in Escalation Routing after
  section 5, never on the SLA Policies page (it no longer has the field).
- [ ] The Twilio WhatsApp sender and credentials are already on proton
  (`TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_WHATSAPP_NUMBER`).
- [ ] A clean checkout of the branch for the image build.

## 1. Copy the files to the VM

From the repo root, to the VM `/tmp`, all three side by side:

```
scripts/ops/proton_deploy_whatsapp_ladder.sh
scripts/ops/proton_deploy_backend_patch.sh
scripts/ops/patches/backend-whatsapp-ladder.patch
```

## 2. Dry run (changes nothing)

```bash
sudo bash /tmp/proton_deploy_whatsapp_ladder.sh --dry-run
```

Expect the env report (flags as true/false, secrets as set/unset, and
`WHATSAPP_TEMPLATE_SIDS_JSON: pic_alert=... ladder_reminder=...`, never a
value), then `ok: patch applies to the running files` and `==> dry-run
complete`. Any `WARN` line says what would not send yet.

## 3. Apply and verify (flags still off)

```bash
sudo bash /tmp/proton_deploy_whatsapp_ladder.sh --apply
sudo bash /tmp/proton_deploy_whatsapp_ladder.sh --verify
```

`--apply` builds `platform-backend:proton-whatsapp-ladder` on top of the image
proton runs now, restores the shared `latest` tag, and checks health. `--verify`
compares each patched file, imports the changed modules, and checks that
`escalation_whatsapp` and `whatsapp_numbers` exist and import. Behaviour does
not change yet.

## 4. Chatwoot image (fork patch 0129)

Build off the VM with Cloud Build (amd64), never on the VM or the Mac, from a
clean checkout:

```bash
git status --short deploy/chatwoot-fork/     # must print nothing
gcloud builds submit deploy/chatwoot-fork/ \
  --config deploy/chatwoot-fork/cloudbuild.yaml \
  --project lv-playground-genai \
  --substitutions _REGISTRY=asia-southeast1-docker.pkg.dev/lv-playground-genai/proton-images,_TAG_SUFFIX=-rcNN,_BUILD_SHA=$(git rev-parse --short HEAD)
```

On the VM (`<TAG>` = the built tag):

```bash
sudo TAG=<TAG> bash /tmp/proton_deploy_chatwoot_image.sh --dry-run
# you: set CHATWOOT_IMAGE=<registry>/proton-chatwoot:<TAG> in tenants/proton.env (sudo nano, in place)
sudo TAG=<TAG> bash /tmp/proton_deploy_chatwoot_image.sh --apply
sudo TAG=<TAG> bash /tmp/proton_deploy_chatwoot_image.sh --verify
```

`--apply` prints the previous `CHATWOOT_IMAGE` and saves it in
`/backups/predeploy-chatwoot-<TAG>-<ts>/rails-image`. Chatwoot is down for
about a minute. Then enter the numbers on the Escalation Routing page (several
per PIC and per dealer role, shown as chips; a local-format number is refused).

## 5. You: the env lines

Edit `tenants/proton.env` in place (`sudo nano`, never `sed -i`: a bind mount
never sees it). Placeholders only here; the real SIDs come from Twilio:

```
WHATSAPP_TEMPLATE_SIDS_JSON=<existing map> plus "pic_alert": "<content SID>", "ladder_reminder": "<content SID>"
ESCALATION_WHATSAPP_ENABLED=true
ESCALATION_POLICY_DRY_RUN=true
ESCALATION_POLICY_STEPS_JSON=<the one line below>
```

Keep any keys already in `WHATSAPP_TEMPLATE_SIDS_JSON`. Once `pic_alert` is
present, the AI's own escalation path also switches from free text to that
template, which is the intended effect. `ESCALATION_POLICY_DRY_RUN` stays
`true` first.

Ladder steps (`contracts/ladder_steps_whatsapp.json`, one line). Steps 3, 4 and
6 gain `"whatsapp"`, step 5 stays phone only:

```json
[{"step_no":1,"delay_working_hours":0,"to_roles":["cre","sales_aftersales_mgr"],"cc_roles":["principal","area_regional_mgr","hod"],"label":""},{"step_no":2,"delay_working_hours":2,"to_roles":[],"cc_roles":[],"label":"ACKNOWLEDGEMENT DUE"},{"step_no":3,"delay_working_hours":4,"to_roles":["principal"],"cc_roles":["owner","sales_aftersales_mgr","cre","area_regional_mgr","hod"],"label":"1ST REMINDER","channels":["email","whatsapp"]},{"step_no":4,"delay_working_hours":8,"to_roles":["owner"],"cc_roles":["principal","sales_aftersales_mgr","cre","area_regional_mgr","hod"],"label":"2ND REMINDER","channels":["email","whatsapp"]},{"step_no":5,"delay_working_hours":8,"to_roles":["principal","owner"],"cc_roles":["sales_aftersales_mgr","cre","area_regional_mgr","hod"],"label":"FINAL ESCALATION - TELEPHONE","channels":["phone"]},{"step_no":6,"delay_working_hours":48,"to_roles":["owner"],"cc_roles":["principal","area_regional_mgr","hod"],"label":"48H UNRESOLVED","fires_after_reply":true,"channels":["email","whatsapp"]}]
```

Delay overrides set on the Ladder page still apply on top.

Then re-create the backend on its own image:

```bash
sudo bash /tmp/proton_deploy_whatsapp_ladder.sh --recreate
```

Never `compose up backend`: that starts `platform-backend:latest` (default's
image) and drops the proton layers. The `--recreate` prints the env report
again; no `WARN` should remain.

## 6. Rollout order (PIC leg dry, ladder dry, then live)

1. **Dry-run week.** Put the Ladder page on Dry run. Escalate test cases to
   `dealer_testing` with a test PIC whose number is a team handset. Read
   `escalation_whatsapp_dry_run` (PIC leg) and `escalation_ladder_dry_run` with
   `whatsapp_to` (ladder) in the backend logs:
   `sudo docker logs proton-backend --since 30m 2>&1 | grep -E 'escalation_(whatsapp|ladder)_dry_run'`.
2. **PIC leg live.** Set `ESCALATION_POLICY_DRY_RUN=false`, then `--recreate`
   (the env report warns that PIC WhatsApp sends live now; that is the point).
3. **Ladder live.** Set the Ladder page to Live. Confirm one template per
   number on the handset, none to the customer's number, and the audit rows
   (`transport=whatsapp`).

## 7. E2E and rehearsal

With a **test login** (never the four Proton staff accounts): add two numbers to
a test PIC and one to a test dealer Principal through the drawers, reload and
see them as chips, and check a local-format number is refused. Rehearse on fresh
`[TEST]` cases, never a real customer's case. Update the tracker's Fix plan tab
through Chrome after the re-test.

## 8. Rollback (reverse order)

| Step | Rollback | Confirm |
|------|----------|---------|
| Flags (soft, first) | `ESCALATION_WHATSAPP_ENABLED=false` (and `ESCALATION_POLICY_DRY_RUN=true`) in `proton.env`, then `sudo bash /tmp/proton_deploy_whatsapp_ladder.sh --recreate` | The env report shows the flag false; no new `transport=whatsapp` rows. |
| Chatwoot image | Put `CHATWOOT_IMAGE` back to the line `--apply` printed (also in `/backups/predeploy-chatwoot-<TAG>-<ts>/rails-image`), then `sudo TAG=<TAG> bash /tmp/proton_deploy_chatwoot_image.sh --rollback` | The routing drawers are back to one number. |
| Backend | `sudo bash /tmp/proton_deploy_whatsapp_ladder.sh --rollback` | The script reports the `pre-whatsapp-ladder` image and `==> ROLLBACK DONE`. |

A rolled-back backend still reads every PIC correctly: the store kept writing
the first number to `pic_whatsapp`, so the old single-number field is always
current. Dealer `whatsapp` keys are simply ignored by the old backend. If
another backend patch was deployed after this one, roll that back first:
`pre-whatsapp-ladder` predates it.

## 9. Backups and markers

| What | Where |
|------|-------|
| Backend | `/backups/predeploy-backend-whatsapp-ladder/`: the patch, the script, `patched.tgz`, `applied`. Image `platform-backend:pre-whatsapp-ladder`. |
| Chatwoot | `/backups/predeploy-chatwoot-<TAG>-<ts>/` (`rails-image` = the previous line). |
| `proton.env` | Make your own copy before editing (`sudo cp -p tenants/proton.env /backups/predeploy-env-whatsapp-ladder/`). The kit never writes it. |

## 10. After the deploy

Record the deploy, the flags, the template SIDs (as "set", never the values) and
the rollback paths in memory and in the tracker.

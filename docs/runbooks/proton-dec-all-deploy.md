# Proton: everything from the PRONET feedback, in one deploy (dec-all)

Ships every change built for the MOM of 10 Dec 2026 to the `proton` tenant so
it can be tested end to end before the Monday 14 Dec run-through:
Phases 1-5 of `docs/superpowers/plans/2026-12-10-pronet-feedback-roadmap.md`,
the WhatsApp ladder code (E1; stays off), phone caller-ID denial, SLA as an
Escalation Routing tab (0131), the ladder duration input (#18, 0132) and the
AI asking for the dealer (#20, 0133).

It replaces running the six phase kits one after another. Each of those was
made for a different base; this one is a single backend patch and a single
agent patch from proton's base `d2c668e2` to the `dec-next` tip. The phase
runbooks are still the reference for each feature's details and are linked
below; their own wrappers are **not** run.

Decided with Yuda on 11 Dec: **straight to proton, "all on, sending safe"**.
Every feature on, except: the ladder stays in dry run, no WhatsApp template
SID for `pic_alert`/`ladder_reminder`, reply-all forwarding waits for a first
dealer round trip, and the customer-email subject tag waits for a threading
test.

| # | Layer | What | Tool |
|---|---|---|---|
| 1 | backend | all backend changes since `d2c668e2` | `scripts/ops/patches/backend-dec-all.patch` |
| 2 | agent | all agent changes since `d2c668e2` (must ship with 1) | `scripts/ops/patches/agent-dec-all.patch` |
| 3 | Caddy | `/escalation/dialog/*` and `/escalation/team-reply/*`, only those | the wrapper |
| 4 | compose | three Rails passthrough lines | you, hunk edit |
| 5 | KB Postgres | three `kb_documents` columns | `scripts/ops/kb_alter_2026-12.sql` |
| 6 | env | the flags | you, in `tenants/proton.env` |
| 7 | Chatwoot | `v4.15.1-custom-rc29`: every fork patch 0001-0133 | Cloud Build + `proton_deploy_chatwoot_image.sh` |
| 8 | ops | role grant, Custom features toggle, contest rule | CRM admin pages |

Layers 1-3 go out with one wrapper, `scripts/ops/proton_deploy_dec_all.sh`.

## 0. Before you start

- A quiet hour: the dialog, team reply and the SLA emails mail real addresses.
- **Escalation Routing points only at test mailboxes** (`dealer_testing` and the
  departments you will use: the Devoteam test mailbox). Check the Departments
  and Dealers tabs before switching anything on.
- **Ladder stays in dry run** (Escalation Routing > Ladder).
- **No `pic_alert` or `ladder_reminder` key in `WHATSAPP_TEMPLATE_SIDS_JSON`.**
  `pic_alert` sends to PICs even with `ESCALATION_WHATSAPP_ENABLED` off. The
  dry run warns if one is there.
- Sign in with your own Devoteam admin login, never one of the four Proton
  staff accounts.
- The whole fork was compiled locally on 11 Dec (upstream v4.15.1 + every
  patch, `vite build` clean), so the image build is not the first compile.

## 1. Build the Chatwoot image (from your Mac, any time before step 7)

```bash
gcloud builds submit deploy/chatwoot-fork/ \
  --config deploy/chatwoot-fork/cloudbuild.yaml \
  --project lv-playground-genai \
  --substitutions _REGISTRY=asia-southeast1-docker.pkg.dev/lv-playground-genai/proton-images,_TAG_SUFFIX=-rc29,_BUILD_SHA=$(git rev-parse --short HEAD)
```

Run it on `dec-next`. The image is `.../proton-chatwoot:v4.15.1-custom-rc29`.

## 2. Copy the files to the VM

```bash
gcloud compute scp \
  scripts/ops/proton_deploy_dec_all.sh \
  scripts/ops/proton_deploy_reply_modes.sh \
  scripts/ops/proton_deploy_backend_patch.sh \
  scripts/ops/proton_deploy_agent_patch.sh \
  scripts/ops/patches/backend-dec-all.patch \
  scripts/ops/patches/agent-dec-all.patch \
  scripts/ops/proton_deploy_chatwoot_image.sh \
  scripts/ops/kb_alter_2026-12.sql \
  crm-ticketing:/tmp/ --project lv-playground-genai --zone asia-southeast2-a
gcloud compute ssh crm-ticketing --project lv-playground-genai --zone asia-southeast2-a
```

`proton_deploy_reply_modes.sh` is only a function library here (Caddy and env
helpers); it is sourced, not run.

## 3. Dry run, apply, verify

```bash
sudo bash /tmp/proton_deploy_dec_all.sh --dry-run
```

Expect: the env report (values shown as true/false/unset, never secrets), the
compose check, `ok: patch applies to the running files` for the backend and
the agent, two Caddy diffs that each add one route, and
`/escalation/forward-reply` not answered by the backend. A backend or agent
hunk that does not apply means proton is not on `d2c668e2` for that file:
stop and diff that file on the VM.

```bash
sudo bash /tmp/proton_deploy_dec_all.sh --apply
sudo bash /tmp/proton_deploy_dec_all.sh --verify     # expect ==> VERIFY OK
```

With the flags still off, both public routes answer JSON from the backend
(`... is disabled (..._ENABLED=false)`).

## 4. Compose passthrough (Rails flags)

If the dry run printed `MISSING:` lines, add them under `x-chatwoot-env:` in
`/opt/platform/deploy/docker-compose.tenant.yml` (edit in place):

```yaml
  EMAIL_THREAD_CLEANUP_ENABLED: ${EMAIL_THREAD_CLEANUP_ENABLED:-false}
  CUSTOMER_EMAIL_CASE_FOOTER_ENABLED: ${CUSTOMER_EMAIL_CASE_FOOTER_ENABLED:-false}
  CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED: ${CUSTOMER_EMAIL_CASE_SUBJECT_ENABLED:-false}
```

They take effect at the image swap in step 7 (rails and sidekiq are re-created there).

## 5. KB Postgres columns

```bash
psql "$KNOWLEDGE_DATABASE_URL" -f /tmp/kb_alter_2026-12.sql
psql "$KNOWLEDGE_DATABASE_URL" -c '\d kb_documents'    # expect active, valid_until, doc_type
```

Idempotent; old code keeps working after it (details:
`proton-workspace-ai-deploy.md` §1).

## 6. Flags

`--apply` prints the lines. Add them to `tenants/proton.env` (edit in place,
keep the inode), then:

```bash
sudo bash /tmp/proton_deploy_dec_all.sh --recreate
```

It refuses if `proton-agent` is not the dec-all agent. Never
`docker compose ... up agent`: that starts default's image.

`ESCALATION_REPLY_TO_TEMPLATE` must be set for team reply (it answers 409
without it); see `proton-reply-modes-deploy.md` R1 for how to choose it.

## 7. Chatwoot image swap

```bash
sudo TAG=v4.15.1-custom-rc29 bash /tmp/proton_deploy_chatwoot_image.sh --dry-run
# (you) CHATWOOT_IMAGE=asia-southeast1-docker.pkg.dev/lv-playground-genai/proton-images/proton-chatwoot:v4.15.1-custom-rc29
sudo TAG=v4.15.1-custom-rc29 bash /tmp/proton_deploy_chatwoot_image.sh --apply
sudo TAG=v4.15.1-custom-rc29 bash /tmp/proton_deploy_chatwoot_image.sh --verify
```

About a minute of Chatwoot downtime. Hard-reload the CRM tab afterwards.

## 8. Ops steps in the CRM

- **Custom features:** switch on `faq_typing_suggestions`.
- **Q1 role grant** (agents see own + unassigned): follow
  `proton-quick-wins-dec.md` §3 exactly; pilot role first, never a role with an
  administrator in it.
- **Contest tagging (Q6):** the automation rule in `proton-quick-wins-dec.md`
  §4 with the proposed keywords (contest, peraduan, giveaway); confirm the
  keywords with Proton on Monday.

## 9. What to test (by MOM row)

Use test contacts and test mailboxes only.

| MOM | Try | Expect |
|---|---|---|
| #16 #17 #24 | Escalate a test WhatsApp case with a photo to a test department + `dealer_testing`, with a message | One HTML email with `[CASE-n]`, the CRM link, your message and the photo; a private note; labels added |
| #24 | Escalate the same case again, adding one more department | Only the new department is emailed |
| #23 | Escalate dialog: type part of a dealer name; right-click > Assign label > type "petaling" | Filtered list, departments apart from dealers |
| #14 / A7 | Sidebar; Escalation Routing > SLA targets; old `/proton/sla-policies` link | No "SLA Policies" item; the SLA form in the tab; the old link opens the tab |
| #18 | Ladder tab: type `30m`, `1h 30m`, `1:04:30`, `abc`, then Save | The hours shown under each; `abc` marked and Save refused |
| #20 | WhatsApp a test number: "my car needs a service" (no dealer named) | The AI asks which dealer once; answer "Glenmarie"; at handoff the Escalate dialog shows that dealer ticked with "AI suggests". An accident/urgent message: no dealer question |
| #25 | On a WhatsApp and a phone case: composer > "Reply to dealer & team" | To/CC limited to routing contacts and staff; the email has the case history; the customer gets nothing |
| #26 | Reply to a test email case | Footer "Your case number is #n" |
| #27 | A 6-email exchange on a test email case | Quoted trails collapsed; record the order you see (never reproduced yet) |
| #1 #3 | Pilot-role test login | Mine / Unassigned only; header "Case #n · Open" |
| #4 #5 | Cases search: a plate, a phone, a name; a From-To range | Matches; a pick list for a repeated name; the range filters on the server |
| #7 #8 #9 | Open a returning customer's conversation | Contact panel open; "Customer summary" of the last 3 cases + latest 5 |
| #10 | Fresh test agent, allow the banner, tab in background, send a test WhatsApp | Beep + desktop notification |
| #11 | Two test contacts with the same phone | Note says "same phone number"; same name only: no link |
| #12 | Departments / Dealers drawer | Several WhatsApp numbers per PIC and dealer role (stored; nothing sent while WhatsApp is off) |
| #30 #31 #32 | Rehearsal call in Malay with background talk; caller with one X50 asks about "my car" | Transcript tags `[background]`; an English translation note; the answer is about the X50 |
| #37 #38 | Expire a test FAQ; type "charging" in the composer | Expired FAQ not suggested; suggestions while typing |
| #35 | WhatsApp "nak masuk peraduan" | Label `contest` |
| SLA #Q5 | Let a test case breach SLA | Alert email subject starts `[CASE-n]` with the CRM link |

## 10. Rollback

In reverse order of what you did:

1. Chatwoot image: `proton_deploy_chatwoot_image.sh --rollback` (rc28).
2. Flags: set them back to false in `proton.env`.
3. Layers 1-3: `sudo bash /tmp/proton_deploy_dec_all.sh --rollback`
   (Caddy -> agent -> backend; backups in `/backups/predeploy-*-dec-all*`).
4. The KB columns can stay (old code ignores them). The compose lines can stay
   (they default to false).
5. Role grant: `proton-quick-wins-dec.md` §3 rollback.

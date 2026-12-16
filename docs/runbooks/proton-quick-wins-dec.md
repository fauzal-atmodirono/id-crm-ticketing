# Proton quick wins (Dec 2026): deploy, ops steps, rollback

Phase 3 of `docs/superpowers/plans/2026-12-10-pronet-feedback-roadmap.md`, built on branch
`quick-wins` (off `dev-yuda`), reviewed on `dec-integration`. Every backend/agent change is
behind a setting that defaults to today's behaviour. The fork patches have no flags (see §6).

| Item | MOM row | Where | Switch |
|---|---|---|---|
| Q1 Mine / Unassigned / All, case status in header | #1, #3 | fork 0115 + 0128 + role grant (§3) | image + Roles & Permissions |
| Q2 Contact panel and "Previous conversations" open | #9 | fork 0113 | image |
| Q3 Duplicate detection on contact + phone + plate, reasons name the key | #11 | agent | `DUPLICATE_DETECTION_KEYS` |
| Q4 Sound + desktop alerts | #10 | backend + fork 0112 | `INBOUND_ALERT_DEFAULT_CHANNELS` + image |
| Q5 `[CASE-n]` + CRM link in SLA / tier-2 emails | #16 | backend | `SLA_ALERT_CASE_LINK_ENABLED` |
| Q6 Contest tagging | #35 | Chatwoot automation (§4) | the rule itself |
| Q9 Ladder timer format | #18 | not built: waits on Proton A23 | n/a |
| Q10 Label search + Departments / Dealers / Other | #23 | fork 0114 | image |

Order of work: §0 code, §1 env, §2 image (0128 must be in it), §3 role grant (after the image),
§4 automation, §5 rehearsal. Never run §3 before the image with 0128 is live.

## 0. Code: ship the backend and agent hunks

The env lines in §1 do nothing without the code (pydantic ignores unknown env), and the VM
source lags dev-yuda, so never copy whole files to `/opt/platform` (it imports the file's whole
future and crash-looped prod once). Ship hunks only, with the two generic scripts, which patch
the files inside the running images and layer them as a new image:

- backend: `scripts/ops/proton_deploy_backend_patch.sh` (accepts only files under
  `backend/apps/backend/src/chatbot`);
- agent: `scripts/ops/proton_deploy_agent_patch.sh` (accepts only files under `agent/app`).

**Order.** Phase 1 (Escalate dialog) deploys first, Mon 14 Dec. Both phases change the backend
and agent `config.py`, so do NOT generate this phase's patches until Phase 1 is live: make them
against what proton runs at that moment (`<proton base>` below; after Phase 1 it is the commit
Phase 1's patches were made to, `48aed7b2` per `proton-escalate-dialog-deploy.md`. Confirm
against the VM's `/backups/predeploy-*` notes before using it). The patch files are not
generated now.

`<phase3 head>` must carry only Phase 3's backend/agent changes. `dec-integration` also holds
other phases, so make a scratch branch: `git switch -c phase3-deploy <phase 1 head>`,
`git merge quick-wins`, then `git cherry-pick` the commit "fix(agent): warn once about a
misspelt DUPLICATE_DETECTION_KEYS" (the Phase 3 review fix). Then, from the repo root
(use `rtk proxy git diff ...` if rtk is installed; it rewrites diff output):

```
git diff <proton base> <phase3 head> -- backend/apps/backend/src \
  ':(exclude)**/test_*.py' ':(exclude)**/conftest.py' > backend-quick-wins.patch
git diff <proton base> <phase3 head> -- agent/app \
  ':(exclude)**/test_*.py' ':(exclude)**/conftest.py' > agent-quick-wins.patch
```

Copy each script and its patch to the VM `/tmp` (`/tmp/backend-quick-wins.patch`,
`/tmp/agent-quick-wins.patch`), then, for each script in turn (backend first, agent second,
`NAME=quick-wins`):

```
sudo NAME=quick-wins bash /tmp/proton_deploy_backend_patch.sh --dry-run   # always first
sudo NAME=quick-wins bash /tmp/proton_deploy_backend_patch.sh --apply
sudo NAME=quick-wins bash /tmp/proton_deploy_backend_patch.sh --verify
sudo NAME=quick-wins bash /tmp/proton_deploy_backend_patch.sh --recreate   # after the proton.env edit in §1
sudo NAME=quick-wins bash /tmp/proton_deploy_backend_patch.sh --rollback
```

and the same five modes with `proton_deploy_agent_patch.sh`. `--dry-run` decides whether the
hunks apply `-F0` to the files proton runs; if it fails, regenerate against the right base, do
not force it. Roll back in the reverse order of deploys (agent before backend here, and this
whole phase before Phase 1).

## 1. Env lines (`tenants/proton.env`, handed to Yuda)

```
DUPLICATE_DETECTION_KEYS=contact,phone,plate
ALERT_RULES_ENABLED=true
INBOUND_ALERT_DEFAULT_CHANNELS=sound,desktop,toast
SLA_ALERT_CASE_LINK_ENABLED=true
```

- `DUPLICATE_DETECTION_KEYS` only matters while `DUPLICATE_DETECTION_ENABLED=true`. Use
  `contact,phone,plate`, not `phone,plate`: dropping `contact` stops an email-only customer
  (a contact with no phone) from ever having their own open case linked. Names are out (MOM
  decision 4); the contact record is identity. Confirm the key list with Proton. Before relying
  on `plate`, count how many proton contacts carry `vehicle_no` (read-only): few plates means
  matches come mostly from phone.
- Even at the default keys, the duplicate-note wording changes on deploy ("same customer" becomes
  "same contact record", "same mobile number" becomes "same phone number", "same vehicle
  registration BMT5518" becomes "same plate BMT 5518"). The roadmap asked for it, but it is not
  byte-identical to today while `DUPLICATE_DETECTION_ENABLED=true`. A misspelt key logs one
  warning (once per distinct value) and is ignored; a value with no known key falls back to all.
- `INBOUND_ALERT_DEFAULT_CHANNELS` is the bottom layer only: an account default saved on the Alert
  preferences page, or an agent's own setting, still wins. See §3b before relying on it.
- `SLA_ALERT_CASE_LINK_ENABLED` adds the link only when `CRM_PUBLIC_URL` is set. Proton's env
  may not have it (rc25 notes record it unset). Phase 1's deploy sets it (`CRM_PUBLIC_URL=https://proton.crm.34-50-103-151.nip.io`,
  "only if it was missing"; see `docs/runbooks/proton-escalate-dialog-deploy.md`, env checklist
  and step 5). If Phase 1 has not, add that line here too; without it only the `[CASE-n]` tag ships.

Recreate the agent and backend after the edit (`--recreate` of the two scripts above, not a
plain `compose up`).

## 2. Chatwoot image

Patches 0112-0115 and 0128 go into the next Cloud Build image together with 0110/0111 from the
escalation rework (or the one after). **0128 must be in the image before the §3 role grant**:
it keeps Knowledge, My status and Alert preferences reachable for users on a custom role.
Patch numbers 0120-0127 are left for Phase 2.

After the branches are merged, regenerate `deploy/chatwoot-fork/PATCH-INVENTORY.md` with
`deploy/chatwoot-fork/rebase.sh --inventory`.

Desktop notifications need HTTPS end to end; check the proton URL serves over HTTPS with no
mixed-content warning before the rehearsal.

Small screens: because "unset" now means "open" (0113), an agent on a phone-width window gets
the contact panel as a full overlay on every conversation until they tap outside, and that
dismissal then persists for desktop too. Acceptable for Proton's desktop agents; tell them.

## 3. Q1: agents see their own and unassigned cases (Roles & Permissions)

The Cases page buttons pass Chatwoot's `assignee_type`; what each agent can see is still
Chatwoot's own visibility rule, which comes from the role.

**Why this step is dangerous.** Ticking any `chatwoot.*` key makes the RBAC mirror give every
member of that role a per-user Chatwoot custom role ("RBAC user <id>") holding only the ticked
native keys. A Chatwoot custom role REPLACES `administrator` and `agent`: the member then has
`custom_role.permissions + ['custom_role']`.

- Upstream Contacts is gated `['administrator','agent','contact_manage']`, so a grant of only
  "Unassigned + own" removes the Contacts page unless **Contacts** is ticked too.
- The fork pages Knowledge, My status and Alert preferences are gated `['administrator','agent']`
  upstream of 0128, which adds `custom_role`. Without 0128 in the image they bounce.
- A Chatwoot administrator in a ticked role loses every admin page; recovery is DB/console only.

Do it in this order, stop at the first failed check:

1. **Record first.** For each target role, write down its current native keys (Roles &
   Permissions page) and its members. Confirm no member's Chatwoot role is `administrator`
   (Settings > Agents). **Stop if any member is an administrator**; fix the membership first.
   Confirm the image in use contains 0128 (the Alert preferences page opens for a test user in
   a custom role, or check the image tag against the build).
2. **Pilot on a new role.** Create `proton_agent_restricted` (Roles & Permissions > New role,
   copy the agent permissions) and add ONE test member (a Devoteam test login, never one of the
   four Proton staff accounts). Do not touch `proton_team` yet.
3. On that role, in Chatwoot access: choose **Unassigned + own** (a radio group: "Default
   access / All conversations / Unassigned + own / Own conversations only", so picking it
   replaces any previous conversation scope), AND tick **Contacts**, plus every other native
   toggle (Reports, Knowledge base) the role's agents use today. Save.
4. **Smoke** with the test login in that same role: Conversations shows Mine + Unassigned only;
   Cases opens on **Mine** and **Unassigned** lists only unassigned cases; another agent's case
   is not reachable by URL; **Contacts** opens; **Knowledge** opens; **My status** opens;
   **Alert preferences** opens. Check the role column in Settings > Agents now reads
   "RBAC user <id>" for that member.
5. Only when step 4 is fully green, repeat steps 1 and 3 on `proton_team` (the four real staff
   accounts), then run the same smoke with the test login added to `proton_team`, then remove it.

**Rollback (per role):** select **Default access**, untick the toggles you ticked, Save. Then
confirm in Settings > Agents that each member's role column no longer reads "RBAC user <id>"
(the mirror deleted the custom role and cleared `custom_role_id`). Re-ticking the old grants is
not a rollback. If any member was demoted anyway, restore from the DB/console.

### 3b. Q4: the alert defaults must reach `proton_team`

`GET /alerts/rules/mine` needs the backend permission `alerts.set_own_preferences`. The seed
grants it only to the built-in `agent` role, and Proton staff are in `proton_team`. A 403 is
swallowed by the browser and falls back to toast-only defaults, so
`INBOUND_ALERT_DEFAULT_CHANNELS` would do nothing for them.

1. Confirm or grant `alerts.set_own_preferences` on `proton_team` (Roles & Permissions). It is a
   backend-only key: it has no `chatwoot.*` part, so there is no mirror and no demotion risk.
2. Check that no stored account rule for `new_inbound` overrides the env: the account defaults
   section of the Alert preferences page shows it. If a row was ever saved there, it wins over
   `INBOUND_ALERT_DEFAULT_CHANNELS`; delete or edit it.
3. In the rehearsal, with a `proton_team` login (the test member added to the role), open
   DevTools > Network and confirm `/alerts/rules/mine` answers **200**.

## 4. Q6: contest tagging (one Chatwoot automation rule, created through the API)

**Keywords are not confirmed by Proton yet.** The proposal below uses "contest", "peraduan",
"giveaway"; replace with Proton's list before creating the rule.

**Why not the UI with three conditions.** Chatwoot does not group conditions: it concatenates
them with their query operators in order, and in SQL AND binds tighter than OR. A UI rule
"Message Type = Incoming AND contains contest OR contains peraduan OR contains giveaway"
therefore evaluates to `(incoming AND contest) OR peraduan OR giveaway`, and any outgoing reply
or private note containing "peraduan" would label the case `contest`.

The fix is ONE content condition with a list of values (Chatwoot turns a values list into
`ILIKE ANY`), ANDed with `message_type equal_to incoming`. The UI cannot enter a values list in
one condition, so create the rule through the Chatwoot API.

1. Create the label `contest` (Settings > Labels) if it does not exist.
2. Create the rule (placeholders only; use an administrator's access token, and do not paste
   it into notes or chat):

```
curl -sS -X POST "$CW_URL/api/v1/accounts/$ACCOUNT_ID/automation_rules" \
  -H "api_access_token: $TOKEN" -H "Content-Type: application/json" \
  -d '{
    "name": "Tag contest messages",
    "description": "Adds the contest label to incoming messages that mention a contest",
    "event_name": "message_created",
    "active": true,
    "conditions": [
      {"attribute_key": "message_type", "filter_operator": "equal_to",
       "values": ["incoming"], "query_operator": "AND"},
      {"attribute_key": "content", "filter_operator": "contains",
       "values": ["contest", "peraduan", "giveaway"]}
    ],
    "actions": [{"action_name": "add_label", "action_params": ["contest"]}]
  }'
```

   (`query_operator` on a condition joins it to the NEXT one; the last condition carries none.
   Re-read the stored rule with `GET .../automation_rules/<id>` and confirm both conditions.)
3. **Fallback**, if the API route is not available: one UI rule per keyword (Settings >
   Automation), each with exactly two conditions, **Message Type** = Incoming AND
   **Message Content** contains `<word>`, action Add a Label `contest`. Three rules, no OR.
4. Test:
   - send "Saya nak masuk peraduan" from a test WhatsApp number: the conversation gets `contest`;
   - send a message without a keyword: no label;
   - **negative:** on a fresh test conversation, reply as an agent (an outgoing message) with a
     sentence containing "peraduan": the label must NOT be added. This is the case the UI
     rule would get wrong.

Rollback: disable or delete the rule (`DELETE .../automation_rules/<id>` or the toggle in
Settings > Automation). Labels already added stay; remove them in bulk from the conversation
list if needed.

## 5. Rehearsal checklist

- Q2: a fresh test agent opens a conversation: contact panel visible, "Previous conversations"
  expanded; close both, reload, they stay closed.
- Q4: fresh test agent: banner "Turn on sound and desktop alerts", allow, a test WhatsApp
  message plays a beep and shows a desktop notification (tab in background). `/alerts/rules/mine`
  answered 200 for the `proton_team` login (§3b).
- Q10: right-click a conversation > Assign label > type "petaling": only matching dealers, under
  "Dealers".
- Q1: header shows "Case #n · Open"; "All cases" opens the Cases page (and is absent for a user
  whose role hides Cases). Role smoke (§3 step 4) passed on the pilot role and on `proton_team`.
- Q5: let a test case breach SLA (or use the test console): email subject starts `[CASE-n]`,
  body has the CRM link (needs `CRM_PUBLIC_URL`).
- Q3: two test contacts with the same phone: note says "same phone number"; same name but
  different phone and plate: no link.
- Q6: the positive, no-keyword and outgoing-reply tests in §4 step 4.

## 6. Rollback

- Env: set the four lines back (or remove them) and recreate the services.
- Backend/agent code: `--rollback` of the two scripts in §0, agent first.
- **Fork patches 0112, 0113, 0114, 0115 and 0128 have no flags.** They cannot be switched off
  one at a time: they roll back only as a whole image (redeploy the previous Chatwoot tag),
  and that image also carries every other patch in the same rc (0110/0111 from Phase 1, and
  Phase 2's patches if they ship in it). Only the backend/agent items (Q3, Q4 defaults, Q5) are
  independently switchable. The role grant (§3) has its own rollback, above, and must be undone
  before moving to an image without 0128.

### Decisions for Yuda

- Accept that 0112-0115 and 0128 roll back only with the whole image, or ask for a follow-up
  patch that gates them through `useCustomFeatures().hasFeature(...)` with a backend flag (as
  0074 does for other surfaces). The Global Constraint "every new behaviour behind a default-off
  flag" is otherwise not met for the fork UI.
- Confirm `DUPLICATE_DETECTION_KEYS=contact,phone,plate` and the Q6 keyword list with Proton.

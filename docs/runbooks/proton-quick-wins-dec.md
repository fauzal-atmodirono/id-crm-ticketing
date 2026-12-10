# Proton quick wins (Dec 2026): deploy, ops steps, rollback

Phase 3 of `docs/superpowers/plans/2026-12-10-pronet-feedback-roadmap.md`, built on branch
`quick-wins` (off `dev-yuda`). Every backend/agent change is behind a setting that defaults
to today's behaviour; fork patches ship in the next Chatwoot image.

| Item | MOM row | Where | Switch |
|---|---|---|---|
| Q1 Mine / Unassigned / All, case status in header | #1, #3 | fork 0115 + role grant (below) | image + Roles & Permissions |
| Q2 Contact panel and "Previous conversations" open | #9 | fork 0113 | image |
| Q3 Duplicate detection on phone + plate, reasons name the key | #11 | agent | `DUPLICATE_DETECTION_KEYS` |
| Q4 Sound + desktop alerts | #10 | backend + fork 0112 | `INBOUND_ALERT_DEFAULT_CHANNELS` + image |
| Q5 `[CASE-n]` + CRM link in SLA / tier-2 emails | #16 | backend | `SLA_ALERT_CASE_LINK_ENABLED` |
| Q6 Contest tagging | #35 | Chatwoot automation (below) | the rule itself |
| Q9 Ladder timer format | #18 | not built: waits on Proton A23 | — |
| Q10 Label search + Departments / Dealers / Other | #23 | fork 0114 | image |

## 1. Env lines (`tenants/proton.env`, handed to Yuda)

```
DUPLICATE_DETECTION_KEYS=phone,plate
ALERT_RULES_ENABLED=true
INBOUND_ALERT_DEFAULT_CHANNELS=sound,desktop,toast
SLA_ALERT_CASE_LINK_ENABLED=true
```

- `DUPLICATE_DETECTION_KEYS` only matters while `DUPLICATE_DETECTION_ENABLED=true`. Before relying
  on `plate`, count how many proton contacts carry `vehicle_no` (read-only) — few plates means
  matches come mostly from phone.
- `INBOUND_ALERT_DEFAULT_CHANNELS` is the bottom layer only: an account default saved on the Alert
  preferences page, or an agent's own setting, still wins.
- `SLA_ALERT_CASE_LINK_ENABLED` adds the link only when `CRM_PUBLIC_URL` is set.

Recreate the agent and backend after the edit (`--recreate`, not a plain `compose up`).

## 2. Chatwoot image

Patches 0112–0115 go into the next Cloud Build image together with 0110/0111 from the
escalation rework (or the one after). Patch numbers after 0115 are free.

After both branches are merged, regenerate `deploy/chatwoot-fork/PATCH-INVENTORY.md` with
`deploy/chatwoot-fork/rebase.sh --inventory`.

Desktop notifications need HTTPS end to end; check the proton URL serves over HTTPS with no
mixed-content warning before the rehearsal.

## 3. Q1: agents see their own and unassigned cases (Roles & Permissions)

The Cases page buttons pass Chatwoot's `assignee_type`; what each agent can see is still
Chatwoot's own visibility rule, which comes from the role.

1. Admin → Roles & Permissions → each agent role (not `administrator`).
2. Tick **Chatwoot: see unassigned conversations + own** (`chatwoot.conversation_unassigned_manage`).
3. Untick **Chatwoot: see and reply to all conversations** (`chatwoot.conversation_manage`) if
   agents must not see each other's cases (MOM #1).
4. Save; the role syncs to the Chatwoot custom role.
5. Smoke with a **test** agent login (never the four Proton staff accounts): Conversations shows
   Mine + Unassigned only; Cases page opens on **Mine**; **Unassigned** lists only unassigned
   cases; another agent's case is not reachable by URL.

Rollback: re-tick the previous grants on the role.

## 4. Q6: contest tagging (Chatwoot automation, no code)

**Keywords are not confirmed by Proton yet.** The proposal below uses "contest", "peraduan",
"giveaway"; replace with Proton's list before creating the rule.

1. Create the label `contest` (Settings → Labels) if it does not exist.
2. Settings → Automation → Add automation rule:
   - Name: `Tag contest messages`
   - Event: **Message Created**
   - Conditions: **Message Type** = Incoming; AND **Message Content** contains `contest`;
     OR **Message Content** contains `peraduan`; OR **Message Content** contains `giveaway`
   - Action: **Add a Label** → `contest`
3. Test: send "Saya nak masuk peraduan" from a test WhatsApp number; the conversation gets the
   `contest` label. Send a message without a keyword; no label.

Rollback: disable or delete the rule. Labels already added stay; remove them in bulk from the
conversation list if needed.

## 5. Rehearsal checklist

- Q2: a fresh test agent opens a conversation → contact panel visible, "Previous conversations"
  expanded; close both, reload → they stay closed.
- Q4: fresh test agent → banner "Turn on sound and desktop alerts" → allow → a test WhatsApp
  message plays a beep and shows a desktop notification (tab in background).
- Q10: right-click a conversation → Assign label → type "petaling" → only matching dealers, under
  "Dealers".
- Q1: header shows "Case #n · Open"; "All cases" opens the Cases page.
- Q5: let a test case breach SLA (or use the test console) → email subject starts `[CASE-n]`,
  body has the CRM link.
- Q3: two test contacts with the same phone → note says "same phone number"; same name but
  different phone and plate → no link.

## 6. Rollback

- Env: set the four lines back (or remove them) and recreate the services.
- Image: redeploy the previous Chatwoot tag.
- Each feature is independent; roll back one without the others.

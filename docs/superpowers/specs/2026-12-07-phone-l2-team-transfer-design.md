# Phone L1 → L2 escalation: transfer to a team or a chosen L2 person

**Date:** 2026-12-07 · **Tenant:** Proton (feature is tenant-generic) · **Status:** design, awaiting approval

## Intent and why

Proton runs both customer calls and escalation inside the CRM. An L1 agent on a
live call must be able to hand the caller to L2 without knowing which L2 person
is free, or to a specific L2 specialist when L1 knows who should take it. If L2
cannot take the call right now, the customer must not be stranded, and the case
must reach L2 for a callback.

Today (FIX-15, `features/chat/phone/hold_transfer.py`, fork patch `0069`) an
agent can transfer only to one named colleague, picked from a flat list of every
agent who is online with a registered softphone. There is no notion of L2:
Proton has 9 agents and **zero Chatwoot teams** (checked on the VM, 7 Dec).

## Goals

1. **Transfer to a team.** L1 picks "L2 Support — ring whole team". Every member
   of that Chatwoot team who is online with a registered softphone rings at the
   same time. The first to answer takes the caller; the other legs stop ringing.
2. **Transfer to a chosen team member.** L1 picks one L2 person; only they ring.
3. **Escalate for callback.** A team member who is offline (or not
   softphone-ready) is shown greyed out with an "Escalate for callback" action.
   Nothing rings and L1 keeps the caller. The conversation is assigned to that
   person and tagged for an L2 callback.
4. **No answer → back to L1 (chosen approach A).** When a team or person
   transfer is not answered within the ring timeout, the caller returns to L1
   automatically, and the conversation is assigned for an L2 callback: to the
   team (assignee cleared) for a team transfer, to the person (and team) for a
   person transfer.
5. **Answered → the conversation follows the call.** When an L2 agent answers,
   the conversation is assigned to them (and to the team when it came through
   the team).
6. **Cold and warm** both work for team and person transfers, exactly as today.
7. **SIP-safe caller number.** The caller number is read correctly when the
   carrier's SIP route delivers `From` as a SIP address
   (`sip:+60123456789@host`), so customer recognition, the pop-up card and the
   number shown to L2 keep working on Proton's production SIP trunk.

## Non-goals

- Transfers to numbers outside the CRM (department lines, dealers): not needed
  — L2 works in the CRM.
- An L2 waiting queue with hold and re-ringing (approach B, not chosen).
- Skills-based routing / Twilio TaskRouter.
- Changing the written escalation (PIC/dealer routing, escalation emails,
  ladder).

## Anti-goals (a failure even if it "works")

- A caller left on hold with nobody connected, or dropped, because L2 did not
  answer.
- Two L2 agents both connected to the caller, or one answering into a call
  someone else already took.
- Reusing the existing `escalate` label: it triggers the email escalation flow
  (`agent/app/services/sync.py::maybe_escalate`) and ladder behaviour. The L2
  callback tag must be its own label.
- Any change to behaviour with the new flag off.

## Constraints

- Twilio live-call rules (binding, as in the RFP builds): TwiML is always valid;
  every await on a live-call webhook is bounded and the worst case stays well
  under Twilio's 15 s; background tasks never raise; no PII in logs (mask
  numbers). Signatures for the hold/transfer webhooks keep FIX-15's existing
  rule in `hold_transfer.py::_verified`: base + path **plus** the query string
  (these callback URLs carry `caller_sid` in the query, deliberately signed).
- Builds on FIX-15's conference model and its compare-and-set session store
  (`CallSessionStore`, Firestore transaction in production). Concurrency between
  several ringing legs, the owner pressing Resume, and Twilio callbacks must go
  through that compare-and-set.
- Agent eligibility to ring stays the FIX-15 rule: registered softphone AND
  Chatwoot `online`, minus the asker.
- New behaviour behind a new flag, default off. It requires
  `PHONE_HOLD_TRANSFER_ENABLED` (already `true` on Proton).
- New settings in `platform/config.py` and `deploy/tenants/example.env`, names
  verbatim (repo convention).
- Ring timeout reuses `PHONE_AGENT_RING_TIMEOUT_SECONDS` (default 20 s) for each
  ringing leg.
- Production enters through Proton's carrier via SIP trunking. The flow works
  only when the trunk terminates into Twilio Programmable Voice (BYOC to a
  number or a SIP domain with our voice webhook), not Elastic SIP Trunking to a
  PBX. This is a deployment prerequisite, not code.

## Approaches considered

1. **Ring every eligible team member at once; first answer wins** — *chosen.*
   Matches how the CRM already rings agents on an AI handoff (stage-2 fan-out),
   reuses the FIX-15 transfer path (caller on hold, L1 connected until someone
   answers, warm/cold). Cost: several ringing legs per transfer, so the session
   tracks a set of target legs and resolves "first answer" with the existing
   compare-and-set.
2. **Ring members one by one** (longest idle first, ~15 s each). Simpler state
   and quieter for L2, but with 3 L2 agents the caller waits 45 s+ before going
   back to L1, which defeats the purpose.
3. **Twilio TaskRouter.** Replaces the existing ringing model; new paid product,
   new setup, long rebuild. Too heavy for a transfer button.

**No-answer behaviour:** approach **A** chosen (back to L1 + callback
assignment) over **B** (an L2 hold queue).

## Design (decided parts)

### What "L2" is
A Chatwoot **team**. Proton creates a team "L2 Support" and adds its members
(an operator task in Chatwoot's Teams settings; no code). Any other team works
the same way.

### The transfer panel (fork, extends patch 0069's transfer picker)

```
Transfer call
──────────────────────────────
L2 Support
  ▸ Ring whole team (3 online)
    Aisyah        ● online
    Ravi          ● online
    Mei Ling      ● online
    Daniel        ○ offline   [Escalate for callback]
Other colleagues
    Komang        ● online
    Fauzal        ● online
──────────────────────────────
Mode:  (•) Cold   ( ) Warm
```

- Teams listed are the account's Chatwoot teams that have at least one member.
- Under each team: its members. Online + softphone-ready members can be rung;
  the others show "Escalate for callback".
- "Ring whole team (n online)" is disabled when n is 0 — L1 can still escalate
  to the team for callback.
- "Other colleagues": eligible agents who are in none of the listed teams, as
  today's list.
- The asker never appears.
- While a transfer rings, L1's panel shows who is ringing ("Ringing L2 Support
  (3)…" / "Ringing Ravi…"). On no answer it shows "L2 didn't answer — you're
  back with the caller. Case assigned to L2 for a callback."

### Backend
- `transfer_targets` grows to return teams with members and each member's
  status (`ringable` or `callback_only`), plus the ungrouped colleagues. Teams
  and members come from the Chatwoot API (`/teams`, `/teams/{id}/team_members`),
  cached briefly like presence.
- `transfer` accepts either a target agent or a target team (and the mode). For
  a team it rings every ringable member (one REST client call each, the same
  custom parameters as today plus the team) and stores all target legs in the
  session.
- Answer: the first answering leg wins through compare-and-set; every other
  ringing leg is cancelled (`end_call(ringing=True)`); a late answer from a
  losing leg gets hang-up TwiML. The conversation is assigned to the winner (and
  the team for a team transfer).
- No answer: when every target leg has ended unanswered, the caller is moved
  back into the room with L1 automatically (L1 is still connected in both
  modes), and the callback assignment is applied (goal 4) with the L2-callback
  label and a private note naming who escalated, to whom, and when. If L1 has
  already left, today's apology + end applies, and the callback assignment
  still happens.
- Escalate for callback (no ringing): a new agent action that applies the
  callback assignment, label and note for the chosen person (or team) and
  returns at once. The call itself is untouched.
- SIP caller number: `usable_caller_id` reads the number out of a `sip:` URI's
  user part (`sip:+60123456789@host` → `+60123456789`; national forms go
  through the existing normalisation). A SIP URI with no phone-like user part
  stays "unknown caller".

### Edge rules (settled after the builder check)

- **How L1's panel learns the outcome.** Today the panel keeps hold/transfer
  state only in the browser. Add an agent endpoint returning the session's
  state for the asker's call (`held` / `in_room` / `transferring` with targets /
  `transfer_answered` by whom / `transfer_unanswered` / `ended`). The panel
  polls it every 2 s while a transfer rings or the caller is held, and stops
  otherwise. It uses the same ownership check as hold/resume. No push channel.
- **L1 presses Resume while a transfer rings.** That is L1 cancelling the
  transfer: every ringing leg is cancelled and **no** callback assignment is
  made (L1 is back with the caller and can still press "Escalate for callback").
- **What "nobody answered" means.** Only legs that ended `no-answer`, `busy` or
  `failed` count. Legs we cancelled ourselves (a losing leg after someone
  answered, or a Resume) do not trigger the callback assignment.
- **Some team legs fail to start.** Re-check each member's eligibility at
  transfer time (fresh presence + registered softphone). Ring the survivors; if
  none could be started, return today's 502 and the caller stays with L1.
- **No conversation linked to the call.** Transfers still work as today. The
  assignment, label and note steps are skipped with a log line; "Escalate for
  callback" answers 409 "No conversation is linked to this call". Returning the
  caller to L1 never depends on the conversation.
- **Chatwoot writes are best-effort.** Assignment, label and note failures after
  a successful transfer (or a no-answer) are logged and never fail the call
  action.
- **Who may escalate for callback.** The action takes the asker's `call_sid` and
  uses the same ownership check as hold/resume/transfer (`_authorise`): only the
  agent on that call, during the call.
- **Team-level callback.** "Escalate for callback" is also offered on the team
  row (assigns to the team, assignee cleared), not only per member.

### New settings
- `PHONE_TEAM_TRANSFER_ENABLED` (backend, default `false`): shows teams in the
  picker and enables team transfer and escalate-for-callback.
- `PHONE_L2_CALLBACK_LABEL` (backend, default `l2_callback`): the label applied
  on a callback assignment. Must not be `escalate`.

## Calls made by me (correct me while reading)

- Caller returns to L1 **automatically** on no answer (today the caller just
  stays on hold until L1 presses Resume).
- On no answer for a **team** transfer the conversation goes to the team with
  the assignee cleared, so any L2 member can pick it up; for a **person** it
  goes to that person (and their team).
- A successful transfer **reassigns the conversation** to whoever answered.
  Today's person-to-person transfer does not; with the new flag on it will.
- Escalate for callback has an optional one-line reason typed by L1, written
  into the private note.
- The ring timeout reuses the existing 20 s setting rather than a new one.

## Left to the builder

- Cache duration for team membership; how team data joins presence.
- Exact session-state shape for multiple target legs, as long as it stays
  compatible with sessions written by the current code during a deploy.
- Which Chatwoot calls do the assignment and labelling (existing helpers in
  `features/chat/adapters/chatwoot.py` vs. new ones).
- Panel copy beyond the strings above; translations follow the fork's i18n
  pattern.

## Testing and go-live

- Unit tests: team ring fan-out; first answer wins and the others are cancelled;
  a late answer from a losing leg; Resume racing an answer; all legs unanswered
  → back to L1 + callback assignment; L1 already gone → apology + assignment;
  escalate-for-callback; flag off = unchanged; `sip:` caller numbers.
- Re-test on the production SIP route before customers use it: a test number on
  the same trunk, pointed at the test tenant (or Proton at a quiet hour). Rows:
  known customer calling; transfer to a named agent; to "L2 Support" with one
  and with several answering at once; nobody answering; escalate for callback;
  caller hanging up while on hold during a transfer. Check the logged `From`
  format the carrier sends.
- Deployment prerequisites: the trunk terminates into Twilio Programmable Voice
  with our webhook; the webhook URL on the trunk/number equals
  `TWILIO_WEBHOOK_BASE_URL` (signature check); the "L2 Support" team exists
  with members.

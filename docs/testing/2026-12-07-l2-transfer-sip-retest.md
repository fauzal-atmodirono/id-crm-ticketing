# L1 to L2 team transfer: go-live and SIP re-test

Run this on the production SIP route before customers use team transfer. Use a
test number on the same trunk, pointed at the test tenant (or Proton at a quiet
hour). Two agents plus one L1 agent are needed: L1 (the asker), L2-A and L2-B
(members of "L2 Support").

## Prerequisites (tick all before calling)

- [ ] The trunk terminates into Twilio Programmable Voice with our voice webhook (not Elastic SIP Trunking to a PBX).
- [ ] The webhook URL on the trunk/number equals `TWILIO_WEBHOOK_BASE_URL` (the signature check depends on it).
- [ ] The "L2 Support" team exists in Chatwoot and has members.
- [ ] The CRM image contains fork patch 0106.
- [ ] `PHONE_HOLD_TRANSFER_ENABLED=true` and `PHONE_TEAM_TRANSFER_ENABLED=true` (the second requires the first).
- [ ] `PHONE_L2_CALLBACK_LABEL` is `l2_callback` (default) or another label that is not `escalate`.
- [ ] `PHONE_AGENT_RING_TIMEOUT_SECONDS` is known (default 20). Below, "T" means this value.
- [ ] L2-A and L2-B have a registered softphone and are Online in Chatwoot (eligibility is re-checked at transfer time).

## Re-test rows

Mark each row Pass or Fail. Note the call time so the logs can be found.

| # | Step | Expected result | Pass/Fail |
|---|------|-----------------|-----------|
| 1 | A known customer (existing contact, mobile number) calls over SIP. L1 answers. | Customer name is recognised in the panel. Log shows `phone_caller_lookup_done`. | |
| 2 | L1 holds, then transfers to a named agent (L2-A). L2-A answers. | L2-A is connected to the caller. Conversation is reassigned to L2-A. Log `phone_call_transferred`. | |
| 3 | L1 transfers to "L2 Support"; only L2-A answers. | Both members ring; first answer wins, the other leg is cancelled. Conversation reassigned to L2-A. | |
| 4 | L1 transfers to "L2 Support"; L2-A and L2-B answer at the same moment. | One member gets the caller, the other leg is cancelled and not connected. Conversation is assigned to whoever won. No duplicate or stuck legs. | |
| 5 | L1 transfers to "L2 Support"; nobody answers. | Caller returns to L1 on its own within about T + a few seconds (up to T + 15 s is acceptable, the watchdog). L1's panel says "L2 didn't answer — you're back with the caller. Case assigned to L2 for a callback." Conversation gets label `l2_callback`, a private note, and is assigned to the team with no assignee. Log `phone_transfer_unanswered`. | |
| 5b | Repeat row 5 transferring to a single named agent (a member of a team) who does not answer. | Same return to L1 and the same panel text. Conversation assigned to that person and their first team, with `l2_callback` label and note. | |
| 5c | Repeat row 5 transferring to a colleague who is in no team (listed under "Other colleagues"), who does not answer. | Same return to L1. The panel says exactly "Nobody answered — you're back with the caller." No assignment, label or note is made; the case stays with L1. Log `phone_transfer_no_team_for_callback`. | |
| 5d | Repeat row 5 on a call with no linked conversation. | Same return to L1. The panel says "Nobody answered — you're back with the caller." No assignment is made. Log `phone_transfer_no_conversation_for_callback`. | |
| 6 | L1 transfers to "L2 Support" and presses Resume while it rings. | Every leg is cancelled. L1 is back with the caller. No callback label, note or assignment is made. | |
| 6b | Observe only (it cannot be forced on demand; backend tests cover it): a transfer refused after the caller was put on hold, for example Twilio refusing every ring. | L1 sees an error. The caller is back with L1 (not left on hold music), and the panel shows the call as connected. If the caller could not be moved back, the panel shows the call as held and Resume works. | |
| 7 | L1 uses "Escalate for callback" on an offline L2 member (then on the team row). | Conversation assigned to that member (or to the team, assignee cleared), `l2_callback` label and private note (with L1's reason, if typed). Call without a linked conversation gives 409 "No conversation is linked to this call". | |
| 8 | The customer hangs up while on hold during a transfer. | Ringing legs stop and the session is removed. No callback is created (no label, note or assignment). Log `phone_held_call_caller_ended`. | |
| 8b | L1 has already left (hung up) while L2 rings, and nobody answers. | The caller hears the apology and the call ends. The callback assignment (`l2_callback` label, private note, assignment) is still made. Log `phone_transfer_unanswered`. | |
| 9 | A ringing leg is cut off (Twilio `canceled` or `completed`) with no member returning no-answer, busy or failed. | Caller returns to L1 with no callback assignment. | |
| 10 | Flag check: set `PHONE_TEAM_TRANSFER_ENABLED=false` on the test tenant and open the picker. | Flat list of agents only, as before. | |

## Where to read

The caller's `From` format as the carrier sends it, and the transfer outcome, are
in the backend container logs. Run on the VM (never print env values):

```
docker logs <tenant>-backend 2>&1 | grep -E 'caller_context|phone_caller_|hold_transfer|phone_transfer|phone_call_'
```

Caller numbers are masked in logs (`caller_context.mask`).

How `From` is read:

- `sip:+60...@host` or `sip:0...@host` is read as the number.
- A non-numeric user part, or an extension that is not a mobile number, stays "unknown caller" (row 1 will then not recognise the customer; this points at the carrier's `From` format, not at our code).

Log events (from `hold_transfer.py` and `caller_context.py`):

| Event | Meaning |
|-------|---------|
| `phone_caller_lookup_done` / `phone_caller_lookup_failed` / `phone_caller_lookup_timed_out` | Customer lookup result |
| `phone_call_held`, `phone_call_resumed` | Hold and Resume |
| `phone_call_transfer_ringing` | Legs started ringing |
| `phone_call_transferred` | Someone answered |
| `phone_transfer_leg_unanswered` | One leg ended no-answer, busy or failed |
| `phone_transfer_unanswered` | Nobody answered; caller returned to L1 (a callback is made only for a team-linked target with a linked conversation) |
| `phone_transfer_no_team_for_callback` | Nobody answered a colleague in no team; no callback made |
| `phone_transfer_team_lookup_failed` | The target's team could not be read at transfer time; the transfer still rang, with no callback if nobody answers |
| `phone_transfer_watchdog_expired` | A lost no-answer update was recovered (T + 15 s) |
| `phone_transfer_answer_stale` | A late answer from a losing or cancelled leg, ignored |
| `phone_transfer_ring_failed` | A leg could not be started |
| `phone_transfer_no_conversation_to_assign` / `phone_transfer_no_conversation_for_callback` | No conversation linked to the call; assign steps skipped |
| `phone_transfer_assign_failed`, `phone_transfer_assign_incomplete`, `phone_transfer_label_failed`, `phone_transfer_note_failed` | Best-effort Chatwoot writes that failed (the call itself is unaffected) |
| `phone_transfer_caller_return_failed`, `phone_transfer_caller_rejoin_failed` | Caller could not be returned to L1 |
| `phone_held_call_caller_ended` | Caller hung up while held |
| `phone_transfer_refusal_unhold_failed` / `phone_transfer_refusal_unhold_conflict` | A refused transfer could not put the caller back with L1; the caller stays on hold and Resume works |
| `hold_transfer_webhook_signature_invalid` | Webhook URL does not match `TWILIO_WEBHOOK_BASE_URL` |

If the watchdog fires often, a Twilio status callback is being lost: check the
webhook base URL and that the trunk can reach it.

## Rollback

Set `PHONE_TEAM_TRANSFER_ENABLED=false` in the tenant env and recreate the
backend. The panel falls back to the flat agent list. In-flight team rings are
treated as stale by the old code.

## Deploy (owned by the user, after this plan)

1. Cloud Build rc26 of the Chatwoot image (includes fork patch 0106).
2. Backend and agent image build.
3. Edit `proton.env` (set the flags above).
4. `--recreate` the stack.

# Proposal: Master and child cases

**For:** Proton Customer Care · **From:** Devoteam · **Date:** 11 December 2026 · **Status:** for Proton to accept or change

## The problem

One customer issue often turns into several cases. A customer whose car broke down on the highway may send a WhatsApp, then call, then email. Each contact opens its own case. Different agents may pick them up, reply twice, escalate twice, and the reports count three cases for one breakdown.

The same happens the other way round. One incident, such as a recall question or a system outage, can bring in many customers at once. Each one gets a separate case, with no link between them.

Today the CRM already spots likely duplicates (same phone number or same plate number), flags them as "possible duplicate" and tells the agents involved. But it cannot tie the cases together. That is the gap this proposal closes.

## The proposal

- **One master case is the source of truth.** All work on the issue happens there.
- **Agents link other cases to it as children.** From any case screen, an agent picks "Link to master case" and chooses the master.
- **The master shows its children.** The master case lists every linked child, with its channel and customer. Each child shows a clear banner: "Handled under master case #…", with a link.
- **Replies and escalations happen on the master.** The escalation dialog, the PIC and dealer emails and the case notes all live on the master. Children are not escalated on their own.
- **Closing the master closes the children.** Each child is closed with an internal note: "Closed with master case #…".
- **Children stop SLA reminders.** Once linked, a child no longer triggers SLA alerts or escalation reminders. The master's SLA clock is the one that counts.
- **Reports count the master only (default).** Children are left out of case totals and SLA results, so one issue counts once. *Alternative:* count every case, with a "linked to master" column so the totals can be filtered either way.

## Rules

1. **One level only.** A child cannot have children of its own, and a master cannot become a child.
2. **A case cannot be its own master.**
3. **Unlinking is allowed until the case is closed.** An agent can undo a wrong link; the child then goes back to normal, with its SLA reminders restarted.
4. **Who may link:** any agent who can see both cases. Supervisors can link and unlink any case.
5. **Every link and unlink is recorded** in the case history (who, when).

## What Proton needs to decide

1. **Report counting.** Count the master only (our default), or count every case with a "linked" marker?
2. **What customers on child cases hear.** When the master is closed, should each child customer get (a) nothing, (b) a short closing message ("Your request has been resolved under case #…"), or (c) a copy of the master's final reply? Our default is (b).
3. **Duplicate detection.** Should "possible duplicate" cases show a one-click "Link to master" suggestion? It would always stay a suggestion that an agent confirms, never automatic.
4. **Who may link.** All agents (our default), or supervisors only?
5. **Reopening.** If a child customer writes again after closure, should their case reopen on its own, or reopen the master?

## Effort

About two weeks of build after Proton accepts, followed by a test round on Proton's test cases before go-live.

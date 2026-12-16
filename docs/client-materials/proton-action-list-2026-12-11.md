# What we need from Proton

After the PRONET meeting of 10 Dec 2026. Several features are already built and wait only for your input. Each item below says exactly what to send.

| Item | What we need | Status |
|---|---|---|
| Case ID format | Your pattern, restart rule, starting number | Ready for your input |
| Department and dealer contacts | Two filled-in CSV sheets | Ready for your input |
| Customer-to-dealer mapping | One CSV: phone, plate, dealer | Ready for your input |
| Past cases to import | Case export file, date range, rough count | Ready for your input |
| Reporting requirements | Only changes since the RFP | Nothing unless changed |
| Customer 360 source | System name and a technical contact | Ready for your input |
| AI-filled request forms | This phase or a later one | Ready for your input |
| Contest keywords | List of contest words or phrases | Ready for your input |
| WhatsApp alert templates | Access to your Meta Business account | Ready for your input |

## 1. Case ID format (A19)

**What we need:** Your exact case number pattern. Tell us if the running number restarts every month or every year. If you continue from your old system, tell us the starting number.

**Format:** Our generator supports the 4-digit year, the 2-digit year, the 2-digit month, and a running number with the digits you choose. Example: `PRT-{yy}{mm}-{seq:5}` gives `PRT-2612-00042`.

**Why:** New cases get numbers that look like your own. Email replies still match on our internal case tag, so customers' email threads keep working.

## 2. Department and dealer contacts (A20)

**What we need:** Fill in the two CSV sheets and send them back. Keep the header row. Delete the example row.

**File to fill in:** `escalation-departments.csv`, `escalation-dealers.csv`, with a `README.md` that explains them.
- Departments: a short key, the person in charge, their email, and optionally WhatsApp numbers, CC emails and a manager email for the second-level alert.
- Dealers: a short key, the dealer name, emails, optionally WhatsApp numbers and the PRO-NET region.
- Several values in one cell are separated by `;`. An empty cell keeps the current value. A row never deletes a contact.
- The dealer WhatsApp column holds the dealer CRE's numbers. They get the first WhatsApp alert.

**Why:** The CRM sends each escalation to the right person and dealer.

## 3. Customer-to-dealer mapping (A21)

**What we need:** One CSV with three columns: `phone`, `plate` and `dealer_slug`. Each row links one customer phone number or one vehicle plate to that customer's dealer.

**Format:** `dealer_slug` must match a dealer key from the dealer sheet in item 2.

**Why:** When the AI cannot tell which dealer the customer means, the CRM pre-selects the dealer from this list.

## 4. Past cases to import (A22)

**What we need:** Your past cases in the format below. Please also tell us the date range they cover and roughly how many cases there are.

**Format:** We send the format file with this page. In short:
- One text file, one case per line (JSONL), UTF-8.
- Each case has your own case ID, the opening time, the customer name and phone (plate is optional), the messages, and a status of resolved or open.
- Times include a UTC offset. Attachments are links.

**Why:** Agents can see the full history of returning customers. Imported cases never message customers.

## 5. Reporting requirements (A24)

**What we need:** Nothing new. We are building the reports from the RFP you already sent (sections 4.48 to 4.82, Appendix C1 monthly and C2 weekly). Tell us only if anything has changed since the RFP, or if you have a newer sample report layout.

**Why:** So the reports match what you expect to see.

## 6. Customer 360 source

**What we need:** The name of the system that holds vehicle and service history (for example, your DMS). Also a technical contact for its API.

**Why:** Nothing is built until we know the system.

## 7. AI-filled request forms

**What we need:** Your decision. Is this in this phase or a later one? It is listed as a future phase today.

**Why:** It sets whether we plan the work now.

## 8. Contest keywords

**What we need:** Your list of contest keywords or phrases.

**Why:** Contest tagging is built but switched off. With your list, cases that mention a contest are tagged automatically.

## 9. WhatsApp alert templates

**What we need:** Connect or share access to Proton's own Meta Business account (WhatsApp Business Account). The templates must be registered there, not under ours.

**Why:** Staff alerts by WhatsApp (to the PIC, the dealer, and escalation reminders) need message templates approved by Meta. Until then, every alert the CRM would send by WhatsApp appears as a note on the case, marked as not sent. Nothing reaches a real person by mistake.

---

Send any of these to [Devoteam contact]; each one can arrive on its own.

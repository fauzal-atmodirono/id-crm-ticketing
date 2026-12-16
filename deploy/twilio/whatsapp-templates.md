# WhatsApp templates for system alerts

DRAFT FOR PROTON SIGN-OFF. Do not submit these to Meta until Proton has approved the wording below.

WhatsApp only accepts free text within 24 hours of the recipient's last message to the Proton number. A PIC, dealer or manager rarely writes to that number, so the four system alerts go out as approved templates instead. Create each one in the Twilio Content Template Builder (type: Text, language as listed), submit it for WhatsApp approval, then put the resulting content SIDs (`HX...`) into `WHATSAPP_TEMPLATE_SIDS_JSON`:

```json
{"pic_alert": "HX...", "dealer_alert": "HX...", "sla_alert": "HX...", "agent_unavailable_alert": "HX..."}
```

A key that is missing from the JSON keeps sending free text for that alert. Empty or invalid JSON keeps all four as free text.

All four use the Meta category **Utility**. Each is a transactional notice about an existing case or an agent's status, to someone who already has a working relationship with Proton. None has promotional content, offers or calls to buy. Variables are numbered `{{1}}`, `{{2}}`, and every variable is a single line of at most 1,024 characters.

Privacy: the PIC and dealer templates carry only the case number, category, dealer and CRM link. The customer's phone number and name are never included.

Each template is given in English (`en`) and Bahasa Melayu (`ms`). The system sends one SID per key, so Proton chooses which language to register under each key (or registers one bilingual body with both lines). Proton decides this at sign-off.

## 1. pic_alert  (variable order: case, category, dealer, link)

| Variable | Content |
|---|---|
| {{1}} | Case number |
| {{2}} | Category / department |
| {{3}} | Dealer (or "-") |
| {{4}} | CRM link to the case |

English:
> Proton CRM: case {{1}} has been escalated to you. Category: {{2}}. Dealer: {{3}}. Please review and take action here: {{4}} Thank you.

Bahasa Melayu:
> Proton CRM: kes {{1}} telah dieskalasikan kepada anda. Kategori: {{2}}. Pengedar: {{3}}. Sila semak dan ambil tindakan di sini: {{4}} Terima kasih.

The E1 PIC leg (`notify_targets`) also uses this template, with **no** free-text fallback: without a `pic_alert` SID that leg logs and skips.

## 2. dealer_alert  (variable order: case, category, dealer, link)

**Reserved, not sent yet. Do not submit it to Meta until dealer WhatsApp reminders are built.**

Same variables as pic_alert.

English:
> Proton CRM: case {{1}} needs your attention. Category: {{2}}. Dealer: {{3}}. Please review and respond here: {{4}} Thank you.

Bahasa Melayu:
> Proton CRM: kes {{1}} memerlukan perhatian anda. Kategori: {{2}}. Pengedar: {{3}}. Sila semak dan balas di sini: {{4}} Terima kasih.

## 3. sla_alert  (variable order: case, SLA state, detail)

| Variable | Content |
|---|---|
| {{1}} | Case number |
| {{2}} | SLA state (for example SLA_BREACH_NO_RESPONSE, or TIER-2) |
| {{3}} | One-line detail of the breach |

English:
> Proton CRM service level alert for case {{1}}. Status: {{2}}. Details: {{3}} Please action this case.

Bahasa Melayu:
> Amaran tahap perkhidmatan Proton CRM untuk kes {{1}}. Status: {{2}}. Butiran: {{3}} Sila ambil tindakan ke atas kes ini.

## 4. agent_unavailable_alert  (variable order: summary)

| Variable | Content |
|---|---|
| {{1}} | One-line summary: who has been unavailable and for how long, with open cases when known |

English:
> Proton CRM agent availability alert: {{1}} Please check the agent's status.

Bahasa Melayu:
> Amaran ketersediaan ejen Proton CRM: {{1}} Sila semak status ejen.

## 5. ladder_reminder  (variable order: stage, case, dealer, hours, link)

| Variable | Content |
|---|---|
| {{1}} | Stage label (for example 1ST REMINDER; stays English, it is the SOP's wording) |
| {{2}} | Case number |
| {{3}} | Dealer (or "-") |
| {{4}} | Working hours unanswered (for example 4.5) |
| {{5}} | CRM link to the case |

English:
> Proton CRM {{1}}: case {{2}} escalated to {{3}} has not been answered for {{4}} working hours. Please review and respond here: {{5}} Thank you.

Bahasa Melayu:
> Proton CRM {{1}}: kes {{2}} yang dieskalasikan kepada {{3}} belum dijawab selama {{4}} jam bekerja. Sila semak dan balas di sini: {{5}} Terima kasih.

Sample values for Meta: `1ST REMINDER`, `12345`, `Proton Kuala Lumpur`, `4.5`, `https://crm.example.com/app/accounts/1/conversations/12345`.

## Notes for submission

- Sample values are required by Meta. Use realistic but fake ones (case `12345`, category `Service`, dealer `Proton Kuala Lumpur`, link `https://crm.example.com/app/accounts/1/conversations/12345`).
- Meta rejects a template that starts or ends with a variable, so each body ends with fixed text.
- Approval usually takes minutes to a day. If a template is rejected, change the wording and resubmit; do not widen the variables.
- A failed template send is logged with the Twilio error code and is not retried as free text.

# Escalation routing CSV templates

Fill these in and send them back; we import them into the Escalation Routing
admin (`escalation.manage`). Keep the header row exactly as is, and delete the
fake example row.

## escalation-departments.csv

| Column | Required | Notes |
|---|---|---|
| slug | yes | Department key: lowercase letters, digits, `-` or `_`, no spaces (e.g. `sales`) |
| pic_name | yes | Person in charge |
| pic_email | yes | One valid email |
| whatsapp_numbers | no | International format, e.g. `+60123456789`. Several: separate with `;` |
| cc_emails | no | Several: separate with `;` |
| tier2_email | no | Manager woken when the first alert goes unanswered |

## escalation-dealers.csv

| Column | Required | Notes |
|---|---|---|
| slug | yes | Dealer key, same rules as above |
| name | no | For your own reference; not stored |
| emails | yes | One or more, separated with `;` |
| whatsapp_numbers | no | International format, `;`-separated. These are the dealer CRE's numbers, which get the first WhatsApp alert on the ladder |
| region | no | PRO-NET region the dealer belongs to |

## How the import behaves

- A slug that already exists is updated; a new slug is created. Rows missing
  from the file are never deleted.
- An empty cell keeps the current value; a row never deletes a contact.
- If any row is invalid, nothing is imported and every bad row number is listed
  (row 1 is the header). You can instead choose to import only the valid rows.
- Save as CSV (UTF-8). Excel's "CSV UTF-8" is fine.

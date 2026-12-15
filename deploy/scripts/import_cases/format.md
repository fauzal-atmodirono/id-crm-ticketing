# Historical case export format (for Proton, action A22)

Please send your past cases as one text file in **JSONL**: one JSON object per
line, one case per line, UTF-8, no commas between lines, no surrounding `[ ]`.
Blank lines are ignored.

## Fields

| Field | Required | Notes |
|---|---|---|
| `case_id` | yes | Your own unique id for the case (text). Used to avoid importing the same case twice. |
| `created_at` | yes | When the case was opened. ISO-8601 **with a UTC offset** (see below). |
| `customer.name` | yes | Customer name. |
| `customer.phone` | yes* | International format with `+` and country code, digits only after it, e.g. `+60123456789`. Cases with the same phone are attached to one customer. *At least one of `customer.phone` or `customer.email` is required. |
| `customer.email` | no* | Customer email address (used for email-only cases with no phone). |
| `customer.plate` | no | Vehicle plate number, e.g. `TEST 1234`. |
| `messages` | yes | List, at least one. Oldest first (we sort by `at` anyway). |
| `messages[].at` | yes | When the message was sent. Same timestamp format. |
| `messages[].from` | yes | `customer` or `agent`. |
| `messages[].private` | no | `true` for internal/operator notes and dealer escalation logs (requires `from: "agent"`). Defaults to `false`. |
| `messages[].text` | yes* | Message text. *May be empty only if there are attachments. |
| `messages[].attachments` | no | List of `https://` URLs (see below). |
| `status` | yes | `resolved` or `open`. |
| `agent_email` | no | Email of the agent who handled the case. Kept on the case as a note field; it does not assign the case or notify anyone. |
| `case_ref` | no | Original Proton case reference (e.g. `030626-PROEV-31728`), stored on `custom_attributes.case_ref`. |
| `channel` | no | Original channel name (`Whatsapp`, `Phone Call`, `Email`), stored on `custom_attributes.imported_channel`. |
| `case_type` | no | L1 classification (`Inquiry`, `Complaint`), stored on `custom_attributes.case_type`. |
| `division` | no | L2 classification (`After Sales`, `Apps`, `Charging`, `Others`, `Product`, `Sales`), stored on `custom_attributes.division`. |
| `modified_by` | no | Last modifying operator name, stored on `custom_attributes.imported_modified_by`. |

## Converting from CaseSmart / Carfix Excel exports

If Proton provides the 4-sheet Excel report (`Case List`, `Phone Logs`, `Email Logs`, `Whatsapp Logs`), convert it to validated JSONL first:

```bash
python3 deploy/scripts/import_cases/convert_casesmart_xlsx.py \
  CRMReport_Sample.xlsx -o cases.jsonl
```

The converter normalizes the mixed date formats (`MM/DD/YYYY` on `Case List`/`Phone Logs`, `DD/MM/YYYY` on `Email Logs`/`Whatsapp Logs`) to `+08:00`, normalizes Malaysian `01...` phone numbers to `+60...`, keeps `Phone Logs` and dealer/team `Email Logs` as `private: true` notes, and validates every generated line with `importer.parse_cases`.

## Timestamps

ISO-8601 with an offset, for example `2025-03-01T09:00:00+08:00` or
`2025-03-01T01:00:00Z`. A timestamp without an offset (`2025-03-01 09:00:00`)
is rejected rather than guessed.

## Attachments

Attachments are given as URLs. The importer **does not download or upload
files**: it adds each URL to the end of the message as a line
`Attachment: <url>`, so agents can open the link. The links therefore need to
stay reachable for as long as Proton wants the history to be usable.

## Example (fake data)

```json
{"case_id": "CASE-0001", "created_at": "2025-03-01T09:00:00+08:00", "customer": {"name": "Test Customer", "phone": "+60000000000", "plate": "TEST 1234"}, "messages": [{"at": "2025-03-01T09:00:00+08:00", "from": "customer", "text": "My car will not start.", "attachments": ["https://files.example.com/photo1.jpg"]}, {"at": "2025-03-01T09:07:00+08:00", "from": "agent", "text": "Sorry to hear that. Where is the car now?", "attachments": []}, {"at": "2025-03-01T09:30:00+08:00", "from": "customer", "text": "At home.", "attachments": []}], "status": "resolved", "agent_email": "agent@example.com"}
```

## What the import does and does not do

- It creates one conversation per case, with the original case and message
  times. It **never sends anything to a customer**: cases go into a dedicated
  internal inbox that has no outbound channel.
- A case whose `case_id` was already imported is skipped, so the same file can
  be run again safely.
- A file with any invalid line is not imported at all until the lines are fixed
  (the dry run lists every problem at once).

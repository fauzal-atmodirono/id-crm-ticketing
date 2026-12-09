# Rebuilding the Power BI artefact

> **Status (2026-08-09):** the `.pbix` itself does **not** exist in this repo and
> cannot be produced here — it is a proprietary binary only Power BI Desktop can
> author. What ships instead is `proton-crm.pbids` (the connection, in
> version-controllable JSON) plus the page-by-page spec below, which is the part
> that can be reviewed and diffed.
>
> §4.55 was raised by the client at the 2026-07-28 demo (feedback item 5).
> The live-connection path is the "Proton go-live" section below; where the
> older appendix disagrees with it, the go-live section wins.
>
> **A claim that it is done needs evidence attached**: the file opened, every
> page rendering against a real dataset, refresh succeeding under the service
> account, and a screenshot of each page pasted into this runbook. Until those
> screenshots are here, report it as in progress.

## Proton go-live

**Owner.** The Power BI workspace belongs to Proton, not to Devoteam: a named
Proton owner holds the Pro or PPU licence, publishes the report and owns the
refresh schedule. **Name of the owner: ______ (to be filled before go-live).**
Building the `.pbix` needs Power BI Desktop, which runs on Windows only, so that
person (or a Windows machine Proton nominates) does the build.

**Identity.** The report reads BigQuery as one read-only service account,
`proton-powerbi-reader@lv-playground-genai.iam.gserviceaccount.com`, never as a
person. It holds `roles/bigquery.dataViewer` on dataset `proton_crm` only and
`roles/bigquery.jobUser` on project `lv-playground-genai`. Create it with
`scripts/ops/proton_powerbi_reader_2026-11-24.sh` (run `--dry-run` first, then
`--apply --key-out <path outside the repo>`; `--revoke` removes everything). The
script writes the key file to the path you give and prints only the path and key
id. Hand that file to Proton through their secret channel, then delete your copy.

**Read this before handing over the key.** `dataViewer` is granted on the whole
`proton_crm` dataset, so this identity can read **every table in it, including raw
conversation text with customer personal data**, not only the reporting views.
Treat the key as PII-sensitive. **Rotate it at least every 90 days**: run
`--revoke`, then `--apply` with a new `--key-out`, and give Proton the new file.

**Recommended hardening (needs approval):** create a `proton_crm_reporting`
dataset holding authorized views over `proton_crm`, and grant the reader only on
that dataset. The reader then cannot touch the raw tables. This changes where the
views live, so it needs a decision before it is built.

**Mode and refresh.** **Import**, refreshed 4 times a day, which matches the
backend metrics sync (`METRICS_SYNC_INTERVAL_HOURS`, default 6). The data in the
report is therefore as old as the last refresh at worst; say so on the report's
first page. Set the schedule in Power BI Service under the dataset's Settings,
Scheduled refresh (for example 00:00, 06:00, 12:00, 18:00 Asia/Kuala_Lumpur), and
set the dataset credential there. Try the service-account key first; if the
Service's BigQuery connector does not accept the key, use the Proton-owned Google
identity (OAuth) described in "Sign-in without a key file".

### Build steps (Proton's Windows owner)

1. Open `proton-crm.pbids` in Power BI Desktop. It opens the Navigator on
   `lv-playground-genai` / `proton_crm`.
2. When asked to sign in, choose the Google BigQuery connector's **Service
   Account** option and supply the key file received from Devoteam. Do not sign
   in with anyone's own Google account.
3. Tick the views you need (list below), **Load**, build the pages, publish to
   the Proton workspace, set the refresh schedule, then paste the Secure Embed URL
   into `REPORTS_EMBED_URL` for the tenant (Part 4 below).

### Sign-in without a key file

If Proton's organisation policy forbids service-account keys
(`iam.disableServiceAccountKeyCreation`), the script tells you so and still
creates the grants. Instead, have the Power BI BigQuery connector sign in through
a **Proton-owned** Google identity, such as a dedicated shared mailbox or Cloud
Identity user created for reporting (not a person's own login, so it survives
staff leaving). Grant that identity the same two roles: `roles/bigquery.dataViewer`
on `proton_crm` and `roles/bigquery.jobUser` on the project. Use the connector's
**Organizational account** sign-in with it in Desktop and in the dataset
credentials. Everything else in this section is unchanged.

### The views, and which RFP 4.55 cut each serves

`proton_crm` defines **47 views** in `bigquery_schema.py`: 44 from `view_ddls`
(42 unconditional plus 2 flagged: `v_csat_by_agent` and `v_channel_anomaly_hourly`, which exist
only when `CSAT_BY_AGENT_ENABLED` / `ANOMALY_HOURLY_ENABLED` are on) and 3 from
`ai_cost_view_ddls`. The dataset grant covers all of them, so the reader needs no
change when one is added. The requirement named 19; the real number is 47.

The six 4.55 cuts: channel, division, trend, PIC, reopen rate (CRR), SLA.

| View | 4.55 cut |
|---|---|
| `v_volume_by_month_channel`, `v_resolution_split`, `v_first_response_by_channel`, `v_csat`, `v_nps`, `v_first_response_by_hours_split` | Channel |
| `v_volume_by_division`, `v_volume_by_type_division`, `v_volume_by_type_division_daily`, `v_concern_pivot` (ROLLUP: filter to one grain or subtotals double-count), `v_category_by_vehicle_model`, `v_complaint_type_ranking` | Division |
| `v_volume_daily`, `v_volume_weekly`, `v_case_state_trend`, `v_state_trend`, `v_state_trend_daily`, `v_volume_after_hours`, `v_peak_hours`, `v_channel_anomaly`, `v_channel_anomaly_hourly` (flag) | Trend |
| `v_dept_pic_performance`, `v_tasks_per_agent`, `v_nps_by_agent`, `v_csat_by_agent` (flag), `v_csat_by_resolution` | PIC |
| `v_reopen_rate`, `v_dealer_escalation`, `v_first_response_by_dealer`, `v_dealer_escalation_slowest_cases` | Reopen rate (CRR) |
| `v_sla_achievement`, `v_resolution_sla_buckets`, `v_case_aging`, `v_resolution_time` | SLA |
| `v_case_lifecycle`, `v_volume_by_tag` (double-counts by design; no totals), `v_ai_accuracy`, `v_ai_deflection`, `v_ai_escalation_reasons`, `v_ai_kb_improvement`, `v_ai_resolution`, `v_ai_root_cause`, `v_ai_vs_human`, `v_kb_coverage`, `v_ai_cost`, `v_ai_cost_surface_coverage`, `v_ai_token_usage` | Supporting (no 4.55 cut) |

**Pass test.** The REP rows for 4.55 show today's numbers in Proton's Power BI
after a refresh.

## Quick start

Open `proton-crm.pbids` in Power BI Desktop. It is already pointed at Proton's
dataset (`lv-playground-genai` / `proton_crm`) in **Import** mode; for another
tenant copy the file and change its project and dataset.

**Import means the report is as fresh as its last refresh.** That is why Proton
go-live sets a 4x/day refresh and puts the refresh time on the report. If
freshness matters more than speed, switch the connection to DirectQuery in
Desktop; the views are the same.

## The five cuts §4.55 names, and the views behind each

| Page | Views | Notes |
|---|---|---|
| **By channel** | `v_volume_by_month_channel`, `v_resolution_split`, `v_first_response_by_channel` | |
| **By division** | `v_volume_by_division`, `v_volume_by_type_division`, `v_concern_pivot` | `v_concern_pivot` uses ROLLUP — filter to the grain you want or subtotal rows double-count. |
| **Trend** | `v_volume_daily`, `v_volume_weekly`, `v_case_state_trend`, `v_volume_after_hours` | `v_case_state_trend` is the real case state; `v_state_trend` is Chatwoot's `status`. They are different questions. |
| **By PIC** | `v_dept_pic_performance`, `v_tasks_per_agent`, `v_nps_by_agent` | |
| **CRR / dealer** | `v_dealer_escalation`, `v_first_response_by_dealer`, `v_dealer_escalation_slowest_cases` | **`v_dealer_escalation` keys on `dealer_escalated_at`, not `created_at`** — its monthly total deliberately does not sum to that month's case count. |
| **SLA** | `v_sla_achievement`, `v_resolution_sla_buckets`, `v_case_aging` | |

### Three things that will otherwise be read wrong

1. **`v_volume_by_tag` double-counts by construction.** A case with three
   labels is in three buckets, and a case with no labels is absent. Do not put
   a total on that page.
2. **Every `day` column is bucketed in `REPORTING_TIMEZONE`** (UTC by default).
   If the deck is compiled in MYT, see the timezone section of the main README
   before assuming a discrepancy is a bug.
3. **Blank columns mean "not yet captured", not "zero"** — most P3 case fields
   are agent-entered. `/metrics/*` responses carry a coverage note; put it on
   the slide.

---

# Appendix: the original connection runbook

**Purpose:** Connect Power BI Desktop to the existing BigQuery `conversations` dataset/views,
build a report, publish it to Power BI Service, and wire the embed URL into the Reports nav item.

**Prerequisites:**
- Power BI Desktop installed (free, Windows/macOS via Parallels or use Power BI web for macOS)
- Power BI Pro or Premium Per User license (for publishing + embed)
- The `proton-powerbi-reader` service-account JSON key (`roles/bigquery.dataViewer` on the dataset, `roles/bigquery.jobUser` on the project), received from Devoteam
- BigQuery project id + dataset name (from `settings.bigquery_project_id` / `settings.bigquery_dataset`)
- Phase-0 nav menu deployed (the Reports item at `PROTON_BACKEND_URL/apps/reports` must exist)

---

## Part 1 — Connect Power BI Desktop to BigQuery

### Step 1: Install the BigQuery connector

1. Open Power BI Desktop → **Get Data** (Home ribbon) → **More…**
2. Search for **Google BigQuery** → select it → **Connect**.
3. On first use, you may be prompted to install the connector. Accept and restart Power BI Desktop.

### Step 2: Authenticate with the reader service account

1. In the BigQuery connector dialog, select **Sign in**.
2. Choose **Service Account** authentication.
3. Upload the JSON key file for `proton-powerbi-reader` (see "Proton go-live").
   It has read-only access to `proton_crm` and nothing else. Do not use any
   individual's Google account.
4. Click **Connect**.

### Step 3: Navigate to the dataset

1. In the Navigator, expand: `<bigquery_project_id>` → `<bigquery_dataset>`.
2. Select the following views (tick the checkboxes):

   | View | Purpose |
   |---|---|
   | `v_volume_by_month_channel` | Monthly volume by channel |
   | `v_volume_daily` | Daily trend |
   | `v_volume_weekly` | Weekly trend |
   | `v_volume_by_division` | Division breakdown |
   | `v_resolution_split` | Bot vs agent closure |
   | `v_resolution_time` | Resolution time p50/p90 |
   | `v_dept_pic_performance` | Dept / PIC case counts + response |
   | `v_sla_achievement` | SLA achievement rate |
   | `v_reopen_rate` | CRR by dealer / dept / PIC |
   | `v_nps` | NPS by channel |
   | `v_nps_by_agent` | NPS by agent |
   | `v_csat` | CSAT by channel |
   | `v_channel_anomaly` | Volume anomaly baseline |
   | `v_peak_hours` | Peak complaint hours heatmap |
   | `v_complaint_type_ranking` | Complaint-type ranking |
   | `v_tasks_per_agent` | Tasks per agent + avg response |
   | `v_first_response_by_channel` | First-response time by channel |
   | `v_case_lifecycle` | Case lifecycle rows |
   | `v_state_trend` | Status trend by month |

3. Click **Load** (not Transform — the views are already clean).

### Step 4: Choose the mode

Proton go-live uses **Import** with a 4x/day scheduled refresh (Step 6). Choose
DirectQuery instead only if live data matters more than report speed.

---

## Part 2 — Build the report

### Recommended page layout

| Page | Visuals | Primary view(s) |
|---|---|---|
| **Overview** | Volume line (monthly), channel donut, division bar | `v_volume_by_month_channel`, `v_volume_by_division` |
| **Agent Performance** | Table (dept/PIC), bar (avg response), bar (tasks/agent) | `v_dept_pic_performance`, `v_tasks_per_agent` |
| **SLA & Quality** | KPI (SLA rate), gauge (CSAT), NPS score | `v_sla_achievement`, `v_csat`, `v_nps` |
| **CRR** | Bar chart by dealer, by dept, by PIC | `v_reopen_rate` |
| **Complaint Types** | Bar ranking (category), heatmap (peak hours) | `v_complaint_type_ranking`, `v_peak_hours` |
| **Response Time** | Line (first-response by channel), scatter lifecycle | `v_first_response_by_channel`, `v_case_lifecycle` |
| **Trends** | Line state trend, anomaly table | `v_state_trend`, `v_channel_anomaly` |

### Slicers to add on every page

- Month slicer (from `v_volume_by_month_channel.month`)
- Channel slicer (from any view `.channel`)
- Division slicer (from `v_volume_by_division.division`)

---

## Part 3 — Publish to Power BI Service

### Step 5: Save and publish

1. **File** → **Save** → name the file `proton-crm-reporting.pbix`.
2. **Home** → **Publish** → select your Power BI workspace (e.g. `Proton CRM`).
3. Wait for upload to complete. Power BI will open a browser link to the report.

### Step 6: Configure scheduled refresh

Import mode needs a schedule.
1. In Power BI Service, go to **Datasets** and find `proton-crm-reporting`.
2. **Settings** then **Scheduled refresh**: set the credential (try the
   service-account key; if the Service's BigQuery connector does not accept it, use
   the Proton-owned Google identity per "Sign-in without a key file"), and add four refresh times a day to match the backend metrics
   sync (default every 6 hours).
3. If the dataset used DirectQuery, skip this step.

### Step 7: Get the embed URL

1. In Power BI Service, open the published report.
2. **File** → **Embed report** → **Website or portal**.
3. Copy the **Secure Embed URL** (format: `https://app.powerbi.com/reportEmbed?reportId=<uuid>&autoAuth=true&ctid=<tenant>`).
4. Keep this URL — it goes into the `REPORTS_EMBED_URL` env var in the next step.

---

## Part 4 — Wire into the Reports nav item (Phase-0 iframe host)

### Step 8: Set `REPORTS_EMBED_URL` per tenant

In `id-crm-ticketing/tenants/<tenant>.env` (e.g. `proton.env`), add:

```env
# Power BI embed URL for the Reports nav item (from Power BI Service → Embed → Website)
REPORTS_EMBED_URL=https://app.powerbi.com/reportEmbed?reportId=<uuid>&autoAuth=true&ctid=<tenant>
```

The Phase-0 iframe host route at `PROTON_BACKEND_URL/apps/reports` reads this env var and
renders `<iframe src="${REPORTS_EMBED_URL}" ... />`. The Chatwoot nav item for **Reports**
already points at that route via `PROTON_BACKEND_URL`.

### Step 9: Verify the embed

1. Open the Chatwoot UI for the tenant.
2. Click **Reports** in the left nav.
3. The Power BI report iframe should load within ~3 s.
4. Confirm slicers and all 7 pages are navigable inside the iframe.

If the iframe shows a blank page or an error, check:
- `REPORTS_EMBED_URL` is set correctly in the tenant env.
- The Power BI workspace allows embedding (Admin Portal → Tenant settings → **Embed codes**).
- The Chatwoot origin is listed in the Power BI allowed domains if org policies restrict embedding.

---

## Looker Studio alternative

If Power BI licensing is not available, the same BigQuery views work with **Looker Studio**
(free, browser-based). Connect via **BigQuery** connector → same view list → build charts.
Share the Looker Studio report URL as `REPORTS_EMBED_URL`. Looker Studio reports embed
cleanly in iframes without additional licensing.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| "Access denied" on BQ connector | Reader lacks `bigquery.dataViewer` on `proton_crm` or `bigquery.jobUser` on the project | Re-run the reader script with `--apply` (safe to repeat) |
| View returns 0 rows | Sync job hasn't run yet | Trigger `POST /metrics/sync` or wait for scheduler |
| `v_reopen_rate` shows all `reopen_count = NULL` | No integration writing `additional_attributes.reopen_count` | Verify the write-back payload includes the field; see mapping.py `_chatwoot_reopen_count` |
| `dealer` column shows `Unknown` everywhere | No `dealer_<slug>` labels on conversations | Ensure ChatwootAdapter writes `dealer_<slug>` labels at classification time |
| iframe shows blank in Chatwoot | `REPORTS_EMBED_URL` not set or misconfigured | Check tenant `.env` and restart container |

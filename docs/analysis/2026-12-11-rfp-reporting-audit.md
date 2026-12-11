# RFP 2026_028 reporting audit (11 Dec 2026)

Every reporting requirement Proton sent in the RFP (4.48–4.82), plus every element of
Appendix C1 (monthly report) and C2 (weekly report), against the code on `dec-next`
(11 Dec). It replaces the reporting section of the August gap analysis
(`2026-08-08-rfp-2026_028-gap-analysis.md` §4.6).

**Rule:** MET = a view or store computes it **and** a CRM page or report endpoint returns
it. "MET (API)" = an endpoint returns it but no page draws it. A chart no page draws is
PARTIAL.

| Status | Total | RFP rows | C1 | C2 |
|---|---|---|---|---|
| MET | 25 (6 API-only) | 19 | 5 | 1 |
| PARTIAL | 56 | 26 | 20 | 10 |
| GAP | 6 | 1 | 5 | 0 |

Not checked: proton's live env values (tenant env not read); the sample `.pptx` decks
(elements come from the C1/C2 PDFs).

## The 10 gaps that matter most

1. **Handle time (AHT) is stored nowhere**: 4.69①, C1 AHT trend, C1 summary rows 5 and 12. Needs talk time on `call_queue_visits`.
2. **Reopen rate always reads 0 %**: `agent/app/services/sync.py:194` writes `reopen_count` into custom_attributes; `metrics/mapping.py:446` reads additional_attributes. Breaks 4.60, CRR in 4.55, AI accuracy (4.56⑤). **A bug, not a missing feature.**
3. **Temp-closed is never written and "escalated to HQ" is not modelled** (4.77, C1 Temp Close, C1 Escalated to HQ). `v_case_state_trend` has no endpoint; the UI state-trend chart overwrites per-division rows (patch 0020:695).
4. **2-hour first-response per dealer/department (4.59) measures the wrong thing**: the customer's first reply (often the bot). `escalation_notified_at` / `escalation_replied_at` exist as attributes but never reach BigQuery.
5. **Calls handled by a human are never surveyed** (`bridge.py:2388`), so 4.63/4.72 have no phone agent rating.
6. **Call records lack working-hours flag, RSA-line flag, misdial**: blocks C1 incoming calls (WH/non-WH), AQT, abandon in WH, RSA call analysis.
7. **Most report pages are all-time with no filters (4.81)**, although the backend accepts from/to and agent/team/channel/dealer filters. Data is a 6-hour batch.
8. **No division × concern × vehicle-model pivot by date**: blocks C1 Inquiry/Complaint/Feedback tables and trends, C2 pivots. `v_concern_pivot` has no model column and no endpoint.
9. **No monthly report or scorecard**: weekly cron only (4.78); CSV exports have no period (4.82); `/metrics/control-items` returns `no_data` for all 14 rows and its rows don't match C1's summary.
10. **No login/logout or working-day history (4.73); no ACW report over a date range (4.69②).**

Also: complaint ranking and peak hours count every case type (4.70); hourly anomaly is API-only and nothing emits its alert (4.79); no Power BI `.pbix`; the Agents page still shows a stale "call-centre metrics not built" placeholder; `example.env:613` ships `RESOLUTION_SLA_TARGETS_JSON=` blank — if proton copied it, every SLA bucket label is NULL (**check proton's value**).

## Every row

Path shorthand (backend under `backend/apps/backend/src/chatbot/features/`): BQ `metrics/bigquery_schema.py`, MAP `metrics/mapping.py`, IR `metrics/insights_router.py`, QAD `metrics/query_adapter.py`, ER `metrics/export_router.py`, SCH `metrics/scheduler.py`, CI `metrics/control_items.py`, CQ `chat/phone/call_queue.py`, ACW `routing/acw.py`, WF `routing/workforce_router.py`, AGS `agent/app/services/sync.py`, P00xx = fork patch.

### RFP rows

| ID | Ask | Status | Evidence / what's missing | Build |
|---|---|---|---|---|
| 4.48 | Built-in reports or Power BI | PARTIAL | Pages exist; Power BI = `.pbids` + runbook, no `.pbix` | Child rows; Proton builds `.pbix` |
| 4.49 | Channel source by case | MET | BQ:331 monthly chart; BQ:649/670 → `/metrics/volume-by-type`, Weekly "Channel mix" | Channel × type matrix (UI) |
| 4.50 | By division | MET | BQ:649, Weekly "By case type & division" | — |
| 4.51 | Daily/weekly/monthly trend | PARTIAL | API granularity on 3 endpoints; UI only monthly channel chart + weekly delta | Trend card with granularity switch |
| 4.52 | After-hours volume | MET (API) | `v_volume_after_hours` via `/metrics/after-hours` | UI page |
| 4.53 | Response, business vs non-business hours | MET (API) | `v_first_response_by_hours_split`, month grain | UI; day grain |
| 4.54 | SLA respecting operating hours | MET | working-minute buckets `v_resolution_sla_buckets` | No holidays; `v_sla_achievement` is wall-clock |
| 4.55 | Power BI on 6 cuts | PARTIAL | views exist, no `.pbix`, CRR broken | `.pbix`; fix CRR |
| 4.56-1 | AI resolution | MET | `v_ai_resolution` | — |
| 4.56-2 | AI vs human | MET | `v_ai_vs_human` | Relabel old "Bot vs Agent" split (means resolved vs unresolved) |
| 4.56-3 | AI satisfaction | MET | `v_csat_by_resolution` | Per case, not per answer |
| 4.56-4 | AI escalation reasons | PARTIAL | reason shown = subcategory; model's handoff reason stays in `ai_actions` | Export `ai_actions` reasons |
| 4.56-5 | AI accuracy | PARTIAL | needs `reopen_count` (broken); no draft acceptance | Fix reopen; capture draft acceptance |
| 4.56-6 | AI deflection | MET | `v_ai_deflection` | — |
| 4.56-7 | AI root cause | PARTIAL | week-over-week volume proxy, no complaint filter | Complaint-only view |
| 4.56-8 | KB improvement | PARTIAL | `v_ai_kb_improvement`; no agent search log | Log KB searches; join FAQs |
| 4.57 | Departments & PIC | MET | `v_dept_pic_performance` → Departments/Weekly | UI all-time |
| 4.58 | Distribution by dealer/dept/PIC | MET | as 4.57 + `v_dealer_escalation` | No per-dealer resolution rate |
| 4.59 | 2-hr first response, resolution, ranking | PARTIAL | `v_first_response_by_dealer` warehouse-only, wrong measure, not ranked | Escalation→reply ≤2 WH view, endpoint, ranked UI |
| 4.60 | Reopen rate (CRR) | PARTIAL | writer/reader attribute mismatch → always 0 | Fix MAP; backfill |
| 4.61 | Case aging | MET | `v_case_aging` → WIP section, Per-Case aging | — |
| 4.62 | Weekly WIP | PARTIAL | Per-Case table lacks delay reason, action taken, next action | Add columns |
| 4.63 | Call-centre KPIs + NPS Call/WA | PARTIAL | `/metrics/callcenter` + queue block; phone survey AI-only | Post-handoff phone survey |
| 4.64 | Call-centre KPI reports | PARTIAL | Call Queue card; stale placeholder; no AHT/ACW | Remove placeholder; 4.69 |
| 4.65 | SLA response achievement | PARTIAL | `v_sla_achievement` measures resolution, not response | Per-channel response attainment |
| 4.66 | Abandon rate | MET | queue abandoned count, "Abandoned in queue" | Needs `PHONE_QUEUE_ENABLED`; fixed 30-day window |
| 4.67 | Tasks per agent + response time | MET | `v_tasks_per_agent` | Ids not names; all-time |
| 4.68 | First response & closure by channel | MET | BQ:535, BQ:427 | Bot-reply caveat |
| 4.69-1 | AHT | GAP | no talk time stored | Capture |
| 4.69-2 | ACW | PARTIAL | ACW state exists; today's minutes only | Range endpoint + UI |
| 4.69-3 | Resolution distribution in day bands | PARTIAL | histogram uses minutes/hours | Re-bucket same day / 1–2 / 3–5 / 5+ |
| 4.70 | Complaint ranking + peak hours | PARTIAL | no case_type filter, no date | Filter to complaints; add day |
| 4.71 | NPS for agent | MET | `v_nps_by_agent` | No phone human calls; ids |
| 4.72 | Agent rating Call & WA | PARTIAL | WA works; phone AI-only; `v_csat_by_agent` no endpoint/UI | Phone survey; endpoint + UI |
| 4.73 | Working days, login/logout, availability | PARTIAL | Workforce today only | Login/logout capture; history |
| 4.74 | Lifecycle, anomaly, tag, auto email | PARTIAL | lifecycle MET; anomaly daily; tag API-only; weekly email only | See 4.78–4.80 |
| 4.75 | Lifecycle tracking | MET | `v_case_lifecycle` + status audit | — |
| 4.76 | Creation→closing distribution | MET | histogram | — |
| 4.77 | Escalation/WIP/temp-closed/closed trend | PARTIAL | `v_case_state_trend` no endpoint/UI; TEMP_CLOSED never written; no "hq"; chart overwrite bug | Writer, endpoint, UI, fix |
| 4.78 | Export + automatic dispatch | PARTIAL | weekly PDF/XLSX + weekly cron; no monthly | Monthly bundle + cron |
| 4.79 | Real-time configurable anomaly | PARTIAL | daily page; hourly API-only, flag off; no alert emitter; env thresholds | Hourly tile, emitter, admin thresholds |
| 4.80 | Report by tag | MET | Chatwoot label reports + `/metrics/by-tag` | Exact label, not keyword |
| 4.81 | Date range + agent/team/channel filters | PARTIAL | backend supports; UI passes no period, no filter controls | Shared period + filter bar |
| 4.82 | CSV/XLS/PDF exports | PARTIAL | CSV on 5 routes, no period, no buttons; weekly PDF/XLSX | Period-aware export everywhere |

### C1 — Monthly report

| Element | Status | Evidence / missing | Build |
|---|---|---|---|
| C1-1 Channel analysis summary | MET (API) | volume-by-type with period; UI week only | Month picker |
| C1-2 Channel × type matrix | PARTIAL | data has both dimensions | UI pivot |
| C1-3 Incoming calls (WH/non-WH, % in 20 s) | PARTIAL | queue KPIs; no WH split | WH aggregation; table |
| C1-4 AQT trend | PARTIAL | avg queue seconds daily; no WH, no misdial, no chart | WH split, misdial, chart |
| C1-5 AHT trend | GAP | nothing stored | Capture |
| C1-6 Inquiry/Complaint/Feedback trends | PARTIAL | division × type × month; no model | Division × type × model view; chart |
| C1-7 Inquiry/Complaint/Feedback analysis tables | PARTIAL | `v_concern_pivot` no model/endpoint/UI | Pivot view, endpoint, nested table |
| C1-8 Escalated to dealers / HQ / N/A | PARTIAL | HQ unmodelled | Map HQ; 3-way view |
| C1-9 Dealer complaint escalation trend | PARTIAL | no case_type; all-time | Case_type + period; chart |
| C1-10 Dealer turnaround + slowest with reasons | PARTIAL | no delay_reason; no period | Add reason + day |
| C1-11 WIP cases with delay reason | PARTIAL | all columns except reason; week-scoped | Reason column; cut-off date |
| C1-12 Temp close cases | GAP | TEMP_CLOSED never written | Writer, list, count |
| C1-13 RSA call analysis | GAP | no RSA flag on calls | `is_rsa` capture |
| C1-14 RSA case table | PARTIAL | fields captured, no date filter | From/to filter |
| C1-S1 Total incoming contact | MET (API) | volume endpoints | — |
| C1-S2 Cases per channel | MET (API) | channel rows | "HQ" source unmodelled |
| C1-S3 QA calls vs 85 % | PARTIAL | QA label API; no scoring UI | Scoring form, tile |
| C1-S4 Call response < 20 s | PARTIAL | queue average wait | Misdial; AI-answered definition |
| C1-S5 AHT < 5 min | GAP | — | Capture |
| C1-S6 WhatsApp response < 4 min | PARTIAL | average incl. bot; no attainment | Human-reply capture; attainment |
| C1-S7 Complaint resolution buckets | MET | `v_resolution_sla_buckets` | Blank-env trap |
| C1-S8 % resolved within target | PARTIAL | counts only | UI percentage |
| C1-S9 WIP count | MET | `v_case_aging` | — |
| C1-S10 Abandon in WH < 5 % | PARTIAL | no WH split | WH aggregation |
| C1-S11 RSA arrival < 60 min | PARTIAL | timestamps captured, nothing computes | Aggregate |
| C1-S12 RSA AHT < 10 min | GAP | — | Capture |
| C1-S13 Social media < 2 WH | PARTIAL | month grain API-only | Attainment view |
| C1-S14 Email < 2 WD | PARTIAL | as S13 | as S13 |
| C1-S15 Month + YTD scorecard | PARTIAL | control-items has no actuals; rows differ; stale rows | Redefine rows, actuals, UI |
| C1-16 Key issues/suggestions | PARTIAL | "Recurring Issues"; narrative human-written | Optional AI draft |

### C2 — Weekly report

| Element | Status | Evidence / missing | Build |
|---|---|---|---|
| C2-1 Inquiries by channel (4-week, WoW %, share) | PARTIAL | one week, all types | 4-week chart, inquiries only |
| C2-2 Inquiries by division | PARTIAL | API has both weeks; UI total delta only | UI |
| C2-3 Inquiry concern × model pivot | PARTIAL | no view | Pivot view |
| C2-4 RSA weekly list | PARTIAL | no week filter | Date filter |
| C2-5 Complaint key highlights | MET (API) | weekly type × division; YTD via API | YTD block in UI |
| C2-6 Complaint trend by division | PARTIAL | rows exist; no charts | UI |
| C2-7 Complaint by channel | PARTIAL | as C2-6 | UI |
| C2-8 Complaint concern × model pivot | PARTIAL | no view | Pivot view |
| C2-9 Resolution lead time (working days) by division | PARTIAL | working minutes stored; view is calendar time | Working-day view; chart |
| C2-10 Outstanding by aging × division | PARTIAL | flat list only | UI chart |
| C2-11 Weekly WIP complaint list | PARTIAL | missing channel, customer, model, action taken, next action | UI columns |

## Data not captured today

| Data | Where it would be written |
|---|---|
| Talk/handle time | dial-status `DialCallDuration` + conference caller-status → `call_queue_visits` |
| Misdial disposition | softphone call-state / call-end prompt → call row |
| RSA-line flag | queue entry + IVR RSA dial |
| Temp-closed state | fork action writing `case_state=TEMP_CLOSED` (router maps only OPEN/WIP/SOLVED) |
| Login/logout | fork Devise hook → presence store |
| Post-handoff phone survey | caller-status / `<Dial action>` callback → nps/csat labels |
| First human reply after handoff | agent webhook stamping `handoff_at`, `first_human_reply_at` → MAP + BQ |
| AI draft acceptance | `ai_actions`, exported |
| Agent KB search log | copilot/KB search → BQ table |

Captured but not reaching reports: `reopen_count` (wrong attribute bag — fix MAP:446 + backfill); `escalation_notified_at`/`escalation_replied_at`/`escalation_notified_targets` (unmapped); `ai_actions` handoff reason; queue `entered_at` vs business hours (aggregation only); RSA timestamps (no computation); QA rubric (no UI); case fields (need `CASE_FIELDS_ENABLED` and agents filling them).

## Kind of work

- **UI over existing endpoints:** period + filter bar on every report page (4.81); trend charts (4.51, C2-1/2/6/7, C1-1/S15 month/YTD); channel × type matrix; pages for after-hours, by-tag, hourly anomaly, abandoned calls; day bands, % within target, aging × division; per-case columns (4.62, C1-11, C2-11); RSA date filter; CSV buttons; clean-ups (stale placeholder, agent names, state-trend overwrite, "Bot vs Agent" label).
- **New views/endpoints/jobs over data already held:** concern × model pivot; complaint-only ranking and peak hours; dealer case_type + delay reason; complaint root cause; working-day lead time; per-channel response attainment; endpoints for warehouse-only views (`v_case_state_trend`, `v_first_response_by_dealer`, `v_csat_by_agent`, `v_call_qa`, `v_concern_pivot`); queue WH split and monthly AQT; RSA arrival KPI; ACW range report; control-items actuals aligned to C1; monthly bundle + cron; generic export; anomaly alert emitter.
- **New data capture first:** AHT/talk time; misdial; RSA-line flag; temp-closed; HQ escalation; reopen mapper fix; escalation reply timestamps in BQ; post-handoff phone survey; human first reply after handoff; login/logout; AI handoff reason + draft acceptance; KB search log.

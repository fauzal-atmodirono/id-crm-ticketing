from __future__ import annotations

from functools import cache
from typing import Literal

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings, loaded from environment variables and .env file."""

    # Provider configuration
    crm_provider: Literal["chatwoot", "zendesk"] = "chatwoot"
    voice_provider: Literal["mock", "gcp"] = "mock"
    knowledge_provider: Literal["mock", "zendesk", "vertex_search"] = "mock"
    session_store: Literal["memory", "firestore"] = "memory"

    # Server settings
    port: int = 8000
    host: str = "127.0.0.1"
    debug: bool = True

    # GCP / Vertex AI settings
    google_genai_use_vertexai: bool = False
    vertex_project_id: str | None = None
    vertex_location: str = "us-central1"
    gemini_model: str = "gemini-4-hydrogen"
    # On a handoff, return the model's own reply alongside the handoff signal
    # (default false: the reply is suppressed and the agent posts the tenant's
    # fixed handoff message). The agent sends this reply to the customer instead
    # of the fixed message when present, so the acknowledgement names what was
    # reported ("the warning light has been reported...").
    handoff_return_ai_reply: bool = False

    # Vertex AI Search settings
    vertex_search_project_id: str = ""
    vertex_search_location: str = "global"
    vertex_search_data_store_id: str = "proton-kb"
    vertex_search_engine_id: str = "proton-kb-engine"

    # Zendesk credentials
    zendesk_subdomain: str = "your-zendesk-subdomain"
    zendesk_email: str = ""
    zendesk_app_id: str = ""
    zendesk_key_id: str = ""
    zendesk_secret_key: str = ""
    zendesk_api_token: str = ""

    # Per-customer identity for tickets on a SHARED Zendesk instance. The
    # domain is used to synthesize the requester email for session-scoped
    # pseudo-users; the name prefix labels the auto-created end-user; the tag
    # (when set) is applied to every ticket so Zendesk triggers can route
    # webhooks back to the correct backend. Override all three per fork so
    # Proton and Wah Chan tickets/end-users stay distinguishable in one tenant.
    zendesk_requester_domain: str = "proton.devoteam.example"
    zendesk_customer_name_prefix: str = "Proton AI Customer"
    zendesk_ticket_tag: str = ""

    # Sunshine Conversations webhook integration secret (used to HMAC-verify
    # inbound /webhooks/sunshine requests). Configured in the Sunshine
    # Conversations dashboard alongside the webhook URL.
    sunshine_webhook_secret: str = ""

    # Secret used to verify webhook calls from Zendesk Support (for standard ticket comment syncing)
    zendesk_support_webhook_secret: str = ""

    # Secret used to verify webhook calls for SLA escalation notifications
    sla_webhook_secret: str = ""

    # --- SLA-timer escalation engine (Chatwoot has no native SLA engine) ---
    # Master switch: when False (default) the in-app SLA scan scheduler is NOT
    # started, so nothing runs unless a deployment explicitly opts in.
    sla_engine_enabled: bool = False
    # First-response SLA: an OPEN conversation with no agent reply older than this
    # many hours fires an SLA_BREACH_NO_RESPONSE audit transition.
    sla_response_hours: int = 8
    # Resolution SLA: a non-resolved conversation older than this many hours fires
    # an SLA_BREACH_UNRESOLVED transition. A per-conversation sla_<int> label /
    # custom attribute (minutes) overrides this default when present.
    sla_resolution_hours: int = 48
    # How often (minutes) the SLA scan job scans Chatwoot conversations.
    sla_scan_interval_minutes: int = 15
    # Optional PIC WhatsApp number (E.164, e.g. "+60123456789") alerted via Twilio
    # on each breach. Empty (default) records the audit transition only, no alert.
    sla_pic_whatsapp: str = ""
    # Per-channel first-response (ack) SLA overrides, in MINUTES, as a JSON
    # object keyed by short channel name, e.g.
    # {"whatsapp": 2, "call": 0.333, "facebook": 120, "instagram": 120, "email": 240}.
    # Empty → the global sla_response_hours applies to every channel.
    sla_ack_minutes_by_channel_json: str = ""
    # P1: measure every SLA threshold on the inbox's configured business hours
    # instead of the wall clock. With this ON, a target of "2 hours" means 2
    # WORKING hours -- a case arriving 18:00 Friday breaches on Monday morning,
    # not at 20:00 Friday. Existing configured targets do NOT need changing;
    # they were always intended as working-hours targets.
    #
    # Default False, and with it off the arithmetic is byte-identical to the
    # pre-P1 engine (asserted in test_sla_clock.py). This engine drives live
    # breach alerts on a production tenant, so the dark path is load-bearing.
    # Per-inbox override: SlaPolicyRepository.resolve().working_hours_enabled.
    sla_working_hours_enabled: bool = False
    # The SAME env var the agent reads (both services load the tenant env file,
    # deploy/docker-compose.tenant.yml). The metrics sync reads it to know
    # whether a missing per-target reply stamp means "did not answer" (agent
    # stamps replies) or "nobody is recording replies" (Task 28 fix 1).
    escalation_reply_linking_enabled: bool = False
    # Task 28: the response ranking shows a row measured on fewer replies than
    # this, but ranks it after every qualifying row (and flags `low_sample`), so
    # a 1-of-1 never outranks a 38-of-40. Same idea as csat_ranking_min_samples.
    escalation_ranking_min_measured: int = 5
    # Let an explicit ACKNOWLEDGED audit transition (recorded by the escalation
    # reply linker via POST /escalation/acknowledge) satisfy the first-response
    # SLA, so "acknowledge the customer" and "update the customer" are two
    # measurable events rather than one. Default False = first-agent-reply is
    # the only signal, exactly as before. Can only ever suppress an ack breach.
    sla_acknowledgement_enabled: bool = False
    # P2: the customer acknowledgement posted into the conversation thread when
    # an escalation happens on a non-Email channel. Blank (the default) means
    # no chat ack is posted -- an operator emptying it is opting out, not
    # asking for an empty message at the customer.
    escalation_ack_chat_template: str = ""
    # Inboxes the SLA engine scans. Empty (default) = the single
    # chatwoot_inbox_id, preserving pre-existing behavior exactly. A
    # comma-separated list scans each. "*" scans every inbox in the account
    # -- needed for the email escalation timers, since the Email inbox is
    # normally not chatwoot_inbox_id.
    sla_inbox_ids: str = ""
    # SLA breach/reminder delivery beyond the WhatsApp ping. Email goes to
    # the department PIC group resolved from the conversation's dept_<slug>
    # label; the note is a private message on the conversation itself. Both
    # default False so an unconfigured deployment keeps today's behaviour
    # (WhatsApp-only, or nothing if sla_pic_whatsapp is also empty).
    sla_alert_email_enabled: bool = False
    sla_alert_note_enabled: bool = False
    # SLA and tier-2 alert emails lead the subject with [CASE-n] (so a reply
    # links to the case) and add the CRM link when crm_public_url is set
    # (MOM 10 Dec #16). Default False = today's subject and body exactly.
    sla_alert_case_link_enabled: bool = False

    # --- Task Timers & Agent Reminders (Phase 6) ---
    # How many minutes before SLA breach the My-Tasks app shows a warning colour
    # and triggers a desktop notification.
    tasks_reminder_warning_minutes: int = 60
    # When True, the SLA scan job sends a reminder to the global PIC WhatsApp
    # (`sla_pic_whatsapp`) when a conversation is within tasks_reminder_warning_minutes
    # of breach; per-agent routing is deferred. Default False keeps the existing behaviour.
    tasks_reminder_whatsapp_enabled: bool = False
    # API key that gates GET /tasks/mine (which returns customer PII — task subjects
    # are customer names). An empty value 401s every request.
    tasks_api_key: str = ""

    # Email channel — when True, AI replies become private draft notes instead of
    # public replies (draft-assist mode). Default False = auto-reply (public).
    email_draft_assist: bool = False

    # Firestore — persistent backing store for the handoff bridge.
    # When `handoff_store=firestore`, the bridge's session ↔ conversation
    # mapping survives backend restarts. Auth via ADC.
    handoff_store: Literal["memory", "firestore"] = "memory"
    firestore_project_id: str = "lv-playground-genai"
    firestore_database_id: str = "proton-db"
    firestore_handoff_collection: str = "handoff_sessions"
    firestore_audit_collection: str = "case_audit_log"

    # --- Real-time, CRM-editable FAQ knowledge base (semantic matching) ---
    # The CRM team authors FAQ entries via the admin router; each write embeds
    # the entry (question + answer) with `embedding_model` and stores the vector
    # in `live_faq_collection` (Firestore, same DB as the handoff store). Auto-
    # created on first write — no manual provisioning or vector index needed,
    # since `/kb/suggest` ranks entries with in-memory cosine similarity.
    # Writes to the admin endpoints require `x-api-key == faq_admin_api_key`
    # (constant-time compared); an empty key 401s every write.
    faq_admin_api_key: str = ""

    # --- pgvector knowledge base (subsystems A+B; default-off) ---
    knowledge_pg_enabled: bool = False
    knowledge_database_url: str = ""
    kb_chunk_size_tokens: int = 800
    kb_chunk_overlap_tokens: int = 100
    kb_score_floor: float = 0.55
    kb_max_upload_bytes: int = 10_485_760  # 10 MiB cap on /kb/knowledge/file uploads
    # RBAC — independent Postgres connection, deliberately NOT shared with
    # knowledge_database_url: RBAC must work without requiring the pgvector KB
    # feature to be enabled. Empty -> require_permission falls back to the
    # existing shared-secret check (today's behavior), no RBAC tables used.
    rbac_enabled: bool = False
    rbac_database_url: str = ""
    # Break-glass bootstrap: the Chatwoot user id to auto-assign the seeded
    # 'administrator' role to on every startup, when set. Without this, a
    # fresh RBAC-enabled DB has an 'administrator' role but nobody assigned to
    # it, and the only way to grant it is POST /authz/roles/{id}/assign —
    # which itself requires roles.manage, a permission nobody has yet. Unset
    # (default) = no auto-assignment; an operator must assign manually (e.g.
    # direct SQL), same as today. Safe to leave set across restarts: the
    # underlying assign is idempotent (checks existence before inserting).
    rbac_bootstrap_admin_user_id: int | None = None

    # RSA (roadside assistance) incident log — own Postgres table, gated the
    # same way the pgvector KB and RBAC are: default-off, needs BOTH flags to
    # activate. Manual staff data entry only, no dispatch-system integration.
    rsa_enabled: bool = False
    rsa_database_url: str = ""

    # FIX-16 abandoned-call rate (RFP 4.66): record each handoff <Dial>
    # outcome (DialCallStatus=canceled == caller hung up before an agent
    # answered) in its own small table and expose abandon rate per day in
    # /metrics/callcenter. Default off; needs BOTH settings. Fail-open.
    call_abandon_enabled: bool = False
    call_abandon_database_url: str = ""

    # RFP 4.63/4.66 + B-IVR-09 call queue (data half): one row per caller put
    # into the queue, hang-up tracking via a Twilio status callback, and a
    # `queue` block on /metrics/callcenter. Default off. Empty database URL
    # reuses call_abandon_database_url. Fail-open.
    phone_queue_enabled: bool = False
    phone_queue_database_url: str = ""
    phone_queue_hold_seconds: int = 20
    phone_queue_max_wait_seconds: int = 180
    phone_queue_answer_target_seconds: int = 20
    # Task 30: the RSA (roadside assistance) line's INBOUND number(s), comma-
    # separated E.164. A call to one of them is flagged `is_rsa` on its queue
    # visit so /metrics/callcenter reports it separately. Empty = no call is RSA.
    phone_rsa_numbers: str = ""
    # The queue's own hold clip, played once per lap after the busy prompt.
    # Should be a short clip, about phone_queue_hold_seconds long, because
    # Twilio plays the whole file before agents are re-rung. Empty = busy
    # prompt then <Pause> for phone_queue_hold_seconds. Deliberately NOT
    # phone_hold_media_url (the agent-hold music, a long track).
    phone_queue_hold_media_url: str = ""

    # --- DMS/TSP integration shell (Package F) ---
    # Wires MockDmsClient into Customer 360's optional `dms` block. Phase 1
    # ships no real DMS adapter, so this is the ONLY thing that can put data
    # in that block — and that data is fabricated demo records. It is the
    # single flag between a demo fixture and a real customer's panel, so it
    # belongs here rather than in a raw os.getenv: anyone auditing a tenant's
    # env must be able to see it, and anyone who needs to turn it off must be
    # able to find it. Off (default) leaves `dms_client=None`, which makes an
    # enabled-but-unwired integration read as "unreachable" (not connected) —
    # never as a misleadingly-empty "ok". Note the integration's own
    # enabled/base_url/credential config is operator-edited in the CRM admin
    # UI and stored in Firestore, NOT here.
    dms_mock_client_enabled: bool = False
    # Customer 360 name-search branch (roadmap M1, MOM 10 Dec #4): queries that
    # are neither phone nor plate-shaped search Chatwoot /contacts/search and
    # return a pick list (`choices`) when multiple contacts match instead of
    # guessing. Default False = byte-identical to today.
    customer360_name_search_enabled: bool = False
    # Sidebar AI customer summary & latest cases (roadmap M2, MOM 10 Dec #7, #8):
    # GET /assist/contact-summary?conversation_id=. Default False = 404 (card hides).
    contact_summary_enabled: bool = False
    # FAQ suggestions while the agent types (fork patch 0118, MOM 10 Dec #37).
    # Each typing pause costs one embedding call plus one Vertex search, so it
    # has its own flag instead of riding on faq_suggestion_popup_enabled.
    # Exposed to the SPA as the switchboard feature `faq_typing_suggestions`,
    # which is listed only while this is true. Default False = byte-identical.
    faq_typing_suggestions_enabled: bool = False
    # Which environment this deployment is. Its ONLY consumer is the mock-DMS
    # sandbox guard: `main.py` passes it to `MockDmsClient(environment=...)`,
    # which refuses to construct unless it is one of "sandbox", "test" or
    # "development" (case-insensitive). Adding it is what makes that guard able
    # to fire at all -- `MockDmsClient()` was previously constructed with no
    # argument, so `environment` took its own default of "sandbox" and the
    # refusal never ran on any tenant.
    #
    # DEFAULTS TO "production", i.e. to REFUSING, because the failure it
    # prevents is a real customer's Customer 360 panel showing "Proton X50
    # (Demo data)" and a fabricated 20,000 km service history, which an agent
    # then quotes back to them. A default of "sandbox" would be the same
    # unreachable guard by another name. That also makes this inert for every
    # existing tenant: `dms_mock_client_enabled` is false everywhere, so
    # nothing reads this value.
    #
    # Deliberately NOT derived from the compose-level `TENANT` variable. A
    # tenant-name allowlist means deciding that e.g. "default" or "demo" counts
    # as sandbox, and a guard whose answer is guessed from a name someone
    # chose for unrelated reasons is one rename away from being wrong in the
    # dangerous direction. An operator who wants demo data says so.
    app_environment: str = "production"
    # --- Phase 5: Agent routing & presence ---
    # Master switch: when False (default) the routing service is bypassed and
    # the static chatwoot_agent_team_id team assignment remains active.
    routing_enabled: bool = False
    # API key that guards write access to the /routing/priorities endpoints.
    # An empty value 401s every write (no unauthenticated mutation).
    routing_admin_api_key: str = ""
    # Off = pick_agent and the phone fan-out consider any online agent. On =
    # only agents who can open the conversation's inbox (members or
    # administrators) are candidates.
    routing_inbox_membership_enabled: bool = False
    # How long an inbox's member list is cached. Inert while the flag is off.
    routing_inbox_members_cache_seconds: int = 60
    # Per-agent round-robin ticket cap: max currently-open conversations an
    # agent may hold before pick_agent skips them. 0 = unlimited (today's
    # behavior, no cap enforced).
    routing_max_concurrent_per_agent: int = 0

    # --- P6: agent presence, custom statuses & workforce dashboard ---
    # Seven independent flags, all off by default, so a first deploy of this
    # package is byte-identical to today. Note routing_enabled (above) is
    # NOT one of them and P6 does not change its default -- a routing engine
    # is switched on deliberately, per tenant, same as before this package.
    #
    # Off = no poller, no presence events -- the missing primitive (§3.1 of
    # the P6 design) that every other P6 flag below builds on.
    presence_tracking_enabled: bool = False
    # Off = only the three native Chatwoot statuses (online/busy/offline)
    # exist; the eight-status catalogue (Available, Busy, Lunch, Break,
    # Coaching, Training, Toilet, Prayer) is not offered anywhere.
    presence_custom_statuses_enabled: bool = False
    # Off = no 10-minute / 1-hour unavailability alerts fire, regardless of
    # presence_tracking_enabled.
    presence_threshold_alerts_enabled: bool = False
    # Off = no After-Call-Work state exists; a call ending never places an
    # agent into a wrap-up status.
    acw_enabled: bool = False
    # Off = pick_agent keeps today's first-match-in-iteration-order
    # selection. On = fewest-open-conversations wins within a tier, tie
    # broken by least-recently-assigned.
    routing_fair_share_enabled: bool = False
    # Off = assignment stays purely event-driven (pick_agent runs only at
    # handoff time); no sweeper polls for unassigned work sitting idle.
    routing_sweep_enabled: bool = False
    # Off = the follow-up-date panel is hidden and no follow_up_at custom
    # attribute is read or written.
    follow_up_date_enabled: bool = False

    # Tuning values for the flags above. Each is inert while its owning flag
    # is off, so shipping non-default tunables ahead of enabling a flag is
    # safe.
    #
    # How often the presence poller ticks. Chatwoot has no presence webhook,
    # so this is the only way to see a status change made in Chatwoot's own
    # UI. The thresholds it drives are 10 minutes and 1 hour, so a minute of
    # granularity is well inside the noise; tighter polling would only
    # multiply Chatwoot API calls for no decision-relevant precision.
    presence_poll_seconds: int = 60
    # Elapsed time in a counts_as_unavailable status before the agent (and
    # admin) are notified.
    presence_warn_minutes: int = 10
    # Elapsed time in a counts_as_unavailable status before the admin gets
    # the escalated alert (with the agent's WIP list attached).
    presence_escalate_minutes: int = 60
    # An agent who forgets to leave After-Call-Work would otherwise be
    # excluded from routing indefinitely -- a self-inflicted outage that
    # would get blamed on the routing engine. This is the auto-exit timeout.
    acw_timeout_seconds: int = 120
    # Minimum age (seconds) an unassigned conversation must reach before the
    # sweeper will assign it. This is the race guard from §3.6 of the P6
    # design: without it, the sweeper and the event-driven assignment path
    # (which runs at handoff time, essentially immediately) would both try
    # to assign the same fresh conversation. 120s is chosen to comfortably
    # exceed that event-driven path's own latency, which is the only race
    # this gate exists to prevent.
    routing_sweep_min_age_seconds: int = 120
    # How often the sweeper itself ticks.
    routing_sweep_interval_seconds: int = 60

    live_faq_collection: str = "live_faq"
    # FIX-23: per-agent thumbs ratings of live-FAQ entries (see faq_ratings.py).
    faq_rating_collection: str = "live_faq_ratings"
    embedding_model: str = "text-embedding-004"

    # Bot-metrics dashboard (Zendesk -> BigQuery sync)
    bigquery_project_id: str = "lv-playground-genai"
    bigquery_dataset: str = "demo_proton"
    bigquery_conversations_table: str = "conversations"

    # Bot-metrics Phase 2 (per-turn MetricsPort -> BigQuery streaming).
    # Also the read side's switch (`build_metrics_query_port`). "noop" -- the
    # default, and what every tenant without a warehouse runs -- means EMPTY
    # reports, not canned ones: the demo fixtures carry one tenant's dealers
    # and vehicle models, so serving them by default put another customer's
    # figures on a freshly provisioned tenant's Reports pages. "mock" is the
    # opt-in for local dev and demos that still want those rows.
    metrics_provider: Literal["noop", "mock", "bigquery"] = "noop"
    bigquery_turn_events_table: str = "turn_events"

    # Bot-metrics Phase 2 (in-app Zendesk -> BQ sync scheduler / the "trigger")
    metrics_sync_enabled: bool = False
    metrics_sync_interval_hours: int = 6

    # Package D risk mitigation: demo-seeded conversations (deploy/scripts/
    # seed_demo_data/ stamps custom_attributes.demo_seed = <batch_id> on every
    # contact/conversation it creates) otherwise flow into the warehouse and
    # inflate every report. Default False (today's behavior, byte-identical)
    # so Package E's reporting pages have data to show during a demo window;
    # flip True before any real reporting to keep marked conversations out.
    metrics_exclude_demo_seed: bool = False

    # Bot-metrics Phase 4 (manual QA accuracy/quality entry)
    qa_provider: Literal["noop", "bigquery"] = "noop"
    bigquery_qa_labels_table: str = "qa_labels"
    qa_api_key: str = ""

    # Metrics read endpoints (departments / call-centre / lifecycle) — agent/PIC-level
    # aggregates, so gated unlike the channel-only /metrics/dashboard.
    metrics_api_key: str = ""

    # Bot-metrics Phase 5 (FAQ feedback recording)
    bigquery_faq_feedback_table: str = "faq_feedback"

    # Task 33 (RFP 4.56-4): creates v_ai_handoff_reasons (AI handoffs grouped
    # by the reason the agent service stamps, AI_HANDOFF_REASON_STAMP_ENABLED)
    # and mounts GET /metrics/ai-escalation-reasons; the ai-performance
    # `escalation_reasons` block then reads it instead of the case
    # subcategory. Off = no view, 404, ai-performance byte-identical.
    ai_handoff_reason_report_enabled: bool = False
    # Task 33 (RFP 4.56-5): creates v_ai_draft_accuracy (suggest-mode drafts by
    # outcome, stamped by the agent's AI_DRAFT_OUTCOME_ENABLED) and mounts GET
    # /metrics/ai-draft-accuracy. Off = no view, 404.
    ai_draft_accuracy_report_enabled: bool = False
    # Task 33 (RFP 4.56-8): log agent KB searches (GET /kb/suggest with the
    # agent's Chatwoot session) to BigQuery `bigquery_kb_search_log_table`,
    # masked, and mount GET /metrics/ai-kb-gaps over v_kb_search_gaps. Needs
    # metrics_provider=bigquery. Off = nothing logged, no table, no view, 404.
    kb_search_log_enabled: bool = False
    # A query is a KB gap when at least this many DISTINCT agents searched it
    # in the period and none of those searches found an FAQ above the floor.
    kb_gap_min_agents: int = 3
    bigquery_kb_search_log_table: str = "kb_search_log"

    # Task 32 (RFP 4.70): creates v_complaint_ranking and v_complaint_peak_hours
    # (complaint cases only, Kuala Lumpur days and hours) and mounts GET
    # /metrics/complaint-ranking; /metrics/callcenter's `complaint_types` block
    # then counts complaint cases only (still all-time, same row shape).
    # Off = no views, 404, callcenter byte-identical.
    complaint_ranking_enabled: bool = False
    # Task 32 (RFP 4.56-7): creates v_complaint_root_cause (complaint cases
    # only, week over week, with the case_detail breakdown) and the
    # ai-performance `root_cause` block reads it instead of v_ai_root_cause.
    # Off = no view, ai-performance byte-identical.
    complaint_root_cause_enabled: bool = False
    # Task 32 (RFP 4.65, C1-S8): creates v_response_attainment (of the cases
    # whose first response is due -- answered, or unanswered past the
    # target -- the share answered within the channel's target from
    # sla_ack_minutes_by_channel_json; a channel with no target has no
    # attainment) and mounts GET /metrics/response-attainment.
    # Off = no view, 404.
    response_attainment_enabled: bool = False

    # Task 34 (RFP 4.73, 4.69-2): agent attendance and After-Call Work over a
    # period. Mounts POST /routing/presence/session (the SPA records the
    # caller's sign-in / sign-out in the Firestore `agent_sessions`
    # collection, never in presence_events) and GET /admin/workforce/history
    # (per agent and Kuala Lumpur day: worked, first login, last logout,
    # minutes per status, ACW minutes). Off = both 404 and nothing is written.
    workforce_history_enabled: bool = False

    # Bot-metrics export: SMTP settings for emailing scheduled reports
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    # Comma-separated list of recipient email addresses
    report_recipients: str = ""
    # Set to True to enable scheduled report emails (disabled by default)
    report_enabled: bool = False
    report_interval_hours: int = 24

    # FIX-14 (RFP 4.74/4.78/4.82): weekly management report, PDF + XLSX by email.
    # Default OFF: no tenant changes behaviour until enabled. Needs smtp_host
    # (+ smtp_user/smtp_password) like every other backend-sent mail.
    weekly_report_email_enabled: bool = False
    # Comma-separated. Separate from report_recipients (which also gets anomaly alerts).
    weekly_report_email_recipients: str = ""
    # APScheduler day_of_week ("mon".."sun") and hour 0-23, in reporting_timezone.
    # Sends the previous full Monday-Sunday week.
    weekly_report_email_day: str = "mon"
    weekly_report_email_hour: int = 8
    # Optional From override for this mail only (e.g. the inbox-5 Gmail sender);
    # empty = smtp_from. Gmail requires it to match the authenticated mailbox.
    weekly_report_smtp_from: str = ""

    # Task 25 (Appendix C1): monthly report (scorecard + sections, XLSX) emailed
    # on the 1st at 08:00 Asia/Kuala_Lumpur for the previous calendar month.
    # Default OFF and no recipients: nothing is sent until both are set.
    monthly_report_email_enabled: bool = False
    # Comma-separated.
    monthly_report_recipients: str = ""
    # Per-tenant scorecard targets, create-only seed at startup (an operator edit
    # in the store always wins). JSON: {"<target_key>": {"comparator": "lte|gte",
    # "value": N, "unit": "seconds|percent|..."}}. Empty = seed nothing.
    control_item_targets_json: str = ""

    # Bot-metrics anomaly detection thresholds
    # Z-score multiplier for channel-volume anomaly detection
    anomaly_zscore_k: float = 3.0
    # Minimum baseline mean volume before a channel can be flagged (low-traffic guard)
    anomaly_min_baseline: int = 20

    def report_recipient_list(self) -> list[str]:
        return [r.strip() for r in self.report_recipients.split(",") if r.strip()]

    @field_validator("weekly_report_email_day", mode="before")
    @classmethod
    def _weekly_day_or_default(cls, v: object) -> str:
        # A typo here must not stop the backend booting (this Settings is built
        # at import time): fall back to the default (mon / 08:00).
        day = str(v).strip().lower()
        return day if day in {"mon", "tue", "wed", "thu", "fri", "sat", "sun"} else "mon"

    @field_validator("weekly_report_email_hour", mode="before")
    @classmethod
    def _weekly_hour_or_default(cls, v: object) -> int:
        try:
            hour = int(str(v).strip())
        except ValueError:
            return 8
        return hour if 0 <= hour <= 23 else 8

    def monthly_report_recipient_list(self) -> list[str]:
        return [r.strip() for r in self.monthly_report_recipients.split(",") if r.strip()]

    def weekly_report_recipient_list(self) -> list[str]:
        return [r.strip() for r in self.weekly_report_email_recipients.split(",") if r.strip()]

    # Chatwoot settings
    chatwoot_api_url: str = "http://localhost:3000"
    chatwoot_api_token: str = ""
    chatwoot_account_id: int = 1
    chatwoot_enabled: bool = True
    # API-channel inbox that our backend creates conversations in and receives
    # agent-reply webhooks from. 0 = unset (fail fast in the adapter).
    chatwoot_inbox_id: int = 0
    # Team the escalated conversation is assigned to (the native-inbox handoff).
    chatwoot_agent_team_id: int = 0
    # Label(s) applied to EVERY escalated conversation so agents can filter them
    # in Chatwoot (the live-chat workspace). Kept CRM-neutral — does NOT create a
    # downstream ticket.
    chatwoot_escalation_label: str = "ai-escalation"
    # Complaint-only label: added on top of the escalation label ONLY when the
    # handoff is a genuine complaint (see chatwoot_complaint_reasons / high
    # urgency), so plain "talk to a human" handoffs stay Chatwoot-only. Empty
    # disables the complaint label entirely.
    chatwoot_complaint_label: str = "escalate"
    # Comma-separated HandoffReason values treated as complaints (-> complaint
    # label + escalation notification). High urgency also counts. Non-complaint
    # reasons (help_request, sales_lead, unknown_retry_limit) stay live-chat-only
    # in Chatwoot.
    chatwoot_complaint_reasons: str = "negative_sentiment"
    # Shared secret required on inbound /webhooks/chatwoot calls (Chatwoot has no
    # built-in HMAC). Compared constant-time; empty leaves the endpoint open.
    chatwoot_webhook_secret: str = ""
    # Domain used to synthesize a customer email on Chatwoot contacts. Web/WhatsApp
    # customers have no real email, but downstream systems that key customers by
    # email need one. Deterministic per session: <sanitized session_id>@<domain>.
    # Use a real TLD so email-format validation passes.
    chatwoot_customer_email_domain: str = "proton-demo.my"
    # Whether an INCOMING message in the Chatwoot inbox runs the AI. Only true when
    # Chatwoot itself is the customer channel (website widget). For a handoff-console
    # deployment (customers on WhatsApp/web, Chatwoot only for agents) this MUST stay
    # False, or the escalation seed message / forwarded customer messages trigger the
    # bot and it re-escalates in an infinite loop.
    chatwoot_bot_replies_to_incoming: bool = False
    # EMAIL-type Chatwoot inbox. When an email arrives, Chatwoot opens a
    # conversation in this inbox and fires a message_created webhook; we run the
    # AI and post a PUBLIC reply so Chatwoot emails it back to the customer. This
    # is the Chatwoot equivalent of the (Zendesk-native) email channel and is the
    # ONLY inbox on which incoming messages take the email path — the API-channel
    # inbox (chatwoot_inbox_id) still uses the native-handoff branch.
    # 0 = email-on-chatwoot disabled (no email routing). Set to the numeric id of
    # the provisioned email inbox to enable it. Honours email_draft_assist just
    # like the Zendesk email path (True = private draft note instead of a send).
    chatwoot_email_inbox_id: int = 0

    # Twilio (WhatsApp Phase A; Phone Phase C). Empty by default so dev
    # environments without Twilio credentials still boot.
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_whatsapp_number: str = ""  # e.g. "whatsapp:+60123456789"
    twilio_phone_number: str = ""  # e.g. "+60123456789"
    twilio_webhook_base_url: str = ""  # public https base for webhooks (ngrok in dev)

    # Voice settings
    voice_default_lang: str = "en-US"
    gemini_tts_model: str = "gemini-3.1-flash-tts-preview"
    gemini_tts_voice: str = "Kore"
    # Flag-gated voice locale profile (e.g. "my_friendly" for natural friendly KL
    # Malaysian delivery) and optional raw prompt overrides. Empty = OFF so
    # tenants that do not opt in stay byte-identical.
    voice_locale_profile: str = ""
    gemini_tts_style_prompt: str = ""
    phone_accent_instruction: str = ""
    # Outbound big-room ambience & headset-warmth DSP (see audio_ambience.py).
    # Default False = raw TTS / Live audio untouched.
    voice_ambience_enabled: bool = False
    voice_ambience_er_level: float = 0.40
    voice_ambience_tail_level: float = 0.32
    voice_ambience_tail_decay: float = 0.75
    voice_ambience_headset_warmth: bool = True

    # Phone (real-time Gemini Live) settings. Must be a Vertex publisher model
    # id: an AI-Studio-only name is rejected by Vertex with a 1008 close (that
    # happened with "gemini-live-2.5-flash-preview"). 2026-12-10: moved off
    # gemini-live-2.5-flash-native-audio (reported retiring 2026-12-13) to
    # gemini-3.8-live; gemini-4-live was AI-Studio-only at the time, so not
    # usable here until Vertex lists it.
    gemini_live_model: str = "gemini-3.8-live"
    # Vertex location for the phone's Live session only. Empty = use
    # vertex_location (the behaviour before this setting existed). Exists
    # because no single location serves both model families (2026-12-10 probe
    # from proton): gemini-4-hydrogen is only on `global`, while Live models
    # 1008 on `global` and only open in a region such as us-central1. So a
    # tenant on Hydrogen sets VERTEX_LOCATION=global and this to us-central1.
    gemini_live_location: str = ""
    # Barge-in sensitivity for the phone Live session. Gemini's DEFAULT VAD is
    # tuned for clean microphone audio; this bridge only ever carries mu-law
    # 8 kHz telephony, where line noise, a cough or a door closing were enough
    # to register as speech and cut the assistant off mid-sentence (reported
    # from proton, 2026-08-19: "a little sound will be breaking the AI agent").
    # LOW start sensitivity = harder to trigger a barge-in. LOW end sensitivity
    # plus a longer silence window = the model waits longer before deciding the
    # CALLER has finished, which matters on a slow or hesitant speaker.
    # Set gemini_live_vad_enabled=false to fall back to the SDK defaults.
    gemini_live_vad_enabled: bool = True
    gemini_live_vad_start_sensitivity: str = "LOW"  # LOW | HIGH
    gemini_live_vad_end_sensitivity: str = "LOW"  # LOW | HIGH
    # Speech required BEFORE a start of speech is committed (Live API
    # prefix_padding_ms): the higher, the less a short noise counts as the
    # caller talking. 2026-11-09: raised 300 -> 600 after a 27 Oct call where
    # background noise (transcribed as Hindi) barged in and cut the answer.
    # MOM #30 (office chatter) wants 900 on proton, but that is an env value
    # set at the rehearsal, not a default: at 900 ms a one-word answer or a
    # spoken CSAT digit can be shorter than the window and never register.
    gemini_live_vad_prefix_padding_ms: int = 600
    # Silence required before the caller's turn is considered over. Twilio's
    # default is far shorter; on a phone call that produced the model talking
    # over a caller who simply paused to think.
    gemini_live_vad_silence_duration_ms: int = 900
    # Caller speech interrupts the assistant (barge-in). False sets the Live
    # API's NO_INTERRUPTION: the assistant always finishes its sentence --
    # for a line so noisy that LOW sensitivity still cuts it off.
    gemini_live_barge_in_enabled: bool = True
    # 2026-11-16 call gaps: cap on the phone's kb_search tool, in seconds.
    # 0 = no cap (today's behaviour). Over the cap the tool answers with no
    # results and the AI answers without the KB instead of staying silent.
    phone_kb_search_timeout_seconds: float = 0.0
    # Point the phone's kb_search tool at the merged CRM FAQ + pgvector port
    # (assist_knowledge_port) so phone answers match chat answers (roadmap P4).
    # Default False = keeps orchestrator._knowledge_port unchanged. Measure
    # added latency on a rehearsal call before enabling.
    phone_kb_merged_enabled: bool = False
    # Phone only (MOM 10 Dec #32): a caller with exactly one known car and a
    # confirmed identity gets that model prefixed onto kb_search queries that
    # name no Proton model, and the prompt says "my car" means that model.
    # Default False = query and prompt unchanged on every channel.
    phone_kb_single_car_model_enabled: bool = False
    # Phone only: offers the model a deny_caller_identity tool for when the
    # caller says "this is not <name>" after a caller-ID / told-number match.
    # It clears the matched contact for the rest of the call (prefix and
    # identity stop, the number link stays, the case records the denial).
    # Default False = tool and prompt text not offered, call unchanged.
    phone_caller_id_denial_enabled: bool = False
    # The phone AI says a short "let me check" before a kb_search lookup
    # instead of going silent. False = today's system instruction, unchanged.
    phone_kb_filler_enabled: bool = False
    gemini_live_voice: str = "Kore"
    # Optional output language hint (e.g. "ms-MY" for Bahasa Melayu). Empty = let
    # the model auto-detect. Only honored by half-cascade Live models; native-audio
    # models auto-detect language and ignore it.
    gemini_live_language: str = ""
    # IVR-4 language reminder. INERT since 2026-11-09 (kept so existing env
    # files still parse): it was sent as a realtime TEXT input, which the Live
    # API treats as a caller turn -- the model answered the reminder and spoke
    # twice per caller turn (27 Oct call). The language rule is now in the
    # phone system instruction.
    phone_language_nudge_enabled: bool = False
    # 2026-11-09 fast start: answer with <Connect><Stream> straight away and
    # play the PDPA recording notice over the stream (synthesised once and
    # cached, mu-law 8 kHz) while Gemini Live connects; the assistant then
    # greets first. Recording starts only after Twilio confirms the notice
    # played. No cached audio yet (first call after a restart, TTS failure)
    # -> today's <Say> notice. Off -> today's TwiML and the caller speaks
    # first.
    phone_fast_start_enabled: bool = False
    # Language code the notice is synthesised in.
    phone_announcement_tts_language: str = "en-US"
    # Package C Task 3: create the Chatwoot conversation ticket the moment the
    # call starts (instead of only at hangup) and stream the transcript into
    # it live, in flush_seconds-ish batches, instead of writing it all at
    # once when the call ends. Default off -> byte-identical to today: the
    # ticket is created only in finalize(), from the complete transcript.
    phone_transcript_live_enabled: bool = False
    # How often (seconds) the live transcript may flush a completed turn or a
    # still-open turn during a monologue. TranscriptSink enforces this; it's
    # a soft interval, not a guarantee (a flush only happens when something
    # polls it -- see PhoneBridge.pump()).
    phone_transcript_flush_seconds: float = 15.0
    # Package C Task 4: derive case_type/division/concern/status from the
    # completed call transcript via a one-shot Gemini classification, run
    # once in finalize() (never in the live audio path). Default off ->
    # byte-identical to today: status stays the exact "open if handoff else
    # solved" binary rule, and no classification custom attributes are
    # written.
    phone_transcript_classification_enabled: bool = False
    # Package C Task 5: start a dual-channel Twilio recording on the live call
    # (see PhoneBridge._maybe_start_recording) and, once
    # /webhooks/phone/recording-status reports "completed", store the
    # recording sid/duration/url as INTERNAL conversation custom attributes
    # (never a customer-visible comment -- retrieval is meant to be gated
    # behind the `call_recording.listen` permission, see features/authz/
    # seed.py). Default off -> byte-identical to today: handle_twilio's
    # "start" branch never calls CallControl.start_recording.
    #
    # PDPA (Malaysia) requires the caller be told the call is recorded BEFORE
    # recording starts. phone_recording_announcement is that operator-
    # configurable, bilingual (EN + Bahasa Melayu) notice text -- deliberately
    # NOT hard-coded, matching the existing lifecycle/persona message
    # convention. THIS ONE SETTING FAILS CLOSED, unlike everywhere else in
    # this package: if phone_recording_enabled is True but no announcement is
    # configured (or no callback base can be built -- see
    # PhoneBridge._maybe_start_recording), recording is refused entirely
    # (logged at WARNING) rather than started silently.
    #
    # SEQUENCING IS SOLVED (Task 6): the notice is read by a scripted TwiML
    # <Say> that /voice/phone/incoming emits in the same <Response>
    # immediately before <Connect><Stream>. TwiML verbs run in document
    # order, and the Media Stream's "start" event is the only trigger for
    # recording, so the disclosure provably precedes recording -- by
    # construction, not by hope. What is STILL true and worth an operator's
    # attention: it is Twilio's default TTS voice reading the operator's own
    # configured text (no language/voice attributes, so a bilingual notice
    # may be mispronounced in its Bahasa Melayu half), and it is a
    # DISCLOSURE, not a recorded consent capture -- nothing records that the
    # caller heard or agreed to it.
    #
    # DEPENDS ON phone_transcript_live_enabled -- enforced in
    # _phone_flag_dependencies below, which see for why.
    phone_recording_enabled: bool = False
    phone_recording_announcement: str = ""
    # Informational only today (no automated deletion job reads this yet) --
    # recorded here so the retention POLICY is operator-visible and
    # configurable from day one rather than bolted on later.
    phone_recording_retention_days: int = 90
    # Post-call transcription of the finished recording. Exists because the
    # LIVE transcript stops at the handoff -- <Connect><Stream> is replaced by
    # <Dial>, so Gemini never hears the human agent's half of the call. Runs
    # from the recording-status webhook as a background task, never on the live
    # call path. DEPENDS on phone_recording_enabled: with no recording there is
    # nothing to transcribe.
    phone_recording_transcription_enabled: bool = False
    recording_transcription_model: str = "gemini-4-hydrogen"
    # Auto-translate post-call transcripts into this language code (e.g. "en"
    # for Proton, MOM 10 Dec #31) as a second private note when the transcript
    # is in another language. Blank = disabled (no second note).
    phone_transcript_translate_to: str = ""
    # Post-call transcript prompts tell the model to mark voices in the room
    # behind the caller as [background] while keeping both the AI assistant and
    # the human agent as AGENT. Default False = the prompts exactly as before
    # this instruction existed.
    phone_transcript_background_tag_enabled: bool = False
    # Copy the finished recording and its transcript to a bucket the TENANT
    # owns. Twilio is otherwise the only copy, which puts residency in
    # Twilio's region, makes PHONE_RECORDING_RETENTION_DAYS unenforceable
    # (no delete adapter exists), and bills storage forever unless
    # phone_recording_twilio_delete_enabled (below) removes Twilio's copy.
    # Layout is <prefix>/<YYYY-MM-DD>/<CallSid>.<mp3|txt> -- date-partitioned
    # so a GCS lifecycle rule can make retention real.
    phone_recording_archive_enabled: bool = False
    phone_recording_archive_bucket: str = ""
    phone_recording_archive_prefix: str = "proton-crm/call-recording"
    phone_recording_archive_format: str = "mp3"  # mp3 | wav
    # Delete Twilio's copy of a recording once the archive above holds it, so
    # Twilio stops billing monthly storage on a duplicate (Twilio's one-time
    # per-minute recording charge is unaffected). ONLY after the archived
    # object is read back with the downloaded size and this recording's SID
    # in its metadata -- any doubt keeps the Twilio copy, because deleting is
    # irreversible. Does nothing unless the archive is on. The backfill for
    # recordings already on Twilio is a separate, explicit operator command:
    # python -m chatbot.features.chat.phone.twilio_recording_cleanup [--apply]
    phone_recording_twilio_delete_enabled: bool = False
    # Browser-softphone access tokens (Twilio Voice grant)
    twilio_api_key_sid: str = ""
    twilio_api_key_secret: str = ""
    twilio_twiml_app_sid: str = ""
    # Public wss base for the <Stream> URL; falls back to twilio_webhook_base_url with https->wss
    public_wss_base_url: str = ""
    # Browser-softphone token endpoint hardening (a public SPA calls it, so it is
    # unauthenticated by nature). Short TTL limits a leaked token's lifetime; the
    # per-IP rate limit bounds the billing blast radius if the endpoint is abused.
    phone_token_ttl_seconds: int = 300
    phone_token_rate_limit: int = 10
    phone_token_rate_window_seconds: int = 60
    # Package C Task 6: real hand-off of a live call to a human. Default off
    # -> byte-identical to today: request_human_handoff never redirects the
    # call, and keeps answering {"status": "ticket_created"} exactly as
    # before. Phase 1 (this task) resolves a single static hunt-group
    # number (see features/chat/phone/handoff_target.py); a routing-backed
    # per-agent resolver is a second implementation of the same interface,
    # added once the §5.2 decision in the design doc lands -- do not build
    # it speculatively here.
    #
    # Also gates the bot's SPOKEN handoff wording (router.py's phone_stream):
    # off keeps the pre-Package-C "a specialist will follow up" line, since
    # promising a transfer that structurally cannot happen would be a
    # customer-visible change with all flags off. DEPENDS ON
    # phone_transcript_live_enabled -- see _phone_flag_dependencies below.
    phone_handoff_enabled: bool = False
    phone_handoff_target_number: str = ""
    # <Dial timeout> in seconds: how long Twilio rings the target before it
    # gives up and posts DialCallStatus=no-answer to /webhooks/phone/dial-status.
    phone_handoff_timeout_seconds: int = 30
    # Review fix (Critical): <Dial> with no callerId defaults to the parent
    # leg's From. This repo's only wired inbound path is the browser
    # softphone (a TwiML App reached via the Voice JS SDK), where From is
    # `client:<identity>` -- which Twilio REJECTS as a caller id for a PSTN
    # <Number> (error 13214), a TwiML error that terminates the call
    # mid-transfer. HandoffTargetResolver.resolve() treats "handoff enabled
    # but no caller id configured" as resolve-to-None (same fail-safe shape
    # as the no-action-URL guard) rather than dialling blind -- see
    # handoff_target.py.
    phone_handoff_caller_id: str = ""

    # --- In-CRM agent softphone (see docs/superpowers/specs/
    # 2026-08-18-agent-softphone-design.md) -------------------------------
    # Default off -> the chained resolver never returns a <Client> target and
    # handoff behaviour is byte-identical to the PSTN hunt group above.
    # DEPENDS ON phone_handoff_enabled: stage 1's <Dial action> is
    # /webhooks/phone/dial-status, which router.py registers only when THAT
    # flag is on -- see _phone_flag_dependencies below.
    phone_agent_softphone_enabled: bool = False
    # Agent Voice token TTL. Short on purpose: unlike the caller-side token
    # this one carries incoming_allow=True, so a leak lets the holder RECEIVE
    # transferred customer calls. The browser re-mints on tokenWillExpire.
    phone_agent_token_ttl_seconds: int = 300
    # How long a softphone registration stays valid without a heartbeat. The
    # browser beats every 30s, so 90 tolerates three misses. Advisory only --
    # a stale entry costs at most one wasted ring, never a stranded caller.
    phone_softphone_registration_ttl_seconds: int = 90
    # <Dial timeout> for stage 1 (the conversation's assigned agent alone).
    # Shorter than the fan-out: one person who may be away should not hold a
    # live caller for long before everyone else gets a chance.
    phone_agent_ring_timeout_seconds: int = 20
    # <Dial timeout> for stage 2 (fan-out to everyone available).
    phone_fanout_ring_timeout_seconds: int = 25
    # Twilio allows at most 10 nouns in a single <Dial>. Exceeding it is a
    # TwiML error that drops a live call, so this is a hard cap, not a
    # preference.
    phone_fanout_max_agents: int = 10
    # Task 31 (RFP 4.63, 4.72): survey after a HUMAN-handled call. When the
    # agent ends a handed-off call and the caller is still on the line, the
    # dial-status `completed` callback reconnects the caller to a survey-only
    # Gemini Live session (phone/human_survey.py) that asks the same CSAT (or
    # sampled NPS) question the AI asks, records the score on the call's
    # conversation (channel "phone") attributed to the agent who ANSWERED, and
    # hangs up -- hard-capped at 60 s; silence records nothing. No survey when
    # nobody answered, the caller hung up first, or the AI already asked on
    # this call. Off (default) -> the completed callback hangs up exactly as
    # today. Inert without phone_handoff_enabled (no dial-status route);
    # attribution to the answering agent needs phone_agent_softphone_enabled
    # (a PSTN leg, the softphone off or a failed lookup: the score is still
    # recorded, stamped unattributed -- Unassigned in the reports, never the
    # assignee).
    phone_human_survey_enabled: bool = False
    # FIX-15 (RFP 4.6): Hold / Resume / Transfer buttons on the softphone.
    # Default off -> no hook in dial-status, /voice/agent/call/* 404, nothing
    # changes. DEPENDS ON phone_agent_softphone_enabled (validator below).
    # The call moves into a Twilio Conference only when an agent first presses
    # Hold or Transfer -- see features/chat/phone/hold_transfer.py.
    phone_hold_transfer_enabled: bool = False
    # L1 -> L2 team transfer: an agent on a live call can ring a whole Chatwoot
    # team (e.g. "L2 Support"). Default off -> every response and side effect
    # is unchanged. DEPENDS ON phone_hold_transfer_enabled (validator below).
    phone_team_transfer_enabled: bool = False
    # Label stamped on a conversation when nobody on the chosen team answers
    # (a callback is owed). Must NOT be "escalate": that label triggers the
    # email escalation flow (validator below).
    phone_l2_callback_label: str = "l2_callback"
    # What the caller hears on hold, looped. Placeholder: a Twilio-hosted
    # public hold track until Proton supplies its own recording (an https
    # mp3/wav Twilio can fetch). Blank = silence.
    phone_hold_media_url: str = "https://com.twilio.music.classical.s3.amazonaws.com/BusyStrings.mp3"
    # Longest a caller stays on hold before the agents are released and the
    # caller hears the bilingual apology and is hung up (20 min default).
    phone_hold_max_seconds: int = 1200

    # --- Caller context for the AI-first phone line (2026-11-09) -----------
    # See features/chat/phone/caller_context.py. On: /voice/phone/incoming
    # hands the caller's number (Twilio From, signature-verified, then
    # HMAC-signed into the stream) to the voice session; the contact is
    # looked up before the greeting (bounded, fail-open), the assistant
    # confirms rather than recites, saves what the caller says
    # (save_caller_details), asks for the mobile number when there is no
    # caller ID (lookup_caller), the call conversation is created ON the
    # caller's contact, and the handoff ring/note carry who/vehicle/dealer.
    # Off (default) = today's anonymous call, byte-identical. Needs
    # TWILIO_AUTH_TOKEN (to verify From and sign it); without it every call
    # is treated as "no caller ID" and the assistant asks for the number.
    phone_caller_context_enabled: bool = False
    # Budget for the pre-greeting lookup (contact search + history). The
    # greeting waits at most this long.
    phone_caller_lookup_timeout_seconds: float = 1.5
    # Budget for each background CRM write of what the caller said.
    phone_caller_save_timeout_seconds: float = 8.0
    # No caller ID: how long the call conversation waits for the caller to
    # say their number (lookup_caller) before it is created anonymously.
    phone_caller_number_wait_seconds: float = 45.0
    # Test-console persona / "Call as" picker: a browser call (From
    # client:...) may claim a number via the Voice SDK `callAs` param. NEVER
    # applied to PSTN calls. Only effective with phone_caller_context_enabled.
    # Demo/test tenants only -- it lets a browser user pick whose record the
    # assistant sees.
    phone_web_call_as_enabled: bool = False
    # The ONLY numbers a browser call may claim (comma list, any Malaysian /
    # E.164 form). Empty (default) = deny all, even with the flag on, so the
    # console cannot be used to look up arbitrary numbers.
    phone_web_call_as_numbers: str = ""

    # --- Pre-filled handoff note (2026-11-09) ------------------------------
    # See features/chat/handoff_note.py. On: every AI -> human handoff (the
    # crm- /chat/turn branch, WhatsApp/email begin_handoff, phone calls) posts
    # ONE structured private note (who + masked mobile, vehicle, dealer, case,
    # reason, priority, AI summary; phone: live transcript link), sets the
    # conversation priority from the AI's urgency (breakdown/safety = urgent)
    # and stores a confirmed dealer as caller_dealer. A handoff never adds a
    # dealer_<slug> label; adding `escalate` does (/escalation/notify fills
    # the dealer from caller_dealer), and a phone call's escalation sends no
    # written customer ack. Off (default) = today's notes, byte-identical.
    handoff_note_enabled: bool = False
    # Budget for the chat note's Chatwoot reads/writes (inline in /chat/turn).
    handoff_note_timeout_seconds: float = 5.0

    # --- MOM #20: the AI asks which dealer (2026-12-11) ---------------------
    # See features/chat/dealer_ask.py. On: the /chat/turn agent asks a LOW or
    # MEDIUM priority dealer-type case (service, repair, parts, warranty,
    # delivery) once which Proton dealer / service centre they use -- never on
    # HIGH/URGENT, never holding up a handoff -- and gets a record_dealer_tool
    # that matches the answer against the configured dealers. A single match
    # is written to the crm- conversation as `suggested_dealer` (first write
    # wins) on handoff, shown in the handoff note, and offered by the Escalate
    # dialog as "AI suggests". Off (default) = instruction and tool list
    # byte-identical.
    ai_ask_dealer_enabled: bool = False

    # Test console "Demo" tab + `python -m chatbot.features.demo.seed`: seed /
    # reset the [DEMO] phone personas (contacts, history, Farid's RSA
    # incident). Off (default) = no /demo/* route and the CLI refuses. Reset
    # only removes records the seeder created (features/demo/safety.py);
    # deletes need an administrator CHATWOOT_API_TOKEN. Seeded cases show in
    # native Chatwoot reports until Reset (METRICS_EXCLUDE_DEMO_SEED drops
    # them from the BigQuery sync only).
    demo_console_enabled: bool = False
    # API inbox the demo conversations go to; 0 = CHATWOOT_INBOX_ID. Must be
    # a Channel::Api inbox (checked before every seed/reset). Keep it 0 or
    # equal to CHATWOOT_INBOX_ID: phone rehearsal calls land on
    # CHATWOOT_INBOX_ID and Reset only cleans unmarked calls on this inbox.
    demo_inbox_id: int = 0
    # Prefix for the Demo tab's CRM links; "" = relative (the test console is
    # served from the CRM's own host).
    demo_crm_base_url: str = ""

    # --- Mock "Proton e.MAS customer app" (demo, 2026-11-09) ---------------
    # See features/customer_app/. On: /customer-app/messages lets the test
    # console's Customer page chat AS a demo persona (text, photo/video,
    # voice note), posting incoming messages into the Chatwoot API inbox the
    # agent bot serves, on the persona's [DEMO] contact. Only persona IDs
    # from the server-side personas.json allow-list are accepted; a contact
    # without "[DEMO]" in its name is never written to. Off (default) = the
    # routes are not mounted. Demo/test tenants only.
    demo_customer_app_enabled: bool = False
    # The Chatwoot API inbox to post into. 0 = DEMO_INBOX_ID, then
    # CHATWOOT_INBOX_ID (one demo inbox for the Demo tab and the app).
    demo_customer_app_inbox_id: int = 0

    # Chat-side caller context (2026-11-09). See features/contact_context/.
    # On: POST /agent/contact-context {"phone"} (x-api-key = PROTON_BACKEND_KEY)
    # returns the minimal "who is this" view the phone path uses (first name,
    # car model(s), plate last 4, usual dealer, open cases -- never the phone,
    # surname or full plate) plus a prompt paragraph, for the agent service's
    # CHAT_CALLER_CONTEXT_ENABLED. Off (default) = not mounted. Reuses the
    # phone lookup budget PHONE_CALLER_LOOKUP_TIMEOUT_SECONDS.
    chat_caller_context_enabled: bool = False
    # /chat/turn + /voice/turn caller context (2026-11-09, brief 6 / R47).
    # On (with CHATWOOT configured): a WhatsApp sender's number (from the
    # Twilio-signed webhook, never from a session id) or a test-console
    # persona number (only with PHONE_WEB_CALL_AS_ENABLED and only a number on
    # PHONE_WEB_CALL_AS_NUMBERS) is looked up once per session, bounded by
    # PHONE_CALLER_LOOKUP_TIMEOUT_SECONDS and fail-open, and the same personal
    # / new-customer paragraph the phone and customer app use is added to the
    # agent instruction. Off (default) = byte-identical instruction.
    chat_turn_caller_context_enabled: bool = False

    # Frontend CORS — origins of the Vue dev/prod app (comma-separated in env).
    # Defaults cover Vite's first few fallback ports (5173-5180) so a stale dev
    # server on 5173 doesn't break a fresh one bound to 5174+.
    frontend_origins: list[str] = [
        "http://localhost:5173",
        "http://localhost:5174",
        "http://localhost:5175",
        "http://localhost:5176",
        "http://localhost:5177",
        "http://localhost:5178",
        "http://localhost:5179",
        "http://localhost:5180",
        # Chatwoot agent-assist FAQ dashboard app (apps/chatwoot-agent-app) is
        # loaded as an iframe from the Chatwoot host and fetches /kb/suggest +
        # /kb/feedback cross-origin. Allowlist the Chatwoot origin (override via
        # FRONTEND_ORIGINS if the app is hosted elsewhere).
        "http://crm.34-50-103-151.nip.io",
    ]

    # --- Proton assist endpoints -------------------------------------------
    # Shared secret for /assist/* endpoints — must match PROTON_BACKEND_KEY
    # in the tenant env. Empty means the endpoint is unconfigured; boot fails
    # gracefully (endpoints return 503) rather than leaving them open.
    proton_backend_key: str = ""
    # Gemini model for summarize/ask; defaults to the same model as the main agent.
    assist_gemini_model: str = "gemini-4-hydrogen"
    # Chatwoot origins allowed to call /assist/* cross-origin. Add each tenant's
    # Chatwoot URL (e.g. http://crm.<IP>.nip.io and proton.crm.<IP>.nip.io).
    assist_cors_origins: list[str] = []
    # When True, /assist/* downloads the conversation's customer attachments
    # (photo/video/voice note/PDF) from the Chatwoot API and sends them to
    # Gemini as inline parts, so "Suggest a reply" can answer about a video
    # instead of asking the customer what they meant. Off = today's text-only
    # behaviour, and not one Chatwoot call is made.
    #
    # Transcript MARKERS ("[sent a video]") are NOT gated on this — a
    # caption-less attachment vanishing from the transcript is a bug under
    # every configuration, so that half always runs. This flag governs only the
    # expensive half: the Chatwoot round trip, the blob download, and the
    # (substantial) video token cost.
    assist_media_understanding_enabled: bool = False
    # Byte budget for the WHOLE assist request, not per attachment: several
    # attachments are base64'd into one JSON body, so guarding each alone still
    # produces a request Gemini rejects. Oversized single files are rejected on
    # their Content-Length before the body is transferred; the rest are dropped
    # whole, video first and voice notes last (see assist/media_registry.py).
    assist_media_max_bytes: int = 14 * 1024 * 1024
    # When True, POST /assist/describe-media is mounted: the agent service
    # calls it to post one private note under each customer voice note, photo,
    # video or PDF (transcript / English / likely issue / follow-up questions).
    # Off = the route does not exist. Independent of
    # `assist_media_understanding_enabled`; reuses `assist_media_max_bytes` as
    # the per-attachment size ceiling.
    assist_media_describe_enabled: bool = False

    # --- Ask Copilot (multi-turn agent) ------------------------------------
    # Model for the copilot tool-calling loop; defaults to the assist model.
    copilot_gemini_model: str = "gemini-4-hydrogen"
    # Hard cap on tool-call rounds per copilot turn, so a misbehaving model
    # cannot loop forever. Each round is one Gemini call.
    copilot_max_tool_iterations: int = 5
    # Optional allowlist of hostnames that custom webhook tools may call.
    # Empty list (default) = any HTTPS host is permitted (admin-trusted input).
    # Set e.g. ["api.acme.com", "hooks.slack.com"] to restrict outbound calls.
    custom_tool_allowed_hosts: list[str] = []

    # Phase 2 — dept→PIC mapping. JSON object keyed by department slug
    # (matches the dept_<x> label key, e.g. "apps", "sales"). Each value:
    # {pic_name, pic_email, pic_whatsapp, chatwoot_team_id?,
    # cc_emails?}. pic_whatsapp may be a string or a list of E.164 numbers. cc_emails is a list of extra addresses CC'd on the escalation
    # email (the "relevant personnel"), used when escalation_cc_pic is true.
    # Empty string disables PIC routing (no lookup attempted).
    pic_map_json: str = ""

    # Case category/subcategory taxonomy — JSON object keyed by main-category
    # slug: {"label": str, "subcategories": [str, ...]}. Same fail-open pattern
    # as PIC_MAP_JSON: malformed/empty -> empty taxonomy, classify_ticket_tool
    # falls back to accepting free text (pre-taxonomy behavior). Default is
    # the client's own taxonomy: RFP 2026_028's "APPENDIX A - Case
    # Categorisation" (see docs/client-materials/RFP 2026_028/
    # case-categorisation.json for the full 6-column, 300-row transcription
    # this is derived from) — division slug -> {label: RFP "Case Division"
    # value, subcategories: RFP "Level 1" values for that division}. Level
    # 2/3/4 have no representation here yet (tracked as a follow-up, not
    # built by this change). Two subcategory strings differ only in
    # whitespace around a slash ("Service/Recall Campaign" vs "Service /
    # Recall Campaign") because the client's own PDF spells the same After
    # Sales concept both ways on different rows — preserved verbatim rather
    # than silently merged. SAME value as agent/'s CASE_TAXONOMY_JSON.
    case_taxonomy_json: str = (
        '{"sales":{"label":"Sales","subcategories":["Delivery","Refund",'
        '"Customer Experience","Promotion","Test Drive","Outlet","Booking",'
        '"Insurance","Finance Information","Vehicle Details","New Model",'
        '"Custom EV Plate (Frame)","Staff","Sales Facilities","Others"]},'
        '"product":{"label":"Product","subcategories":["Infotainment",'
        '"Accessories","Vehicle Specification","Vehicle Model",'
        '"Specification","Performance","Features","Others"]},'
        '"network":{"label":"Network","subcategories":["Outlet Facilities"]},'
        '"charging":{"label":"Charging","subcategories":["Infotainment",'
        '"Others","Home Charging","Charging Credit","Public Charging",'
        '"Compatibility","Configuration","Booking","Refund","Billing",'
        '"Vendor"]},"apps":{"label":"Apps",'
        '"subcategories":["Apps Synchronization","Service Function",'
        '"Remote Control","Unable to update.","Dealer Information","E-Mall",'
        '"Notification","Vehicle Order Issue","smart points","Function",'
        '"Finance Calculator","Test Drive Order Issue","Profile","Others",'
        '"User ID","Unable to register","Operation","Apps Information",'
        '"Point system","Information","Content"]},'
        '"aftersales":{"label":"After Sales",'
        '"subcategories":["Brake / Electronic Parking Brake","Airconditioner",'
        '"Steering","Suspension","Cooling System","Body","Electrical","ADAS",'
        '"Features","Airbag","Others","Spare Part","Warranty",'
        '"Service Operation","Technical","Service/Recall Campaign",'
        '"Service / Recall Campaign","Roadside Assistance","User Manual",'
        '"Staff","Service Facilities"]},"others":{"label":"Others",'
        '"subcategories":["Misdial","Job Vacancy","Scams/Spams",'
        '"No Respond From Customer","Call Disconnected","Test Call"]},'
        '"marketing":{"label":"Marketing","subcategories":["Merchandise",'
        '"Charging Credit","Event/Campaign","Request to Collab",'
        '"Marketing inquiry","Sponsorship"]}}'
    )

    # Vehicle-model / product-line dimension — JSON object {"options": [str, ...]}.
    # Same fail-open pattern as CASE_TAXONOMY_JSON. Empty -> the vehicle_model
    # custom attribute is never offered/written (byte-identical to today) —
    # tenants with no product-line concept simply leave this unset.
    vehicle_models_json: str = (
        '{"options": ["e.MAS 5", "e.MAS 7", "e.MAS 7 PHEV", "Not Applicable"]}'
    )

    # Case-type dimension (Inquiry/Complaint/Compliment & Feedback) — JSON
    # object {"options": [str, ...]}. Same fail-open pattern. Ships with the
    # client's exact RFP 2026_028 Appendix A "Case Category" values (note
    # "Compliment & Feedback", not "Feedback"), but stays
    # configurable/overridable per tenant like every other dimension here.
    case_type_options_json: str = '{"options": ["Inquiry", "Complaint", "Compliment & Feedback"]}'

    # Level-2 (+ folded Level 3/4) case detail — RFP 2026_028 Appendix A's
    # fourth taxonomy tier stored in a THIRD custom attribute, "case_detail"
    # (not three more attributes for Level 2/3/4 separately). JSON object
    # {"options": [str, ...]}, the SAME shape and fail-open pattern as
    # CASE_TYPE_OPTIONS_JSON/VEHICLE_MODELS_JSON — reused as-is by
    # option_lists.py's OptionList/build_option_list, no new
    # parsing code needed.
    #
    # Each value is prefix-encoded against the FULL case_subcategory value
    # ("<Case Division>: <Level 1>"), one level deeper than case_subcategory
    # is against case_category, using the same ": " join:
    # "<Case Division>: <Level 1>: <Level 2>". Where the RFP row also has a
    # Level 3 and/or Level 4, they are folded into that SAME value (never a
    # 4th/5th picker) with " — " (em dash) appended in order: "...<Level
    # 2> — <Level 3> — <Level 4>", e.g. "Sales: Refund: Booking — Status
    # — Dealer Refund". An em dash was chosen over "/" (already used
    # inside several Level 2 strings themselves, e.g. "Roadside Assistance:
    # Panel Workshop/Location") and over a second ": " (which would collide
    # visually with the division/level-1 join).
    #
    # Full-chain prefixing (NOT Level-1-only, e.g. NOT "Delivery: No
    # Estimated Time Delivery") is deliberate: Level 1 names repeat across
    # divisions with their OWN distinct Level 2 sets — "Refund" under both
    # Sales and Charging, "Infotainment" under both Product and Charging,
    # "Charging Credit" under both Marketing and Charging, "Booking" under
    # both Sales and Charging. A Level-1-only prefix would mix unrelated
    # divisions' Level 2 options together in the sidebar cascade
    # (deploy/chatwoot-fork/patches/0050-case-detail-hierarchy.patch).
    #
    # 246 unique values, covering the 258 of 300 RFP rows that carry a
    # Level 2 (the remaining 42 rows have no Level 2 in the source PDF, so
    # no case_detail option is generated for them — their Level 1 alone,
    # via case_subcategory, is the full available detail). Generated from
    # docs/client-materials/RFP 2026_028/case-categorisation.json, not
    # hand-transcribed — see that file for the source-of-truth rows this
    # is derived from. SAME value as agent/'s CASE_DETAIL_OPTIONS_JSON
    # (both services parse it independently).
    case_detail_options_json: str = (
        '{"options":["Sales: Delivery: No Estimated Time Delivery","Sales: Refund: Delay","Sales: '
        'Customer Experience: Poor Buying Experience — Sale Specialist Profesionalism","Sales: Del'
        'ivery: No Allocation - Delay","Sales: Delivery: Overpromised - ETD","Sales: Refund: No Re'
        'cords","Sales: Refund: Others","Sales: Promotion: Ended Promotion","Sales: Test Drive: No'
        't Available","Sales: Test Drive: Others","Product: Infotainment: QR Code Broken","Product'
        ': Infotainment: Account not exist","Product: Infotainment: App Fault Notification","Produ'
        'ct: Infotainment: Data not Sync","Product: Infotainment: 3rd party Apps Update","Product:'
        ' Infotainment: OTA","Product: Infotainment: Malfunction","Product: Infotainment: Others",'
        '"Product: Infotainment: Display Malfunction","Product: Infotainment: No GPS Signal","Netw'
        'ork: Outlet Facilities: Ambience/Environment","Network: Outlet Facilities: Refreshment","'
        'Network: Outlet Facilities: Staff Grooming","Network: Outlet Facilities: Furniture & Fitt'
        'ings","Charging: Infotainment: Charging abnormally Interupted","Charging: Home Charging: '
        'Assessment","Charging: Home Charging: Installation","Charging: Charging Credit: Not Entit'
        'le","Charging: Charging Credit: Didn’t received Points","Charging: Charging Credit: other'  # noqa: RUF001
        's","Charging: Public Charging: Map Innacurate location","Charging: Public Charging: Price'
        '","Charging: Public Charging: Car DHU Map not Updated","Charging: Public Charging: smart '
        'point charging","Charging: Public Charging: others","Charging: Configuration: Charging sp'
        'eed","Charging: Configuration: Electical phase","Charging: Home Charging: Function","Char'
        'ging: Home Charging: Quality","Charging: Home Charging: Warranty","Charging: Home Chargin'
        'g: Others","Charging: Public Charging: Power supply Issue","Charging: Public Charging: Lo'
        'ose Cable","Charging: Public Charging: Pre-Authorization","Charging: Public Charging: Oth'
        'ers","Apps: Service Function: Apps Stuck / Frozen","Apps: Service Function: Payment","App'
        's: Remote Control: Unable to view data balance","Apps: Remote Control: Others","Apps: Una'
        'ble to update.: Apps Version","Apps: Remote Control: Climate / Weather","Apps: Remote Con'
        'trol: Car Location","Apps: Dealer Information: Contact not updated","Apps: Dealer Informa'
        'tion: Innacurate location","Apps: Service Function: Unable to received OTP","Apps: Servic'
        'e Function: Unable to register","Apps: Service Function: Others","Apps: E-Mall: Order Ful'
        'fillment","Apps: E-Mall: Order not received","Apps: E-Mall: Order not found","Apps: E-Mal'
        'l: Price","Apps: E-Mall: Merchandise Quality","Apps: E-Mall: Merchandise Stock","Apps: E-'
        'Mall: Others","Apps: Notification: Error","Apps: Notification: Others","Apps: Vehicle Ord'
        'er Issue: Others","Apps: Vehicle Order Issue: Order Synhcronization","Apps: smart points:'
        ' Validity","Apps: smart points: Unable to use","Apps: smart points: Others","Apps: Functi'
        'on: Data info not updated","After Sales: Brake / Electronic Parking Brake: Faulty","After'
        ' Sales: Brake / Electronic Parking Brake: Noise","After Sales: Brake / Electronic Parking'
        ' Brake: Judder","After Sales: Brake / Electronic Parking Brake: Warning Light","After Sal'
        'es: Brake / Electronic Parking Brake: Burned Smell","After Sales: Brake / Electronic Park'
        'ing Brake: Others","After Sales: Airconditioner: Smell","After Sales: Airconditioner: Fau'
        'lty","After Sales: Airconditioner: Leakage","After Sales: Airconditioner: Not Cold","Afte'
        'r Sales: Airconditioner: Others","After Sales: Steering: Noise","After Sales: Steering: V'
        'ibration","After Sales: Steering: Position","After Sales: Steering: Heavy","After Sales: '
        'Steering: Alignment","After Sales: Suspension: Leakage","After Sales: Suspension: Noise",'
        '"After Sales: Suspension: Hard","After Sales: Suspension: Alignment","After Sales: Suspen'
        'sion: Others","After Sales: Cooling System: Smell","After Sales: Cooling System: Leakage"'
        ',"After Sales: Cooling System: Others","After Sales: Body: Noise — Interior","After Sales'
        ': Body: Dented — Interior","After Sales: Body: Alignment — Interior","After Sales: Body: '
        'Gap — Interior","After Sales: Body: Leakage — Interior","After Sales: Body: Rusty — Inter'
        'ior","After Sales: Body: Vibration — Interior","After Sales: Body: Others — Interior","Af'
        'ter Sales: Body: Noise — Exterior","After Sales: Body: Dented — Exterior","After Sales: B'
        'ody: Allignment — Exterior","After Sales: Body: Gap — Exterior","After Sales: Body: Leaka'
        'ge — Exterior","After Sales: Body: Rusty — Exterior","After Sales: Body: Vibration — Exte'
        'rior","After Sales: Body: Others — Exterior","After Sales: Electrical: Failure","After Sa'
        'les: Electrical: Improper Function","After Sales: Electrical: Noise","After Sales: Electr'
        'ical: Others","After Sales: ADAS: Failure","After Sales: ADAS: Warning Light","After Sale'
        's: ADAS: Others","After Sales: Features: Failure","After Sales: Features: Improper Functi'
        'on","After Sales: Features: Safety Features","After Sales: Features: Others","After Sales'
        ': Airbag: Airbag not deploy","After Sales: Airbag: Airbag sudden deploy","After Sales: Ai'
        'rbag: Recall","After Sales: Airbag: Others","After Sales: Spare Part: Parts Arrival Delay'
        '","After Sales: Spare Part: No Stock","After Sales: Spare Part: Price","After Sales: Spar'
        'e Part: Others","After Sales: Spare Part: Quality","After Sales: Warranty: Rejected","Aft'
        'er Sales: Warranty: Status","After Sales: Warranty: Period","After Sales: Service Operati'
        'on: General Repair","After Sales: Service Operation: Accident Repair","After Sales: Servi'
        'ce Operation: Insurance Claim","After Sales: Service Operation: Repair Quality","After Sa'
        'les: Service Operation: Service Profesionalism","After Sales: Service Operation: Courtesy'
        ' Car","After Sales: Service Operation: Delay Vehicle Repair","After Sales: Service Operat'
        'ion: Outlet Facilities","After Sales: Service Operation: Others","After Sales: Technical:'
        ' Major Repair","After Sales: Technical: Others","After Sales: Technical: Comeback Job","A'
        'fter Sales: Service/Recall Campaign: Information","After Sales: Service/Recall Campaign: '
        'Others","Sales: Outlet: Contact","Sales: Outlet: Location","Sales: Outlet: Others","Sales'
        ': Booking: Fees","Sales: Booking: Status","Sales: Booking: Information","Sales: Booking: '
        'Cancellation","Sales: Booking: Others","Sales: Delivery: Vehicle ETD","Sales: Delivery: S'
        'tock Availability","Sales: Delivery: Others","Sales: Refund: Booking — Status — Dealer Re'
        'fund","Sales: Refund: Booking — Status — HQ Refund","Sales: Refund: Booking — Timeframe",'
        '"Sales: Insurance: Insurance Package","Sales: Insurance: Insurance Renewal","Sales: Insur'
        'ance: Insurance Coverage","Sales: Insurance: Other Insurance Matters","Sales: Test Drive:'
        ' Appointment Booking","Sales: Test Drive: Appointment Cancellation","Sales: Finance Infor'
        'mation: Bank Loan","Sales: Finance Information: Loan Tenure","Sales: Finance Information:'
        ' Others","Sales: Vehicle Details: Price","Sales: Vehicle Details: Colour","Sales: Vehicle'
        ' Details: Others","Sales: Promotion: Ongoing Promotion","Sales: Promotion: Irrelevant Pro'
        'motion","Sales: Promotion: Misleading Promotion","Sales: New Model: Launch Date","Sales: '
        'New Model: Price","Sales: New Model: Brochure","Sales: New Model: Promotion","Sales: New '
        'Model: Release Date","Product: Accessories: Package","Product: Accessories: Delivery Stat'
        'us","Product: Accessories: Others","Product: Infotainment: Vehicle Settings","Product: In'
        'fotainment: Data Information","Product: Infotainment: Software Updates","Product: Infotai'
        'nment: Charging Map Display","Marketing: Merchandise: Package","Marketing: Merchandise: D'
        'elivery Status","Marketing: Merchandise: Others","Marketing: Charging Credit: Not Entitle'
        '","Marketing: Charging Credit: Didn’t received","Charging: Booking: WallBox — Assessment"'  # noqa: RUF001
        ',"Charging: Booking: WallBox — Installation","Charging: Refund: Home Assesment — Status",'
        '"Charging: Refund: Home Assesment — Timeframe","Charging: Billing: Charging Billing","Cha'
        'rging: Home Charging: Price","Charging: Home Charging: Purchase Matter","Charging: Home C'
        'harging: Assessment — Status","Charging: Home Charging: Assessment — Reschedule","Chargin'
        'g: Home Charging: Installation — Status","Charging: Home Charging: Installation — Resched'
        'ule","Charging: Public Charging: Charging Location","Charging: Public Charging: Charger M'
        'alfunction","Charging: Public Charging: Promotion","Apps: User ID: Forget User ID","Apps:'
        ' User ID: Information","Apps: User ID: New Account ID","Apps: User ID: Others","Apps: Ope'
        'ration: Vehicle Registration","Apps: Operation: Data Balance Information","Apps: Operatio'
        'n: Finance Calculator","Apps: Point system: Validity","Apps: Point system: Redemption","A'
        'pps: Point system: others","Apps: Information: Vehicle data not updated","Apps: Informati'
        'on: Info / Event not updated","Apps: Operation: Test Drive Order Issue","Apps: Informatio'
        'n: Profile","After Sales: Spare Part: Stock Availbility","After Sales: Spare Part: Parts '
        'Information","After Sales: Spare Part: ETA","After Sales: Warranty: Warranty Information"'
        ',"After Sales: Warranty: Warranty Coverage","After Sales: Warranty: Warranty Period","Aft'
        'er Sales: Warranty: Extended Limited Warranty","After Sales: Warranty: Others","After Sal'
        'es: Service Operation: Vehicle Repair/Service Status","After Sales: Service Operation: Re'
        'gular Maintenance Service Time","After Sales: Service Operation: Service Appointment","Af'
        'ter Sales: Service Operation: Service / Repair Price","After Sales: Service Operation: Se'
        'rvice Advisor\'s Professionalism/Attitude","After Sales: Service / Recall Campaign: Infor'
        'mation","After Sales: Service / Recall Campaign: Others","After Sales: Roadside Assistanc'
        'e: Request for RSA Contact","After Sales: Roadside Assistance: Service Provided","After S'
        'ales: Roadside Assistance: Panel Workshop/Location","After Sales: Roadside Assistance: To'
        'w Truck Varieties","After Sales: Roadside Assistance: Towing Charges","After Sales: Roads'
        'ide Assistance: Others","After Sales: User Manual: Obtain User Manual","After Sales: User'
        ' Manual: Car Features"]}'
    )

    # SOP resolution-time targets, in working hours, per case_type. JSON:
    # {"<case_type lowercased>": {"buckets_wh": [int, ...], "labels": [str, ...]}}.
    # buckets_wh are the upper edges (exclusive) of every bucket except the
    # last, which is open-ended; labels must have exactly one more entry than
    # buckets_wh. Malformed/missing entries fall back to being excluded from
    # v_resolution_sla_buckets (that case_type's rows simply won't bucket).
    resolution_sla_targets_json: str = (
        '{"inquiry": {"buckets_wh": [8], "labels": ["Within 8wh", ">8wh"]},'
        '"complaint": {"buckets_wh": [24, 48, 72], '
        '"labels": ["<24wh", "24-48wh", "48-72wh", ">72wh"]},'
        '"feedback": {"buckets_wh": [48], "labels": ["Within 48h", ">48h"]}}'
    )

    # Phase 2 — escalation notifications
    escalation_email_enabled: bool = False
    # When true (default), escalation emails CC the department's configured
    # cc_emails (the "relevant personnel" beyond the To-recipient PIC).
    escalation_cc_pic: bool = True
    # P2: the same idea on the dealer forward, which had no CC at all. Default
    # FALSE, not True like escalation_cc_pic -- the dealer leg carries the full
    # transcript to an address outside the company, so widening its recipient
    # list has to be a deliberate act.
    escalation_cc_dealer: bool = False
    # P2: byte budget for attachments carried into the PIC/dealer escalation
    # mail (photos of the damaged part, PDFs). 0 (default) disables the feature
    # entirely and costs not even an API call. Applies to the whole mail, not
    # per file; newest attachments win when it cannot fit everything, and what
    # was left out is described in the body rather than silently dropped.
    escalation_attachment_budget_bytes: int = 0
    # P2 (§4.39, SMTP half): post a private note on the conversation when an
    # escalation leg fails to send, so the operator learns the PIC was never
    # told instead of seeing an `escalate` label and assuming it worked.
    # Private always -- the customer must never be shown our SMTP problems.
    escalation_failure_note_enabled: bool = False
    # P2 task 6: consult Chatwoot agent availability when escalating, so an
    # offline PIC's online colleagues are told too. Can only ever WIDEN the
    # recipient list -- the PIC is always included. Off by default because it
    # costs an extra API call per escalation.
    escalation_presence_check_enabled: bool = False

    # Addresses this service must NEVER send to, comma-separated. Enforced in
    # SmtpEmailSender itself, so no routing record, env var, stale automation
    # rule or hand-typed CC can get past it. Exists because sustained delivery
    # failures to a dead domain get the sending account rate-limited, which
    # takes every real escalation down with it.
    email_blocked_recipients: str = ""

    # P4: the calendar the report buckets use. Defaults to UTC, and that
    # default is the IDENTITY TRANSFORM -- the emitted view DDL is
    # byte-identical to pre-P4, so no existing dashboard number moves until an
    # operator deliberately changes this. Switching it RE-BUCKETS EVERY
    # HISTORICAL FIGURE on every chart in one deploy: run
    # scripts/compare-reporting-timezone.py first and keep the output.
    # Validated against an allowlist at view-creation time, so a typo fails
    # where somebody is watching rather than at query time on a dashboard.
    reporting_timezone: str = "UTC"

    # P5: the control-item slide (14 metrics vs 14 targets) and its
    # operator-editable targets store. Off = the endpoint is not mounted.
    control_items_enabled: bool = False
    # Seed the targets store from RESOLUTION_SLA_TARGETS_JSON at startup.
    # Creates only; never overwrites an operator edit, so it is safe to leave
    # on -- but off by default so a first deploy changes nothing.
    targets_seed_enabled: bool = False

    # P3: the case-record panel in the conversation sidebar (case_detail,
    # vehicle plate/chassis, WIP notes...) and its GET/PATCH endpoints. Off
    # means the endpoints 404, so the fork panel simply does not render rather
    # than showing a permissions error on every conversation.
    case_fields_enabled: bool = False
    # Attach a coverage note to any report block grouped by one of these
    # sparse, agent-entered fields. ON by default, unlike everything else
    # here: a chart built on a half-filled column that does not say so invites
    # precisely the wrong conclusion.
    report_coverage_disclosure: bool = True
    # Twilio content SIDs for approved WhatsApp templates, as a JSON object keyed
    # pic_alert / dealer_alert / sla_alert / agent_unavailable_alert. Empty (or
    # malformed) keeps today's free-text alerts. See deploy/twilio/whatsapp-templates.md.
    whatsapp_template_sids_json: str = ""
    # Mock mode for STAFF WhatsApp alerts (pic/dealer/SLA/agent-unavailable/ladder):
    # nothing goes to Twilio; each alert becomes a private note on the case showing
    # what would be sent. For use until Proton's own Meta Business account is
    # connected. Customer-facing WhatsApp is never affected.
    whatsapp_alerts_mock_enabled: bool = False
    # Public https base of the CRM, used for the case link in WhatsApp alerts.
    crm_public_url: str = ""
    escalation_level2_whatsapp: str = ""  # E.164, e.g. "+60112345678"
    escalation_tier2_hours: float = 4.0  # hours after first breach before level-2 alert

    # EM-7: two-thread email escalation for natively-escalated Email-channel
    # conversations (agent applies the `escalate` label). Independent of the
    # AI-driven escalation_email_enabled/escalation_cc_pic pair above, which
    # covers a different trigger (the AI's own autonomous handoff decision).
    email_escalation_ack_enabled: bool = False
    email_escalation_ack_template: str = (
        "Your case has been escalated to a specialist team who will follow up shortly."
    )
    # dealer slug -> email, e.g. {"kl_pj": "kl-pj-service@dealer.example"}.
    # Empty (default) means no dealer email is ever sent.
    dealer_email_map_json: str = ""

    # How long the customer may wait AFTER a dealer/PIC has answered the
    # escalation (features/chat/customer_update.py). Appendix B B-EM-05 gives
    # the agent 4 working hours to pass that answer on; nothing measured it
    # before. Off by default: with the flag off no clock exists, no field is
    # surfaced and no breach can fire.
    escalation_customer_update_enabled: bool = False
    escalation_customer_update_hours: float = 4.0

    # The five-step dealer ladder (features/chat/escalation_ladder.py). Off by
    # default; EM-7's one-shot escalation is unchanged while it is off.
    escalation_policy_enabled: bool = False
    # Dry run defaults ON, so enabling the ladder cannot send mail on the
    # first deploy: the sweep logs what it would send, to whom, at what time,
    # and touches nothing. A ladder firing on wrong timers damages a real
    # business relationship and is not recoverable with a hotfix, so a
    # tenant's first week of ladder output is meant to be read, not sent.
    escalation_policy_dry_run: bool = True
    escalation_policy_scan_interval_seconds: int = 300
    # Operator override for the step table: a JSON list of
    # {step_no, delay_working_hours, to_roles[], cc_roles[], label, channel}.
    # Empty = the SOP's five steps. Malformed = the SOP's five steps, logged
    # -- never a half-parsed ladder with a rung silently missing.
    escalation_policy_steps_json: str = ""

    # E1: WhatsApp reminders to PIC / dealer-role numbers (approved templates
    # only, never free text; ladder rungs also need "whatsapp" in the step's
    # channels). Off = no new Twilio calls. Dry run follows
    # ESCALATION_POLICY_DRY_RUN.
    escalation_whatsapp_enabled: bool = False

    # Send escalation mail as a designed HTML email (case number, CRM link, the
    # agent's message, the customer's photo) alongside the plain-text part.
    # Off (default) = the plain-text mail, byte-identical to today.
    escalation_html_email_enabled: bool = False

    # The CRM's Escalate dialog API (GET/POST /escalation/dialog/{id}): pick
    # departments and dealers, email only those not yet notified. Off (default)
    # = both routes 404. Needs RBAC on: callers act as themselves (cases.manage).
    escalate_dialog_enabled: bool = False

    # Master and child cases (docs/proposals/2026-12-11-master-child-cases.md):
    # GET/POST/DELETE /case-links/{id}, the child's `master_case_id` attribute
    # honoured by the SLA engine, the escalation ladder, the Escalate dialog
    # and the BigQuery sync. Off (default) = the routes 404 and a stray
    # `master_case_id` attribute changes nothing anywhere. Needs RBAC on:
    # callers act as themselves (cases.manage). Read by the agent too (the
    # close-the-children cascade).
    master_child_cases_enabled: bool = False

    # Reply-To template for escalation mail, e.g.
    # "support+case{conv_id}@proton.example". Empty (default) means no
    # Reply-To and no [CASE-n] subject tag -- mail is byte-identical to
    # pre-reply-loop behavior. `{conv_id}` is the only placeholder.
    escalation_reply_to_template: str = ""

    # --- P7: AI conversational quality --------------------------------------
    # Nine settings, all default-off/default-zero, so a tenant that sets none
    # of them gets byte-identical behaviour to before P7: sentiment stays
    # unclassified, no translate action exists, FAQ ranking is pure semantic
    # search, media attachments get today's generic instruction, and nothing
    # is auto-summarised or indexed on resolve.

    # Task 1: classify sentiment per turn (an extra tool argument on the
    # existing per-turn Gemini call, never a second round-trip) and write
    # session_state["sentiment"], which the existing ticket-creation gate and
    # API response already read. Off = the field stays None, exactly as today.
    sentiment_classifier_enabled: bool = False
    # Task 2: replace the static "## Tone" persona paragraph with one selected
    # by the current sentiment (operator-editable in Knowledge Settings).
    # Inert without sentiment_classifier_enabled above. Off = the static
    # paragraph, unchanged.
    sentiment_tone_adjustment_enabled: bool = False
    # Task 3: the agent-facing translate action (POST /assist/translate) that
    # renders an inbound message in the agent's own language as a private
    # note, on demand. Off = no translate action exists.
    translation_enabled: bool = False
    # Task 3: OUTBOUND Tamil replies to CUSTOMERS specifically. This is a
    # separate, one-directional gate and is NOT symmetric with
    # translation_enabled above: inbound Tamil translation (so an agent can
    # READ a Tamil message) is enabled by translation_enabled alone and is
    # useful now -- an imperfect translation an agent reads is far better
    # than a message they cannot read at all. Outbound Tamil sends unverified
    # machine translation directly to a customer in a regulated automotive-
    # support context, and ships disabled on purpose pending a signed-off
    # evaluation (30 real Tamil enquiries, scored by a Tamil speaker). Do not
    # flip this just because translation_enabled is on -- keep it False until
    # that evaluation exists.
    translation_outbound_tamil_enabled: bool = False
    # Task 4: weight given to a keyword-overlap score (against the authored
    # FAQ `keywords` field) blended into `_rank`'s cosine-similarity ranking.
    # 0.0 is not merely "off" -- it is required to reproduce today's ranking
    # EXACTLY, entry for entry and score for score. That equivalence is the
    # entire safety argument for shipping hybrid ranking onto a live tenant:
    # a defaulted call must be provably identical to the pre-P7 call, not
    # just similar. Raise it only after the calibration evaluation set
    # (task 10) shows a net improvement -- a large weight would regress the
    # common case (semantic search, which already works) to fix the rare one
    # (exact codes like e.MAS7 that embed poorly).
    faq_keyword_weight: float = 0.0
    # Task 7: a transient, dismissible FAQ-suggestion strip rendered above the
    # fork's composer when a suggestion's confidence exceeds a threshold.
    # Off = side panel only -- an agent's typing path is left alone by
    # default.
    faq_suggestion_popup_enabled: bool = False
    # Task 8: append a media-diagnosis instruction (describe what's visible,
    # name the likely fault, state a confidence level, ask at most one
    # follow-up question) whenever an image/video part reaches the model.
    # Off = today's generic instruction, unchanged.
    media_diagnosis_prompt_enabled: bool = False
    # Task 9: index a resolved conversation's SUMMARY (never its transcript)
    # into its own pgvector namespace, separate from the authored FAQ corpus,
    # so it can be purged independently of curated content and its
    # suggestions labelled in the panel as machine-generated rather than
    # approved guidance. This is a PII mitigation, not PII masking (the real
    # fix is R16, blocked on Q7) -- off by default for that reason.
    # Off = nothing indexed.
    resolved_case_index_enabled: bool = False
    # Task 9: fire the existing agent-triggered POST /assist/summarize
    # automatically on the resolve event and post the summary as a private
    # note; idempotent per resolve -- a case resolved, reopened and resolved
    # again appends a second summary rather than overwriting the first. Off =
    # summaries stay agent-triggered only, exactly as today. Independent of
    # resolved_case_index_enabled above -- the two share a resolve-event
    # handler, not a dependency.
    auto_summary_on_resolve_enabled: bool = False

    # --- P8: AI & agent measurement -----------------------------------------
    # Six settings, all default-off/default-zero, so a tenant that sets none
    # of them gets byte-identical behaviour to before P8: no Gemini call here
    # is metered, no cost view exists, no NPS question is ever asked, CSAT
    # stays channel-level only, and QA stays the existing channel-agnostic
    # human rubric.

    # Task 2: master switch for the metering wrapper every backend Gemini
    # call site is routed through (the client-boundary wrapper, not a
    # per-call-site change -- see metered_genai.py). Off = the wrapper
    # records nothing and adds no latency; the backend keeps recording zero
    # token counts, exactly as today. On = every wrapped call writes a
    # TokenUsage row.
    #
    # MISSING USAGE METADATA RECORDS None, NEVER 0. A zero-token call is a
    # real, observed thing; "we did not capture it" is a different thing, and
    # a cost report that conflates the two UNDERSTATES SPEND, silently, in
    # the direction that looks good. Every reader of token_usage.py or
    # ai_actions' output_tokens/cached_tokens columns must preserve this
    # distinction -- do not "simplify" a missing value to 0.
    token_metering_enabled: bool = False
    # Task 4: mounts GET /metrics/ai-cost and the v_ai_cost view (day x
    # service x surface x model). Off = no cost endpoint, no view. Meaningful
    # only once token_metering_enabled has been on long enough to have rows
    # to report on; an unpriced model is reported as "unpriced", never as
    # free, so a new model never silently shows a $0 cost.
    ai_cost_reporting_enabled: bool = False
    # Task 5: fraction (0.0-1.0) of end-of-conversation surveys that ask NPS
    # ("how likely are you to recommend") INSTEAD OF CSAT, for the sampled
    # fraction -- never both, since asking both halves the response rate for
    # each. 0.0 (default) = no NPS question is ever asked, exactly as today;
    # v_nps_by_agent stays correctly empty rather than sparse. Attribution is
    # to the agent assigned at the moment the survey is answered, recorded
    # then and never re-derived from a later reassignment.
    nps_sample_rate: float = 0.0
    # Task 6: mounts v_csat_by_agent, a sibling of v_csat (which this does
    # NOT change -- existing dashboards read it). Off = CSAT stays
    # channel-level only, byte-identical to today.
    #
    # EVERY RATE METRIC RETURNS ITS DENOMINATOR, NO EXCEPTIONS. A per-agent
    # score without a sample-size count is how a measurement becomes an
    # industrial-relations grievance -- v_csat_by_agent always returns the
    # rating count alongside the average, flag on or off.
    csat_by_agent_enabled: bool = False
    # Task 6: an agent with fewer ratings than this is excluded from ranked
    # league-table views (but still appears, with their count, in the
    # unranked listing -- suppressed from rankings, never from existence).
    # 10 is arbitrary but non-zero on purpose: a bare Settings() must not
    # silently produce n=1 "rankings". Inert while csat_by_agent_enabled is
    # off.
    csat_ranking_min_samples: int = 10
    # Task 7: adds a `channel` dimension to QA records and, for calls, the
    # five-criterion rubric (greeting, identification, resolution, closing,
    # compliance) scored as a percentage against P5's targets-store 85%
    # value. Off = today's channel-agnostic manual qa_labels mechanism,
    # unchanged; v_quality is unaffected. Manual only, deliberately -- the
    # phone transcript path has never run against a real Twilio call, so
    # automated scoring on it would be confident noise (see
    # docs/testing/phone-channel-package-c-verification.md).
    call_qa_enabled: bool = False

    # --- P9: notification & alerting UX --------------------------------------
    # All default-off/default-inert, so a tenant that sets none of these gets
    # byte-identical behaviour to before P9: no new alert surface, no hourly
    # detector, no freshness banner.
    #
    # Task 2/3. **This setting does not currently gate anything.** The alert
    # module ships in fork patch 0057 and the only switch its client reads is
    # `hasFeature('inbound_alerts')`, from the fork's PROTON_FEATURES list; this
    # setting does not populate that and no endpoint reports it to the frontend,
    # so the two are independent switches. Same gap as
    # faq_suggestion_popup_enabled -- blocked-work register 3g/3h. Kept because
    # unifying them is the recorded fix (it needs main.py + tenant env +
    # compose), and deleting it would lose the only backend-side record that the
    # feature exists.
    #
    # What the module does once PROTON_FEATURES enables it: moves the three
    # working alert primitives (toast, sound, desktop notification) out of the
    # my-tasks iframe and into the Chatwoot fork, subscribed to the ActionCable
    # stream the SPA already uses. my-tasks keeps its SLA alerts either way --
    # this is an ADDITION, and breaking my-tasks would trade a working alert
    # surface for a new one.
    inbound_alerts_enabled: bool = False
    # Task 1/6: the per-agent alert-rule store and the preferences UI behind it.
    # Off = no rules exist and no preferences page is mounted, so every agent
    # gets the built-in defaults.
    alert_rules_enabled: bool = False
    # new_inbound's default channels, comma-separated from sound,desktop,toast
    # (features/alerts/rules_store.defaults_for). Blank = the built-in
    # toast-only default. A stored account rule or agent override still wins.
    # Proton: "sound,desktop,toast" (MOM 10 Dec #10).
    inbound_alert_default_channels: str = ""
    # Task 4: the hourly channel-volume anomaly detector.
    #
    # Two properties are load-bearing and easy to "simplify" into uselessness.
    # First, the baseline is SAME-HOUR-ACROSS-DAYS (this Tuesday 14:00 against
    # recent 14:00s), never trailing hours -- a trailing-hours baseline flags
    # every lunchtime dip as an anomaly. Second, the minimum-volume floor below
    # is mandatory, not a refinement: without it the detector alerts every night
    # at 03:00, when two messages instead of the usual one is a 100% deviation.
    anomaly_hourly_enabled: bool = False
    # Deliberately LOOSER than the daily detector's anomaly_zscore_k (3.0):
    # hourly buckets are smaller and noisier, so reusing the daily threshold
    # would produce alerts nobody can act on. Tuned for signal an operator will
    # actually respond to rather than for statistical purity.
    anomaly_hourly_zscore_k: float = 3.5
    # The mandatory floor. An hour with fewer than this many conversations is
    # never flagged, however large its deviation looks -- see anomaly_hourly_
    # enabled above for why 03:00 makes this non-optional. Lower than the daily
    # anomaly_min_baseline (20) because an hour legitimately carries far less
    # volume than a day.
    anomaly_hourly_min_baseline: int = 5
    # Task 35 (RFP 4.79): the four anomaly thresholds above (daily k/floor,
    # hourly k/floor) become editable in the CRM (GET/PUT
    # /admin/anomaly-thresholds, `alerts.manage`, Firestore collection
    # `anomaly_thresholds`). The env values stay the defaults a grain falls back
    # to when nothing is stored or the store cannot be read. Both anomaly
    # endpoints apply the values in force at request time -- no view rebuild --
    # and echo them with `thresholds_source: admin|env`. Off = the admin routes
    # 404 and both endpoints are byte-identical to today.
    anomaly_thresholds_admin_enabled: bool = False
    # Task 5: the shared as-of/source freshness contract on every report page.
    # Off = pages render exactly as today, with no freshness line. On, a page
    # states what its numbers are as-of and where they came from: alerting and
    # the anomaly page are live, while BigQuery-backed dashboards are a batch
    # sync (metrics_sync_interval_hours, default 6) and say so. The point is
    # that a difference between a dashboard figure and the live CRM is EXPECTED,
    # and its size becomes visible instead of being read as a bug.
    dashboard_freshness_enabled: bool = False

    # --- P10: self-service taxonomy admin, category->department, data-scoped
    # RBAC -------------------------------------------------------------------
    # Four settings, all default-off, so a tenant that sets none of them is
    # byte-identical to today: no taxonomy admin store is consulted (the
    # CASE_TAXONOMY_JSON/CASE_TYPE_OPTIONS_JSON/CASE_DETAIL_OPTIONS_JSON env
    # vars stay the live source, exactly as before this package), no
    # department is ever suggested from a category, and every role resolves
    # to the account-wide scope it has always had.
    #
    # Task 1/2/3/4: mounts the Firestore-backed taxonomy store's admin CRUD
    # endpoints (features/taxonomy/router.py) and seeds the store on boot. It
    # does NOT push anything into Chatwoot -- the attribute-definition sync has
    # its own flag below and is off. Off = those endpoints 404 (so the fork's
    # admin page does not render) and CASE_TAXONOMY_JSON/CASE_TYPE_OPTIONS_JSON/
    # CASE_DETAIL_OPTIONS_JSON remain the only source, read exactly as before
    # -- this flag does not stop them being read.
    #
    # ON DOES NOT MEAN "SWITCH SOURCE": once a tenant's store has been seeded
    # (task 2's seed.py, non-destructive), those three env vars become the
    # SEED only -- editing them afterwards has no further effect. An operator
    # edits the taxonomy through the admin endpoints/page instead.
    #
    # RETIRE, NEVER DELETE. There is deliberately no delete method on the
    # store (see features/taxonomy/store.py) -- a category attached to
    # historical cases must stay resolvable forever, or reports grouped by
    # category silently lose rows and a case's own category field stops
    # resolving. "Retire" hides a node from the active tree/picker and keeps
    # it readable by key. This is a constraint a later "simplification" could
    # easily remove by re-adding delete; don't.
    #
    # THE STORE IS AUTHORITATIVE; THE CHATWOOT SYNC IS DOWNSTREAM. A write
    # lands in the store first and always succeeds or fails atomically on its
    # own; the push into Chatwoot's custom-attribute definition happens after,
    # and if IT fails the store is NOT rolled back -- the operator's edit is
    # never silently discarded by a transient Chatwoot API error. A failed
    # sync instead surfaces an explicit out-of-sync/retry state. Do not
    # "simplify" this into a single transactional write that undoes the store
    # change on sync failure -- that trades a visible retry for a silent data
    # loss.
    taxonomy_admin_enabled: bool = False
    # Task 3's Chatwoot custom-attribute push, split out of the flag above.
    # On -> every save/retire on the taxonomy admin page rewrites the
    # case_category / case_subcategory / case_detail / case_type list values
    # from the store's ACTIVE nodes, so agents see the change on their next
    # page load.
    #
    # FIX-76 (TAX-002) rewrote `features/taxonomy/chatwoot_sync.py` to write
    # exactly what fork patch 0050's prefix cascade reads and what
    # `chatwoot-config/provision_case_taxonomy.py` provisioned: "Division",
    # "Division: Category", "Division: Category: Detail". Before that it wrote
    # the case TYPES into case_category and bare detail labels into
    # case_detail (killing the cascade), renamed the sidebar labels, and
    # PATCHed by key where Chatwoot wants the id -- which is why this was
    # pinned off. For the seeded Appendix A taxonomy the new output is
    # byte-identical to the live pickers except one detail the store cannot
    # hold ("Charging: Public Charging: Others", case-collapsed into "...:
    # others" at seed time). It never writes an empty list, so a failed
    # Firestore read cannot wipe the pickers.
    #
    # Still default-off: turning it on changes the live pickers on the next
    # save. Run the dry run first, inside the backend container:
    #   python -m chatbot.features.taxonomy.chatwoot_sync          # read-only
    #   python -m chatbot.features.taxonomy.chatwoot_sync --apply  # one-off
    # Retired values a conversation still carries stay displayed through fork
    # patch 0109 -- deploy that image before (or with) turning this on.
    taxonomy_chatwoot_sync_enabled: bool = False
    # Task 26b: at boot, create (never update/delete) the Chatwoot conversation
    # attribute definitions delay_reason / wip_action_taken / wip_next_action so
    # agents can fill the report WIP fields in the sidebar. Independent of the
    # taxonomy sync above.
    wip_fields_definitions_enabled: bool = False
    # Task 5: gates GET /admin/taxonomy/coverage (active categories with no
    # mapped department; dept_* slugs no category maps to). Off = that endpoint
    # 404s. Also requires taxonomy_admin_enabled, since the store is what the
    # report reads. `taxonomy/router.py::_check_coverage_enabled` is the
    # consumer; test_p10_wiring.py drives both states through the real app.
    #
    # WHAT THIS DOES NOT DO YET: `TaxonomyNode.department` exists and the
    # coverage report reads it, but nothing suggests a dept_<slug> label to an
    # agent from it -- the escalation suggestion path was never wired, so
    # category and escalation-department remain the two disconnected taxonomies
    # they are today. The half that shipped is the operationally valuable half:
    # the report that makes a correctly-categorised-but-unroutable case visible
    # before it fails silently at escalation time.
    #
    # When the suggestion is built it must be SUGGEST-ONLY, matching the
    # existing AI-suggested escalation department (dept_suggestion.py, da6c335):
    # pre-fill a value the agent can override, and record the override.
    # Auto-applying it would misroute exactly the exceptional cases that get
    # escalated -- the ones where the category is right and the department
    # genuinely isn't the mapped default. Never wire this to apply the label
    # without a human confirming it.
    category_department_mapping_enabled: bool = False
    # Wave 2 Task 29 (FIX-49; RFP 2026_028 2.2.5, PDPA 2010): PII masking.
    # On: backend responses shown to people -- Customer 360, RSA incidents
    # and their CSV export, case-record fields, AI activity previews -- mask
    # phone, e-mail, MyKad/IC, VIN/chassis, card (Luhn) and passport numbers
    # for any caller without `pii.view` (administrator by seed; superadmin
    # always unmasked). Fail closed: an unidentified caller is masked. Off =
    # byte-identical responses. Never applied to what is sent to the LLM or
    # to escalation recipients. Rules: features/privacy/pii.py. Requires
    # RBAC_ENABLED (refused at boot otherwise). The fork's contact sidebar and
    # contact list mask on the client from patch 0085 (GET /authz/me/pii).
    # (Declared here, not after data_scoped_rbac_enabled: that field anchors
    # the P11 block in test_p11_flags.py.)
    pii_masking_enabled: bool = False
    # Wave 2 Task 28 (FIX-48; RFP 2026_028 4.83): data-scoped permissions.
    # On: every backend-owned data surface narrows to the caller's effective
    # scope (union of their roles' scopes over inbox ids / team ids / dealer
    # slugs / departments; administrator and superadmin unrestricted) --
    # Customer 360, case fields, reports (/metrics/*), the escalation-routing
    # admin, RSA incidents and the AI activity monitor. See
    # `features/authz/data_scope.py` for the rules and enforcement points.
    #
    # DEFAULT-PRESERVING: a role with no scope restricts nothing, so turning
    # this on changes nothing until an operator saves a scope on a role (Roles
    # & Permissions page, fork patch 0084). With it on, the scoped surfaces
    # need a Chatwoot session (the shared x-api-key carries no person); the
    # fork's reports client sends one from patch 0084 on, so deploy that image
    # before flipping this. FAIL CLOSED: an unreadable scope is "nothing",
    # never "everything". Requires RBAC_ENABLED (refused at boot otherwise).
    #
    # Not governed: Chatwoot's own conversation lists (inbox views and the
    # fork's Cases list read Chatwoot directly) -- those follow Chatwoot inbox
    # membership; keep membership in line with each user's inbox scope.
    data_scoped_rbac_enabled: bool = False

    # --- P11: voice partials (DTMF menu, after-hours, voicemail, retention) ---
    # Six default-off and one deliberately default-ON. NOTE UP FRONT: no real
    # Twilio call has ever reached any of this code, so nothing in this block may
    # be reported as MET on the strength of the suite alone -- see
    # docs/testing/phone-channel-package-c-verification.md and the blocked-work
    # register. Three of the seven currently have no consumer; each says so.
    #
    # Gates the in-CRM call-recording player: GET /calls/{conversation_id}/
    # recording (+ /audio, /transcript, POST /retranscribe) in
    # features/chat/phone/recording_router.py, mounted in main.py, permission
    # call_recording.listen. Off = 404 for a permitted caller. Finds the call's
    # archived object (PHONE_RECORDING_ARCHIVE_*) from the conversation's
    # `call_recording_object` attribute or, for older calls, its archive note;
    # streams it from GCS with the backend's service account behind a
    # short-lived HMAC link; every play is an audit-log row.
    call_recording_retrieval_enabled: bool = False
    # Task 31 (FIX-31): on -> `/voice/phone/incoming` answers with the Proton
    # SOP's DTMF IVR (features/chat/phone/ivr.py + ivr_router.py) instead of
    # going straight into the AI voice bridge: bilingual welcome, 1 English /
    # 2 Bahasa Melayu, then 1 RSA / 2 Inquiry / 3 Complaint / 0 repeat. Needs
    # twilio_auth_token and twilio_webhook_base_url (every IVR webhook is
    # signature-checked); without either it logs and serves today's bridge.
    # Off -> the IVR routes are not registered and the incoming TwiML is
    # byte-identical to before.
    phone_dtmf_menu_enabled: bool = False
    # Task 31: read by `after_hours.py::evaluate_after_hours_call`, which the
    # IVR menu calls after the category choice. On -> outside the SOP office
    # hours (phone_ivr_* below) a non-RSA caller hears the bilingual
    # after-hours message (then voicemail, if phone_voicemail_ingest_enabled).
    # Task 4: also on the AI path (menu off), together with
    # phone_voicemail_ingest_enabled and the call queue (phone_queue_enabled):
    # when a handoff finds nobody / rings out and the tenant's Chatwoot inbox
    # working hours say closed, a non-urgent caller hears the after-hours
    # message and leaves a voicemail instead of joining the queue. Urgent
    # (breakdown/safety) callers -- from the dial-status branch and the AI
    # bridge alike -- still join the queue as urgent visits at night while
    # phone_rsa_after_hours_bypass is on, and the queue's max-wait ending
    # dials phone_ivr_rsa_number. Hours lookup failure -> in hours.
    phone_after_hours_enabled: bool = False
    # DEFAULT ON -- the only default-on flag in this programme, and deliberately
    # so. §8.1.6 requires roadside assistance 24/7, so when the after-hours path
    # does run, an out-of-hours RSA caller must reach help rather than a
    # closed-for-the-day message: a stranded motorist at 2 a.m. hitting a
    # voicemail box is the one failure in this package with a safety dimension
    # rather than a reporting one. It takes effect only in combination with
    # phone_after_hours_enabled. Turning it OFF is a deliberate act and is logged
    # as one (`after_hours_bypass_disabled_by_config`). Do not "tidy" this to
    # False for consistency with its neighbours.
    phone_rsa_after_hours_bypass: bool = True
    # Task 31: on -> the IVR records a voicemail (after hours, or when the
    # agent ring stage ends unanswered) and `/voice/phone/ivr/voicemail` turns
    # it into a Chatwoot conversation on the phone inbox with the recording
    # link, tagged `voicemail` (voicemail_ingest.py::ingest_voicemail). The
    # transcript is added when phone_recording_transcription_enabled is on.
    # Task 4: with the menu off, on -> only `/voice/phone/ivr/voicemail` is
    # registered, used by the AI path's after-hours message (with
    # phone_after_hours_enabled) and the call queue's max-wait voicemail.
    phone_voicemail_ingest_enabled: bool = False
    # **DOES NOT CURRENTLY GATE ANYTHING.** Task 6 (per-utterance transcript
    # flush when a human agent is on the call, vs today's fifteen-second cadence
    # for an AI-only call) was not implemented: `transcript_sink.py` is unchanged
    # and no code reads this. Note the existing, separate
    # `phone_transcript_live_enabled` is what actually controls today's live
    # transcript -- do not confuse the two.
    phone_live_transcript_enabled: bool = False
    # Read by `retention.py::start_recording_retention_job`, which `main.py`
    # calls: on -> a daily tick is scheduled, the first one an interval after
    # boot (never at boot, so a crash-looping container cannot drive a deletion
    # pass per restart). The tick DELETES NOTHING and marks nothing deleted
    # unless a candidate source and a recording deleter are both injected, and
    # neither exists yet -- there is no Twilio recording-delete adapter and no
    # store that lists recordings due for purge. So on means "the schedule and
    # the reporting are real"; **the 90-day policy is still not in force on any
    # tenant**, and turning this on does not change that.
    phone_retention_job_enabled: bool = False

    # --- Call-recording player (after the P11 block on purpose: test_p11_flags
    # pins that block to its seven flags). Consumer: features/chat/phone/
    # recording_router.py, gated by call_recording_retrieval_enabled above.
    # HMAC key for the player's short-lived audio/transcript links. Empty (or
    # under 32 characters) -> the player answers 503 rather than signing with a
    # guessable key. Generate with `openssl rand -hex 32`; rotating it only
    # invalidates links minted in the last few minutes.
    call_recording_signing_secret: str = ""
    # Lifetime of one player link, seconds. Clamped to 30..300: the link is a
    # bearer credential (an <audio> element cannot send the Chatwoot session
    # headers), so it must stay short; the panel re-mints on expiry.
    call_recording_url_ttl_seconds: int = 300
    # Minimum seconds between two re-transcriptions of one conversation (each
    # is a full Gemini audio call). 429 inside the window.
    call_recording_retranscribe_cooldown_seconds: int = 600
    # Re-transcription caps per rolling hour, in-process (one backend container
    # per tenant): per requesting user, and across the tenant. 0 = no cap.
    # Each run is one full-call Gemini audio request, so these bound cost even
    # when many different conversations are re-run.
    call_recording_retranscribe_user_hourly_cap: int = 5
    call_recording_retranscribe_global_hourly_cap: int = 30
    # Post-call transcriber prompt: off -> the original prompt, byte-identical;
    # on -> the Proton glossary (models, PRO-NET, RSA, DealerStore dealer names)
    # plus the Malay/English/Mandarin/Tamil, no-noise-scripts, [inaudible]
    # rules (features/chat/phone/recording_glossary.py). Proton-specific
    # vocabulary, so default off; proton sets it true.
    phone_transcript_glossary_enabled: bool = False

    @field_validator("call_recording_url_ttl_seconds", mode="before")
    @classmethod
    def _recording_ttl_clamped(cls, v: object) -> int:
        # A typo must not stop the backend booting; anything unreadable is the
        # default and anything out of range is pulled back inside it.
        try:
            ttl = int(str(v).strip())
        except ValueError:
            return 300
        return max(30, min(300, ttl))

    # --- Task 31: IVR routing, timings, office hours and voices ---
    # Outside the P11 block on purpose (test_p11_flags pins that block to
    # exactly seven settings). Read by phone/ivr.py and ivr_router.py.
    # Where Inquiry/Complaint (and a caller who never chose) go in office
    # hours: "ai" = the AI voice bridge (today's live path, the default);
    # "agent" = ring agents (online softphones, else phone_handoff_target_number)
    # with the SOP's queue-busy prompt. "agent" with no target -> "ai".
    phone_ivr_non_rsa_route: str = "ai"
    # E.164 RSA line, dialled 24/7 for menu option 1. Empty -> the AI bridge
    # takes RSA calls (24/7), as today. A placeholder number refuses boot.
    phone_ivr_rsa_number: str = ""
    # SOP B28: queue-busy prompt after this many seconds of ringing (non-RSA).
    phone_ivr_queue_busy_after_seconds: int = 10
    # SOP B32: agent must attend within this many seconds (total ring time).
    phone_ivr_agent_attend_seconds: int = 20
    phone_ivr_gather_timeout_seconds: int = 5
    phone_ivr_voicemail_max_seconds: int = 120
    # Upper bound on opening the Chatwoot case before dialling a person
    # (agent route / RSA line). On timeout the call is dialled without a
    # conversation_id; keep well under Twilio's 15 s webhook timeout.
    phone_ivr_case_open_timeout_seconds: float = 3.0
    # SOP office hours. Mon-Fri weekday window; Sat, Sun and the listed public
    # holidays (comma-separated YYYY-MM-DD, local dates) the weekend window.
    # Malformed values fail OPEN (treated as in hours), logged.
    phone_ivr_timezone: str = "Asia/Kuala_Lumpur"
    phone_ivr_weekday_hours: str = "08:30-17:30"
    phone_ivr_weekend_hours: str = "09:00-17:00"
    # Malaysian national public holidays 2026 (same list as the Studio flow).
    # Keep current every year.
    phone_ivr_public_holidays: str = (
        "2026-01-01,2026-02-17,2026-02-18,2026-03-21,2026-03-22,2026-05-01,"
        "2026-05-27,2026-05-31,2026-06-01,2026-06-17,2026-08-25,2026-08-31,"
        "2026-09-16,2026-11-08,2026-12-25"
    )
    # SOP B12: female voice. Twilio <Say voice=...> ids. Amazon Polly has no
    # Malay voice, so both default to Google's female Standard voices (the
    # same ids twiml.py and the Studio flow use).
    phone_tts_voice_en: str = "Google.en-US-Standard-C"
    phone_tts_voice_ms: str = "Google.ms-MY-Standard-A"

    # --- P13: authorisation/case audit-log retention ------------------------
    # Both of these were previously read by `authz/audit_purge.py` via
    # `getattr(settings, ..., default)` and were NOT declared here, so no
    # environment variable configured or disabled the purge, and the job's own
    # disable test set an attribute pydantic had never declared -- it passed
    # while the flag did not exist. Declared fields, so a typo'd or removed
    # field is now an AttributeError at the call site rather than a silent
    # default.
    #
    # Off by default, and the default must stay off: this is a job whose whole
    # purpose is deleting rows from the trail that exists to be consulted after
    # something goes wrong.
    audit_purge_job_enabled: bool = False
    # 2557 = 7*365 + 2 leap days, the same arithmetic
    # `docs/runbooks/data-retention.md` §4 uses for the BigQuery seven-year
    # expiration. Deliberately NOT 365 (the value the unreachable code assumed):
    # §4.84 requires operations data to be retained at least seven years, and
    # the authorisation trail is operations data, so a 365-day default would
    # have made "turn the purge on" a contract breach performed by a default
    # nobody chose. Shorten it per tenant only against a written retention
    # decision. Must be >= 1 (see `_retention_windows_are_positive`).
    audit_log_retention_days: int = 2557

    # --- Term dictionary -------------------------------------------------
    # Which vocabulary this tenant's UI renders. Default "automotive" is
    # DEFAULT-PRESERVING, not a product statement: unset means today's
    # wording, byte-identical, which is what every tenant deployed before the
    # dictionary existed needs. proton has no value set and must keep saying
    # Dealer/Vehicle/RSA/WIP with nothing written and nothing deployed.
    #
    # The cost is that the product's default vocabulary is a vertical, so a
    # tenant provisioned without TERM_PROFILE=generic would show a bank the
    # word "Dealer". That is the safer failure: it is loud and immediate,
    # caught the first time anyone opens the new tenant. The other direction
    # is silent and lands on a live customer during an unrelated deploy.
    # add-tenant.sh writes TERM_PROFILE=generic so neither happens.
    #
    # A superadmin's stored choice overrides this; see term_dictionary.py.
    term_profile: Literal["generic", "automotive"] = "automotive"

    # --- Phase 2: reply modes (after the term dictionary on purpose: the phase tests slice fields by anchor) ---
    # TEAM_REPLY_ENABLED: dealer replies are linked and marked on every
    # reply, and the Escalate dialog's round note carries who was emailed.
    # Read by the backend AND the agent. Default off = today's notes.
    team_reply_enabled: bool = False
    # CASE_NOTE_MARKER: "first_line" (marker line in the note) or
    # "content_attributes" (kind carried in content_attributes).
    case_note_marker: str = "first_line"
    # TEAM_REPLY_FORWARD_ENABLED: a dealer reply that left people out is
    # forwarded to them by the backend. Read by the backend AND the agent;
    # inert without TEAM_REPLY_ENABLED.
    team_reply_forward_enabled: bool = False

    # Settings configurations
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @model_validator(mode="after")
    def _data_scoping_requires_rbac(self) -> Settings:
        """`DATA_SCOPED_RBAC_ENABLED` without `RBAC_ENABLED` would restrict
        nothing (no session -> no person -> no scope), so refuse to boot.

        A data-access flag that silently does nothing is the dangerous shape:
        an operator configures a dealer-scoped role, reasonably believes that
        user is confined, and nothing in the product says otherwise.
        """
        if self.data_scoped_rbac_enabled and not self.rbac_enabled:
            raise ValueError(
                "DATA_SCOPED_RBAC_ENABLED requires RBAC_ENABLED=true: data scopes "
                "are resolved from the caller's Chatwoot session and RBAC roles."
            )
        return self

    @model_validator(mode="after")
    def _pii_masking_requires_rbac(self) -> Settings:
        """Without RBAC there is no person, so nobody could hold `pii.view`
        and everyone would be masked -- refuse rather than boot into that."""
        if self.pii_masking_enabled and not self.rbac_enabled:
            raise ValueError(
                "PII_MASKING_ENABLED requires RBAC_ENABLED=true: who sees personal "
                "data unmasked is decided by the pii.view permission."
            )
        return self

    @model_validator(mode="after")
    def _phone_flag_dependencies(self) -> Settings:
        """Package C whole-branch review fix (Important 10): recording and
        handoff DEPEND on phone_transcript_live_enabled -- fail fast rather
        than lose a callback's write.

        Both features have a Twilio callback that fires after the call and
        resolves its conversation with ``find_conversation_ticket``, which
        never creates. With ``phone_transcript_live_enabled`` off, the
        conversation only comes into existence inside ``PhoneBridge.
        finalize()``. Twilio's recording-status callback, or a 30s
        ``no-answer`` dial-status, can easily win that race -- classification
        alone can add up to 10s to finalize() -- and when it does,
        ``find_conversation_ticket`` returns ``None``, the handler answers
        **200**, and Twilio never retries. A recording, or an owed
        ``unanswered_handoff`` tag, is then silently gone with only a log
        line.

        Making the dependency structural is the only fix that cannot be
        misconfigured: with the ticket created at the Twilio "start" event,
        it always exists before either callback can fire. Enforced here so a
        bad combination is a startup error with a readable message (see
        ``create_app``/``get_settings``, both of which construct Settings
        eagerly), never a silently-dropped write in production.
        """
        missing = [
            name
            for name, enabled in (
                ("PHONE_RECORDING_ENABLED", self.phone_recording_enabled),
                ("PHONE_HANDOFF_ENABLED", self.phone_handoff_enabled),
            )
            if enabled
        ]
        if missing and not self.phone_transcript_live_enabled:
            raise ValueError(
                f"{'/'.join(missing)} requires PHONE_TRANSCRIPT_LIVE_ENABLED=true. "
                "Those features' Twilio callbacks resolve the conversation by session "
                "id and never create one, so without the ticket being created at call "
                "start they can fire before it exists and their write (recording "
                "attachment, unanswered_handoff tag) is silently lost -- Twilio does "
                "not retry a 200. Enable PHONE_TRANSCRIPT_LIVE_ENABLED first."
            )
        if self.phone_hold_transfer_enabled and not self.phone_agent_softphone_enabled:
            raise ValueError(
                "PHONE_HOLD_TRANSFER_ENABLED requires PHONE_AGENT_SOFTPHONE_ENABLED=true: "
                "hold and transfer act on a call an agent answered in the softphone."
            )
        if self.phone_l2_callback_label.strip().lower() == "escalate":
            raise ValueError(
                "PHONE_L2_CALLBACK_LABEL must not be 'escalate': that label triggers "
                "the email escalation flow."
            )
        if self.phone_team_transfer_enabled and not self.phone_hold_transfer_enabled:
            raise ValueError(
                "PHONE_TEAM_TRANSFER_ENABLED requires PHONE_HOLD_TRANSFER_ENABLED=true: "
                "team transfer extends the hold/transfer controls."
            )
        if self.phone_agent_softphone_enabled and not self.phone_handoff_enabled:
            raise ValueError(
                "PHONE_AGENT_SOFTPHONE_ENABLED requires PHONE_HANDOFF_ENABLED=true. "
                "Stage 1 dials with action=/webhooks/phone/dial-status, and router.py "
                "registers that route only when PHONE_HANDOFF_ENABLED is on -- so with "
                "handoff off Twilio would POST the dial outcome to a 404 on a call that "
                "is still live, and the caller would be dropped with no apology and no "
                "unanswered_handoff tag."
            )
        return self

    @model_validator(mode="after")
    def _fanout_max_agents_cannot_exceed_twilios_dial_limit(self) -> Settings:
        """Whole-branch review fix (Important 1): `phone_fanout_max_agents`
        had a comment declaring it a hard cap but nothing enforcing that --
        an operator who set it above 10 got a `<Dial>` with more than 10
        nouns, which is a TwiML error that drops a live call. Refused at
        boot, same shape as `_retention_windows_are_positive` just below:
        the alternative is discovering it from a dropped caller, not a
        readable startup error.
        """
        cap = self.phone_fanout_max_agents
        if not (1 <= cap <= 10):
            raise ValueError(
                f"PHONE_FANOUT_MAX_AGENTS={cap} is out of range. Twilio allows at "
                "most 10 nouns in a single <Dial>; exceeding it is a TwiML error "
                "that drops a live call, so this must be between 1 and 10."
            )
        return self

    @model_validator(mode="after")
    def _retention_windows_are_positive(self) -> Settings:
        """A retention window of 0 or less means "delete everything, now".

        Both purge jobs compute `now - timedelta(days=window)` and delete what
        is older, so a window of 0 selects every row and a negative window
        selects rows from the future as well. Neither is a policy anybody would
        write down, and both are plausible typos (an empty value cannot happen
        -- pydantic rejects that -- but `=0` reads like "off" to someone who has
        not read the code, and it is the opposite). Refused at boot, because the
        alternative is discovering it from an audit trail or a set of call
        recordings that no longer exist. Turning a job OFF is what its
        `*_ENABLED` flag is for.
        """
        for name, value in (
            ("AUDIT_LOG_RETENTION_DAYS", self.audit_log_retention_days),
            ("PHONE_RECORDING_RETENTION_DAYS", self.phone_recording_retention_days),
        ):
            if value < 1:
                raise ValueError(
                    f"{name}={value} would purge every record on the first run "
                    "(the cutoff is now minus the window). Use a positive number "
                    "of days; to disable a purge, set its *_ENABLED flag to false."
                )
        return self


@cache
def get_settings() -> Settings:
    """Helper function to load and cache application settings."""
    return Settings()

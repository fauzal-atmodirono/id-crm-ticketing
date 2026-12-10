# Proton phone (Dec 2026): deploy, env lines, rehearsal, rollback

Phase 5 (P1-P4) of `docs/superpowers/plans/2026-12-10-pronet-feedback-roadmap.md`, built on
branch `phone-dec`, reviewed on `dec-integration`. Backend only (`backend/` image); no fork
patch, no agent change. Every item is behind a setting whose default is today's behaviour.

| Item | MOM row | Switch | Default |
|---|---|---|---|
| P1 Stricter noise rejection on the live call | #30 | `GEMINI_LIVE_VAD_PREFIX_PADDING_MS` | 600 (today) |
| P1 `[background]` wording in transcript prompts | #30 | `PHONE_TRANSCRIPT_BACKGROUND_TAG_ENABLED` | false |
| P2 Translated transcript as a second private note | #31 | `PHONE_TRANSCRIPT_TRANSLATE_TO` | blank (off) |
| P3 Caller's only car prefixed onto kb_search, "my car" prompt line | #32 | `PHONE_KB_SINGLE_CAR_MODEL_ENABLED` | false |
| P5 Caller denies the caller-ID identity mid-call | review | `PHONE_CALLER_ID_DENIAL_ENABLED` | false |
| P4 Phone kb_search on the merged FAQ + pgvector port | roadmap P4 | `PHONE_KB_MERGED_ENABLED` | false, **do not enable yet** |

## 0. Code: the caller-ID denial patch (P5)

P5 (`deny_caller_identity`, `PHONE_CALLER_ID_DENIAL_ENABLED`) ships as its own small
backend patch, `scripts/ops/patches/backend-phone-callerid.patch` (hunks only, no tests,
from `787b6a80` to `d80ae216`). Apply it with the generic backend patch script, the same
pattern as the other backend deploys. Copy `proton_deploy_backend_patch.sh` and the patch
to the VM `/tmp`, then:

```bash
sudo NAME=phone-callerid bash /tmp/proton_deploy_backend_patch.sh --dry-run   # patch --check, changes nothing
sudo NAME=phone-callerid bash /tmp/proton_deploy_backend_patch.sh --apply     # flag still off
sudo NAME=phone-callerid bash /tmp/proton_deploy_backend_patch.sh --verify
sudo NAME=phone-callerid bash /tmp/proton_deploy_backend_patch.sh --recreate  # after the env edit in section 1
sudo NAME=phone-callerid bash /tmp/proton_deploy_backend_patch.sh --rollback  # back to pre-phone-callerid
```

The patch must be named `backend-phone-callerid.patch` in `/tmp`. Backup:
`/backups/predeploy-backend-phone-callerid`. If `--check` fails because proton lacks the
earlier phone work this patch builds on, regenerate it from proton's actual base as the
reply-modes runbook describes. Never `compose up backend` (default's image).

## 1. Env lines (`tenants/proton.env`, handed to Yuda)

```
GEMINI_LIVE_VAD_PREFIX_PADDING_MS=900
PHONE_TRANSCRIPT_TRANSLATE_TO=en
PHONE_TRANSCRIPT_BACKGROUND_TAG_ENABLED=true
PHONE_KB_SINGLE_CAR_MODEL_ENABLED=true
PHONE_CALLER_ID_DENIAL_ENABLED=true   # optional; needs PHONE_CALLER_CONTEXT_ENABLED
```

- Not `PHONE_KB_MERGED_ENABLED`. Its search runs pgvector, the live FAQ and Vertex one after the
  other, so it will not fit `PHONE_KB_SEARCH_TIMEOUT_SECONDS` (1.5 s planned) and a timeout
  loses even the Vertex results the phone gets today. Enable it only after the merged search
  runs its branches in parallel with sub-timeouts and has been measured under that cap.
- `PHONE_TRANSCRIPT_TRANSLATE_TO` and `PHONE_TRANSCRIPT_BACKGROUND_TAG_ENABLED` need
  `PHONE_RECORDING_TRANSCRIPTION_ENABLED=true` (already on for proton).
- Accepted translation targets: `en`, `ms`, `zh`, `ta` (`EN-GB` reads as `en`). Anything else is
  logged once as `recording_transcript_translate_target_invalid` and no translation happens.
- The translation runs last, after the recording is archived and Twilio's copy removed, capped at
  90 s (`recording_transcript_translate_failed`, `reason=timeout`). It is not added to the
  Re-transcribe path: a `[Re-transcribed]` note gets no translation.
- Apply with `--recreate` on the backend, not a plain `compose up`.

## 2. Rehearsal checklist (before the demo, on proton)

1. Office noise: someone talking in the background while the caller speaks; the AI is not cut off.
2. One-word answers: "ya", "ok", "tak" are heard at 900 ms. If any is dropped, lower the value and retest.
3. A spoken CSAT digit ("lima", "5") registers.
4. Re-transcribe a handoff recording with the new wording: the human agent's half is complete
   (nothing from the agent side reduced to `[background]`), and room voices behind the caller
   are marked.
5. Re-transcribe the 10 Dec X50 recording and note the outcome here (the P3 cause check).
6. A Malay call produces the second private note `[Translation ms -> en]`; an English call
   produces none; labels stay `CUSTOMER:` / `AGENT:`.
7. A single-car caller asks "what is the warranty": the kb_search query log shows
   `Proton X50 warranty`; "S70 price" from the same caller stays `S70 price`.
8. Caller ID match, then "this is not Ahmad" (needs `PHONE_CALLER_ID_DENIAL_ENABLED=true`): the AI
   calls `deny_caller_identity` first (before saving the new name), apologises, asks the caller's name, and from then on does not
   name Ahmad's car or dealer. Also works for a number the caller told and lookup_caller matched. Pass: kb_search queries lose the model prefix, the case carries
   `caller_identity_denied` = "Caller said they are not Ahmad ...", the handoff note says so and
   shows no vehicle from Ahmad's record, and nothing is written to Ahmad's contact. The phone
   number link stays; the conversation was already created on Ahmad's contact and stays there
   (Chatwoot cannot move it). Flag off: the old known gap (prefix continues).

## 3. Rollback

Per item, set the line back and recreate the backend:

- P1 noise: delete `GEMINI_LIVE_VAD_PREFIX_PADDING_MS` (default 600).
- `[background]` wording: `PHONE_TRANSCRIPT_BACKGROUND_TAG_ENABLED=false`.
- P2: blank `PHONE_TRANSCRIPT_TRANSLATE_TO`. Existing translation notes stay.
- P3: `PHONE_KB_SINGLE_CAR_MODEL_ENABLED=false`.
- P5: `PHONE_CALLER_ID_DENIAL_ENABLED=false`. Denial notes already on cases stay.

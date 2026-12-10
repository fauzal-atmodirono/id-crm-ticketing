#!/usr/bin/env bash
# Proton: move Gemini to gemini-4-hydrogen (text) + gemini-3.8-live (phone)
# + gemini-3.1-flash-tts-preview (TTS). dev-yuda 9673bf49 + 39cf211d.
#
# Why three moving parts, not just an env edit (probed from proton 10 Dec):
#   - gemini-4-hydrogen is only served from Vertex `global` (404 in
#     us-central1), but every Live model 1008s on `global`. So proton goes to
#     VERTEX_LOCATION=global with GEMINI_LIVE_LOCATION=us-central1, which needs
#     the backend code from 39cf211d.
#   - The CRM's Knowledge -> Settings page has SAVED assist/copilot model
#     overrides (gemini-2.5-flash); a saved value beats env, so they are set
#     here too, through the same /kb/settings endpoint the page uses.
#   - proton-agent runs an image that is NOT platform-agent:latest, so it is
#     re-created on its running image (a plain `compose up agent` would swap
#     it, the same trap as the backend).
#
# ORDER (after the user has edited tenants/proton.env -- see --preflight):
#   copy this script, proton_deploy_backend_patch.sh and
#   backend-models.patch to the VM /tmp, then
#   sudo bash /tmp/proton_deploy_models_2026-12-10.sh --preflight
#   sudo bash /tmp/proton_deploy_models_2026-12-10.sh --apply
#   sudo bash /tmp/proton_deploy_models_2026-12-10.sh --verify
# ROLLBACK: the user restores tenants/proton.env.bak-pre-models, then
#   sudo bash /tmp/proton_deploy_models_2026-12-10.sh --rollback
# No secret value is ever printed: only model names and locations.
set -euo pipefail
MODE="${1:---preflight}"
D=/opt/platform/deploy
ENV=$D/tenants/proton.env
BK=/backups/predeploy-models-20261210
HYDROGEN=gemini-4-hydrogen
OLD_TEXT=gemini-2.5-flash
C="docker compose -p proton -f docker-compose.tenant.yml --env-file tenants/proton.env"
cd "$D"

envval() { sed -n "s/^$1=//p" "$ENV" | tail -1; }
env_ready() {
  [ "$(envval GEMINI_MODEL)" = "$HYDROGEN" ] && [ "$(envval VERTEX_LOCATION)" = "global" ] \
    && [ -n "$(envval GEMINI_LIVE_LOCATION)" ]
}
show_env() {
  for k in GEMINI_MODEL VERTEX_LOCATION GEMINI_LIVE_LOCATION GEMINI_LIVE_MODEL GEMINI_TTS_MODEL \
           ASSIST_GEMINI_MODEL COPILOT_GEMINI_MODEL RECORDING_TRANSCRIPTION_MODEL; do
    printf '  %-30s %s\n' "$k" "$(envval $k || true)"
  done
}
# Saved CRM overrides for assist/copilot, via the backend's own endpoint.
kb_settings() {  # $1 = JSON body for PUT, or empty for GET
  docker exec -i -e BODY="${1:-}" proton-backend python - <<'PY'
import json, os, urllib.request
body = os.environ.get("BODY") or None
req = urllib.request.Request("http://127.0.0.1:8080/kb/settings",
    data=body.encode() if body else None, method="PUT" if body else "GET",
    headers={"x-api-key": os.environ.get("PROTON_BACKEND_KEY", ""), "content-type": "application/json"})
s = json.load(urllib.request.urlopen(req, timeout=15))
s = s.get("settings", s)
for k in ("assist_gemini_model", "copilot_gemini_model"):
    v = s.get(k)
    print(f"  {k:22s} {v.get('value') if isinstance(v, dict) else v} ({v.get('source') if isinstance(v, dict) else '?'})")
PY
}
recreate_agent_on_running_image() {
  local cur saved; cur=$(docker inspect -f '{{.Image}}' proton-agent)
  saved=$(docker image inspect -f '{{.Id}}' platform-agent:latest)
  docker tag "$cur" platform-agent:latest
  $C up -d --no-build --force-recreate agent 2>&1 | tail -1
  docker tag "$saved" platform-agent:latest
  for _ in $(seq 1 60); do
    docker exec proton-agent python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz').status==200 else 1)" 2>/dev/null \
      && { echo "ok: agent healthz"; break; }
    sleep 5
  done
  [ "$(docker inspect -f '{{.Image}}' proton-agent)" = "$cur" ] \
    && echo "ok: proton-agent still on $(echo "$cur" | cut -c8-19)" \
    || { echo "FAIL: proton-agent changed image"; return 1; }
}
# What each container will actually use, plus one real call per model.
verify() {
  echo "-- agent effective:"
  docker exec proton-agent python -c "from app.config import get_settings as g; s=g(); print('  ', s.gemini_model, s.vertex_location)"
  echo "-- backend effective + live probes:"
  docker exec -i proton-backend python - <<'PY'
import asyncio
from google.genai import types
from chatbot.platform.config import get_settings
from chatbot.platform.metered_genai import build_metered_genai_client
s = get_settings()
print("   text", s.gemini_model, "@", s.vertex_location, "| live", s.gemini_live_model, "@", s.gemini_live_location or s.vertex_location, "| tts", s.gemini_tts_model, "| transcribe", s.recording_transcription_model)
async def main():
    c = build_metered_genai_client(s, surface="ops.probe")
    try:
        r = await c.aio.models.generate_content(model=s.gemini_model, contents="Reply with the word ok.")
        print("   OK   text", s.gemini_model, "->", (r.text or "").strip()[:10])
    except Exception as e:
        print("   FAIL text", s.gemini_model, "->", type(e).__name__, str(e)[:160])
    lc = build_metered_genai_client(s, surface="ops.probe", location=s.gemini_live_location or None)
    try:
        async with lc.aio.live.connect(model=s.gemini_live_model, config=types.LiveConnectConfig(response_modalities=["AUDIO"])):
            print("   OK   live", s.gemini_live_model)
    except Exception as e:
        print("   FAIL live", s.gemini_live_model, "->", type(e).__name__, str(e)[:160])
    try:
        from google.cloud import texttospeech
        t = texttospeech.TextToSpeechClient()
        out = await asyncio.to_thread(t.synthesize_speech,
            input=texttospeech.SynthesisInput(text="Test."),
            voice=texttospeech.VoiceSelectionParams(language_code="en-US", name=s.gemini_tts_voice, model_name=s.gemini_tts_model),
            audio_config=texttospeech.AudioConfig(audio_encoding=texttospeech.AudioEncoding.MP3))
        print("   OK   tts", s.gemini_tts_model, len(out.audio_content), "bytes")
    except Exception as e:
        print("   FAIL tts", s.gemini_tts_model, "->", type(e).__name__, str(e)[:160])
asyncio.run(main())
PY
  echo "-- CRM saved overrides:"; kb_settings ""
  echo "-- tracebacks since start: backend=$(docker logs proton-backend 2>&1 | grep -c Traceback || true) agent=$(docker logs proton-agent 2>&1 | grep -c Traceback || true)"
}

case "$MODE" in
--preflight)
  echo "==> PREFLIGHT (nothing changes)"
  echo "-- tenants/proton.env (model/location keys):"; show_env
  if env_ready; then echo "ok: env is ready"; else
    cat <<EOF
NOT READY: the user edits tenants/proton.env first (back it up to
tenants/proton.env.bak-pre-models), so that it has:
  GEMINI_MODEL=$HYDROGEN
  VERTEX_LOCATION=global
  GEMINI_LIVE_LOCATION=us-central1
(GEMINI_LIVE_MODEL / GEMINI_TTS_MODEL / transcription take the new code defaults.)
EOF
  fi
  [ -e tenants/proton.env.bak-pre-models ] && echo "ok: env backup present" || echo "NOTE: no tenants/proton.env.bak-pre-models yet"
  echo "-- CRM saved overrides now:"; kb_settings ""
  echo "-- backend patch:"; NAME=models bash /tmp/proton_deploy_backend_patch.sh --dry-run | tail -3
  echo "-- agent image: running $(docker inspect -f '{{.Image}}' proton-agent | cut -c8-19), latest $(docker image inspect -f '{{.Id}}' platform-agent:latest | cut -c8-19) (kept)"
  echo "==> preflight complete";;
--apply)
  env_ready || { echo "env not ready: run --preflight"; exit 1; }
  [ -e tenants/proton.env.bak-pre-models ] || { echo "no tenants/proton.env.bak-pre-models: back up first"; exit 1; }
  mkdir -p "$BK"; cp "$0" "$BK/" 2>/dev/null || true
  kb_settings "" > "$BK/kb-overrides-before.txt"; echo "ok: saved overrides recorded in $BK"
  echo "-- backend (new code + new env in one recreate):"
  NAME=models bash /tmp/proton_deploy_backend_patch.sh --apply
  echo "-- CRM overrides -> $HYDROGEN:"
  kb_settings "{\"assist_gemini_model\": \"$HYDROGEN\", \"copilot_gemini_model\": \"$HYDROGEN\"}"
  echo "-- agent (env only, same image):"; recreate_agent_on_running_image
  sleep 10; verify
  echo "==> APPLY DONE (rollback: user restores env backup, then --rollback)";;
--verify) verify;;
--rollback)
  env_ready && { echo "env still on Hydrogen: restore tenants/proton.env.bak-pre-models first"; exit 1; }
  NAME=models bash /tmp/proton_deploy_backend_patch.sh --rollback
  kb_settings "{\"assist_gemini_model\": \"$OLD_TEXT\", \"copilot_gemini_model\": \"$OLD_TEXT\"}"
  recreate_agent_on_running_image
  verify
  echo "==> ROLLBACK DONE";;
*) echo "usage: $0 --preflight|--apply|--verify|--rollback"; exit 2;;
esac

#!/usr/bin/env bash
# Installs and enables the systemd service + timer for auto-upgrade-chatwoot.sh.
# Safe to re-run (idempotent).
set -euo pipefail

if [[ ${EUID} -ne 0 ]]; then
  exec sudo -E bash "$0" "$@"
fi

PLATFORM_DIR="${PLATFORM_DIR:-/opt/platform}"
DEPLOY_DIR="${PLATFORM_DIR}/deploy"
ENV_DEFAULTS="/etc/default/chatwoot-auto-upgrade"

chmod +x "${DEPLOY_DIR}/scripts/auto-upgrade-chatwoot.sh" "${DEPLOY_DIR}/scripts/upgrade-chatwoot.sh"

install -m 0644 "${DEPLOY_DIR}/systemd/chatwoot-auto-upgrade.service" /etc/systemd/system/chatwoot-auto-upgrade.service
install -m 0644 "${DEPLOY_DIR}/systemd/chatwoot-auto-upgrade.timer" /etc/systemd/system/chatwoot-auto-upgrade.timer

if [[ ! -f "${ENV_DEFAULTS}" ]]; then
  cat > "${ENV_DEFAULTS}" <<'EOF'
# Configuration for /opt/platform/deploy/scripts/auto-upgrade-chatwoot.sh
CHATWOOT_AR_HOST=asia-southeast2-docker.pkg.dev
CHATWOOT_AR_REPO=nbs-presales/proton-images/proton-chatwoot
CANARY_TENANT=default
CANARY_BAKE_SECONDS=3600
PROMOTE_TIMEZONE=Asia/Jakarta
PROMOTE_WINDOW_HOURS="01 02 03 04"
# Optional Slack/Google Chat/Teams webhook for failure & rollback alerts:
AUTO_UPGRADE_ALERT_WEBHOOK=
EOF
  chmod 0600 "${ENV_DEFAULTS}"
  echo "==> Created ${ENV_DEFAULTS}"
fi

mkdir -p /var/lib/platform-chatwoot-updater
systemctl daemon-reload
systemctl enable --now chatwoot-auto-upgrade.timer
echo "==> Enabled chatwoot-auto-upgrade.timer:"
systemctl status chatwoot-auto-upgrade.timer --no-pager | head -n 12

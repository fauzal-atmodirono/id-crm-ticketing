#!/usr/bin/env bash
# Wrapper: run proton_demo_escalation.py inside proton-backend and keep its
# backup on the VM (a container recreate would lose /tmp).
#   sudo bash /tmp/proton_demo_escalation.sh show|routing|restore-routing|stage [--dry-run]|restore
set -euo pipefail
BK=/backups/demo-escalation-20261117
mkdir -p "$BK"
# put the VM copy of the backup back first, so restore works after a recreate
[ -f "$BK/demo_escalation_backup.json" ] && docker cp "$BK/demo_escalation_backup.json" proton-backend:/tmp/demo_escalation_backup.json
docker cp /tmp/proton_demo_escalation.py proton-backend:/tmp/proton_demo_escalation.py
docker exec proton-backend python /tmp/proton_demo_escalation.py "$@" 2>&1 | grep -vE '^\S+ \S+ \[(info|debug)'
docker cp proton-backend:/tmp/demo_escalation_backup.json "$BK/" 2>/dev/null || true

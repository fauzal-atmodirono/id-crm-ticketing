# Chatwoot Production Upgrade & Rollback Runbook

**Owner:** Platform engineering · **Script:** `deploy/scripts/upgrade-chatwoot.sh`

This runbook defines the repeatable, canary-gated workflow for upgrading Chatwoot
on the multi-tenant VM (`default`, `proton`, and future tenants)—both for
**same-minor custom patch releases** (0 Rails migrations, e.g. `v4.15.1-custom-rc33` → `rc34`)
and **upstream Chatwoot version jumps** (N Rails migrations, e.g. `v4.15.1` → `v4.20.3`).

---

## Architecture & Rules

1. **Never build Chatwoot on the production VM or on an `arm64` Mac.** Always build `amd64` images in Cloud Build (`deploy/chatwoot-fork/cloudbuild.yaml`).
2. **Always promote `canary (default)` → `production (proton)` using the exact same immutable image.** `upgrade-chatwoot.sh` enforces this by verifying that `<canary>-chatwoot-rails` is healthy on the exact target image digest before allowing a non-canary upgrade.
3. **Never edit `tenants/<tenant>.env` with `sed -i`.** Edit only the `CHATWOOT_IMAGE=` line manually (e.g. `sudo nano /opt/platform/deploy/tenants/<tenant>.env`).
4. **Never roll back a schema-migrating upgrade by swapping the image tag alone.** Rails migrations are one-way; use `upgrade-chatwoot.sh --rollback <backup-dir>`, which verifies checksums and restores the pre-upgrade PostgreSQL dump cleanly.

---

## Step 1: Rebase Patches & Verify Build Inputs (Local)

For an **upstream version bump** (e.g. `v4.20.3` → `v4.21.0`), work on a dedicated branch (`feat/chatwoot-<version>`), keeping `dev-yuda` pinned to the current production version until promotion:

```bash
# 1. Check patch conflicts against the new upstream tag
deploy/chatwoot-fork/rebase.sh --src /tmp/chatwoot-upstream --ref v4.21.0

# 2. Resolve any conflicts in the upstream-hook patches, update UPSTREAM_VERSION,
#    and regenerate PATCH-INVENTORY.md
deploy/chatwoot-fork/rebase.sh --inventory

# 3. Run fork unit tests
pytest deploy/chatwoot-fork/tests
```

For a **same-minor patch release** (e.g. adding patch `0162` on `v4.15.1`), run `pytest deploy/chatwoot-fork/tests` on your branch before submitting to Cloud Build.

---

## Step 2: Build & Push Immutable `amd64` Image (Cloud Build)

```bash
REGISTRY=asia-southeast1-docker.pkg.dev/lv-playground-genai/proton-images
VERSION="$(cat deploy/chatwoot-fork/UPSTREAM_VERSION)"
SUFFIX="-rcNN"
BUILD_SHA="$(git rev-parse --short HEAD)"

gcloud builds submit deploy/chatwoot-fork/ \
  --config deploy/chatwoot-fork/cloudbuild.yaml \
  --substitutions "_REGISTRY=${REGISTRY},_TAG_SUFFIX=${SUFFIX},_BUILD_SHA=${BUILD_SHA}"
```

Record the pushed image reference:
`IMAGE="${REGISTRY}/proton-chatwoot:${VERSION}-custom${SUFFIX}"`

---

## Step 3: Upgrade Canary Tenant (`default`) First

On `crm-ticketing` (SSH):

```bash
cd /opt/platform/deploy
IMAGE="asia-southeast1-docker.pkg.dev/lv-playground-genai/proton-images/proton-chatwoot:<TAG>"

# 1. Read-only dry run (pulls image, reports exact pending Rails migration count)
sudo ./scripts/upgrade-chatwoot.sh --tenant default --image "${IMAGE}" --dry-run

# 2. Update ONLY CHATWOOT_IMAGE in tenants/default.env
sudo nano /opt/platform/deploy/tenants/default.env

# 3. Apply (takes verified pg_dump backup, stops rails/sidekiq, runs db:migrate if needed, recreates, verifies)
sudo ./scripts/upgrade-chatwoot.sh --tenant default --image "${IMAGE}" --apply --yes

# 4. Re-verify health, 0 pending migrations, /app/login, and clean logs
sudo ./scripts/upgrade-chatwoot.sh --tenant default --image "${IMAGE}" --verify
```

### Mandatory Canary Smoke Gate (Before Touching Production)

Before promoting to `proton`, sign in to `https://crm.<VM_IP>.nip.io` and verify:
- [ ] Login lands on **My cases** (`/proton/cases`); search, status, sort, and More filters work.
- [ ] Conversation view: Contact panel open by default, AI customer summary + Latest cases load, right-click label search works.
- [ ] Composer: **Reply**, **Reply to dealer & team** (purple note, 0 customer leakage), **Private note**, and FAQ suggestions work.
- [ ] Escalate dialog opens, lists departments/dealers, and sends cleanly on a `[TEST]` case.
- [ ] Real-time ActionCable/WebSocket updates and inbound sound/toast alerts fire without refreshing.
- [ ] Reports dashboards render charts with zero console errors.
- [ ] For upstream version jumps: run the Playwright E2E suite against the canary.

---

## Step 4: Promote to Production (`proton`) in a Maintenance Window

Schedule a short 5-minute maintenance window with Proton (expected Chatwoot downtime: 1–3 minutes while migrations run and containers restart).

```bash
cd /opt/platform/deploy
IMAGE="asia-southeast1-docker.pkg.dev/lv-playground-genai/proton-images/proton-chatwoot:<TAG>"

# 1. Dry run — automatically checks that `default` is healthy on the exact same image digest
sudo ./scripts/upgrade-chatwoot.sh --tenant proton --image "${IMAGE}" --dry-run

# 2. Update ONLY CHATWOOT_IMAGE in tenants/proton.env
sudo nano /opt/platform/deploy/tenants/proton.env

# 3. Apply — requires typing "proton" to confirm on schema-migrating upgrades
sudo ./scripts/upgrade-chatwoot.sh --tenant proton --image "${IMAGE}" --apply

# 4. Verify + run targeted Playwright E2E checks against proton
sudo ./scripts/upgrade-chatwoot.sh --tenant proton --image "${IMAGE}" --verify
```

> **Note for same-minor emergency hotfixes on `proton`** when `default` is intentionally on a different major/minor canary (for example, `default` testing `v4.20.3` while `proton` receives a `v4.15.1` patch): pass `--canary-tenant none` explicitly after reviewing the dry-run output.

---

## Step 5: Rollback Procedure

Every `--apply` prints its exact backup directory (`/backups/upgrade-<tenant>-<UTC-timestamp>/`) and previous image reference.

```bash
cd /opt/platform/deploy

# 1. Revert CHATWOOT_IMAGE in tenants/<tenant>.env to the previous image ref saved in:
cat /backups/upgrade-<tenant>-<STAMP>/prev-rails-image
sudo nano /opt/platform/deploy/tenants/<tenant>.env

# 2. Run rollback (verifies SHA-256 + pg_restore --list before stopping anything)
sudo ./scripts/upgrade-chatwoot.sh \
  --tenant <tenant> \
  --rollback /backups/upgrade-<tenant>-<STAMP>
```

### Rollback Behavior & RPO
- **Zero-migration patch swap:** Skips DB restore and recreates `chatwoot-rails` + `chatwoot-sidekiq` on the previous image (**RPO = 0**, zero data loss).
- **Schema-migrating upgrade:** Drops and recreates `chatwoot_<tenant>` and restores the pre-upgrade dump cleanly so no orphaned migration tables remain (**RPO = time since pre-upgrade dump**; any conversations, messages, or actions created after the backup are lost).
- For disaster recovery covering all tenant databases and attachments, see `docs/runbooks/disaster-recovery.md` and `deploy/scripts/restore.sh`.

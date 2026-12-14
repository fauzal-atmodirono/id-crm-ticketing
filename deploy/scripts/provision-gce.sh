#!/usr/bin/env bash
# Provisions the single GCE VM that hosts the whole platform: a static
# external IP, a Debian 12 VM, and a firewall rule opening 80/443 to it.
# Safe to re-run: every resource is guarded with a "describe || create"
# check so an interrupted run can just be re-invoked.
#
# Usage:
#   PROJECT_ID=my-gcp-project ./deploy/scripts/provision-gce.sh
#
# After it finishes, copy the app onto the VM and run bootstrap-vm.sh (see
# the root README.md "GCE deploy" section for the full sequence).
set -euo pipefail

# ---------------------------------------------------------------------------
# Config — override via environment before invoking, e.g.
#   PROJECT_ID=my-project ZONE=asia-southeast2-a ./provision-gce.sh
# ---------------------------------------------------------------------------
PROJECT_ID="${PROJECT_ID:?Set PROJECT_ID to your GCP project id}"
ZONE="${ZONE:-asia-southeast2-a}"
REGION="${ZONE%-*}"
VM_NAME="${VM_NAME:-crm-ticketing}"
MACHINE_TYPE="${MACHINE_TYPE:-e2-standard-4}"
ADDRESS_NAME="${ADDRESS_NAME:-${VM_NAME}-ip}"
NETWORK_NAME="${NETWORK_NAME:-crm-vpc}"
SUBNET_NAME="${SUBNET_NAME:-crm-subnet-id}"
NETWORK_TAG="${NETWORK_TAG:-crm-ticketing}"
FIREWALL_RULE_NAME="${FIREWALL_RULE_NAME:-allow-${NETWORK_TAG}-http}"
IAP_FIREWALL_RULE_NAME="${IAP_FIREWALL_RULE_NAME:-allow-${NETWORK_TAG}-iap-ssh}"
SERVICE_ACCOUNT="${SERVICE_ACCOUNT:-crm-ticketing-vm@${PROJECT_ID}.iam.gserviceaccount.com}"
BOOT_DISK_SIZE="${BOOT_DISK_SIZE:-60GB}"
BOOT_DISK_TYPE="${BOOT_DISK_TYPE:-pd-balanced}"
IMAGE_FAMILY="${IMAGE_FAMILY:-debian-12}"
IMAGE_PROJECT="${IMAGE_PROJECT:-debian-cloud}"

echo "==> Project: ${PROJECT_ID}  Zone: ${ZONE}  VM: ${VM_NAME}"

# ---------------------------------------------------------------------------
# 0. VPC network + regional subnet (idempotent)
# ---------------------------------------------------------------------------
if gcloud compute networks describe "${NETWORK_NAME}" \
    --project="${PROJECT_ID}" >/dev/null 2>&1; then
  echo "==> VPC network ${NETWORK_NAME} already exists, skipping create"
else
  echo "==> Creating custom-mode VPC network ${NETWORK_NAME}"
  gcloud compute networks create "${NETWORK_NAME}" \
    --project="${PROJECT_ID}" \
    --subnet-mode=custom
fi

if gcloud compute networks subnets describe "${SUBNET_NAME}" \
    --project="${PROJECT_ID}" --region="${REGION}" >/dev/null 2>&1; then
  echo "==> Subnet ${SUBNET_NAME} already exists, skipping create"
else
  echo "==> Creating subnet ${SUBNET_NAME} in ${REGION}"
  gcloud compute networks subnets create "${SUBNET_NAME}" \
    --project="${PROJECT_ID}" \
    --network="${NETWORK_NAME}" \
    --region="${REGION}" \
    --range=10.10.0.0/24 \
    --enable-private-ip-google-access
fi

# ---------------------------------------------------------------------------
# 1. Reserve a static external IP
# ---------------------------------------------------------------------------
if gcloud compute addresses describe "${ADDRESS_NAME}" \
    --project="${PROJECT_ID}" --region="${REGION}" >/dev/null 2>&1; then
  echo "==> Static address ${ADDRESS_NAME} already exists, skipping create"
else
  echo "==> Reserving static address ${ADDRESS_NAME}"
  gcloud compute addresses create "${ADDRESS_NAME}" \
    --project="${PROJECT_ID}" \
    --region="${REGION}"
fi

EXTERNAL_IP="$(gcloud compute addresses describe "${ADDRESS_NAME}" \
  --project="${PROJECT_ID}" --region="${REGION}" \
  --format='value(address)')"

# ---------------------------------------------------------------------------
# 2. Create the VM (idempotent)
# ---------------------------------------------------------------------------
if gcloud compute instances describe "${VM_NAME}" \
    --project="${PROJECT_ID}" --zone="${ZONE}" >/dev/null 2>&1; then
  echo "==> VM ${VM_NAME} already exists, skipping create"
else
  echo "==> Creating VM ${VM_NAME}"
  gcloud compute instances create "${VM_NAME}" \
    --project="${PROJECT_ID}" \
    --zone="${ZONE}" \
    --machine-type="${MACHINE_TYPE}" \
    --image-family="${IMAGE_FAMILY}" \
    --image-project="${IMAGE_PROJECT}" \
    --boot-disk-size="${BOOT_DISK_SIZE}" \
    --boot-disk-type="${BOOT_DISK_TYPE}" \
    --subnet="${SUBNET_NAME}" \
    --tags="${NETWORK_TAG}" \
    --address="${EXTERNAL_IP}" \
    --service-account="${SERVICE_ACCOUNT}" \
    --scopes=cloud-platform
fi

# ---------------------------------------------------------------------------
# 3. Firewall: allow tcp:80,443 to instances tagged crm-ticketing
# ---------------------------------------------------------------------------
if gcloud compute firewall-rules describe "${FIREWALL_RULE_NAME}" \
    --project="${PROJECT_ID}" >/dev/null 2>&1; then
  echo "==> Firewall rule ${FIREWALL_RULE_NAME} already exists, skipping create"
else
  echo "==> Creating firewall rule ${FIREWALL_RULE_NAME}"
  gcloud compute firewall-rules create "${FIREWALL_RULE_NAME}" \
    --project="${PROJECT_ID}" \
    --network="${NETWORK_NAME}" \
    --direction=INGRESS \
    --action=ALLOW \
    --rules=tcp:80,tcp:443 \
    --target-tags="${NETWORK_TAG}" \
    --source-ranges=0.0.0.0/0
fi

if gcloud compute firewall-rules describe "${IAP_FIREWALL_RULE_NAME}" \
    --project="${PROJECT_ID}" >/dev/null 2>&1; then
  echo "==> Firewall rule ${IAP_FIREWALL_RULE_NAME} already exists, skipping create"
else
  echo "==> Creating IAP SSH firewall rule ${IAP_FIREWALL_RULE_NAME}"
  gcloud compute firewall-rules create "${IAP_FIREWALL_RULE_NAME}" \
    --project="${PROJECT_ID}" \
    --network="${NETWORK_NAME}" \
    --direction=INGRESS \
    --action=ALLOW \
    --rules=tcp:22 \
    --target-tags="${NETWORK_TAG}" \
    --source-ranges=35.235.240.0/20
fi

# ---------------------------------------------------------------------------
# Done
# ---------------------------------------------------------------------------
PUBLIC_IP_DASH="${EXTERNAL_IP//./-}"

cat <<EOF

==> Provisioning complete.

External IP:      ${EXTERNAL_IP}
PUBLIC_IP (.env): ${PUBLIC_IP_DASH}

Next steps:
  1. Copy the app onto the VM:
       gcloud compute scp --recurse --zone="${ZONE}" --project="${PROJECT_ID}" \\
         deploy agent ${VM_NAME}:/tmp/platform
       gcloud compute ssh --zone="${ZONE}" --project="${PROJECT_ID}" ${VM_NAME} \\
         --command="sudo mkdir -p /opt/platform && sudo mv /tmp/platform/* /opt/platform/"
  2. SSH in and run the bootstrap script:
       gcloud compute ssh --zone="${ZONE}" --project="${PROJECT_ID}" ${VM_NAME}
       sudo PUBLIC_IP=${PUBLIC_IP_DASH} /opt/platform/deploy/scripts/bootstrap-vm.sh
  3. Provision each customer, then visit their subdomains:
       cd /opt/platform/deploy && ./scripts/add-tenant.sh <tenant-name>
       http://<tenant>.crm.${PUBLIC_IP_DASH}.nip.io
       http://<tenant>.tickets.${PUBLIC_IP_DASH}.nip.io
       http://<tenant>.agent.${PUBLIC_IP_DASH}.nip.io
       http://<tenant>.mail.${PUBLIC_IP_DASH}.nip.io

See the root README.md "GCE deploy" section for the full walkthrough.
EOF

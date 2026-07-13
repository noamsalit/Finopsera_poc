#!/usr/bin/env bash
# scripts/provision-hetzner-vm.sh
# One-time provisioning of the remote Postgres + ingest API VM on
# Hetzner Cloud. Idempotent -- safe to re-run; skips resources that
# already exist. See
# docs/superpowers/specs/2026-07-13-remote-db-api-deployment-design.md.
set -euo pipefail

TOKEN_FILE=".hetzner-lab/token"
if [ ! -s "$TOKEN_FILE" ]; then
  echo "Missing or empty $TOKEN_FILE -- create a Hetzner API token first (see the plan's Prerequisite section)." >&2
  exit 1
fi
export HCLOUD_TOKEN
HCLOUD_TOKEN="$(cat "$TOKEN_FILE")"

VM_NAME="finops-mitm-lab"
SSH_KEY_NAME="finops-mitm-lab-admin"
FIREWALL_NAME="finops-mitm-lab-fw"
REGION="fsn1"
SERVER_TYPE="cx23"
IMAGE="ubuntu-24.04"
SSH_PUB_KEY_PATH="${SSH_PUB_KEY_PATH:-$HOME/.ssh/id_ed25519.pub}"
SSH_PRIV_KEY_PATH="${SSH_PUB_KEY_PATH%.pub}"

if [ ! -f "$SSH_PUB_KEY_PATH" ]; then
  echo "No SSH key found at $SSH_PUB_KEY_PATH -- generating one (no passphrase, for scripted admin access)."
  ssh-keygen -t ed25519 -N "" -f "$SSH_PRIV_KEY_PATH"
fi

if ! hcloud ssh-key describe "$SSH_KEY_NAME" >/dev/null 2>&1; then
  echo "Creating Hetzner SSH key resource: $SSH_KEY_NAME"
  hcloud ssh-key create --name "$SSH_KEY_NAME" --public-key-from-file "$SSH_PUB_KEY_PATH"
else
  echo "SSH key resource $SSH_KEY_NAME already exists, skipping."
fi

if ! hcloud firewall describe "$FIREWALL_NAME" >/dev/null 2>&1; then
  echo "Creating firewall: $FIREWALL_NAME"
  hcloud firewall create --name "$FIREWALL_NAME"
  hcloud firewall add-rule "$FIREWALL_NAME" --direction in --protocol tcp --port 22 --source-ips 0.0.0.0/0 --source-ips ::/0
  hcloud firewall add-rule "$FIREWALL_NAME" --direction in --protocol tcp --port 8090 --source-ips 0.0.0.0/0 --source-ips ::/0
else
  echo "Firewall $FIREWALL_NAME already exists, skipping."
fi

if ! hcloud server describe "$VM_NAME" >/dev/null 2>&1; then
  echo "Creating VM: $VM_NAME"
  hcloud server create \
    --name "$VM_NAME" \
    --type "$SERVER_TYPE" \
    --image "$IMAGE" \
    --location "$REGION" \
    --ssh-key "$SSH_KEY_NAME" \
    --firewall "$FIREWALL_NAME"
  echo "Enabling automatic backups"
  hcloud server enable-backup "$VM_NAME"
else
  echo "VM $VM_NAME already exists, skipping creation."
fi

VM_IP="$(hcloud server ip "$VM_NAME")"
echo "$VM_IP" > .hetzner-lab/vm-ip.txt
echo "VM ready. Public IP: $VM_IP (written to .hetzner-lab/vm-ip.txt)"

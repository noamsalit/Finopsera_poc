#!/usr/bin/env bash
# scripts/provision-mitm-lab-readonly-user.sh
# One-time provisioning of the restricted SSH user partners use to reach
# Postgres via tunnel, and rotation of the finops_readonly DB password off
# its dev-only value (attribution/sql/003_finops_readonly_and_admin_role.sql).
# Idempotent -- safe to re-run. Run directly on the VM as root (copy up
# and run, or `ssh root@<VM> "bash -s" < this script`). See
# docs/superpowers/specs/2026-07-19-mitm-lab-admin-design.md.
set -euo pipefail

VM_USER="mitm-lab-readonly"
SECRETS_DIR="/root/.mitm-lab-admin"

if ! id "$VM_USER" &>/dev/null; then
    echo "Creating user $VM_USER (nologin shell -- SSH's forced command= in"
    echo "authorized_keys is the real gate regardless of shell, this is"
    echo "defense in depth on top of it)..."
    useradd --create-home --shell /usr/sbin/nologin "$VM_USER"
else
    echo "User $VM_USER already exists, skipping creation."
fi

SSH_DIR="/home/$VM_USER/.ssh"
mkdir -p "$SSH_DIR"
touch "$SSH_DIR/authorized_keys"
chown -R "$VM_USER:$VM_USER" "/home/$VM_USER"
chmod 700 "$SSH_DIR"
chmod 600 "$SSH_DIR/authorized_keys"
echo "SSH directory ready at $SSH_DIR (owner $VM_USER, mode 700/600)."

mkdir -p "$SECRETS_DIR"
chmod 700 "$SECRETS_DIR"

if [ -s "$SECRETS_DIR/finops_readonly_password" ]; then
    echo "finops_readonly password already rotated (found $SECRETS_DIR/finops_readonly_password) -- skipping rotation."
    echo "Delete that file first if you genuinely want to re-rotate."
else
    echo "Rotating finops_readonly Postgres password..."
    NEW_PASSWORD=$(openssl rand -hex 24)
    CONTAINER=$(docker ps --filter "name=postgres" --format '{{.Names}}' | head -n1)
    if [ -z "$CONTAINER" ]; then
        echo "ERROR: no running container matching 'postgres' found. Run 'docker ps' to find the right name and adjust this script." >&2
        exit 1
    fi
    echo "Using Postgres container: $CONTAINER"
    docker exec -i "$CONTAINER" psql -U finops_admin -d finops -c "ALTER ROLE finops_readonly WITH PASSWORD '$NEW_PASSWORD';"
    printf '%s' "$NEW_PASSWORD" > "$SECRETS_DIR/finops_readonly_password"
    chmod 600 "$SECRETS_DIR/finops_readonly_password"
    echo "New password written to $SECRETS_DIR/finops_readonly_password on this VM (not printed here)."
fi

echo ""
echo "Provisioning complete. To grant a partner access, append a line like"
echo "this to $SSH_DIR/authorized_keys (replace the key and comment):"
echo '  command="echo '"'"'no shell access'"'"'",no-pty,no-agent-forwarding,no-X11-forwarding,no-user-rc ssh-ed25519 AAAA... partner-name'

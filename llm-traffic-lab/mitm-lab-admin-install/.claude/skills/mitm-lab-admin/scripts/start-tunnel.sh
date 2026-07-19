#!/usr/bin/env bash
# .claude/skills/mitm-lab-admin/scripts/start-tunnel.sh
# Opens a detached SSH tunnel forwarding localhost:15432 to the VM's
# Postgres. Not persistent across reboot/logout by design -- open a
# fresh one each session. Mirrors start-tunnel.ps1.
set -euo pipefail

# .../mitm-lab-admin/admin-config.env -- one level up from scripts/,
# valid from both the bundle and the installed
# ~/.claude/skills/mitm-lab-admin copy.
SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG_PATH="$SKILL_DIR/admin-config.env"
KEY_PATH="$HOME/.ssh/mitm_lab_admin_ed25519"
PID_FILE="/tmp/mitm-lab-admin-tunnel.pid"
LOCAL_PORT=15432

if [ ! -f "$CONFIG_PATH" ]; then
    echo "ERROR: $CONFIG_PATH not found -- run setup-connection.sh first." >&2
    exit 1
fi
if [ ! -f "$KEY_PATH" ]; then
    echo "ERROR: no SSH key found at $KEY_PATH -- run setup-connection.sh first." >&2
    exit 1
fi

VM_HOST=$(grep '^VM_HOST=' "$CONFIG_PATH" | cut -d= -f2- | tr -d '\r')
SSH_PORT=$(grep '^SSH_PORT=' "$CONFIG_PATH" | cut -d= -f2- | tr -d '\r')
SSH_USER=$(grep '^SSH_USER=' "$CONFIG_PATH" | cut -d= -f2- | tr -d '\r')
PG_PORT=$(grep '^PG_PORT=' "$CONFIG_PATH" | cut -d= -f2- | tr -d '\r')
if [ -z "$VM_HOST" ] || [ -z "$SSH_PORT" ] || [ -z "$SSH_USER" ] || [ -z "$PG_PORT" ]; then
    echo "ERROR: $CONFIG_PATH is missing VM_HOST, SSH_PORT, SSH_USER, or PG_PORT." >&2
    exit 1
fi

if [ -f "$PID_FILE" ]; then
    existing_pid=$(cat "$PID_FILE")
    if kill -0 "$existing_pid" 2>/dev/null; then
        echo "Tunnel already running (PID $existing_pid) -- skipping."
        echo "Tunnel up: localhost:$LOCAL_PORT -> ${VM_HOST}:${PG_PORT}"
        exit 0
    else
        rm -f "$PID_FILE"
    fi
fi

ssh -N -L "${LOCAL_PORT}:localhost:${PG_PORT}" -p "$SSH_PORT" -i "$KEY_PATH" \
    -o StrictHostKeyChecking=accept-new \
    "${SSH_USER}@${VM_HOST}" &
tunnel_pid=$!
sleep 2

if ! kill -0 "$tunnel_pid" 2>/dev/null; then
    echo "ERROR: SSH tunnel process exited immediately -- run the ssh command manually to see the real error." >&2
    exit 1
fi

echo "$tunnel_pid" > "$PID_FILE"
echo "Tunnel up: localhost:$LOCAL_PORT -> ${VM_HOST}:${PG_PORT} (PID $tunnel_pid)"

#!/usr/bin/env bash
# .claude/skills/mitm-lab-admin/scripts/setup-connection.sh
# Copies this skill to ~/.claude/skills/mitm-lab-admin (so it's available
# in any future Claude Code session without needing the downloaded bundle
# to still exist), then generates an SSH keypair for connecting to the
# mitm-lab read-only database, if one doesn't already exist. Never reads
# or prints the private key's contents -- only ever references it by
# path. Prints the PUBLIC key for the user to send to the lab admin.
# Mirrors setup-connection.ps1.
set -euo pipefail

# .../mitm-lab-admin-install/.claude/skills/mitm-lab-admin (this script's
# own containing skill directory) -- one level up from scripts/.
SKILL_SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALL_DIR="$HOME/.claude/skills/mitm-lab-admin"

echo "Copying skill to $INSTALL_DIR ..."
mkdir -p "$INSTALL_DIR"
cp -R "$SKILL_SOURCE_DIR/." "$INSTALL_DIR/"

KEY_PATH="$HOME/.ssh/mitm_lab_admin_ed25519"
PUB_KEY_PATH="${KEY_PATH}.pub"

if [ -f "$KEY_PATH" ]; then
    echo "SSH key already exists at $KEY_PATH -- skipping generation."
else
    echo "Generating a new SSH keypair at $KEY_PATH (no passphrase -- this authenticates an unattended tunnel, and the private key never leaving this machine is the actual security boundary, not a passphrase on top of it)..."
    mkdir -p "$(dirname "$KEY_PATH")"
    ssh-keygen -t ed25519 -f "$KEY_PATH" -N "" -q
    if [ ! -f "$KEY_PATH" ]; then
        echo "ERROR: ssh-keygen did not produce a key at $KEY_PATH" >&2
        exit 1
    fi
fi

echo ""
echo "Your PUBLIC key (safe to share -- send this to the lab admin):"
echo "----------------------------------------------------------------"
cat "$PUB_KEY_PATH"
echo "----------------------------------------------------------------"
echo ""
echo "Send the block above to the lab admin (Slack, email, whatever)."
echo "Wait for them to confirm your access is granted before running start-tunnel.sh."

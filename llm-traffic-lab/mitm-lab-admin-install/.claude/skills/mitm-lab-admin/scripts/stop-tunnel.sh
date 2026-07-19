#!/usr/bin/env bash
# .claude/skills/mitm-lab-admin/scripts/stop-tunnel.sh
# Kills the tunnel started by start-tunnel.sh and verifies it's actually
# gone rather than assuming the kill succeeded. Mirrors stop-tunnel.ps1.
set -uo pipefail

PID_FILE="/tmp/mitm-lab-admin-tunnel.pid"

if [ ! -f "$PID_FILE" ]; then
    echo "No tunnel PID file found -- nothing to stop."
    exit 0
fi

tunnel_pid=$(cat "$PID_FILE")
if kill -0 "$tunnel_pid" 2>/dev/null; then
    kill "$tunnel_pid" 2>/dev/null || true
    sleep 1
fi
rm -f "$PID_FILE"

if kill -0 "$tunnel_pid" 2>/dev/null; then
    echo "FAILED: process $tunnel_pid is still running after kill."
    exit 1
else
    echo "Tunnel stopped and confirmed gone."
fi

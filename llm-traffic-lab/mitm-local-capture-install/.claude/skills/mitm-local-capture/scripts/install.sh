#!/usr/bin/env bash
# .claude/skills/mitm-local-capture/scripts/install.sh
# macOS installer for mitm-local-capture. Mirrors install.ps1's flow:
# copy the skill to ~/.claude/skills/mitm-local-capture, set up a Python
# venv, trust the mitm CA in the login keychain, write local config,
# register a launchd LaunchAgent, and verify with a real round-trip.
# UNVERIFIED ON REAL HARDWARE as of 2026-07-18 -- see Task 8 of
# docs/superpowers/plans/2026-07-18-mitm-local-capture-skill-packaging.md.
set -euo pipefail

BUNDLE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../.." && pwd)"
SKILL_SOURCE_DIR="$BUNDLE_ROOT/.claude/skills/mitm-local-capture"
INSTALL_DIR="$HOME/.claude/skills/mitm-local-capture"
LABEL="com.finopsera.mitm-local-capture"
PLIST_PATH="$HOME/Library/LaunchAgents/$LABEL.plist"
MITM_CA_CERT="$HOME/.mitmproxy/mitmproxy-ca-cert.pem"

is_healthy_install() {
    [ -f "$INSTALL_DIR/mitmproxy/.venv/bin/mitmdump" ] &&
    [ -f "$INSTALL_DIR/.mitm-lab/connection.env" ] &&
    [ -f "$PLIST_PATH" ]
}

install_dependencies() {
    if ! command -v python3 >/dev/null 2>&1; then
        if command -v brew >/dev/null 2>&1; then
            echo "Python 3 not found -- installing via Homebrew..."
            brew install python@3.12
        else
            echo "ERROR: Python 3 and Homebrew are both missing."
            echo "Install Homebrew manually first: https://brew.sh"
            echo "(its installer needs an interactive sudo password this script cannot supply)"
            echo "then re-run this script."
            exit 1
        fi
    else
        echo "Python 3 found: $(python3 --version)"
    fi

    mkdir -p "$INSTALL_DIR/mitmproxy"
    python3 -m venv "$INSTALL_DIR/mitmproxy/.venv"
    "$INSTALL_DIR/mitmproxy/.venv/bin/pip" install -r "$INSTALL_DIR/mitmproxy/requirements.txt"
}

install_trust() {
    local mitmdump="$INSTALL_DIR/mitmproxy/.venv/bin/mitmdump"
    if [ ! -f "$MITM_CA_CERT" ]; then
        echo "Bootstrapping the mitm CA (one quick mitmdump run)..."
        "$mitmdump" --mode local:nonexistent-bootstrap-process &
        local pid=$!
        sleep 3
        kill "$pid" 2>/dev/null || true
    fi
    if [ ! -f "$MITM_CA_CERT" ]; then
        echo "ERROR: mitm CA cert not found at $MITM_CA_CERT after bootstrap."
        echo "Check System Settings -> Network for a pending Network Extension approval, approve it, then re-run this script."
        exit 1
    fi

    if ! security find-certificate -c "mitmproxy" "$HOME/Library/Keychains/login.keychain-db" >/dev/null 2>&1; then
        echo "Installing mitm CA into the login keychain..."
        security add-trusted-cert -d -r trustRoot -k "$HOME/Library/Keychains/login.keychain-db" "$MITM_CA_CERT"
    else
        echo "mitm CA already trusted -- skipping."
    fi

    local profile="$HOME/.zshrc"
    if [ -n "${SHELL:-}" ] && [[ "$SHELL" == */bash ]]; then
        profile="$HOME/.bash_profile"
    fi
    local marker="# >>> mitm-local-capture >>>"
    if ! grep -qF "$marker" "$profile" 2>/dev/null; then
        {
            echo "$marker"
            echo "export NODE_EXTRA_CA_CERTS=\"$MITM_CA_CERT\""
            echo "export SSL_CERT_FILE=\"$MITM_CA_CERT\""
            echo "# <<< mitm-local-capture <<<"
        } >> "$profile"
        echo "Appended env vars to $profile (open a new terminal, or 'source $profile', for them to take effect there)."
    else
        echo "Env vars already present in $profile -- skipping."
    fi
    export NODE_EXTRA_CA_CERTS="$MITM_CA_CERT"
    export SSL_CERT_FILE="$MITM_CA_CERT"
}

write_local_config() {
    mkdir -p "$INSTALL_DIR/.mitm-lab"
    local config_path="$INSTALL_DIR/.mitm-lab/connection.env"

    local ingest_host ingest_port ingest_token
    ingest_host=$(grep '^INGEST_HOST=' "$BUNDLE_ROOT/install-config.env" | cut -d= -f2-)
    ingest_port=$(grep '^INGEST_PORT=' "$BUNDLE_ROOT/install-config.env" | cut -d= -f2-)
    ingest_token=$(grep '^INGEST_TOKEN=' "$BUNDLE_ROOT/install-config.env" | cut -d= -f2-)
    if [ -z "$ingest_host" ] || [ -z "$ingest_port" ] || [ -z "$ingest_token" ]; then
        echo "ERROR: install-config.env at $BUNDLE_ROOT is missing INGEST_HOST, INGEST_PORT, or INGEST_TOKEN."
        exit 1
    fi

    local cert_dest="$INSTALL_DIR/ingest-api-cert.pem"
    cp "$BUNDLE_ROOT/ingest-api-cert.pem" "$cert_dest"

    cat > "$config_path" <<EOF
INGEST_URL=https://${ingest_host}:${ingest_port}/ingest
INGEST_TOKEN=${ingest_token}
INGEST_API_CERT=${cert_dest}
EOF
    echo "Wrote $config_path"
}

write_start_script() {
    local start_script="$INSTALL_DIR/start-capture.sh"
    cat > "$start_script" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
set -a
source "$INSTALL_DIR/.mitm-lab/connection.env"
set +a
cd "$INSTALL_DIR"
exec "$INSTALL_DIR/mitmproxy/.venv/bin/mitmdump" --mode "local:Claude,claude" -s "$INSTALL_DIR/mitmproxy/addon.py"
EOF
    chmod +x "$start_script"
    echo "Wrote $start_script"
}

register_persistence() {
    if [ -f "$PLIST_PATH" ]; then
        # The plist file existing on disk does not guarantee launchd
        # currently has the job loaded (e.g. a prior `launchctl unload`,
        # or a plist left over from an install that never completed load).
        # `launchctl load` on an already-loaded label is a harmless no-op
        # (it just reports "service already loaded" on stderr), so retrying
        # it here is cheap insurance against silently skipping straight to
        # verification with nothing actually registered with launchd --
        # see invoke_verification's ensure_persistence_running for the
        # matching defensive check on the "already healthy" fast path.
        echo "LaunchAgent already registered -- ensuring it's loaded..."
        launchctl load "$PLIST_PATH" 2>/dev/null || true
        return
    fi
    mkdir -p "$HOME/Library/LaunchAgents" "$INSTALL_DIR/data"
    # NOTE for uninstall.sh (Task 7): KeepAlive below means launchd will
    # immediately relaunch this job if killed, so uninstall MUST
    # `launchctl unload "$PLIST_PATH"` before removing $INSTALL_DIR, or it
    # will hit the same file-lock problem uninstall.ps1 originally had
    # (fixed there via Stop-ScheduledTask before removal).
    cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$INSTALL_DIR/start-capture.sh</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>$INSTALL_DIR/data/launchd-stdout.log</string>
    <key>StandardErrorPath</key>
    <string>$INSTALL_DIR/data/launchd-stderr.log</string>
</dict>
</plist>
EOF
    # Unlike Windows' Register-ScheduledTask with an AtLogOn trigger (which
    # only registers -- it does not run until the next logon), `launchctl
    # load` on a plist with RunAtLoad=true starts the job immediately. So,
    # on this fresh-registration path, the capture process really is
    # starting here and there is something for invoke_verification to
    # intercept afterwards.
    launchctl load "$PLIST_PATH"
    echo "Registered and loaded LaunchAgent '$LABEL' (RunAtLoad, KeepAlive)."
}

wait_for_network_extension_consent() {
    echo "Checking whether local-mode interception actually started (may need System Settings -> Network approval)..."
    local deadline=$((SECONDS + 30))
    while [ $SECONDS -lt $deadline ]; do
        if pgrep -f "mitmdump.*local:Claude" >/dev/null 2>&1; then
            echo "Interception process is running."
            return 0
        fi
        sleep 2
    done
    echo "WARNING: could not confirm the capture process is running after 30s."
    echo "Open System Settings -> Network and approve the mitmproxy Network Extension if prompted, then re-run this script."
    return 1
}

ensure_persistence_running() {
    # Defensive check for the two call paths that can reach
    # invoke_verification WITHOUT having just gone through
    # register_persistence's fresh `launchctl load` +
    # wait_for_network_extension_consent:
    #   1. main()'s "existing healthy install" fast path, which jumps
    #      straight to invoke_verification. is_healthy_install only checks
    #      that files exist on disk (venv, config, plist) -- it does not
    #      confirm launchd currently has the job loaded and running, e.g.
    #      the plist can exist from a prior install where the user never
    #      approved the Network Extension prompt, or from a job that was
    #      later unloaded out-of-band.
    #   2. register_persistence's own "plist already exists -- skip"
    #      branch, which now retries `launchctl load` (see comment there)
    #      but still may not have given the Network Extension consent
    #      prompt time to be approved.
    # Checked here, at the top of invoke_verification, so it's
    # self-sufficient regardless of which call site reaches it -- mirrors
    # install.ps1's Invoke-Verification, which for the same reason
    # (Windows' AtLogOn trigger not auto-starting) checks and restarts the
    # Scheduled Task at the top of its own verification function.
    if pgrep -f "mitmdump.*local:Claude" >/dev/null 2>&1; then
        return 0
    fi
    echo "Capture process not currently running -- attempting to (re)start the LaunchAgent..."
    launchctl load "$PLIST_PATH" 2>/dev/null || true
    wait_for_network_extension_consent || true
}

invoke_verification() {
    ensure_persistence_running

    echo "Spawning a fresh 'claude -p' process to verify end-to-end capture..."
    export NODE_EXTRA_CA_CERTS="$MITM_CA_CERT"
    export SSL_CERT_FILE="$MITM_CA_CERT"
    local log_path="$INSTALL_DIR/data/mitm-ingest-client.log"
    local before=0
    [ -f "$log_path" ] && before=$(wc -l < "$log_path")

    # This install's mitmdump runs unscoped to session (--mode
    # local:Claude,claude captures EVERY `claude` process on the machine),
    # so a plain "any new ingest_ok line" check can false-PASS on unrelated
    # concurrent Claude Code activity -- this is the same false-positive
    # risk install.ps1's Invoke-Verification hit and fixed on Windows.
    # Embedding a nonce in the verification prompt, behind the
    # VERIFICATION_MARKER prefix that ingest_client.py already checks for
    # (see its _send_sync -- this bundled ingest_client.py is shared with
    # install.ps1 and already has this marker scheme, so install.sh only
    # needs to embed the same marker string, not change the Python), scopes
    # the check to this specific verification call.
    local nonce
    nonce=$(uuidgen | tr '[:upper:]' '[:lower:]' | cut -c1-8)
    claude -p "mitm-local-capture-verify-marker: $nonce" >/dev/null

    local deadline=$((SECONDS + 20))
    while [ $SECONDS -lt $deadline ]; do
        if [ -f "$log_path" ] && tail -n +$((before + 1)) "$log_path" | grep '"event": "ingest_ok"' | grep -q "$nonce"; then
            echo "PASS: capture verified (ingest_ok containing nonce '$nonce' found in $log_path)."
            return 0
        fi
        sleep 2
    done
    echo "FAIL: no ingest_ok entry containing nonce '$nonce' appeared in $log_path within 20s."
    echo "Check launchd status: launchctl list | grep $LABEL"
    echo "Check for ingest_failed entries in $log_path for the real reason."
    exit 1
}

main() {
    if is_healthy_install; then
        echo "Existing healthy install detected at $INSTALL_DIR -- skipping to verification."
        invoke_verification
        return
    fi

    echo "Copying skill to $INSTALL_DIR ..."
    mkdir -p "$INSTALL_DIR"
    cp -R "$SKILL_SOURCE_DIR/." "$INSTALL_DIR/"

    install_dependencies
    install_trust
    write_local_config
    write_start_script
    register_persistence
    wait_for_network_extension_consent || true
    invoke_verification
}

main "$@"

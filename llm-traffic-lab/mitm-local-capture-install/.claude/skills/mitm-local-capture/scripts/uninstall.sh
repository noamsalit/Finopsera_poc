#!/usr/bin/env bash
# .claude/skills/mitm-local-capture/scripts/uninstall.sh
# Reverts everything install.sh set up: unloads and removes the launchd
# LaunchAgent, removes the mitm CA from the login keychain, strips the
# env-var block from the shell profile(s), and removes the installed skill
# copy -- verifying each removal by re-reading actual system state rather
# than assuming the command succeeded. Mirrors uninstall.ps1's structure.
# UNVERIFIED ON REAL HARDWARE as of 2026-07-18 -- see Task 8 of
# docs/superpowers/plans/2026-07-18-mitm-local-capture-skill-packaging.md.
set -uo pipefail

INSTALL_DIR="$HOME/.claude/skills/mitm-local-capture"
LABEL="com.finopsera.mitm-local-capture"
PLIST_PATH="$HOME/Library/LaunchAgents/$LABEL.plist"
MITM_CA_CERT="$HOME/.mitmproxy/mitmproxy-ca-cert.pem"

failures=()

echo "Unloading and removing LaunchAgent '$LABEL'..."
if [ -f "$PLIST_PATH" ]; then
    # KeepAlive=true in the plist (see register_persistence in install.sh)
    # means launchd will immediately relaunch mitmdump if it's merely
    # killed, and the running process holds open file handles inside
    # $INSTALL_DIR (its log files under data/). `launchctl unload` must
    # happen here, before the $INSTALL_DIR removal step far below, or that
    # rm -rf can hit the same file-lock problem uninstall.ps1 originally
    # had on Windows (fixed there via Stop-ScheduledTask before removal).
    launchctl unload "$PLIST_PATH" 2>/dev/null || true
    rm -f "$PLIST_PATH"
fi
if [ -f "$PLIST_PATH" ] || launchctl list 2>/dev/null | grep -q "$LABEL"; then
    failures+=("LaunchAgent '$LABEL' still present after unload/remove.")
else
    echo "  confirmed removed."
fi

echo "Removing mitm CA from login keychain..."
if [ -f "$MITM_CA_CERT" ]; then
    security delete-certificate -c "mitmproxy" "$HOME/Library/Keychains/login.keychain-db" 2>/dev/null || true
    if security find-certificate -c "mitmproxy" "$HOME/Library/Keychains/login.keychain-db" >/dev/null 2>&1; then
        failures+=("mitm CA cert still present in login keychain.")
    else
        echo "  confirmed removed."
    fi
else
    echo "  no CA cert found at $MITM_CA_CERT -- nothing to remove."
fi

echo "Removing env vars from shell profile..."
for profile in "$HOME/.zshrc" "$HOME/.bash_profile"; do
    if [ -f "$profile" ] && grep -qF "# >>> mitm-local-capture >>>" "$profile"; then
        # BSD/macOS sed requires an explicit (empty) argument to -i for an
        # in-place edit with no backup file. On GNU sed (Linux), `-i ''`
        # would instead be parsed as the script argument and error out --
        # irrelevant here since this script targets macOS only, but worth
        # noting if this line is ever copy-pasted into a Linux script.
        sed -i '' '/# >>> mitm-local-capture >>>/,/# <<< mitm-local-capture <<</d' "$profile"
        if grep -qF "# >>> mitm-local-capture >>>" "$profile"; then
            failures+=("Marker block still present in $profile after sed removal.")
        else
            echo "  confirmed removed from $profile."
        fi
    fi
done

echo "Removing installed skill directory $INSTALL_DIR ..."
if [ -d "$INSTALL_DIR" ]; then
    rm -rf "$INSTALL_DIR"
fi
if [ -d "$INSTALL_DIR" ]; then
    failures+=("$INSTALL_DIR still exists after rm -rf.")
else
    echo "  confirmed removed."
fi

if [ ${#failures[@]} -gt 0 ]; then
    echo ""
    echo "UNINSTALL INCOMPLETE:"
    for f in "${failures[@]}"; do echo "  - $f"; done
    exit 1
else
    echo ""
    echo "Uninstall complete and verified."
fi

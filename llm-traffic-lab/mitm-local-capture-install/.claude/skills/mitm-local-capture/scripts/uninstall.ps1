# .claude/skills/mitm-local-capture/scripts/uninstall.ps1
# Reverts everything install.ps1 set up: removes the mitm CA from the
# trust store, unsets the persistent env vars, unregisters the Scheduled
# Task, and removes the installed skill copy -- verifying each removal by
# re-reading actual system state rather than assuming the command succeeded.

param(
    [switch]$SkipToTaskRemoval  # internal: used when this script re-launches itself elevated
)

$ErrorActionPreference = "Stop"
$ScriptPath = $PSCommandPath

$InstallDir = Join-Path $env:USERPROFILE ".claude\skills\mitm-local-capture"
$TaskName = "MitmLocalCapture"
$MitmCaCert = Join-Path $env:USERPROFILE ".mitmproxy\mitmproxy-ca-cert.pem"

function Remove-PersistedTask {
    if (-not (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue)) {
        return
    }
    # If mitmdump is currently running (started via this task), it holds a
    # lock on its own log file inside $InstallDir, which would otherwise make
    # the final Remove-Item below fail. Stopping the task first releases that
    # lock. Not itself a failure point -- swallow errors if the task isn't
    # actually running or something else goes wrong; the point is just to
    # free the file lock if a capture process happens to be active.
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    try {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction Stop
    } catch {
        if ($_.Exception.Message -match "Access is denied") {
            # The task was registered with -RunLevel Highest (install.ps1),
            # so removing it needs an elevated caller too -- same self-
            # elevation pattern install.ps1 uses for Register-ScheduledTask.
            # The relaunched child re-enters this function already elevated,
            # so its own Unregister-ScheduledTask call succeeds directly
            # (no further "Access is denied" branch taken) and returns.
            Write-Host "  Removing the Scheduled Task needs admin rights -- relaunching elevated (approve the UAC prompt)..."
            Start-Process -FilePath "powershell.exe" -Verb RunAs -Wait -ArgumentList "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$ScriptPath`"", "-SkipToTaskRemoval"
        } else {
            Write-Host "  Unregister-ScheduledTask threw: $($_.Exception.Message)"
        }
    }
}

if ($SkipToTaskRemoval) {
    Remove-PersistedTask
    exit 0
}

$failures = @()

Write-Host "Unregistering Scheduled Task '$TaskName'..."
Remove-PersistedTask
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    $failures += "Scheduled Task '$TaskName' still present after Unregister-ScheduledTask."
} else {
    Write-Host "  confirmed removed."
}

Write-Host "Removing mitm CA from Windows trust store..."
if (Test-Path $MitmCaCert) {
    $caThumbprint = (Get-PfxCertificate -FilePath $MitmCaCert).Thumbprint
    Get-ChildItem Cert:\CurrentUser\Root | Where-Object { $_.Thumbprint -eq $caThumbprint } | Remove-Item -Force -ErrorAction SilentlyContinue
    $stillTrusted = Get-ChildItem Cert:\CurrentUser\Root | Where-Object { $_.Thumbprint -eq $caThumbprint }
    if ($stillTrusted) {
        $failures += "mitm CA cert (thumbprint $caThumbprint) still present in Cert:\CurrentUser\Root."
    } else {
        Write-Host "  confirmed removed."
    }
} else {
    Write-Host "  no CA cert found at $MitmCaCert -- nothing to remove."
}

Write-Host "Unsetting persistent env vars..."
[System.Environment]::SetEnvironmentVariable("NODE_EXTRA_CA_CERTS", $null, "User")
[System.Environment]::SetEnvironmentVariable("SSL_CERT_FILE", $null, "User")
$stillSetNodeExtraCaCerts = [System.Environment]::GetEnvironmentVariable("NODE_EXTRA_CA_CERTS", "User")
if ($stillSetNodeExtraCaCerts) {
    $failures += "NODE_EXTRA_CA_CERTS still set to '$stillSetNodeExtraCaCerts' after removal."
} else {
    Write-Host "  confirmed NODE_EXTRA_CA_CERTS unset."
}
$stillSetSslCertFile = [System.Environment]::GetEnvironmentVariable("SSL_CERT_FILE", "User")
if ($stillSetSslCertFile) {
    $failures += "SSL_CERT_FILE still set to '$stillSetSslCertFile' after removal."
} else {
    Write-Host "  confirmed SSL_CERT_FILE unset."
}

Write-Host "Removing installed skill directory $InstallDir ..."
if (Test-Path $InstallDir) {
    try {
        Remove-Item -Path $InstallDir -Recurse -Force -ErrorAction Stop
    } catch {
        Write-Host "  Remove-Item threw: $($_.Exception.Message)"
    }
}
if (Test-Path $InstallDir) {
    $failures += "$InstallDir still exists after Remove-Item."
} else {
    Write-Host "  confirmed removed."
}

if ($failures.Count -gt 0) {
    Write-Host ""
    Write-Host "UNINSTALL INCOMPLETE:"
    $failures | ForEach-Object { Write-Host "  - $_" }
    exit 1
} else {
    Write-Host ""
    Write-Host "Uninstall complete and verified."
}

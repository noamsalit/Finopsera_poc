# .claude/skills/mitm-local-capture/scripts/install.ps1
# Installs the mitm-local-capture skill: copies itself to
# ~/.claude/skills/mitm-local-capture, sets up a Python venv, trusts the
# mitm CA, writes local config from install-config.env, registers a
# Scheduled Task for reboot-persistent capture, and verifies with a real
# round-trip. Idempotent -- re-running on an already-healthy install skips
# straight to verification. See
# docs/superpowers/specs/2026-07-13-endpoint-deployment-design.md.

param(
    [switch]$SkipToTaskRegistration  # internal: used when this script re-launches itself elevated
)

$ErrorActionPreference = "Stop"
$ScriptPath = $PSCommandPath

$BundleRoot = Split-Path -Parent (Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)))  # .../mitm-local-capture-install
$SkillSourceDir = Join-Path $BundleRoot ".claude\skills\mitm-local-capture"
$InstallDir = Join-Path $env:USERPROFILE ".claude\skills\mitm-local-capture"
$TaskName = "MitmLocalCapture"
$MitmCaCert = Join-Path $env:USERPROFILE ".mitmproxy\mitmproxy-ca-cert.pem"

function Test-HealthyInstall {
    $venvOk = Test-Path (Join-Path $InstallDir "mitmproxy\.venv\Scripts\mitmdump.exe")
    $configOk = Test-Path (Join-Path $InstallDir ".mitm-lab\connection.env")
    $taskOk = $null -ne (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue)
    return $venvOk -and $configOk -and $taskOk
}

function Install-Dependencies {
    Write-Host "Checking for Python 3..."
    $pythonOk = $false
    try {
        $ver = & python --version 2>&1
        if ($ver -match "Python 3\.") { $pythonOk = $true }
    } catch {}
    if (-not $pythonOk) {
        Write-Host "Python 3 not found -- installing via winget..."
        winget install --id Python.Python.3.12 -e --accept-source-agreements --accept-package-agreements

        # winget's installer updates the Machine/User PATH in the registry,
        # but that does NOT propagate to this already-running process's own
        # $env:Path -- only new processes launched after the change would
        # see it. Without this refresh, the "python -m venv" call two lines
        # below would fail right after Python was "successfully" installed,
        # in the same script run, with no clear explanation why. Re-reading
        # both scopes from the registry rebuilds this process's PATH so the
        # rest of this run can actually see the newly-installed python.exe.
        $env:Path = [System.Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path", "User")

        $pythonOk = $false
        try {
            $ver = & python --version 2>&1
            if ($ver -match "Python 3\.") { $pythonOk = $true }
        } catch {}
        if (-not $pythonOk) {
            throw "Python was installed via winget, but 'python' still isn't runnable in this session even after refreshing PATH. Close this terminal, open a new one, and re-run this script -- a fresh process will pick up the PATH change that this one couldn't."
        }
        Write-Host "Python 3 found after install: $ver"
    } else {
        Write-Host "Python 3 found: $ver"
    }

    Write-Host "Creating venv at $InstallDir\mitmproxy\.venv ..."
    New-Item -ItemType Directory -Force -Path (Join-Path $InstallDir "mitmproxy") | Out-Null
    python -m venv (Join-Path $InstallDir "mitmproxy\.venv")
    & (Join-Path $InstallDir "mitmproxy\.venv\Scripts\pip.exe") install -r (Join-Path $InstallDir "mitmproxy\requirements.txt")
}
function Install-Trust {
    $mitmdump = Join-Path $InstallDir "mitmproxy\.venv\Scripts\mitmdump.exe"
    if (-not (Test-Path $MitmCaCert)) {
        Write-Host "Bootstrapping the mitm CA (one quick mitmdump run)..."
        Start-Process -FilePath $mitmdump -ArgumentList "--mode", "local:nonexistent-bootstrap-process" -NoNewWindow -PassThru | ForEach-Object {
            Start-Sleep -Seconds 3
            Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
        }
    }
    if (-not (Test-Path $MitmCaCert)) {
        throw "mitm CA cert not found at $MitmCaCert after bootstrap -- local mode may not have started. Check for a UAC prompt (WinDivert driver) that needs approval, then re-run this script."
    }

    $caThumbprint = (Get-PfxCertificate -FilePath $MitmCaCert).Thumbprint
    $alreadyTrusted = Get-ChildItem Cert:\CurrentUser\Root | Where-Object { $_.Thumbprint -eq $caThumbprint }
    if (-not $alreadyTrusted) {
        Write-Host "Installing mitm CA into the Windows trust store..."
        Import-Certificate -FilePath $MitmCaCert -CertStoreLocation "Cert:\CurrentUser\Root" | Out-Null
    } else {
        Write-Host "mitm CA already trusted -- skipping."
    }

    [System.Environment]::SetEnvironmentVariable("NODE_EXTRA_CA_CERTS", $MitmCaCert, "User")
    [System.Environment]::SetEnvironmentVariable("SSL_CERT_FILE", $MitmCaCert, "User")
}
function Write-LocalConfig {
    $configDir = Join-Path $InstallDir ".mitm-lab"
    New-Item -ItemType Directory -Force -Path $configDir | Out-Null
    $configPath = Join-Path $configDir "connection.env"

    $adminConfig = Get-Content (Join-Path $BundleRoot "install-config.env") -Raw
    $hostMatch = [regex]::Match($adminConfig, '(?m)^INGEST_HOST=(.+)$')
    $portMatch = [regex]::Match($adminConfig, '(?m)^INGEST_PORT=(.+)$')
    $tokenMatch = [regex]::Match($adminConfig, '(?m)^INGEST_TOKEN=(.+)$')
    if (-not ($hostMatch.Success -and $portMatch.Success -and $tokenMatch.Success)) {
        throw "install-config.env at $BundleRoot is missing INGEST_HOST, INGEST_PORT, or INGEST_TOKEN."
    }
    $ingestHost = $hostMatch.Groups[1].Value.Trim()
    $ingestPort = $portMatch.Groups[1].Value.Trim()
    $ingestToken = $tokenMatch.Groups[1].Value.Trim()

    $certDest = Join-Path $InstallDir "ingest-api-cert.pem"
    Copy-Item (Join-Path $BundleRoot "ingest-api-cert.pem") $certDest -Force

    @"
INGEST_URL=https://${ingestHost}:${ingestPort}/ingest
INGEST_TOKEN=$ingestToken
INGEST_API_CERT=$certDest
"@ | Set-Content -Path $configPath -Encoding ascii
    Write-Host "Wrote $configPath"
}

function Write-StartScript {
    $startScriptPath = Join-Path $InstallDir "start-capture.ps1"
    @'
$ErrorActionPreference = "Stop"
$installDir = $PSScriptRoot
Get-Content (Join-Path $installDir ".mitm-lab\connection.env") | ForEach-Object {
    if ($_ -match "^([^=]+)=(.*)$") {
        Set-Item -Path ("env:" + $Matches[1]) -Value $Matches[2]
    }
}
Set-Location $installDir
# mitmdump's OWN stdout/stderr (startup errors, WinDivert driver failures,
# addon load errors) is otherwise invisible: the Scheduled Task action runs
# this with -WindowStyle Hidden, so anything not routed through
# ingest_client.py's own logging (which only engages once a request is
# actually captured) would vanish with no way to diagnose a failed start.
# Mirrors install.sh's launchd StandardOutPath/StandardErrorPath, which
# already does this on macOS.
$dataDir = Join-Path $installDir "data"
New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
$stdoutLog = Join-Path $dataDir "mitmdump-stdout.log"
$stderrLog = Join-Path $dataDir "mitmdump-stderr.log"
& (Join-Path $installDir "mitmproxy\.venv\Scripts\mitmdump.exe") --mode "local:Claude,claude.exe" -s (Join-Path $installDir "mitmproxy\addon.py") 1> $stdoutLog 2> $stderrLog
'@ | Set-Content -Path $startScriptPath -Encoding ascii
    Write-Host "Wrote $startScriptPath"
}
function Register-Persistence {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existing) {
        Write-Host "Scheduled Task '$TaskName' already registered -- skipping."
        return
    }

    $startScript = Join-Path $InstallDir "start-capture.ps1"
    $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -File `"$startScript`""
    # AtLogOn covers boot/reboot (a logon fires). The Power-Troubleshooter
    # event trigger covers resume-from-sleep/hibernate, which does NOT fire a
    # logon event -- without it, capture stays dead after the first sleep until
    # the next actual logon. MultipleInstances=IgnoreNew (default) means the
    # resume trigger is a no-op when capture is already running.
    $trigger = New-ScheduledTaskTrigger -AtLogOn
    $resumeCls = Get-CimClass -Namespace Root/Microsoft/Windows/TaskScheduler -ClassName MSFT_TaskEventTrigger
    $resumeTrigger = New-CimInstance -CimClass $resumeCls -ClientOnly
    $resumeTrigger.Enabled = $true
    $resumeTrigger.Subscription = "<QueryList><Query Id='0' Path='System'><Select Path='System'>*[System[Provider[@Name='Microsoft-Windows-Power-Troubleshooter'] and (EventID=1)]]</Select></Query></QueryList>"
    # -AllowStartIfOnBatteries / -DontStopIfGoingOnBatteries: New-ScheduledTaskSettingsSet
    # defaults BOTH battery guards ON, which silently stops capture the moment a
    # laptop unplugs and blocks it from restarting until back on AC. A background
    # capture service must ignore power state.
    $settings = New-ScheduledTaskSettingsSet -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -RunLevel Highest -LogonType Interactive

    try {
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger @($trigger, $resumeTrigger) -Settings $settings -Principal $principal | Out-Null
        Write-Host "Registered Scheduled Task '$TaskName' (AtLogOn + resume-from-sleep, highest privileges, auto-restart, battery-immune)."
    } catch {
        if ($_.Exception.Message -match "Access is denied") {
            Write-Host "Registering the Scheduled Task needs admin rights -- relaunching elevated (approve the UAC prompt)..."
            # -WindowStyle Hidden: the elevated child now does ONLY registration
            # (see -SkipToTaskRegistration in main, below), which is sub-second --
            # there's no reason for a visible console window, just the UAC prompt
            # itself (kept, that part is unavoidable and expected). Verification
            # used to run inside this elevated child too, which is what produced
            # the confusing "random terminal window doing stuff" experience, and
            # turned out to hang indefinitely in testing -- moved to the parent's
            # own (already-working, non-elevated) context instead.
            Start-Process -FilePath "powershell.exe" -Verb RunAs -Wait -WindowStyle Hidden -ArgumentList "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$ScriptPath`"", "-SkipToTaskRegistration"
            if (-not (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue)) {
                throw "Scheduled Task registration did not complete after elevation. Re-run this script."
            }
        } else {
            throw
        }
    }
}
function Invoke-Verification {
    # Registering the Scheduled Task (Register-Persistence) does not start it --
    # it only fires on future logons. Without this, nothing is actually
    # intercepting traffic yet, so the "claude -p" call below has nothing to be
    # caught by and this function can never pass on a fresh install. Checked
    # here, at the top, so it's self-sufficient regardless of which of main's
    # three call sites (elevated re-launch, skip-to-verify on a healthy
    # install, or fresh-install fallthrough) invokes it.
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if (-not $task) {
        throw "Scheduled Task '$TaskName' not found -- it must be registered before verification can run."
    }
    if ($task.State -ne "Running") {
        Write-Host "Scheduled Task '$TaskName' is registered but not running (state: $($task.State)) -- starting it..."
        Start-ScheduledTask -TaskName $TaskName
        Start-Sleep -Seconds 3
    }

    Write-Host "Spawning a fresh 'claude -p' process to verify end-to-end capture..."
    $env:NODE_EXTRA_CA_CERTS = $MitmCaCert
    $env:SSL_CERT_FILE = $MitmCaCert
    $logPath = Join-Path $InstallDir "data\mitm-ingest-client.log"
    $before = 0
    if (Test-Path $logPath) { $before = (Get-Content $logPath).Count }

    # This install's mitmdump runs unscoped to session (--mode
    # local:Claude,claude.exe captures EVERY claude.exe process on the
    # machine), so a plain "any new ingest_ok line" check can false-PASS on
    # unrelated concurrent Claude Code activity. Embedding a nonce in the
    # verification prompt and requiring it to appear in the matched log line
    # (see ingest_client.py's ingest_ok body snippet) scopes the check to
    # this specific verification call.
    #
    # The "mitm-local-capture-verify-marker:" prefix must match character-for-
    # character the VERIFICATION_MARKER constant checked in ingest_client.py's
    # _send_sync -- that's what tells ingest_client.py this is a verification
    # call (so it should log a body snippet at all) rather than ordinary
    # production traffic (which logs no snippet). The marker alone is not
    # enough to scope a single run, since it's the same string on every
    # verification -- the nonce appended after it is what distinguishes this
    # run from a stale marker-containing line left over from a previous one.
    $nonce = [System.Guid]::NewGuid().ToString("N").Substring(0, 8)

    # "claude -p" itself has no built-in timeout -- on a busy machine (many
    # concurrent Claude Code processes competing for resources) it can take
    # well over a minute, and without a bound here a slow/wedged call would
    # hang this whole script indefinitely. Run it as a background job so it
    # can be bounded; 90s is generous enough for real-world slowness but
    # still fails the install with a clear reason instead of hanging forever.
    $claudeJob = Start-Job -ScriptBlock {
        param($nonce)
        & claude -p "mitm-local-capture-verify-marker: $nonce" | Out-Null
    } -ArgumentList $nonce
    $claudeCompleted = Wait-Job -Job $claudeJob -Timeout 90
    if (-not $claudeCompleted) {
        Stop-Job -Job $claudeJob -ErrorAction SilentlyContinue
        Remove-Job -Job $claudeJob -Force -ErrorAction SilentlyContinue
        throw "FAIL: 'claude -p' verification call did not complete within 90s. This may mean 'claude' isn't on PATH, the machine is severely overloaded, or the call is genuinely stuck -- check Task Manager for a hung claude/node process."
    }
    Remove-Job -Job $claudeJob -Force -ErrorAction SilentlyContinue

    $deadline = (Get-Date).AddSeconds(20)
    $result = $null
    while ((Get-Date) -lt $deadline) {
        if (Test-Path $logPath) {
            $newLines = Get-Content $logPath | Select-Object -Skip $before
            foreach ($line in $newLines) {
                $entry = $line | ConvertFrom-Json
                if ($entry.event -eq "ingest_ok" -and $entry.message -like "*$nonce*") { $result = $entry; break }
            }
        }
        if ($result) { break }
        Start-Sleep -Seconds 2
    }

    if ($result) {
        Write-Host "PASS: capture verified, event=$($result.event), nonce=$nonce"
    } else {
        throw "FAIL: no ingest_ok entry containing nonce '$nonce' appeared in $logPath within 20s of the verification request. Check that the Scheduled Task started (Get-ScheduledTaskInfo -TaskName '$TaskName') and check $logPath for ingest_failed entries showing the real reason."
    }
}

function main {
    if ($SkipToTaskRegistration) {
        # Registration only -- this runs inside the elevated relaunch (see
        # Register-Persistence's catch block). Verification does NOT need
        # admin rights and does not belong here; it runs once, in the
        # parent's normal (non-elevated) context, after this elevated child
        # exits and Register-Persistence returns below.
        Register-Persistence
        return
    }
    if (Test-HealthyInstall) {
        Write-Host "Existing healthy install detected at $InstallDir -- skipping to verification."
        Invoke-Verification
        return
    }
    Write-Host "Copying skill to $InstallDir ..."
    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
    Copy-Item -Path (Join-Path $SkillSourceDir "*") -Destination $InstallDir -Recurse -Force

    Install-Dependencies
    Install-Trust
    Write-LocalConfig
    Write-StartScript
    Register-Persistence
    Invoke-Verification
}

main

# scripts/setup-local-capture.ps1
# One-time-ish setup for local mitm capture: reads the shared ingest
# token from a file you were given (or generates one locally if you're
# testing solo, with no file to point at), stores local config -- host,
# token, and the ingest API's own cert path -- trusts the mitm CA (OS
# store + NODE_EXTRA_CA_CERTS + SSL_CERT_FILE), and prints the exact
# command to start capture. See docs/specs/local-mitm-capture-and-ingest-api.md.

$ErrorActionPreference = "Stop"
$configDir = ".mitm-lab"
New-Item -ItemType Directory -Force -Path $configDir | Out-Null
$configPath = Join-Path $configDir "connection.env"
$ingestCertPath = (Resolve-Path "ingest-api/certs/ingest-api-cert.pem" -ErrorAction SilentlyContinue)
if (-not $ingestCertPath) {
    throw "ingest-api/certs/ingest-api-cert.pem not found -- run scripts/generate-ingest-api-cert.ps1 first."
}

if (-not (Test-Path $configPath)) {
    Write-Host "No local config found -- creating $configPath"
    $ingestHost = Read-Host "Ingest API host/IP (today: 127.0.0.1)"
    $tokenFilePath = Read-Host "Path to the token file you were given (leave blank to generate one for solo local testing)"

    if ([string]::IsNullOrWhiteSpace($tokenFilePath)) {
        $ingestToken = -join ((1..48) | ForEach-Object { "{0:x}" -f (Get-Random -Maximum 16) })
        Write-Host "No token file given -- generated a local-only token for solo testing."
        Write-Host "This is NOT how real multi-user distribution works (spec: admin generates one, hands it out via Drive) -- fine for today's local validation only."
    } else {
        if (-not (Test-Path $tokenFilePath)) {
            throw "No file found at '$tokenFilePath' -- check the path and try again."
        }
        $ingestToken = (Get-Content -Path $tokenFilePath -Raw).Trim()
        if ([string]::IsNullOrWhiteSpace($ingestToken)) {
            throw "Token file at '$tokenFilePath' is empty."
        }
        Write-Host "Token read from $tokenFilePath -- the token file itself is no longer needed after this."
    }

    @"
INGEST_URL=https://$($ingestHost):8090/ingest
INGEST_TOKEN=$ingestToken
INGEST_API_CERT=$ingestCertPath
"@ | Set-Content -Path $configPath -Encoding ascii
    Write-Host "Wrote $configPath"
}

# mitmproxy needs one run to generate its CA before we can install/trust it.
$mitmCaDir = "$env:USERPROFILE\.mitmproxy"
$mitmCaCert = Join-Path $mitmCaDir "mitmproxy-ca-cert.pem"
if (-not (Test-Path $mitmCaCert)) {
    Write-Host "Bootstrapping the mitm CA (one quick mitmdump run)..."
    Start-Process -FilePath "mitmproxy\.venv\Scripts\mitmdump.exe" -ArgumentList "--mode", "local:nonexistent-bootstrap-process" -NoNewWindow -PassThru | ForEach-Object {
        Start-Sleep -Seconds 3
        Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
    }
}

if (Test-Path $mitmCaCert) {
    Write-Host "Installing mitm CA into the Windows trust store (Chat/Chromium reads this)..."
    Import-Certificate -FilePath $mitmCaCert -CertStoreLocation "Cert:\CurrentUser\Root" | Out-Null
} else {
    Write-Warning "mitm CA cert not found at $mitmCaCert -- local mode may not have run successfully. Check for a UAC prompt that needs approval."
}

[System.Environment]::SetEnvironmentVariable("NODE_EXTRA_CA_CERTS", $mitmCaCert, "User")
[System.Environment]::SetEnvironmentVariable("SSL_CERT_FILE", $mitmCaCert, "User")

Write-Host ""
Write-Host "Setup complete. Before starting capture, load $configPath into this shell session:"
Write-Host "  Get-Content $configPath | ForEach-Object { if (`$_ -match '^([^=]+)=(.*)$') { Set-Item -Path (`"env:`" + `$Matches[1]) -Value `$Matches[2] } }"
Write-Host "Then start capture:"
Write-Host "  mitmproxy\.venv\Scripts\mitmdump.exe --mode local:Claude,claude.exe -s mitmproxy\addon.py"
Write-Host ""
Write-Host "Note: this may trigger a Windows admin-elevation prompt (WinDivert driver access) -- approve it once."

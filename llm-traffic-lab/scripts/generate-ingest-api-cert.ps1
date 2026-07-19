# scripts/generate-ingest-api-cert.ps1
# Generates a self-signed cert for the ingest API's own TLS (separate from
# and unrelated to the mitm CA -- see docs/specs/local-mitm-capture-and-ingest-api.md).
# For today's local test, the SAN is 127.0.0.1; a real deployment would use
# the VM's actual public IP instead.
param(
    [string]$OutDir = "ingest-api/certs",
    [string]$SanIp = "127.0.0.1"
)

New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

$opensslConfig = @"
[req]
distinguished_name = req_distinguished_name
x509_extensions = v3_req
prompt = no

[req_distinguished_name]
CN = $SanIp

[v3_req]
subjectAltName = IP:$SanIp
"@
$configPath = Join-Path $OutDir "openssl.cnf"
Set-Content -Path $configPath -Value $opensslConfig -Encoding ascii

openssl req -x509 -newkey rsa:2048 -nodes `
    -keyout (Join-Path $OutDir "ingest-api-key.pem") `
    -out (Join-Path $OutDir "ingest-api-cert.pem") `
    -days 825 -config $configPath -extensions v3_req

Write-Host "Wrote $OutDir/ingest-api-cert.pem and ingest-api-key.pem (SAN: $SanIp)"

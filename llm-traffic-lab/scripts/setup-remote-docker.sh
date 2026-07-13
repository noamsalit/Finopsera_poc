#!/usr/bin/env bash
# scripts/setup-remote-docker.sh
# Installs Docker + Compose plugin on a fresh Ubuntu 24.04 VM. Run ON
# the VM (this script gets copied up and executed via ssh in Step 2
# below) -- not on the local machine.
set -euo pipefail

if command -v docker >/dev/null 2>&1; then
  echo "Docker already installed, skipping."
else
  apt-get update
  apt-get install -y ca-certificates curl
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  echo \
    "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu \
    $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update
  apt-get install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin
fi

docker --version
docker compose version
mkdir -p /opt/finops-mitm-lab
echo "Docker ready. App directory: /opt/finops-mitm-lab"

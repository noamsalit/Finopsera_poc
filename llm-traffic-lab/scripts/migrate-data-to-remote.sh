#!/usr/bin/env bash
# scripts/migrate-data-to-remote.sh
# One-time migration of locally-captured data onto the fresh remote
# Postgres. Data-only dump/restore -- the remote schema already exists
# (created by the same sql/001+002 that ran locally, mounted as
# Postgres init scripts on both sides).
#
# Local capture may still be running while this executes, so the local
# raw_data count is a moving target -- this script captures the row
# count of the dump's own snapshot (COUNT_FILE) at dump time, which is
# the correct number to verify the remote against, not a fresh local
# count taken after the fact.
set -euo pipefail

VM_IP="$(cat .hetzner-lab/vm-ip.txt)"
DUMP_FILE=".hetzner-lab/finops-data-dump.sql"
COUNT_FILE=".hetzner-lab/migrated-row-count.txt"

echo "Snapshotting the local row count immediately before dumping..."
docker compose -f attribution/docker-compose.yml exec -T postgres \
  psql -U finops_admin -d finops -t -A -c "select count(*) from raw_data;" \
  > "$COUNT_FILE"
echo "Snapshot count: $(cat "$COUNT_FILE")"

echo "Dumping local data (data-only)..."
docker compose -f attribution/docker-compose.yml exec -T postgres \
  pg_dump -U finops_admin -d finops --data-only --no-owner --no-privileges \
  > "$DUMP_FILE"

echo "Copying dump to the VM..."
scp "$DUMP_FILE" root@"$VM_IP":/root/finops-data-dump.sql

echo "Restoring on the remote Postgres..."
ssh root@"$VM_IP" '
  cd /opt/finops-mitm-lab &&
  docker compose -f attribution/docker-compose.yml cp /root/finops-data-dump.sql postgres:/tmp/dump.sql &&
  docker compose -f attribution/docker-compose.yml exec -T postgres \
    psql -U finops_admin -d finops -v ON_ERROR_STOP=1 -f /tmp/dump.sql
'

echo "Migration complete. Verify remote's raw_data count against $COUNT_FILE ($(cat "$COUNT_FILE")), not a fresh local count query."

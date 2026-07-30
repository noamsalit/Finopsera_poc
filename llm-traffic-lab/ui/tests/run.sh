#!/usr/bin/env bash
# Runs the UI smoke tests inside the finops-ui container (it already has flask,
# psycopg and the app code). Uses the finops_test database, never finops.
set -euo pipefail
C=finops-mitm-lab-finops-ui-1
RO_DSN=$(docker inspect $C --format '{{range .Config.Env}}{{println .}}{{end}}' | grep '^UI_READONLY_DSN=' | cut -d= -f2-)
# Copy the code under test too, not just the tests. Copying only test_ui.py
# means the suite runs against whatever queries.py/app.py were baked into the
# image at build time -- so a local edit appears to pass without ever having
# been executed, which is exactly how a mutation check silently returns green.
D="$(cd "$(dirname "$0")/.." && pwd)"
docker cp "$D/tests/test_ui.py" $C:/app/test_ui.py >/dev/null
docker cp "$D/queries.py"       $C:/app/queries.py >/dev/null
docker cp "$D/app.py"           $C:/app/app.py     >/dev/null
docker exec $C pip install -q pytest 2>/dev/null || true
docker exec \
  -e UI_ADMIN_DSN="host=postgres port=5432 dbname=finops_test user=finops_admin password=finops_admin_dev" \
  -e LIVE_READONLY_DSN="$RO_DSN" \
  $C python -m pytest /app/test_ui.py -q "$@"

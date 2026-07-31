#!/usr/bin/env bash
# Chat evaluation. Slow (two model round trips per question) and therefore NOT
# part of tests/run.sh -- a suite nobody runs protects nothing.
set -euo pipefail
C=finops-mitm-lab-finops-ui-1
D="$(cd "$(dirname "$0")/.." && pwd)"
docker cp "$D/app.py"             $C:/app/app.py     >/dev/null
docker cp "$D/queries.py"         $C:/app/queries.py >/dev/null
docker cp "$D/tests/eval_chat.py" $C:/app/eval_chat.py >/dev/null
docker exec $C python /app/eval_chat.py "$@"

"""Pytest configuration for orchestrator tests.

Adds ingest-api/ to sys.path so that tests can import from the ingest-api
module. This is needed by later tasks' tests.
"""

import sys
from pathlib import Path

# Add the ingest-api directory to sys.path so tests can import from it.
# Navigate up from orchestrator/tests to llm-traffic-lab, then into ingest-api.
ingest_api_path = Path(__file__).parent.parent.parent.parent / "ingest-api"
if str(ingest_api_path) not in sys.path:
    sys.path.insert(0, str(ingest_api_path))

"""Canonical-JSON hashing shared by every dedup mechanism (system
chunks, tool versions, messages). See
docs/superpowers/specs/2026-07-19-raw-data-dedup-design.md.

Callers must hash the Pydantic-model-validated (KEEP/NICE-trimmed) form
of a value, not the raw untrimmed JSON -- see this plan's Global
Constraints for why."""
from __future__ import annotations

import hashlib
import json
from typing import Any


def normalize_message_content(content: Any):
    """A message's `content` can arrive as a plain string or as an
    equivalent single-item list of {"type": "text", "text": ...} blocks
    -- same meaning, different bytes (confirmed against real captured
    data). Normalize both to the list form before hashing."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return content


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def content_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()

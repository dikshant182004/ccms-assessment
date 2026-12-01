"""Shared small utilities."""
from __future__ import annotations

from datetime import datetime, timezone


def utcnow() -> datetime:
    """Naive-UTC now — every DB column is TIMESTAMP WITHOUT TIME ZONE.

    ``datetime.utcnow`` is deprecated since Python 3.12; this keeps exactly
    its naive-UTC semantics (no tzinfo), so stored values are unchanged.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)

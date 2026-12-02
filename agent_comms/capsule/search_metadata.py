"""Chronological ordering shared by storage replication and search."""
from datetime import datetime, timezone


def timestamp(value):
    try:
        dt = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, OSError, OverflowError):
        return float("-inf")

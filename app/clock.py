"""The one place that knows what time it is.

Everything that needs "now" calls ``clock.utcnow()`` (attribute access, not
``from clock import utcnow``) so tests can monkeypatch a single function to
fast-forward link expiry without sleeping.
"""

from __future__ import annotations

from datetime import UTC, datetime


def utcnow() -> datetime:
    return datetime.now(UTC)

"""Tenant quota accounting. All three functions MUST run inside the caller's transaction."""

from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import Tenant


def reserve(s: Session, tenant_id: str, size: int) -> None:
    """Atomically reserve ``size`` bytes or raise 409.

    ``FOR UPDATE`` makes concurrent reservations for one tenant queue up on the
    tenant row: each one sees the counters AFTER the previous one committed, so
    the check-then-increment below can never interleave. Different tenants do
    not block each other.
    """
    t = s.execute(select(Tenant).where(Tenant.id == tenant_id).with_for_update()).scalar_one()
    available = t.quota_bytes - t.used_bytes - t.reserved_bytes
    if size > available:
        raise ApiError(
            409,
            "quota_exceeded",
            "not enough quota for this transfer",
            requested_bytes=size,
            available_bytes=available,
        )
    s.execute(
        update(Tenant).where(Tenant.id == tenant_id).values(reserved_bytes=Tenant.reserved_bytes + size)
    )


def release_reservation(s: Session, tenant_id: str, size: int) -> None:
    """Give reserved bytes back (abort / cleanup). A single UPDATE takes the row lock itself;
    the CHECK constraint turns any accounting bug into an error instead of negative quota."""
    s.execute(
        update(Tenant).where(Tenant.id == tenant_id).values(reserved_bytes=Tenant.reserved_bytes - size)
    )


def commit_reservation(s: Session, tenant_id: str, size: int) -> None:
    """reserved -> used in ONE statement, so no reader ever sees the bytes counted twice or zero times."""
    s.execute(
        update(Tenant)
        .where(Tenant.id == tenant_id)
        .values(
            reserved_bytes=Tenant.reserved_bytes - size,
            used_bytes=Tenant.used_bytes + size,
        )
    )


def usage(s: Session, tenant_id: str) -> dict:
    t = s.get(Tenant, tenant_id)
    assert t is not None
    return {
        "tenant_id": t.id,
        "name": t.name,
        "quota_bytes": t.quota_bytes,
        "used_bytes": t.used_bytes,
        "reserved_bytes": t.reserved_bytes,
        "available_bytes": t.quota_bytes - t.used_bytes - t.reserved_bytes,
    }

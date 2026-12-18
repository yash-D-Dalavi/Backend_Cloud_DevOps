"""Idempotent tenant seeding at startup."""

from __future__ import annotations

from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.auth import hash_key
from app.context import AppContext
from app.models import Tenant


def seed_tenants(ctx: AppContext) -> None:
    """Insert tenants if missing. On re-run only name and key hash follow the env;
    quota and usage counters are never touched (quota lives in the DB, not in code)."""
    with ctx.session_factory.begin() as s:
        for t in ctx.settings.tenants:
            stmt = pg_insert(Tenant).values(
                id=t.id,
                name=t.name,
                api_key_hash=hash_key(t.api_key),
                quota_bytes=t.quota_bytes,
                used_bytes=0,
                reserved_bytes=0,
            )
            s.execute(
                stmt.on_conflict_do_update(
                    index_elements=[Tenant.id],
                    set_={"name": stmt.excluded.name, "api_key_hash": stmt.excluded.api_key_hash},
                )
            )

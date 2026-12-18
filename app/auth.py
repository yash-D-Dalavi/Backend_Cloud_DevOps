"""X-API-Key authentication. The key maps to exactly one tenant."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header
from sqlalchemy import select

from app.context import AppContext, get_ctx
from app.errors import ApiError
from app.models import Tenant


@dataclass(frozen=True)
class TenantCtx:
    id: str
    name: str


def hash_key(api_key: str) -> str:
    # Keys are high-entropy random strings in production, so a plain SHA-256 lookup
    # is fine (no need for a slow password hash) and avoids storing keys in clear.
    return hashlib.sha256(api_key.encode()).hexdigest()


def current_tenant(
    ctx: Annotated[AppContext, Depends(get_ctx)],
    x_api_key: Annotated[str | None, Header()] = None,
) -> TenantCtx:
    if not x_api_key:
        raise ApiError(401, "unauthorized", "missing X-API-Key header")
    with ctx.session_factory() as s:
        row = s.execute(
            select(Tenant.id, Tenant.name).where(Tenant.api_key_hash == hash_key(x_api_key))
        ).first()
    if row is None:
        raise ApiError(401, "unauthorized", "invalid X-API-Key")
    return TenantCtx(id=row.id, name=row.name)

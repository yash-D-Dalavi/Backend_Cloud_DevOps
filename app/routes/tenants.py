from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from app.auth import TenantCtx, current_tenant
from app.context import AppContext, get_ctx
from app.services import quota

router = APIRouter()


@router.get("/tenants/me/usage")
def my_usage(
    ctx: Annotated[AppContext, Depends(get_ctx)],
    tenant: Annotated[TenantCtx, Depends(current_tenant)],
) -> dict:
    with ctx.session_factory() as s:
        return quota.usage(s, tenant.id)

"""HTTP layer for transfers. Thin: parse, call a service, return."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request, Response
from starlette.concurrency import run_in_threadpool

from app.auth import TenantCtx, current_tenant
from app.context import AppContext, get_ctx
from app.errors import ApiError
from app.schemas import StartTransferRequest, normalize_sha256
from app.services import transfers as svc
from app.storage.base import Spool

router = APIRouter()
Ctx = Annotated[AppContext, Depends(get_ctx)]
Tenant = Annotated[TenantCtx, Depends(current_tenant)]


@router.post("/transfers", status_code=201)
def start_transfer(body: StartTransferRequest, ctx: Ctx, tenant: Tenant) -> dict:
    return svc.start_transfer(ctx, tenant.id, tenant.name, body)


async def _receive_body(request: Request, ctx: AppContext, limit: int) -> Spool:
    """Stream the request body into a temp file, hashing as we go.

    Memory stays at one network piece (~64 KiB) per in-flight request, not 16 MiB,
    so 8 parallel uploads fit comfortably in a 256 MB container. Disk writes happen
    in the thread pool so they never block the event loop.
    """
    spool = ctx.storage.open_spool()
    try:
        received = 0
        async for piece in request.stream():
            received += len(piece)
            if received > limit:  # stop reading early: body longer than this chunk may be
                raise ApiError(422, "bad_chunk_size", f"chunk body must be exactly {limit} bytes")
            await run_in_threadpool(spool.write, piece)
        await run_in_threadpool(spool.finish)
        return spool
    except BaseException:
        spool.discard()
        raise


@router.put("/transfers/{transfer_id}/chunks/{n}")
async def put_chunk(
    transfer_id: str,
    n: int,
    request: Request,
    ctx: Ctx,
    tenant: Tenant,
    x_chunk_sha256: Annotated[str, Header()],
) -> dict:
    try:
        declared = normalize_sha256(x_chunk_sha256)
    except ValueError:
        raise ApiError(422, "bad_chunk_hash", "X-Chunk-SHA256 must be 64 hex characters") from None

    # 404 / 409 / 422(range) before we spend bandwidth on the body.
    expected = await run_in_threadpool(svc.precheck_chunk, ctx, tenant.id, transfer_id, n)

    spool = await _receive_body(request, ctx, expected)
    try:
        if spool.size != expected:
            raise ApiError(422, "bad_chunk_size", f"chunk {n} must be exactly {expected} bytes, got {spool.size}")
        if spool.sha256 != declared:
            raise ApiError(422, "chunk_hash_mismatch", "body does not match X-Chunk-SHA256; nothing stored")
        return await run_in_threadpool(svc.store_chunk, ctx, tenant.id, transfer_id, n, spool, declared)
    finally:
        spool.discard()  # no-op if the file was renamed into staging


@router.get("/transfers/{transfer_id}")
def get_transfer(transfer_id: str, ctx: Ctx, tenant: Tenant) -> dict:
    return svc.get_status(ctx, tenant.id, transfer_id)


@router.post("/transfers/{transfer_id}/complete")
def complete_transfer(transfer_id: str, ctx: Ctx, tenant: Tenant) -> dict:
    return svc.complete_transfer(ctx, tenant.id, transfer_id)


@router.delete("/transfers/{transfer_id}", status_code=204)
def abort_transfer(transfer_id: str, ctx: Ctx, tenant: Tenant) -> Response:
    svc.abort_transfer(ctx, tenant.id, transfer_id)
    return Response(status_code=204)

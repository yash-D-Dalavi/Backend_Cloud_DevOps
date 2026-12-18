"""Downloads (API key and signed-link) and link management."""

from __future__ import annotations

from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Body, Depends, Request, Response
from fastapi.responses import StreamingResponse

from app.auth import TenantCtx, current_tenant
from app.context import AppContext, get_ctx
from app.errors import ApiError
from app.http_range import RangeNotSatisfiable, if_range_allows_partial, parse_range
from app.links import InvalidLink
from app.models import FileObject
from app.schemas import CreateLinkRequest
from app.services import files as svc
from app.services.transfers import file_dict

router = APIRouter()
Ctx = Annotated[AppContext, Depends(get_ctx)]
Tenant = Annotated[TenantCtx, Depends(current_tenant)]


def _iter_range(fh, start: int, length: int, bufsize: int):
    """Yield ``length`` bytes from ``start`` in bufsize pieces; always closes the file."""
    try:
        fh.seek(start)
        remaining = length
        while remaining > 0:
            data = fh.read(min(bufsize, remaining))
            if not data:
                break
            remaining -= len(data)
            yield data
    finally:
        fh.close()


def serve_file(request: Request, ctx: AppContext, f: FileObject) -> Response:
    """Shared by GET /files/{id} and GET /d/{token}: 200 / 206 / 416, ETag, If-Range."""
    total = f.size_bytes
    etag = f'"{f.sha256}"'  # strong validator: content-addressed, files are immutable
    headers = {
        "Accept-Ranges": "bytes",
        "ETag": etag,
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(f.filename)}",
        "Cache-Control": "private, no-store",
    }
    status, start, end = 200, 0, total - 1
    range_header = request.headers.get("range")
    if range_header is not None and if_range_allows_partial(request.headers.get("if-range"), etag):
        try:
            start, end = parse_range(range_header, total)
        except RangeNotSatisfiable:
            return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{total}"})
        status = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{total}"
    length = end - start + 1
    headers["Content-Length"] = str(length)
    try:
        fh = ctx.storage.open_object(f.id)
    except FileNotFoundError:
        raise ApiError(500, "object_missing", "file object missing on disk") from None
    return StreamingResponse(
        _iter_range(fh, start, length, ctx.settings.download_buffer_bytes),
        status_code=status,
        headers=headers,
        media_type="application/octet-stream",
    )


@router.get("/files/{file_id}")
def download_file(file_id: str, request: Request, ctx: Ctx, tenant: Tenant) -> Response:
    return serve_file(request, ctx, svc.get_file(ctx, tenant.id, file_id))


@router.get("/files/{file_id}/info")
def file_info(file_id: str, ctx: Ctx, tenant: Tenant) -> dict:
    return file_dict(svc.get_file(ctx, tenant.id, file_id))


@router.post("/files/{file_id}/links", status_code=201)
def create_link(
    file_id: str,
    request: Request,
    ctx: Ctx,
    tenant: Tenant,
    body: Annotated[CreateLinkRequest | None, Body()] = None,
) -> dict:
    body = body or CreateLinkRequest()
    out = svc.create_link(ctx, tenant.id, file_id, body.ttl_seconds)
    base = ctx.settings.public_base_url or str(request.base_url).rstrip("/")
    out["url"] = f"{base}{out['path']}"
    return out


@router.delete("/files/{file_id}/links/{link_id}", status_code=204)
def revoke_link_for_file(file_id: str, link_id: str, ctx: Ctx, tenant: Tenant) -> Response:
    svc.revoke_link(ctx, tenant.id, link_id, file_id)
    return Response(status_code=204)


@router.delete("/links/{link_id}", status_code=204)
def revoke_link(link_id: str, ctx: Ctx, tenant: Tenant) -> Response:
    svc.revoke_link(ctx, tenant.id, link_id)
    return Response(status_code=204)


@router.get("/d/{token}")
def download_by_link(token: str, request: Request, ctx: Ctx) -> Response:
    """The ONLY data endpoint without X-API-Key: the signed token is the credential."""
    try:
        f = svc.resolve_link(ctx, token)
    except InvalidLink:
        raise ApiError(403, "forbidden", "invalid, expired or revoked link") from None
    return serve_file(request, ctx, f)

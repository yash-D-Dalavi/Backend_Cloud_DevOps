"""Files and signed links."""

from __future__ import annotations

import uuid
from datetime import timedelta

from sqlalchemy import select, update

from app import clock
from app.context import AppContext
from app.errors import not_found
from app.links import InvalidLink, LinkClaims, sign, verify
from app.models import FileObject, Link


def get_file(ctx: AppContext, tenant_id: str, file_id: str) -> FileObject:
    with ctx.session_factory() as s:
        f = s.execute(
            select(FileObject).where(FileObject.id == file_id, FileObject.tenant_id == tenant_id)
        ).scalar_one_or_none()
    if f is None:
        raise not_found("file")
    return f


def create_link(ctx: AppContext, tenant_id: str, file_id: str, ttl_seconds: int) -> dict:
    get_file(ctx, tenant_id, file_id)  # 404 for other tenants' files
    now = clock.utcnow()
    link = Link(
        id=str(uuid.uuid4()),
        file_id=file_id,
        tenant_id=tenant_id,
        created_at=now,
        expires_at=now + timedelta(seconds=ttl_seconds),
    )
    with ctx.session_factory.begin() as s:
        s.add(link)
    token = sign(
        ctx.settings.link_signing_secret,
        LinkClaims(link.id, file_id, tenant_id, int(link.expires_at.timestamp())),
    )
    return {
        "link_id": link.id,
        "file_id": file_id,
        "expires_at": link.expires_at.isoformat(),
        "token": token,
        "path": f"/d/{token}",
    }


def revoke_link(ctx: AppContext, tenant_id: str, link_id: str, file_id: str | None = None) -> None:
    """Idempotent. 404 if the link is not this tenant's (or not for ``file_id``)."""
    with ctx.session_factory.begin() as s:
        q = select(Link).where(Link.id == link_id, Link.tenant_id == tenant_id)
        if file_id is not None:
            q = q.where(Link.file_id == file_id)
        link = s.execute(q.with_for_update()).scalar_one_or_none()
        if link is None:
            raise not_found("link")
        if link.revoked_at is None:
            s.execute(update(Link).where(Link.id == link_id).values(revoked_at=clock.utcnow()))


def resolve_link(ctx: AppContext, token: str) -> FileObject:
    """Token -> file, or InvalidLink. Order: signature, expiry, DB row, revocation."""
    claims = verify(ctx.settings.link_signing_secret, token)
    now = clock.utcnow()
    if claims.exp_epoch <= int(now.timestamp()):
        raise InvalidLink("expired")
    with ctx.session_factory() as s:
        link = s.get(Link, claims.link_id)
        if (
            link is None
            or link.revoked_at is not None
            or link.expires_at <= now
            or link.file_id != claims.file_id
            or link.tenant_id != claims.tenant_id
        ):
            raise InvalidLink("link not valid")
        f = s.get(FileObject, claims.file_id)
    if f is None:
        raise InvalidLink("file gone")
    return f

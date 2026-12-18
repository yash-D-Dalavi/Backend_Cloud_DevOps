"""Transfer lifecycle: start, chunk upload, status, complete, abort.

State machine:   (POST /transfers) -> uploading -> completed
                                          \\-> deleted (abort or abandoned cleanup)

Concurrency rule: every mutation of one transfer takes ``SELECT ... FOR UPDATE``
on its row (``_lock_transfer``). That single lock is what serialises chunk
uploads, complete, abort and the cleanup sweeper against each other.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC

from sqlalchemy import delete, select, text, update
from sqlalchemy.orm import Session

from app import clock
from app.chunkmath import (
    MAX_TOTAL_CHUNKS,
    compress_ranges,
    expected_chunk_len,
    total_chunks,
)
from app.context import AppContext
from app.errors import ApiError, not_found
from app.models import Chunk, FileObject, Transfer
from app.schemas import StartTransferRequest
from app.services import quota
from app.storage.base import ChunkUnavailable, Spool

log = logging.getLogger("imdx.transfers")

UPLOADING = "uploading"
COMPLETED = "completed"


# --------------------------------------------------------------------- helpers
def _lock_transfer(s: Session, tenant_id: str, transfer_id: str) -> Transfer:
    """Row-lock the transfer. 404 if absent OR owned by another tenant."""
    t = s.execute(
        select(Transfer)
        .where(Transfer.id == transfer_id, Transfer.tenant_id == tenant_id)
        .with_for_update()
    ).scalar_one_or_none()
    if t is None:
        raise not_found("transfer")
    return t


def _get_transfer(s: Session, tenant_id: str, transfer_id: str) -> Transfer:
    t = s.execute(
        select(Transfer).where(Transfer.id == transfer_id, Transfer.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if t is None:
        raise not_found("transfer")
    return t


def _transfer_dict(t: Transfer) -> dict:
    return {
        "transfer_id": t.id,
        "tenant_id": t.tenant_id,
        "filename": t.filename,
        "size_bytes": t.size_bytes,
        "chunk_size": t.chunk_size,
        "total_chunks": t.total_chunks,
        "sha256": t.sha256,
        "status": t.status,
        "file_id": t.file_id,
    }


def file_dict(f: FileObject) -> dict:
    return {
        "file_id": f.id,
        "tenant_id": f.tenant_id,
        "transfer_id": f.transfer_id,
        "filename": f.filename,
        "size_bytes": f.size_bytes,
        "sha256": f.sha256,
        "created_at": f.created_at.astimezone(UTC).isoformat(),  # always UTC, whatever the DB session tz
    }


def discard_transfer_locked(s: Session, t: Transfer) -> None:
    """Delete a transfer (and, by ON DELETE CASCADE, its chunk rows) and give its
    reserved quota back - in the caller's transaction, row already locked.
    The caller removes the staging files AFTER committing."""
    quota.release_reservation(s, t.tenant_id, t.size_bytes)
    s.execute(delete(Transfer).where(Transfer.id == t.id))


# ----------------------------------------------------------------------- start
def start_transfer(ctx: AppContext, tenant_id: str, tenant_name: str, req: StartTransferRequest) -> dict:
    if req.tenant is not None and req.tenant.strip().lower() not in (
        tenant_id.lower(),
        tenant_name.lower(),
    ):
        # Decision: a body that names someone else's tenant is a 404, same as any
        # other cross-tenant reference (never confirm another tenant exists).
        raise not_found("tenant")

    n_chunks = total_chunks(req.size_bytes, req.chunk_size)
    if n_chunks > MAX_TOTAL_CHUNKS:
        raise ApiError(422, "too_many_chunks", f"file would need more than {MAX_TOTAL_CHUNKS} chunks")

    now = clock.utcnow()
    transfer = Transfer(
        id=str(uuid.uuid4()),
        tenant_id=tenant_id,
        filename=req.filename,
        size_bytes=req.size_bytes,
        sha256=req.sha256,
        chunk_size=req.chunk_size,
        total_chunks=n_chunks,
        status=UPLOADING,
        created_at=now,
        last_activity_at=now,
    )
    with ctx.session_factory.begin() as s:
        quota.reserve(s, tenant_id, req.size_bytes)  # raises 409; rollback leaves nothing behind
        s.add(transfer)
    return _transfer_dict(transfer)


# ---------------------------------------------------------------------- chunks
def precheck_chunk(ctx: AppContext, tenant_id: str, transfer_id: str, n: int) -> int:
    """Cheap lock-free validation BEFORE we read the request body, so a bad
    request does not cost a 16 MiB upload. Returns the exact expected length.
    Everything here is immutable per transfer, so no lock is needed; the
    authoritative state check is repeated under the lock in ``store_chunk``."""
    with ctx.session_factory() as s:
        t = _get_transfer(s, tenant_id, transfer_id)
    if t.status != UPLOADING:
        raise ApiError(409, "not_uploading", f"transfer is {t.status}")
    if not 0 <= n < t.total_chunks:
        raise ApiError(422, "chunk_out_of_range", f"chunk index must be in [0, {t.total_chunks - 1}]")
    return expected_chunk_len(t.size_bytes, t.chunk_size, n)


def store_chunk(
    ctx: AppContext, tenant_id: str, transfer_id: str, n: int, spool: Spool, sha256: str
) -> dict:
    """Persist one verified chunk. ``spool`` is already fully received, size- and hash-checked.

    Under the transfer row lock:
      1. chunk row exists, same hash  -> 200, touch nothing on disk
      2. chunk row exists, other hash -> 409
      3. no row -> os.replace(spool -> staging/<id>/chunk_<n>), insert row,
         refresh last_activity_at, COMMIT.
    The file is renamed into place BEFORE the commit: a row therefore always implies a
    durable file. A crash between rename and commit leaves an orphan file with no row,
    which recovery deletes (or a retry simply overwrites).
    """
    with ctx.session_factory.begin() as s:
        # Don't wait forever behind a long 'complete' on this same transfer.
        s.execute(text("SET LOCAL lock_timeout = '30s'"))
        t = _lock_transfer(s, tenant_id, transfer_id)
        if t.status != UPLOADING:
            raise ApiError(409, "not_uploading", f"transfer is {t.status}")
        now = clock.utcnow()
        existing = s.get(Chunk, (transfer_id, n))
        if existing is not None:
            if existing.sha256 != sha256:
                raise ApiError(409, "chunk_conflict", f"chunk {n} was already received with different content")
            s.execute(update(Transfer).where(Transfer.id == t.id).values(last_activity_at=now))
            return {"transfer_id": t.id, "chunk": n, "status": "already_received", "duplicate": True}
        ctx.storage.commit_chunk(spool, t.id, n)
        s.add(Chunk(transfer_id=t.id, idx=n, sha256=sha256, size_bytes=spool.size, received_at=now))
        s.execute(update(Transfer).where(Transfer.id == t.id).values(last_activity_at=now))
    return {"transfer_id": transfer_id, "chunk": n, "status": "stored", "duplicate": False}


# ---------------------------------------------------------------------- status
def get_status(ctx: AppContext, tenant_id: str, transfer_id: str) -> dict:
    with ctx.session_factory() as s:
        t = _get_transfer(s, tenant_id, transfer_id)
        received = list(
            s.scalars(select(Chunk.idx).where(Chunk.transfer_id == transfer_id).order_by(Chunk.idx))
        )
    out = _transfer_dict(t)
    out.update(
        received_chunks_count=len(received),
        missing_chunks_count=t.total_chunks - len(received),
        received_ranges=compress_ranges(received),
        received_chunk_indices=received,
        last_activity_at=t.last_activity_at.astimezone(UTC).isoformat(),
    )
    return out


# -------------------------------------------------------------------- complete
def complete_transfer(ctx: AppContext, tenant_id: str, transfer_id: str) -> dict:
    """Assemble, verify, publish. At most one assembly per transfer (row lock).

    Sequence (see decisions.md Q1):
      1. BEGIN; SELECT transfer FOR UPDATE      (2nd caller blocks here)
      2. already completed? return the same file (idempotent)
      3. every chunk row present? else 409
      4. stream chunks -> staging/<id>/.assembling_<attempt>, hashing, fsync
      5. hash != declared? delete temp file, 422, transfer stays 'uploading'
      6. os.replace(.assembling_<attempt> -> objects/<file_id>) + fsync dir
      7. INSERT files; transfer -> completed; reserved -> used; COMMIT   <- visible here
      8. remove staging/<id>
    """
    storage = ctx.storage
    promoted_file_id: str | None = None
    repaired: ChunkUnavailable | None = None
    result: dict | None = None
    committed = False
    try:
        with ctx.session_factory.begin() as s:
            t = _lock_transfer(s, tenant_id, transfer_id)
            if t.status == COMPLETED:
                f = s.get(FileObject, t.file_id)
                assert f is not None
                return file_dict(f)

            have = set(s.scalars(select(Chunk.idx).where(Chunk.transfer_id == t.id)))
            missing = [i for i in range(t.total_chunks) if i not in have]
            if missing:
                raise ApiError(
                    409,
                    "incomplete",
                    "not all chunks have been uploaded",
                    missing_chunks_count=len(missing),
                    missing_ranges=compress_ranges(missing),
                )

            try:
                asm = storage.assemble(
                    t.id,
                    t.total_chunks,
                    lambda n: expected_chunk_len(t.size_bytes, t.chunk_size, n),
                    uuid.uuid4().hex,
                )
            except ChunkUnavailable as exc:
                # DB and disk disagree (should be impossible; e.g. disk damage). Forget the
                # chunk so the client can re-send it, and COMMIT that repair.
                s.execute(delete(Chunk).where(Chunk.transfer_id == t.id, Chunk.idx == exc.index))
                storage.delete_chunk(t.id, exc.index)
                repaired = exc
            else:
                if asm.sha256 != t.sha256:
                    storage.discard_assembly(asm)
                    raise ApiError(
                        422,
                        "sha256_mismatch",
                        "assembled file does not match the declared sha256; transfer is still resumable",
                        declared_sha256=t.sha256,
                        computed_sha256=asm.sha256,
                    )
                file_id = str(uuid.uuid4())
                storage.promote(asm, file_id)
                promoted_file_id = file_id  # from here on, a failure must delete the object
                now = clock.utcnow()
                f = FileObject(
                    id=file_id,
                    tenant_id=t.tenant_id,
                    transfer_id=t.id,
                    filename=t.filename,
                    size_bytes=t.size_bytes,
                    sha256=t.sha256,
                    created_at=now,
                )
                s.add(f)
                s.flush()  # file row must exist before the transfer points at it
                s.execute(
                    update(Transfer)
                    .where(Transfer.id == t.id)
                    .values(status=COMPLETED, file_id=file_id, completed_at=now, last_activity_at=now)
                )
                quota.commit_reservation(s, t.tenant_id, t.size_bytes)
                result = file_dict(f)
        committed = True  # <- COMMIT happened at the exit of the `with` block above
    except BaseException:
        if promoted_file_id is not None and not committed:
            storage.delete_object(promoted_file_id)
        raise
    if repaired is not None:
        raise ApiError(
            409,
            "chunk_lost",
            f"chunk {repaired.index} was missing or damaged on disk; re-upload it ({repaired.reason})",
            chunk=repaired.index,
        )
    assert result is not None
    storage.remove_transfer(transfer_id)  # staging chunks; a crash here only leaves garbage
    return result


# ----------------------------------------------------------------------- abort
def abort_transfer(ctx: AppContext, tenant_id: str, transfer_id: str) -> None:
    with ctx.session_factory.begin() as s:
        t = _lock_transfer(s, tenant_id, transfer_id)
        if t.status != UPLOADING:
            raise ApiError(409, "not_uploading", "only uploading transfers can be aborted")
        discard_transfer_locked(s, t)
    ctx.storage.remove_transfer(transfer_id)


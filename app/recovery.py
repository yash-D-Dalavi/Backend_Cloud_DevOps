"""Startup reconciliation after a crash / kill -9 (requirement 9).

Runs BEFORE the server accepts traffic (inside the lifespan), so nothing races with it.
(Assumes ONE app instance per volume - see the stand-ins table.)

Why this is enough - the write ordering used everywhere:
  * chunk:   file renamed into place, THEN row inserted.   -> row implies file
  * object:  file renamed into objects/, THEN row inserted. -> row implies file
  * cleanup: rows deleted, THEN files removed.              -> leftovers are garbage, never dangling rows
So after a crash the only inconsistencies possible are ORPHAN FILES (no row) and, if the
disk itself lied, rows whose file is missing. This module removes the first kind and
repairs the second, then recomputes quota counters from the source of truth.
"""

from __future__ import annotations

import logging
from collections import defaultdict

from sqlalchemy import delete, select, update

from app.chunkmath import expected_chunk_len
from app.context import AppContext
from app.models import Chunk, FileObject, Tenant, Transfer

log = logging.getLogger("imdx.recovery")


def recover_on_startup(ctx: AppContext) -> dict:
    st = ctx.storage
    report: dict[str, int] = defaultdict(int)

    # 1. Upload buffers of requests that died mid-body.
    report["spool_files_removed"] += st.clear_spool()

    with ctx.session_factory.begin() as s:
        uploading = {
            t.id: t for t in s.scalars(select(Transfer).where(Transfer.status == "uploading"))
        }

        # 2. Staging dirs.
        for tid in st.list_staging_transfers():
            if tid not in uploading:
                # transfer deleted/completed/never committed -> whole dir is garbage
                st.remove_transfer(tid)
                report["orphan_staging_dirs_removed"] += 1
                continue
            t = uploading[tid]
            for name in st.list_stray_files(tid):  # .assembling_* from a killed 'complete'
                st.remove_stray_file(tid, name)
                report["stray_files_removed"] += 1
            on_disk = st.list_chunks(tid)
            rows = {c.idx: c for c in s.scalars(select(Chunk).where(Chunk.transfer_id == tid))}
            for n in sorted(on_disk):
                if n not in rows:  # killed between rename and commit
                    st.delete_chunk(tid, n)
                    report["orphan_chunk_files_removed"] += 1
            for n in rows:
                disk = on_disk.get(n)
                if disk is None or disk != expected_chunk_len(t.size_bytes, t.chunk_size, n):
                    s.execute(delete(Chunk).where(Chunk.transfer_id == tid, Chunk.idx == n))
                    st.delete_chunk(tid, n)
                    report["chunk_rows_dropped"] += 1  # client will see it as missing and resend

        # uploading transfers that have chunk rows but no staging dir at all
        staged = set(st.list_staging_transfers())
        for tid in uploading:
            if tid not in staged:
                n_dropped = s.execute(delete(Chunk).where(Chunk.transfer_id == tid)).rowcount
                report["chunk_rows_dropped"] += n_dropped or 0

        # 3. Final objects.
        file_ids = set(s.scalars(select(FileObject.id)))
        on_disk_objects = st.list_objects()
        for orphan in on_disk_objects - file_ids:  # killed between promote and commit
            st.delete_object(orphan)
            report["orphan_objects_removed"] += 1
        for missing in file_ids - on_disk_objects:
            # Should be impossible (see ordering above). We do NOT hide it.
            log.critical("file %s has a DB row but no object on disk", missing)
            report["files_missing_object"] += 1

        # 4. Quota counters recomputed from the source of truth.
        used = dict(
            s.execute(select(FileObject.tenant_id, _sum(FileObject.size_bytes)).group_by(FileObject.tenant_id)).all()
        )
        reserved = dict(
            s.execute(
                select(Transfer.tenant_id, _sum(Transfer.size_bytes))
                .where(Transfer.status == "uploading")
                .group_by(Transfer.tenant_id)
            ).all()
        )
        for t in s.scalars(select(Tenant)):
            want_used = int(used.get(t.id, 0))
            want_reserved = int(reserved.get(t.id, 0))
            if (t.used_bytes, t.reserved_bytes) != (want_used, want_reserved):
                log.warning(
                    "quota drift for %s: used %s->%s reserved %s->%s",
                    t.id, t.used_bytes, want_used, t.reserved_bytes, want_reserved,
                )
                s.execute(
                    update(Tenant)
                    .where(Tenant.id == t.id)
                    .values(used_bytes=want_used, reserved_bytes=want_reserved)
                )
                report["quota_rows_corrected"] += 1

    result = {k: v for k, v in report.items() if v}  # only report what was actually fixed
    log.info("recovery report: %s", result)
    return result


def _sum(col):
    from sqlalchemy import func

    return func.coalesce(func.sum(col), 0)

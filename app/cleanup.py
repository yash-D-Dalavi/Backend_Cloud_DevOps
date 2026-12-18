"""Abandoned-transfer sweeper (requirement 8)."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from sqlalchemy import select

from app import clock
from app.context import AppContext
from app.models import Transfer
from app.services.transfers import UPLOADING, discard_transfer_locked

log = logging.getLogger("imdx.cleanup")


def sweep_once(ctx: AppContext, now=None, batch: int = 200) -> int:
    """Delete transfers idle longer than ABANDONED_TIMEOUT_SECONDS. Returns how many.

    Per candidate, in its own short transaction:
      SELECT ... WHERE id=? AND status='uploading' AND last_activity_at < cutoff
             FOR UPDATE SKIP LOCKED
    * SKIP LOCKED: a transfer currently being touched by a chunk upload / complete is
      skipped (it is obviously not abandoned); it is reconsidered on the next sweep.
    * Repeating the ``last_activity_at < cutoff`` test in the locking SELECT is the
      "re-check under the lock": if a chunk committed between candidate listing and
      locking, the row no longer matches and is left alone.
    Then release reserved bytes + delete the row in the SAME transaction, COMMIT, and only
    then remove the staging files. (If we crash between commit and file removal we leave
    garbage that recovery deletes; the reverse order could leave a transfer pointing at
    deleted chunks.)
    """
    now = now or clock.utcnow()
    cutoff = now - timedelta(seconds=ctx.settings.abandoned_timeout_seconds)
    with ctx.session_factory() as s:
        candidates = list(
            s.scalars(
                select(Transfer.id)
                .where(Transfer.status == UPLOADING, Transfer.last_activity_at < cutoff)
                .order_by(Transfer.last_activity_at)
                .limit(batch)
            )
        )
    removed = 0
    for tid in candidates:
        with ctx.session_factory.begin() as s:
            t = s.execute(
                select(Transfer)
                .where(
                    Transfer.id == tid,
                    Transfer.status == UPLOADING,
                    Transfer.last_activity_at < cutoff,
                )
                .with_for_update(skip_locked=True)
            ).scalar_one_or_none()
            if t is None:
                continue
            discard_transfer_locked(s, t)
        ctx.storage.remove_transfer(tid)
        removed += 1
        log.info("cleanup: removed abandoned transfer %s", tid)
    return removed


async def sweeper_loop(ctx: AppContext) -> None:
    interval = ctx.settings.cleanup_interval_seconds
    while True:
        await asyncio.sleep(interval)
        try:
            await asyncio.to_thread(sweep_once, ctx)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("cleanup sweep failed; will retry next interval")

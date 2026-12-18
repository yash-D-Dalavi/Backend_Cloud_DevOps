"""Requirements 8 and 9: abandoned-transfer cleanup, the cleanup-vs-upload race, crash recovery."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from helpers import MIB, make_blob, put, start, upload_all
from sqlalchemy import text

from app import clock
from app.cleanup import sweep_once
from app.recovery import recover_on_startup


def _age(server, tid, seconds=7200):
    with server.ctx.engine.begin() as c:
        c.execute(
            text("UPDATE transfers SET last_activity_at = :t WHERE id = :i"),
            {"t": clock.utcnow() - timedelta(seconds=seconds), "i": tid},
        )


def _count(server, sql):
    with server.ctx.engine.connect() as c:
        return c.execute(text(sql)).scalar()


# ------------------------------------------------------------------- cleanup
def test_abandoned_transfer_is_deleted_and_quota_released(server, a):
    blob = make_blob(3 * MIB)
    old = start(a, blob).json()["transfer_id"]
    fresh = start(a, blob).json()["transfer_id"]
    put(a, old, 0, blob.chunk(0))
    put(a, fresh, 0, blob.chunk(0))
    _age(server, old)
    assert sweep_once(server.ctx) == 1
    assert a.get(f"/transfers/{old}").status_code == 404
    assert not (server.root / "staging" / old).exists()
    assert (server.root / "staging" / fresh / "chunk_0").exists()
    assert a.get("/tenants/me/usage").json()["reserved_bytes"] == 3 * MIB
    assert _count(server, "SELECT count(*) FROM chunks") == 1  # cascade removed the old rows


def test_completed_transfers_are_never_swept(server, a):
    blob = make_blob(2 * MIB)
    tid = start(a, blob).json()["transfer_id"]
    upload_all(a, tid, blob)
    assert a.post(f"/transfers/{tid}/complete").status_code == 200
    _age(server, tid)
    assert sweep_once(server.ctx) == 0
    assert a.get("/tenants/me/usage").json()["used_bytes"] == 2 * MIB


def test_cleanup_skips_a_transfer_whose_row_is_locked(server, a):
    """A chunk upload holds FOR UPDATE on the row -> SKIP LOCKED makes cleanup leave it alone."""
    blob = make_blob(2 * MIB)
    tid = start(a, blob).json()["transfer_id"]
    _age(server, tid)
    with server.ctx.engine.connect() as c:
        c.execute(text("SELECT 1 FROM transfers WHERE id=:i FOR UPDATE"), {"i": tid})
        assert sweep_once(server.ctx) == 0  # skipped, did not block
        c.rollback()
    assert a.get(f"/transfers/{tid}").status_code == 200
    assert sweep_once(server.ctx) == 1  # lock gone -> now it is collected


def test_chunk_refreshing_activity_rescues_transfer_from_cleanup(server, a):
    blob = make_blob(2 * MIB)
    tid = start(a, blob).json()["transfer_id"]
    _age(server, tid)
    assert put(a, tid, 0, blob.chunk(0)).status_code == 200  # refreshes last_activity_at
    assert sweep_once(server.ctx) == 0
    assert a.get(f"/transfers/{tid}").status_code == 200


def test_chunk_after_cleanup_fails_cleanly_no_orphans(server, a):
    blob = make_blob(2 * MIB)
    tid = start(a, blob).json()["transfer_id"]
    _age(server, tid)
    assert sweep_once(server.ctx) == 1
    assert put(a, tid, 0, blob.chunk(0)).status_code == 404
    assert not (server.root / "staging" / tid).exists()
    assert not list((server.root / "tmp").iterdir())
    u = a.get("/tenants/me/usage").json()
    assert u["reserved_bytes"] == 0 and u["used_bytes"] == 0


def test_cleanup_vs_upload_race_invariant(server, a):
    """30 rounds: PUT and sweep released at the same instant. Whoever wins, the end state is
    either (A) chunk stored + transfer alive + quota reserved, or (B) transfer gone + no
    files + quota released. Never orphan files, never negative/leaked quota."""
    blob = make_blob(2 * MIB)
    outcomes = {"upload_won": 0, "cleanup_won": 0}
    for _ in range(30):
        tid = start(a, blob).json()["transfer_id"]
        _age(server, tid)
        barrier = threading.Barrier(2)

        def do_put(tid=tid, barrier=barrier):
            barrier.wait()
            return put(a, tid, 0, blob.chunk(0)).status_code

        def do_sweep(barrier=barrier):
            barrier.wait()
            return sweep_once(server.ctx)

        with ThreadPoolExecutor(2) as ex:
            f_put, f_sweep = ex.submit(do_put), ex.submit(do_sweep)
            code, removed = f_put.result(), f_sweep.result()

        u = a.get("/tenants/me/usage").json()
        staging = server.root / "staging" / tid
        if code == 200:
            outcomes["upload_won"] += 1
            assert removed == 0
            assert a.get(f"/transfers/{tid}").json()["received_ranges"] == "0"
            assert (staging / "chunk_0").read_bytes() == blob.chunk(0)
            assert u["reserved_bytes"] == 2 * MIB
            assert a.delete(f"/transfers/{tid}").status_code == 204  # reset for next round
        else:
            outcomes["cleanup_won"] += 1
            assert code == 404 and removed == 1
            assert a.get(f"/transfers/{tid}").status_code == 404
            assert not staging.exists()
            assert u["reserved_bytes"] == 0
        assert u["reserved_bytes"] >= 0
        assert not list((server.root / "tmp").iterdir())
    assert sum(outcomes.values()) == 30


def test_background_sweeper_task_runs_by_itself(start_server):
    srv = start_server(cleanup_interval_seconds=0.2, abandoned_timeout_seconds=1)
    from conftest import Api

    api = Api(srv.base_url, "dev-key-tenant-a")
    blob = make_blob(2 * MIB)
    tid = start(api, blob).json()["transfer_id"]
    put(api, tid, 0, blob.chunk(0))
    deadline = time.time() + 15
    while time.time() < deadline and api.get(f"/transfers/{tid}").status_code == 200:
        time.sleep(0.3)
    assert api.get(f"/transfers/{tid}").status_code == 404
    assert api.get("/tenants/me/usage").json()["reserved_bytes"] == 0
    assert not (srv.root / "staging" / tid).exists()


# ------------------------------------------------------------------- recovery
def test_recovery_cleans_every_crash_leftover(server, a):
    """Simulate the aftermath of kill -9 at each dangerous instant, then run startup recovery."""
    blob = make_blob(3 * MIB)
    tid = start(a, blob).json()["transfer_id"]
    put(a, tid, 0, blob.chunk(0))
    put(a, tid, 1, blob.chunk(1))
    stg = server.root / "staging" / tid
    # (1) killed during 'complete': temp assembly file left behind
    (stg / ".assembling_deadbeef").write_bytes(b"x" * 1000)
    # (2) killed between chunk rename and DB commit: chunk file without a row
    (stg / "chunk_2").write_bytes(blob.chunk(2))
    # (3) killed between promote and commit: object file without a files row
    (server.root / "objects" / "99999999-9999-9999-9999-999999999999").write_bytes(b"half-published")
    # (4) killed mid-request-body: leftover spool
    (server.root / "tmp" / "upload_abc").write_bytes(b"partial")
    # (5) staging dir of a transfer that no longer exists
    ghost = server.root / "staging" / "88888888-8888-8888-8888-888888888888"
    ghost.mkdir()
    (ghost / "chunk_0").write_bytes(b"x")
    # (6) quota counters drifted
    with server.ctx.engine.begin() as c:
        c.execute(text("UPDATE tenants SET reserved_bytes = 1, used_bytes = 12345 WHERE id='tenant-a'"))

    report = recover_on_startup(server.ctx)

    assert report["stray_files_removed"] == 1
    assert report["orphan_chunk_files_removed"] == 1
    assert report["orphan_objects_removed"] == 1
    assert report["spool_files_removed"] == 1
    assert report["orphan_staging_dirs_removed"] == 1
    assert report["quota_rows_corrected"] == 1
    assert sorted(p.name for p in stg.iterdir()) == ["chunk_0", "chunk_1"]
    assert not list((server.root / "objects").iterdir())
    assert not ghost.exists() and not list((server.root / "tmp").iterdir())
    u = a.get("/tenants/me/usage").json()
    assert (u["used_bytes"], u["reserved_bytes"]) == (0, 3 * MIB)
    # the transfer is fully usable afterwards
    assert a.get(f"/transfers/{tid}").json()["received_ranges"] == "0-1"
    assert put(a, tid, 2, blob.chunk(2)).status_code == 200
    assert a.post(f"/transfers/{tid}/complete").status_code == 200


def test_recovery_drops_chunk_rows_whose_file_is_missing_or_wrong_size(server, a):
    blob = make_blob(3 * MIB)
    tid = start(a, blob).json()["transfer_id"]
    upload_all(a, tid, blob)
    (server.root / "staging" / tid / "chunk_0").unlink()
    (server.root / "staging" / tid / "chunk_1").write_bytes(b"truncated")
    report = recover_on_startup(server.ctx)
    assert report["chunk_rows_dropped"] == 2
    assert a.get(f"/transfers/{tid}").json()["received_ranges"] == "2"
    assert put(a, tid, 0, blob.chunk(0)).status_code == 200
    assert put(a, tid, 1, blob.chunk(1)).status_code == 200
    assert a.post(f"/transfers/{tid}/complete").status_code == 200


def test_recovery_is_a_noop_on_a_healthy_system(server, a):
    blob = make_blob(2 * MIB)
    tid = start(a, blob).json()["transfer_id"]
    upload_all(a, tid, blob)
    fid = a.post(f"/transfers/{tid}/complete").json()["file_id"]
    tid2 = start(a, blob).json()["transfer_id"]
    put(a, tid2, 0, blob.chunk(0))
    assert recover_on_startup(server.ctx) == {}
    assert a.get(f"/files/{fid}").content == blob.data
    assert a.get(f"/transfers/{tid2}").json()["received_ranges"] == "0"


def test_restart_of_the_whole_app_keeps_state(start_server, tmp_path):
    """Stop the server (graceful here; kill -9 is exercised by `make load`), start a new one
    on the same DB + volume: everything is still there."""
    root = tmp_path / "persist"
    s1 = start_server(root=root)
    from conftest import Api

    api = Api(s1.base_url, "dev-key-tenant-a")
    blob = make_blob(3 * MIB)
    tid = start(api, blob).json()["transfer_id"]
    put(api, tid, 0, blob.chunk(0))
    put(api, tid, 2, blob.chunk(2))
    # a half-written temp file as if killed mid-assembly / mid-upload
    (root / "staging" / tid / ".assembling_cafe").write_bytes(b"zz")
    (root / "tmp" / "upload_zzz").write_bytes(b"zz")

    s2 = start_server(root=root)
    api2 = Api(s2.base_url, "dev-key-tenant-a")
    st = api2.get(f"/transfers/{tid}").json()
    assert st["received_ranges"] == "0,2"
    assert not list((root / "staging" / tid).glob(".assembling_*"))
    assert not list((root / "tmp").iterdir())
    assert api2.get("/tenants/me/usage").json()["reserved_bytes"] == 3 * MIB
    assert put(api2, tid, 1, blob.chunk(1)).status_code == 200
    assert api2.post(f"/transfers/{tid}/complete").status_code == 200

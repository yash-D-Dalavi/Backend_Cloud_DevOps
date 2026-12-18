"""Requirement 4: complete = streaming assembly, SHA-256 check, atomic publish, idempotency."""

from __future__ import annotations

import threading
import tracemalloc
from concurrent.futures import ThreadPoolExecutor

from helpers import MIB, make_blob, put, start, upload_all
from sqlalchemy import text

from app.chunkmath import expected_chunk_len
from app.storage.local import LocalStorage


def _prepare(a, size=4 * MIB + 321):
    blob = make_blob(size)
    tid = start(a, blob).json()["transfer_id"]
    upload_all(a, tid, blob)
    return tid, blob


def test_complete_happy_path(server, a):
    tid, blob = _prepare(a)
    r = a.post(f"/transfers/{tid}/complete")
    assert r.status_code == 200
    j = r.json()
    assert j["size_bytes"] == len(blob.data) and j["sha256"] == blob.sha
    # final object on disk is exactly the bytes sent, staging is gone
    assert (server.root / "objects" / j["file_id"]).read_bytes() == blob.data
    assert not (server.root / "staging" / tid).exists()
    # quota moved reserved -> used
    u = a.get("/tenants/me/usage").json()
    assert (u["used_bytes"], u["reserved_bytes"]) == (len(blob.data), 0)
    st = a.get(f"/transfers/{tid}").json()
    assert st["status"] == "completed" and st["file_id"] == j["file_id"]
    assert a.get(f"/files/{j['file_id']}").content == blob.data


def test_incomplete_is_409_and_lists_missing(server, a):
    blob = make_blob(4 * MIB)
    tid = start(a, blob).json()["transfer_id"]
    for n in (0, 3):
        put(a, tid, n, blob.chunk(n))
    r = a.post(f"/transfers/{tid}/complete")
    assert r.status_code == 409
    d = r.json()["detail"]
    assert d["missing_ranges"] == "1-2" and d["missing_chunks_count"] == 2
    assert not list((server.root / "objects").iterdir())


def test_sha_mismatch_422_stays_resumable_nothing_visible(server, a):
    blob = make_blob(3 * MIB)
    wrong = "f" * 64
    r = a.post("/transfers", json={"filename": "x", "size_bytes": 3 * MIB, "sha256": wrong, "chunk_size": MIB})
    tid = r.json()["transfer_id"]
    upload_all(a, tid, blob)
    r = a.post(f"/transfers/{tid}/complete")
    assert r.status_code == 422 and r.json()["detail"]["error"] == "sha256_mismatch"
    # temp assembly removed, no object, chunks kept, quota still reserved, status uploading
    assert not list((server.root / "staging" / tid).glob(".assembling_*"))
    assert not list((server.root / "objects").iterdir())
    assert len(list((server.root / "staging" / tid).glob("chunk_*"))) == 3
    st = a.get(f"/transfers/{tid}").json()
    assert st["status"] == "uploading" and st["received_chunks_count"] == 3
    u = a.get("/tenants/me/usage").json()
    assert (u["used_bytes"], u["reserved_bytes"]) == (0, 3 * MIB)
    # still operable: duplicate chunk upload is fine and complete can be retried
    assert put(a, tid, 0, blob.chunk(0)).status_code == 200
    assert a.post(f"/transfers/{tid}/complete").status_code == 422
    # and the client can give up and get its quota back
    assert a.delete(f"/transfers/{tid}").status_code == 204
    assert a.get("/tenants/me/usage").json()["reserved_bytes"] == 0
    assert not (server.root / "staging" / tid).exists()


def test_complete_twice_is_idempotent(server, a):
    tid, _ = _prepare(a)
    r1 = a.post(f"/transfers/{tid}/complete")
    r2 = a.post(f"/transfers/{tid}/complete")
    assert r1.status_code == r2.status_code == 200 and r1.json() == r2.json()
    assert len(list((server.root / "objects").iterdir())) == 1
    u = a.get("/tenants/me/usage").json()
    assert u["used_bytes"] == 4 * MIB + 321 and u["reserved_bytes"] == 0  # not double-counted


def test_concurrent_complete_assembles_once(server, a, monkeypatch):
    tid, blob = _prepare(a, 6 * MIB)
    calls = []
    real = LocalStorage.assemble

    def counting(self, *args, **kw):
        calls.append(1)
        return real(self, *args, **kw)

    monkeypatch.setattr(LocalStorage, "assemble", counting)
    barrier = threading.Barrier(6)

    def go(_):
        barrier.wait()
        r = a.post(f"/transfers/{tid}/complete")
        return r.status_code, r.json()

    with ThreadPoolExecutor(6) as ex:
        results = list(ex.map(go, range(6)))
    assert all(code == 200 for code, _ in results)
    assert len({j["file_id"] for _, j in results}) == 1
    assert len(calls) == 1  # exactly ONE assembly
    assert len(list((server.root / "objects").iterdir())) == 1
    assert a.get("/tenants/me/usage").json()["used_bytes"] == len(blob.data)


def test_chunk_after_complete_is_409(a):
    tid, blob = _prepare(a)
    assert a.post(f"/transfers/{tid}/complete").status_code == 200
    assert put(a, tid, 0, blob.chunk(0)).status_code == 409
    assert a.delete(f"/transfers/{tid}").status_code == 409


def test_damaged_chunk_on_disk_is_forgotten_so_client_can_resend(server, a):
    tid, blob = _prepare(a, 3 * MIB)
    (server.root / "staging" / tid / "chunk_1").write_bytes(b"short")  # simulate disk damage
    r = a.post(f"/transfers/{tid}/complete")
    assert r.status_code == 409 and r.json()["detail"]["error"] == "chunk_lost"
    assert a.get(f"/transfers/{tid}").json()["received_ranges"] == "0,2"
    assert put(a, tid, 1, blob.chunk(1)).status_code == 200
    assert a.post(f"/transfers/{tid}/complete").status_code == 200


def test_failure_after_promote_removes_object(server, a, monkeypatch):
    """If the DB commit fails AFTER the file was renamed into objects/, the object is deleted."""
    tid, _ = _prepare(a)
    from app.services import transfers as svc

    def boom(*args, **kw):
        raise RuntimeError("simulated DB failure")

    monkeypatch.setattr(svc.quota, "commit_reservation", boom)
    r = a.post(f"/transfers/{tid}/complete")
    assert r.status_code == 500
    assert not list((server.root / "objects").iterdir())
    with server.ctx.engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM files")).scalar() == 0
    assert a.get(f"/transfers/{tid}").json()["status"] == "uploading"


def test_assembly_memory_is_bounded(tmp_path):
    """Assembling 24 MiB must allocate far less than 24 MiB (we hold one 256 KiB buffer)."""
    st = LocalStorage(tmp_path, buffer_bytes=262_144)
    st.init()
    tid = "11111111-1111-1111-1111-111111111111"
    size, cs = 24 * MIB, MIB
    blob = make_blob(size, cs)
    d = tmp_path / "staging" / tid
    d.mkdir()
    for n in range(blob.total):
        (d / f"chunk_{n}").write_bytes(blob.chunk(n))
    tracemalloc.start()
    asm = st.assemble(tid, blob.total, lambda n: expected_chunk_len(size, cs, n), "a" * 32)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert asm.sha256 == blob.sha and asm.size_bytes == size
    assert peak < 2 * MIB, f"peak {peak} bytes - assembly is not streaming"

"""Requirements 1, 2, 3: start transfer, chunk upload rules, resume ranges."""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from helpers import MIB, make_blob, put, sha, start

from app.chunkmath import compress_ranges, expected_chunk_len, total_chunks


# ---------------------------------------------------------------- pure functions
@pytest.mark.parametrize(
    "idx,expected",
    [
        ([], ""),
        ([0], "0"),
        ([0, 1, 2], "0-2"),
        (list(range(0, 42)) + [43] + list(range(45, 61)), "0-41,43,45-60"),
        ([5, 3, 4, 9], "3-5,9"),
        ([2, 2, 3], "2-3"),
    ],
)
def test_compress_ranges(idx, expected):
    assert compress_ranges(idx) == expected


def test_chunk_math():
    assert total_chunks(1, MIB) == 1
    assert total_chunks(MIB, MIB) == 1
    assert total_chunks(MIB + 1, MIB) == 2
    assert expected_chunk_len(3 * MIB, MIB, 2) == MIB  # exact multiple: last chunk is full
    assert expected_chunk_len(3 * MIB + 5, MIB, 3) == 5
    assert expected_chunk_len(3 * MIB + 5, MIB, 0) == MIB


# ---------------------------------------------------------------------- start
def test_start_returns_everything(a):
    blob = make_blob(3 * MIB + 7)
    r = start(a, blob, filename="  report.pdf  ")
    assert r.status_code == 201
    j = r.json()
    assert j["tenant_id"] == "tenant-a"
    assert j["filename"] == "report.pdf"
    assert (j["size_bytes"], j["chunk_size"], j["total_chunks"]) == (3 * MIB + 7, MIB, 4)
    assert j["sha256"] == blob.sha and j["status"] == "uploading" and j["transfer_id"]
    assert a.get("/tenants/me/usage").json()["reserved_bytes"] == 3 * MIB + 7


def test_sha256_is_normalized_to_lowercase(a):
    blob = make_blob(2 * MIB)
    r = a.post("/transfers", json={"filename": "f", "size_bytes": 2 * MIB, "sha256": blob.sha.upper(), "chunk_size": MIB})
    assert r.status_code == 201 and r.json()["sha256"] == blob.sha


@pytest.mark.parametrize(
    "patch",
    [
        {"chunk_size": MIB - 1},
        {"chunk_size": 16 * MIB + 1},
        {"chunk_size": 0},
        {"size_bytes": 0},
        {"size_bytes": -5},
        {"size_bytes": "12"},
        {"sha256": "abc"},
        {"sha256": "z" * 64},
        {"filename": ""},
        {"filename": "   "},
        {"filename": "../etc/passwd"},
        {"filename": "a/b"},
        {"filename": "a\\b"},
        {"filename": "a\x00b"},
        {"filename": "x" * 256},
    ],
)
def test_start_validation_422(a, patch):
    body = {"filename": "f.bin", "size_bytes": 2 * MIB, "sha256": "a" * 64, "chunk_size": MIB, **patch}
    assert a.post("/transfers", json=body).status_code == 422
    assert a.get("/tenants/me/usage").json()["reserved_bytes"] == 0  # nothing reserved


def test_chunk_size_bounds_accepted(a):
    for cs in (MIB, 16 * MIB):
        body = {"filename": "f", "size_bytes": 20 * MIB, "sha256": "a" * 64, "chunk_size": cs}
        assert a.post("/transfers", json=body).status_code == 201


# --------------------------------------------------------------------- chunks
def test_wrong_hash_422_nothing_stored(server, a):
    blob = make_blob(3 * MIB)
    tid = start(a, blob).json()["transfer_id"]
    r = put(a, tid, 0, blob.chunk(0), digest="0" * 64)
    assert r.status_code == 422
    assert a.get(f"/transfers/{tid}").json()["received_chunks_count"] == 0
    assert not list((server.root / "staging").glob("*/chunk_*"))
    assert not list((server.root / "tmp").iterdir())  # spool cleaned up too


def test_bad_hash_header_format_422(a):
    blob = make_blob(2 * MIB)
    tid = start(a, blob).json()["transfer_id"]
    assert put(a, tid, 0, blob.chunk(0), digest="nothex").status_code == 422
    assert a.put(f"/transfers/{tid}/chunks/0", content=blob.chunk(0)).status_code == 422  # header missing


def test_wrong_size_422(a):
    blob = make_blob(3 * MIB + 10)  # chunks: 1MiB,1MiB,1MiB,10 bytes
    tid = start(a, blob).json()["transfer_id"]
    short = blob.chunk(0)[:-1]
    assert put(a, tid, 0, short).status_code == 422  # middle chunk too short
    assert put(a, tid, 0, blob.chunk(0) + b"x").status_code == 422  # too long
    assert put(a, tid, 3, blob.chunk(3) + b"x").status_code == 422  # last chunk too long
    assert put(a, tid, 3, blob.chunk(3)[:-1]).status_code == 422  # last chunk too short
    assert put(a, tid, 3, blob.chunk(3)).status_code == 200  # last chunk may be short
    assert put(a, tid, 1, blob.chunk(3)).status_code == 422  # short chunk in the middle


def test_last_chunk_full_size_when_exact_multiple(a):
    blob = make_blob(2 * MIB)
    tid = start(a, blob).json()["transfer_id"]
    assert put(a, tid, 1, blob.chunk(1)).status_code == 200


def test_out_of_range_and_unknown_transfer(a):
    blob = make_blob(2 * MIB)
    tid = start(a, blob).json()["transfer_id"]
    assert put(a, tid, 2, b"x" * MIB).status_code == 422
    assert put(a, tid, -1, b"x" * MIB).status_code == 422
    assert put(a, "00000000-0000-0000-0000-000000000000", 0, b"x").status_code == 404


def test_idempotent_duplicate_200_and_conflict_409(server, a):
    blob = make_blob(2 * MIB)
    tid = start(a, blob).json()["transfer_id"]
    r1 = put(a, tid, 0, blob.chunk(0))
    assert r1.status_code == 200 and r1.json()["status"] == "stored"
    path = server.root / "staging" / tid / "chunk_0"
    mtime = path.stat().st_mtime_ns
    r2 = put(a, tid, 0, blob.chunk(0))
    assert r2.status_code == 200 and r2.json()["status"] == "already_received"
    assert path.stat().st_mtime_ns == mtime  # file untouched
    other = os.urandom(MIB)
    assert put(a, tid, 0, other).status_code == 409
    assert path.read_bytes() == blob.chunk(0)  # original kept
    assert a.get(f"/transfers/{tid}").json()["received_chunks_count"] == 1


def test_resume_status_ranges(a):
    blob = make_blob(10 * MIB)
    tid = start(a, blob).json()["transfer_id"]
    for n in (0, 1, 2, 4, 7, 8):
        assert put(a, tid, n, blob.chunk(n)).status_code == 200
    j = a.get(f"/transfers/{tid}").json()
    assert j["received_ranges"] == "0-2,4,7-8"
    assert j["received_chunks_count"] == 6 and j["missing_chunks_count"] == 4
    assert j["received_chunk_indices"] == [0, 1, 2, 4, 7, 8]
    assert j["total_chunks"] == 10 and j["status"] == "uploading"


def test_out_of_order_upload(a):
    blob = make_blob(5 * MIB + 1)
    tid = start(a, blob).json()["transfer_id"]
    for n in (5, 2, 0, 4, 1, 3):
        assert put(a, tid, n, blob.chunk(n)).status_code == 200
    assert a.get(f"/transfers/{tid}").json()["received_ranges"] == "0-5"


def test_same_chunk_same_instant_identical_bytes(server, a):
    """8 simultaneous identical PUTs: all 200, exactly one file, content intact."""
    blob = make_blob(2 * MIB)
    tid = start(a, blob).json()["transfer_id"]
    barrier = threading.Barrier(8)

    def go(_):
        barrier.wait()
        return put(a, tid, 0, blob.chunk(0)).status_code

    with ThreadPoolExecutor(8) as ex:
        codes = list(ex.map(go, range(8)))
    assert codes == [200] * 8
    files = list((server.root / "staging" / tid).iterdir())
    assert [f.name for f in files] == ["chunk_0"]
    assert files[0].read_bytes() == blob.chunk(0)
    assert sha(files[0].read_bytes()) == sha(blob.chunk(0))
    assert a.get(f"/transfers/{tid}").json()["received_chunks_count"] == 1


def test_same_chunk_same_instant_different_bytes(server, a):
    """Two different bodies race for chunk 0: exactly one wins (200), the rest get 409,
    and the file on disk is byte-for-byte the winner's - never a mix."""
    blob = make_blob(2 * MIB)
    tid = start(a, blob).json()["transfer_id"]
    bodies = [os.urandom(MIB) for _ in range(6)]
    barrier = threading.Barrier(6)

    def go(i):
        barrier.wait()
        return i, put(a, tid, 0, bodies[i]).status_code

    with ThreadPoolExecutor(6) as ex:
        results = list(ex.map(go, range(6)))
    winners = [i for i, c in results if c == 200]
    assert len(winners) == 1 and sorted(c for _, c in results) == [200] + [409] * 5
    assert (server.root / "staging" / tid / "chunk_0").read_bytes() == bodies[winners[0]]


def test_eight_parallel_different_chunks(a):
    blob = make_blob(16 * MIB + 5)
    tid = start(a, blob).json()["transfer_id"]
    with ThreadPoolExecutor(8) as ex:
        codes = list(ex.map(lambda n: put(a, tid, n, blob.chunk(n)).status_code, range(blob.total)))
    assert set(codes) == {200}
    assert a.get(f"/transfers/{tid}").json()["received_ranges"] == f"0-{blob.total - 1}"

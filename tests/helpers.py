"""Small builders shared by the test modules."""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass

MIB = 1024 * 1024


@dataclass
class Blob:
    data: bytes
    chunk_size: int = MIB

    @property
    def sha(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    @property
    def total(self) -> int:
        return -(-len(self.data) // self.chunk_size)

    def chunk(self, n: int) -> bytes:
        return self.data[n * self.chunk_size : (n + 1) * self.chunk_size]


def make_blob(size: int, chunk_size: int = MIB, seed: int = 1) -> Blob:
    return Blob(random.Random(seed).randbytes(size), chunk_size)


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def start(api, blob: Blob, filename: str = "data.bin", **extra):
    body = {
        "filename": filename,
        "size_bytes": len(blob.data),
        "sha256": blob.sha,
        "chunk_size": blob.chunk_size,
        **extra,
    }
    return api.post("/transfers", json=body)


def put(api, tid: str, n: int, body: bytes, digest: str | None = None):
    return api.put(
        f"/transfers/{tid}/chunks/{n}",
        content=body,
        headers={"X-Chunk-SHA256": digest or sha(body)},
    )


def upload_all(api, tid: str, blob: Blob, order=None):
    for n in order if order is not None else range(blob.total):
        r = put(api, tid, n, blob.chunk(n))
        assert r.status_code == 200, r.text


def finished_file(api, blob: Blob | None = None, filename: str = "data.bin") -> tuple[str, Blob]:
    """Start, upload and complete a file; return (file_id, blob)."""
    blob = blob or make_blob(3 * MIB + 123)
    r = start(api, blob, filename)
    assert r.status_code == 201, r.text
    tid = r.json()["transfer_id"]
    upload_all(api, tid, blob)
    r = api.post(f"/transfers/{tid}/complete")
    assert r.status_code == 200, r.text
    return r.json()["file_id"], blob

"""Local-filesystem storage on a single volume.

Layout (everything under ``STORAGE_ROOT``, which MUST be one filesystem so that
``os.replace`` is an atomic rename and never a copy):

    tmp/upload_<random>                          request bodies being received
    staging/<transfer_id>/chunk_<n>              accepted chunks
    staging/<transfer_id>/.assembling_<attempt>  the file being assembled
    objects/<file_id>                            final, immutable files

Durability recipe used for every publish: write temp file -> fsync(file) ->
os.replace(temp, final) -> fsync(parent dir). The directory fsync makes the
rename itself survive power loss. (kill -9 only needs the rename to be atomic;
fsync is for the OS crashing / power loss.)
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

from app.storage.base import Assembly, ChunkUnavailable, Spool, Storage

_ID_RE = re.compile(r"^[0-9a-f-]{32,36}$")  # server-generated uuids only
_CHUNK_RE = re.compile(r"^chunk_([0-9]+)$")
# While assembling a huge file, flush dirty pages every N bytes so a 256 MB container
# is never asked to hold hundreds of MB of dirty page cache.
_FSYNC_EVERY = 32 * 1024 * 1024


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _check_id(value: str) -> str:
    if not _ID_RE.match(value):  # defence in depth: never build paths from odd strings
        raise ValueError("invalid id")
    return value


class LocalSpool:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.size = 0
        self._hash = hashlib.sha256()
        self._f: BinaryIO | None = open(path, "wb")  # noqa: SIM115 - closed in finish/discard

    @property
    def sha256(self) -> str:
        return self._hash.hexdigest()

    def write(self, data: bytes) -> None:
        assert self._f is not None
        self._hash.update(data)
        self._f.write(data)
        self.size += len(data)

    def finish(self) -> None:
        """Flush and fsync so the bytes are durable BEFORE we rename them into place."""
        assert self._f is not None
        self._f.flush()
        os.fsync(self._f.fileno())
        self._f.close()
        self._f = None

    def discard(self) -> None:
        """Idempotent. After a successful commit_chunk the path no longer exists."""
        if self._f is not None:
            self._f.close()
            self._f = None
        self.path.unlink(missing_ok=True)


class LocalStorage(Storage):
    def __init__(self, root: Path, buffer_bytes: int = 262_144) -> None:
        self.root = Path(root)
        self.tmp = self.root / "tmp"
        self.staging = self.root / "staging"
        self.objects = self.root / "objects"
        self.buffer_bytes = buffer_bytes

    def init(self) -> None:
        for d in (self.tmp, self.staging, self.objects):
            d.mkdir(parents=True, exist_ok=True)

    # ---- chunk upload -------------------------------------------------
    def open_spool(self) -> Spool:
        return LocalSpool(self.tmp / f"upload_{uuid.uuid4().hex}")

    def _dir(self, transfer_id: str) -> Path:
        return self.staging / _check_id(transfer_id)

    def commit_chunk(self, spool: Spool, transfer_id: str, n: int) -> None:
        assert isinstance(spool, LocalSpool)
        d = self._dir(transfer_id)
        if not d.exists():
            d.mkdir(parents=True, exist_ok=True)
            _fsync_dir(self.staging)
        os.replace(spool.path, d / f"chunk_{n}")  # atomic: readers see old or new, never half
        _fsync_dir(d)

    def delete_chunk(self, transfer_id: str, n: int) -> None:
        (self._dir(transfer_id) / f"chunk_{n}").unlink(missing_ok=True)

    def remove_transfer(self, transfer_id: str) -> None:
        shutil.rmtree(self._dir(transfer_id), ignore_errors=True)

    # ---- assembly -----------------------------------------------------
    def assemble(
        self,
        transfer_id: str,
        total_chunks: int,
        expected_len: Callable[[int], int],
        attempt_id: str,
    ) -> Assembly:
        d = self._dir(transfer_id)
        path = d / f".assembling_{_check_id(attempt_id)}"
        digest = hashlib.sha256()
        written = 0
        since_sync = 0
        buf = bytearray(self.buffer_bytes)  # THE buffer: memory use is O(256 KiB), not O(file)
        view = memoryview(buf)
        try:
            with open(path, "wb") as out:
                for n in range(total_chunks):
                    try:
                        src = open(d / f"chunk_{n}", "rb", buffering=0)  # noqa: SIM115
                    except FileNotFoundError:
                        raise ChunkUnavailable(n, "file missing on disk") from None
                    with src:
                        if os.fstat(src.fileno()).st_size != expected_len(n):
                            raise ChunkUnavailable(n, "unexpected size on disk")
                        while True:
                            got = src.readinto(buf)
                            if not got:
                                break
                            digest.update(view[:got])
                            out.write(view[:got])
                            written += got
                            since_sync += got
                            if since_sync >= _FSYNC_EVERY:
                                out.flush()
                                os.fsync(out.fileno())
                                since_sync = 0
                out.flush()
                os.fsync(out.fileno())
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return Assembly(handle=str(path), sha256=digest.hexdigest(), size_bytes=written)

    def discard_assembly(self, assembly: Assembly) -> None:
        Path(assembly.handle).unlink(missing_ok=True)

    def promote(self, assembly: Assembly, file_id: str) -> None:
        final = self.objects / _check_id(file_id)
        os.replace(assembly.handle, final)  # the atomic publish of the bytes
        _fsync_dir(self.objects)

    # ---- final objects ------------------------------------------------
    def open_object(self, file_id: str) -> BinaryIO:
        return open(self.objects / _check_id(file_id), "rb")  # noqa: SIM115 - caller closes

    def delete_object(self, file_id: str) -> None:
        (self.objects / _check_id(file_id)).unlink(missing_ok=True)

    # ---- introspection (crash recovery) --------------------------------
    def list_staging_transfers(self) -> list[str]:
        return sorted(p.name for p in self.staging.iterdir() if p.is_dir())

    def list_chunks(self, transfer_id: str) -> dict[int, int]:
        out: dict[int, int] = {}
        for p in self._dir(transfer_id).iterdir():
            m = _CHUNK_RE.match(p.name)
            if m and p.is_file():
                out[int(m.group(1))] = p.stat().st_size
        return out

    def list_stray_files(self, transfer_id: str) -> list[str]:
        return sorted(
            p.name for p in self._dir(transfer_id).iterdir() if not _CHUNK_RE.match(p.name)
        )

    def remove_stray_file(self, transfer_id: str, name: str) -> None:
        (self._dir(transfer_id) / Path(name).name).unlink(missing_ok=True)

    def list_objects(self) -> set[str]:
        return {p.name for p in self.objects.iterdir() if p.is_file()}

    def clear_spool(self) -> int:
        count = 0
        for p in self.tmp.iterdir():
            p.unlink(missing_ok=True)
            count += 1
        return count

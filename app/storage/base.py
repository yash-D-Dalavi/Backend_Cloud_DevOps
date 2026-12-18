"""Storage interface. Everything that touches bytes goes through this.

``LocalStorage`` (local.py) implements it on a Docker volume. To plug in S3/MinIO
you would implement the same methods:

* ``open_spool`` / ``commit_chunk``  -> PutObject of one chunk key
* ``assemble`` + ``promote``         -> multipart-copy / ComposeObject to the final key
* ``open_object``                    -> ranged GetObject

Nothing outside ``app/storage`` knows about paths.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import BinaryIO, Protocol


class ChunkUnavailable(Exception):
    """A chunk the DB says exists is missing or has the wrong size on disk."""

    def __init__(self, index: int, reason: str) -> None:
        super().__init__(f"chunk {index}: {reason}")
        self.index = index
        self.reason = reason


class Spool(Protocol):
    """A temporary upload buffer that hashes bytes as they are written."""

    size: int

    @property
    def sha256(self) -> str: ...

    def write(self, data: bytes) -> None: ...

    def finish(self) -> None: ...

    def discard(self) -> None: ...


@dataclass(frozen=True)
class Assembly:
    """Result of streaming all chunks into one temporary file."""

    handle: str  # opaque to callers (a path for LocalStorage)
    sha256: str
    size_bytes: int


class Storage(ABC):
    @abstractmethod
    def init(self) -> None: ...

    # ---- chunk upload -------------------------------------------------
    @abstractmethod
    def open_spool(self) -> Spool: ...

    @abstractmethod
    def commit_chunk(self, spool: Spool, transfer_id: str, n: int) -> None:
        """Atomically make the spooled bytes the durable chunk ``n``."""

    @abstractmethod
    def delete_chunk(self, transfer_id: str, n: int) -> None: ...

    @abstractmethod
    def remove_transfer(self, transfer_id: str) -> None:
        """Delete the whole staging area of a transfer."""

    # ---- assembly -----------------------------------------------------
    @abstractmethod
    def assemble(
        self,
        transfer_id: str,
        total_chunks: int,
        expected_len: Callable[[int], int],
        attempt_id: str,
    ) -> Assembly:
        """Stream chunks 0..total-1 into a temp file with a bounded buffer,
        hashing on the fly. Raises ``ChunkUnavailable``. Cleans up after itself on error."""

    @abstractmethod
    def discard_assembly(self, assembly: Assembly) -> None: ...

    @abstractmethod
    def promote(self, assembly: Assembly, file_id: str) -> None:
        """Atomically publish the assembled file as the final object ``file_id``."""

    # ---- final objects ------------------------------------------------
    @abstractmethod
    def open_object(self, file_id: str) -> BinaryIO: ...

    @abstractmethod
    def delete_object(self, file_id: str) -> None: ...

    # ---- introspection used by crash recovery -------------------------
    @abstractmethod
    def list_staging_transfers(self) -> list[str]: ...

    @abstractmethod
    def list_chunks(self, transfer_id: str) -> dict[int, int]:
        """{chunk index: size on disk} for every ``chunk_<n>`` file."""

    @abstractmethod
    def list_stray_files(self, transfer_id: str) -> list[str]:
        """Names in a staging dir that are not ``chunk_<n>`` (e.g. ``.assembling_*``)."""

    @abstractmethod
    def remove_stray_file(self, transfer_id: str, name: str) -> None: ...

    @abstractmethod
    def list_objects(self) -> set[str]: ...

    @abstractmethod
    def clear_spool(self) -> int:
        """Delete every leftover upload buffer. Only safe at startup."""

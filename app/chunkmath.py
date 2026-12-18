"""Pure arithmetic about chunks. No I/O, so it is trivial to unit-test."""

from __future__ import annotations

from collections.abc import Iterable

MIN_CHUNK_SIZE = 1024 * 1024  # 1 MiB
MAX_CHUNK_SIZE = 16 * 1024 * 1024  # 16 MiB
# Safety valve so GET /transfers/{id} and complete never loop over millions of chunks.
MAX_TOTAL_CHUNKS = 100_000


def total_chunks(size_bytes: int, chunk_size: int) -> int:
    """ceil(size / chunk_size) using integers only."""
    return -(-size_bytes // chunk_size)


def expected_chunk_len(size_bytes: int, chunk_size: int, n: int) -> int:
    """Exact byte length chunk ``n`` must have.

    Every chunk except the last is ``chunk_size``. The last one carries the
    remainder: ``(size - 1) % chunk_size + 1`` gives ``chunk_size`` (not 0)
    when the file is an exact multiple of ``chunk_size``.
    """
    last = total_chunks(size_bytes, chunk_size) - 1
    if n < last:
        return chunk_size
    return (size_bytes - 1) % chunk_size + 1


def compress_ranges(indices: Iterable[int]) -> str:
    """[0,1,2,4,6,7] -> "0-2,4,6-7". Empty input -> ""."""
    parts: list[str] = []
    start: int | None = None
    prev: int | None = None
    for i in sorted(set(indices)):
        if start is None:
            start = prev = i
        elif i == prev + 1:  # type: ignore[operator]
            prev = i
        else:
            parts.append(_fmt(start, prev))  # type: ignore[arg-type]
            start = prev = i
    if start is not None:
        parts.append(_fmt(start, prev))  # type: ignore[arg-type]
    return ",".join(parts)


def _fmt(a: int, b: int) -> str:
    return str(a) if a == b else f"{a}-{b}"

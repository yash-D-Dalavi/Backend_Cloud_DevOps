"""Parsing of the HTTP ``Range`` request header (RFC 9110 section 14).

Supported forms (single range only):

* ``bytes=start-end``   inclusive, ``end`` is clamped to the last byte
* ``bytes=start-``      from ``start`` to the end
* ``bytes=-suffix``     the last ``suffix`` bytes (whole file if suffix > size)

Anything else - wrong unit, multiple ranges, ``end < start``, ``start`` past
the end of the file, ``bytes=-0`` - raises ``RangeNotSatisfiable`` and the
route answers ``416`` with ``Content-Range: bytes */<size>``.
(RFC 9110 would also allow ignoring a bad Range and sending 200; the brief
explicitly asks for 416, so that is what we do.)
"""

from __future__ import annotations

import re

_RANGE_RE = re.compile(r"^bytes=([0-9]*)-([0-9]*)$", re.IGNORECASE)


class RangeNotSatisfiable(Exception):
    pass


def parse_range(header: str, total: int) -> tuple[int, int]:
    """Return ``(start, end)`` inclusive byte offsets, both within ``[0, total-1]``."""
    m = _RANGE_RE.match(header.strip())
    if not m:
        raise RangeNotSatisfiable("malformed or unsupported Range header")
    first, last = m.groups()
    if first == "" and last == "":
        raise RangeNotSatisfiable("empty range")
    if first == "":  # suffix form: last N bytes
        n = int(last)
        if n == 0:
            raise RangeNotSatisfiable("zero-length suffix")
        n = min(n, total)
        return total - n, total - 1
    start = int(first)
    if start >= total:
        raise RangeNotSatisfiable("start beyond end of file")
    if last == "":
        return start, total - 1
    end = int(last)
    if end < start:
        raise RangeNotSatisfiable("end before start")
    return start, min(end, total - 1)


def if_range_allows_partial(if_range: str | None, etag: str) -> bool:
    """True if a Range may be honoured given the ``If-Range`` header.

    No ``If-Range`` -> yes. With one, only an exact (strong) ETag match
    counts; a date or a stale/weak validator means "send the whole thing".
    """
    if if_range is None:
        return True
    return if_range.strip() == etag

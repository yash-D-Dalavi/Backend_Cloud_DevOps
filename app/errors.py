"""One error type for the whole API.

Services raise ``ApiError``; FastAPI's stock HTTPException handler turns it
into ``{"detail": {"error": "<code>", "message": "...", ...extra}}``.
Keeping a short machine-readable ``error`` code makes tests and clients
independent of the human message.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException


class ApiError(HTTPException):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        headers: dict[str, str] | None = None,
        **extra: Any,
    ) -> None:
        super().__init__(
            status_code=status_code,
            detail={"error": code, "message": message, **extra},
            headers=headers,
        )


def not_found(what: str = "resource") -> ApiError:
    # Used for "does not exist" AND "belongs to another tenant" so existence
    # never leaks across tenants.
    return ApiError(404, "not_found", f"{what} not found")

"""Request bodies. Pydantic does the validation; failures become HTTP 422."""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from app.chunkmath import MAX_CHUNK_SIZE, MIN_CHUNK_SIZE

_SHA_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def normalize_sha256(value: str) -> str:
    """64 hex chars -> lowercase. Raises ValueError otherwise."""
    value = value.strip()
    if not _SHA_RE.match(value):
        raise ValueError("must be 64 hexadecimal characters")
    return value.lower()


class StartTransferRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tenant: str | None = None
    filename: str
    size_bytes: StrictInt = Field(gt=0)
    sha256: str
    chunk_size: StrictInt = Field(ge=MIN_CHUNK_SIZE, le=MAX_CHUNK_SIZE)

    @field_validator("filename")
    @classmethod
    def _safe_filename(cls, v: str) -> str:
        v = v.strip()
        if not v or len(v) > 255:
            raise ValueError("filename must be 1-255 characters")
        if "/" in v or "\\" in v or ".." in v:
            raise ValueError("filename must not contain '/', '\\' or '..'")
        if any(ord(c) < 32 or ord(c) == 127 for c in v):  # includes NUL
            raise ValueError("filename must not contain control characters")
        return v

    @field_validator("sha256")
    @classmethod
    def _sha(cls, v: str) -> str:
        return normalize_sha256(v)


class CreateLinkRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    ttl_seconds: StrictInt = Field(default=900, ge=1, le=3600)

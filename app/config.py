"""Runtime configuration, read once from environment variables.

Every variable is listed (with a comment) in ``.env.example``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

GIB = 1024**3

# Documented, NON-secret development keys (see README). Override via env.
DEV_KEY_A = "dev-key-tenant-a"
DEV_KEY_B = "dev-key-tenant-b"


@dataclass(frozen=True)
class TenantSeed:
    id: str
    name: str
    api_key: str
    quota_bytes: int


@dataclass(frozen=True)
class Settings:
    database_url: str
    storage_root: Path
    link_signing_secret: str
    tenants: tuple[TenantSeed, ...]
    cleanup_interval_seconds: float = 60.0
    abandoned_timeout_seconds: float = 3600.0
    public_base_url: str = ""
    enable_ui: bool = True
    assembly_buffer_bytes: int = 262_144  # 256 KiB: the only read buffer used in assembly
    download_buffer_bytes: int = 262_144
    db_pool_size: int = 20
    db_max_overflow: int = 20
    log_level: str = "INFO"

    def __post_init__(self) -> None:
        if len(self.link_signing_secret) < 16:
            raise ValueError("LINK_SIGNING_SECRET must be at least 16 characters")
        keys = [t.api_key for t in self.tenants]
        if len(set(keys)) != len(keys) or any(not k for k in keys):
            raise ValueError("tenant API keys must be non-empty and distinct")

    @staticmethod
    def from_env(env: Mapping[str, str] | None = None) -> Settings:
        e = os.environ if env is None else env

        def get(name: str, default: str | None = None) -> str:
            value = e.get(name, default)
            if value is None or value == "":
                if default is None:
                    raise ValueError(f"environment variable {name} is required")
                return default
            return value

        tenants = (
            TenantSeed(
                id="tenant-a",
                name="Tenant A",
                api_key=get("TENANT_A_KEY", DEV_KEY_A),
                quota_bytes=int(get("TENANT_A_QUOTA_BYTES", str(2 * GIB))),
            ),
            TenantSeed(
                id="tenant-b",
                name="Tenant B",
                api_key=get("TENANT_B_KEY", DEV_KEY_B),
                quota_bytes=int(get("TENANT_B_QUOTA_BYTES", str(5 * GIB))),
            ),
        )
        return Settings(
            database_url=get("DATABASE_URL"),
            storage_root=Path(get("STORAGE_ROOT", "./data")),
            link_signing_secret=get("LINK_SIGNING_SECRET"),
            tenants=tenants,
            cleanup_interval_seconds=float(get("CLEANUP_INTERVAL_SECONDS", "60")),
            abandoned_timeout_seconds=float(get("ABANDONED_TIMEOUT_SECONDS", "3600")),
            public_base_url=e.get("PUBLIC_BASE_URL", "").rstrip("/"),
            enable_ui=get("ENABLE_UI", "true").lower() in ("1", "true", "yes"),
            assembly_buffer_bytes=int(get("ASSEMBLY_BUFFER_BYTES", "262144")),
            download_buffer_bytes=int(get("DOWNLOAD_BUFFER_BYTES", "262144")),
            db_pool_size=int(get("DB_POOL_SIZE", "20")),
            db_max_overflow=int(get("DB_MAX_OVERFLOW", "20")),
            log_level=get("LOG_LEVEL", "INFO"),
        )

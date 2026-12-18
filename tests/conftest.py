"""Test fixtures: a REAL uvicorn server on a random port + REAL PostgreSQL.

Each test gets: truncated tables, a fresh temp storage dir, a fresh app. Concurrency tests
therefore exercise real sockets, real threads and real row locks - nothing is mocked.

Set TEST_DATABASE_URL (default: the docker-compose db published on localhost:5432).
The database named in the URL is created if it does not exist.
"""

from __future__ import annotations

import os
import socket
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import uvicorn
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.config import DEV_KEY_A, DEV_KEY_B, Settings
from app.main import create_app

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+psycopg://imdx:imdx@localhost:5432/imdx_test"
)
SECRET = "test-signing-secret-0123456789"


@pytest.fixture(scope="session", autouse=True)
def _database():
    url = make_url(TEST_DB_URL)
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        if not c.execute(text("SELECT 1 FROM pg_database WHERE datname=:n"), {"n": url.database}).scalar():
            c.execute(text(f'CREATE DATABASE "{url.database}"'))
    admin.dispose()
    eng = create_engine(url)
    with eng.begin() as c:
        c.execute(text("DROP SCHEMA public CASCADE"))
        c.execute(text("CREATE SCHEMA public"))
    eng.dispose()


def make_settings(root: Path, **overrides) -> Settings:
    from app.config import GIB, TenantSeed

    base = dict(
        database_url=TEST_DB_URL,
        storage_root=root,
        link_signing_secret=SECRET,
        tenants=(
            TenantSeed("tenant-a", "Tenant A", DEV_KEY_A, 2 * GIB),
            TenantSeed("tenant-b", "Tenant B", DEV_KEY_B, 5 * GIB),
        ),
        cleanup_interval_seconds=3600.0,  # tests call sweep_once() themselves
        abandoned_timeout_seconds=3600.0,
        log_level="WARNING",
    )
    base.update(overrides)
    return Settings(**base)


def _truncate():
    eng = create_engine(TEST_DB_URL)
    with eng.begin() as c:
        exists = c.execute(text("SELECT to_regclass('public.tenants')")).scalar()
        if exists:
            c.execute(text("TRUNCATE links, files, chunks, transfers, tenants CASCADE"))
    eng.dispose()


@dataclass
class Server:
    app: object
    base_url: str
    root: Path

    @property
    def ctx(self):
        return self.app.state.ctx


class _Thread:
    def __init__(self, app):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        cfg = uvicorn.Config(app, log_level="warning", lifespan="on")
        self.server = uvicorn.Server(cfg)
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [sock]}, daemon=True)
        self.thread.start()
        deadline = time.time() + 20
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError("server did not start")
            time.sleep(0.02)

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=20)


@pytest.fixture
def start_server(tmp_path):
    """Factory: start_server(**settings_overrides) -> Server. Stopped automatically."""
    running: list[_Thread] = []
    _truncate()

    def _start(root: Path | None = None, **overrides) -> Server:
        root = root or tmp_path / "data"
        app = create_app(make_settings(root, **overrides))
        t = _Thread(app)
        running.append(t)
        return Server(app, f"http://127.0.0.1:{t.port}", root)

    yield _start
    for t in running:
        t.stop()


@pytest.fixture
def server(start_server) -> Server:
    return start_server()


class Api:
    """Tiny httpx wrapper that always sends an API key."""

    def __init__(self, base_url: str, key: str | None):
        headers = {"X-API-Key": key} if key else {}
        self.c = httpx.Client(base_url=base_url, headers=headers, timeout=60)

    def __getattr__(self, name):
        return getattr(self.c, name)


@pytest.fixture
def a(server):
    api = Api(server.base_url, DEV_KEY_A)
    yield api
    api.c.close()


@pytest.fixture
def b(server):
    api = Api(server.base_url, DEV_KEY_B)
    yield api
    api.c.close()


@pytest.fixture
def anon(server):
    api = Api(server.base_url, None)
    yield api
    api.c.close()

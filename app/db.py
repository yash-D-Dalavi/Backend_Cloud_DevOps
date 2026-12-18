"""Engine / session factory / schema creation."""

from __future__ import annotations

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.models import Base


def make_engine(url: str, pool_size: int = 20, max_overflow: int = 20) -> Engine:
    # pool_size + max_overflow (40) matches Starlette's default 40 worker threads:
    # every blocked sync request can hold one connection without starving others.
    return create_engine(
        url,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_pre_ping=True,
    )


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    # expire_on_commit=False: we hand plain values back to routes after commit.
    return sessionmaker(engine, expire_on_commit=False)


def create_schema(engine: Engine) -> None:
    """Create tables if missing. An advisory lock makes concurrent starts safe."""
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(727001)"))
        Base.metadata.create_all(conn)

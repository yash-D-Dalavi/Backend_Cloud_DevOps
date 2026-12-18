"""AppContext bundles everything a request handler needs (no globals)."""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import Request
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.storage.base import Storage


@dataclass
class AppContext:
    settings: Settings
    engine: Engine
    session_factory: sessionmaker[Session]
    storage: Storage


def get_ctx(request: Request) -> AppContext:
    return request.app.state.ctx

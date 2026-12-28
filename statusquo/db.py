"""Postgres connections.

Two roles, two URLs (config/.env, defaults match docker-compose.yml):
  DATABASE_URL      owner. Applies the schema and loads data. Never answers questions.
  APP_DATABASE_URL  statusquo_app. Everything that answers a question connects as this
                    role, inside `viewer_session()`, so row-level security is on.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Iterator

from synth import config as _config  # noqa: F401  (loads config/.env)

OWNER_URL = os.environ.get("DATABASE_URL", "postgresql://statusquo:statusquo@localhost:5432/statusquo")
APP_URL = os.environ.get("APP_DATABASE_URL", "postgresql://statusquo_app:statusquo_app@localhost:5432/statusquo")


def connect(url: str | None = None, **kw):
    import psycopg

    conn = psycopg.connect(url or APP_URL, **kw)
    _register(conn)
    return conn


def _register(conn) -> None:
    import psycopg
    from pgvector.psycopg import register_vector

    try:
        register_vector(conn)
    except psycopg.ProgrammingError:  # extension not created yet (fresh database)
        pass


def make_pool(url: str | None = None, size: int = 4, timeout: float = 10.0):
    """App-role connections shared by every request. Each one is lent for a single transaction
    and tested before it is lent, so a database restart costs a reconnect, not an error.
    Returned closed: open() it when the server starts."""
    from psycopg_pool import ConnectionPool

    return ConnectionPool(url or APP_URL, min_size=1, max_size=size, timeout=timeout, open=False, name="statusquo-api",
                          kwargs={"autocommit": True}, configure=_register, check=ConnectionPool.check_connection)


@contextmanager
def borrow(db) -> Iterator:
    """A connection from `db`, which is a pool (the API) or one connection (CLI, evals, tests)."""
    from psycopg_pool import ConnectionPool

    if isinstance(db, ConnectionPool):
        with db.connection() as conn:
            yield conn
    else:
        yield db


@contextmanager
def viewer_session(db, person_id: str) -> Iterator:
    """A transaction in which row-level security filters every evidence table to what
    `person_id` may see. The setting is transaction-local, so it can't outlive the
    request on a pooled connection. A pooled connection is held only for this block: never
    call a model inside it."""
    with borrow(db) as conn, conn.transaction(), conn.cursor() as cur:
        cur.execute("SELECT set_config('sq.viewer', %s, true)", (person_id,))
        yield cur


def available(url: str | None = None) -> bool:
    try:
        with connect(url or APP_URL, connect_timeout=2):
            return True
    except Exception:
        return False

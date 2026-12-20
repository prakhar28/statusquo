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
    from pgvector.psycopg import register_vector

    conn = psycopg.connect(url or APP_URL, **kw)
    try:
        register_vector(conn)
    except psycopg.ProgrammingError:  # extension not created yet (fresh database)
        pass
    return conn


@contextmanager
def viewer_session(conn, person_id: str) -> Iterator:
    """A transaction in which row-level security filters every evidence table to what
    `person_id` may see. The setting is transaction-local, so it can't outlive the
    request on a pooled connection."""
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("SELECT set_config('sq.viewer', %s, true)", (person_id,))
            yield cur


def available(url: str | None = None) -> bool:
    try:
        with connect(url or APP_URL, connect_timeout=2):
            return True
    except Exception:
        return False

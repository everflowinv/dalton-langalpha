"""Shared isolated PostgreSQL database helper for Dalton migration round-trip tests.

Creates a fresh temporary ``*_test`` database, upgrades upstream Alembic to ``head``
and Dalton Alembic to ``target_revision``, yields ``(iso_dsn, dalton_cfg)``, and drops
the temporary database unconditionally on exit.

Using an isolated database per migration test avoids downgrading the shared test
database past irreversible revisions (such as ``d082``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
import uuid

from alembic import command
from alembic.config import Config
import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from tests.integration.dalton._db_guard import extract_effective_test_db_name

PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _replace_dsn_dbname(base_dsn: str, db_name: str) -> str:
    raw = base_dsn.strip()
    if raw.startswith(("postgresql://", "postgres://")):
        parts = urlsplit(raw)
        return urlunsplit(parts._replace(path=f"/{db_name}"))
    params = conninfo_to_dict(raw)
    params["dbname"] = db_name
    return make_conninfo(**params)


def _to_sqlalchemy_url(dsn: str) -> str:
    raw = dsn.strip()
    if raw.startswith("postgresql://"):
        sa_url = "postgresql+psycopg://" + raw[len("postgresql://") :]
    elif raw.startswith("postgres://"):
        sa_url = "postgresql+psycopg://" + raw[len("postgres://") :]
    else:
        params = conninfo_to_dict(raw)
        user = params.get("user", "")
        password = params.get("password", "")
        host = params.get("host", "localhost")
        port = params.get("port", "")
        dbname = params.get("dbname", "")
        auth = f"{user}:{password}@" if password else (f"{user}@" if user else "")
        hostport = f"{host}:{port}" if port else host
        sa_url = f"postgresql+psycopg://{auth}{hostport}/{dbname}"
    return sa_url.replace("%", "%%")


def build_dalton_alembic_cfg(dsn: str) -> Config:
    """Build a Dalton Alembic ``Config`` targeting ``dsn`` without altering pytest logging."""
    cfg = Config()
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "src" / "dalton" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", _to_sqlalchemy_url(dsn))
    return cfg


def build_upstream_alembic_cfg(dsn: str) -> Config:
    """Build an upstream Alembic ``Config`` targeting ``dsn`` without altering pytest logging."""
    cfg = Config()
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", _to_sqlalchemy_url(dsn))
    return cfg


def _create_and_upgrade_isolated_db(
    base_dsn: str,
    *,
    target_revision: str,
    prefix: str,
) -> tuple[str, str, Config]:
    extract_effective_test_db_name(base_dsn, source="isolated_dalton_db(base_dsn)")
    db_name = f"{prefix}_{uuid.uuid4().hex[:10]}_test"
    with psycopg.connect(base_dsn, autocommit=True) as admin_conn:
        with admin_conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))

    iso_dsn = _replace_dsn_dbname(base_dsn, db_name)
    try:
        upstream_cfg = build_upstream_alembic_cfg(iso_dsn)
        dalton_cfg = build_dalton_alembic_cfg(iso_dsn)
        command.upgrade(upstream_cfg, "head")
        command.upgrade(dalton_cfg, target_revision)
    except Exception:
        _drop_isolated_db(base_dsn, db_name)
        raise
    return db_name, iso_dsn, dalton_cfg


def _drop_isolated_db(base_dsn: str, db_name: str) -> None:
    assert db_name.endswith("_test")
    with psycopg.connect(base_dsn, autocommit=True) as admin_conn:
        with admin_conn.cursor() as cur:
            cur.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = %s AND pid <> pg_backend_pid()
                """,
                (db_name,),
            )
            cur.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db_name)))


@contextmanager
def isolated_dalton_db(
    base_dsn: str,
    *,
    target_revision: str,
    prefix: str = "dalton_mig",
) -> Iterator[tuple[str, Config]]:
    """Sync context manager provisioning an isolated ``*_test`` DB at ``target_revision``."""
    db_name, iso_dsn, dalton_cfg = _create_and_upgrade_isolated_db(
        base_dsn, target_revision=target_revision, prefix=prefix
    )
    try:
        yield iso_dsn, dalton_cfg
    finally:
        _drop_isolated_db(base_dsn, db_name)


@asynccontextmanager
async def async_isolated_dalton_db(
    base_dsn: str,
    *,
    target_revision: str,
    prefix: str = "dalton_mig",
) -> AsyncIterator[tuple[str, Config]]:
    """Async context manager provisioning an isolated ``*_test`` DB at ``target_revision``."""
    db_name, iso_dsn, dalton_cfg = await asyncio.to_thread(
        _create_and_upgrade_isolated_db,
        base_dsn,
        target_revision=target_revision,
        prefix=prefix,
    )
    try:
        yield iso_dsn, dalton_cfg
    finally:
        await asyncio.to_thread(_drop_isolated_db, base_dsn, db_name)

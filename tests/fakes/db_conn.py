"""A stand-in for the app DB pool when a unit test runs code that opens its own transaction."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import create_autospec

import pytest
from psycopg import AsyncConnection, AsyncCursor

from src.server.database import pool as db_pool


def install_fake_pool_connection(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Make ``pool.get_db_connection()`` yield one autospecced ``AsyncConnection``.

    Its ``transaction()`` and ``cursor()`` work as async context managers. The
    cursor is an autospecced ``AsyncCursor`` that finds no rows (``fetchone()``
    returns None, ``fetchall()`` returns []); the test stubs the database
    functions whose results matter.
    """
    fake_conn = create_autospec(AsyncConnection, instance=True)
    cursor = create_autospec(AsyncCursor, instance=True)
    cursor.fetchone.return_value = None
    cursor.fetchall.return_value = []
    fake_conn.cursor.return_value.__aenter__.return_value = cursor

    # A plain function with the real signature, so a test can still autospec over it.
    @asynccontextmanager
    async def get_db_connection(conn: Any = None) -> AsyncIterator[Any]:
        yield conn if conn is not None else fake_conn

    monkeypatch.setattr(db_pool, "get_db_connection", get_db_connection)
    return fake_conn

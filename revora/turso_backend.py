"""Remote SQLite-compatible storage for the hosted Revora entry point only."""
from __future__ import annotations

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from functools import partial

import turso_serverless as remote
import libsql
import sqlite3
from revora import storage

LOCATOR = "turso:revora"


class NamedRow:
    def __init__(self, columns, values):
        self.columns, self.values = columns, values
    def keys(self): return list(self.columns)
    def __getitem__(self, key):
        return self.values[self.columns.index(key)] if isinstance(key, str) else self.values[key]
    def __iter__(self): return iter(self.values)
    def __len__(self): return len(self.values)


class Cursor:
    def __init__(self, connection, cursor):
        self.connection, self.cursor = connection, cursor
        self.rowcount = cursor.rowcount
        self.lastrowid = cursor.lastrowid
        self.named = bool(connection.row_factory)
        self.columns = tuple(col[0] for col in (cursor.description or ()))

    async def fetchone(self):
        row = await self.connection.call(self.cursor.fetchone)
        return NamedRow(self.columns, tuple(row)) if row is not None and self.named else row

    async def fetchall(self):
        rows = await self.connection.call(self.cursor.fetchall)
        return [NamedRow(self.columns, tuple(r)) for r in rows] if self.named else rows

    async def close(self):
        await self.connection.call(self.cursor.close)


class Execution:
    def __init__(self, connection, fn, args):
        self.connection, self.fn, self.args = connection, fn, args
        self.cursor = None

    async def run(self):
        if self.cursor is None:
            self.cursor = Cursor(self.connection, await self.connection.call(self.fn, *self.args))
        return self.cursor

    def __await__(self):
        return self.run().__await__()

    async def __aenter__(self):
        return await self.run()

    async def __aexit__(self, *_):
        if self.cursor:
            await self.cursor.close()


class Connection:
    """Adapt synchronous DB-API calls to Revora's aiosqlite-shaped interface.

    Each connection owns one worker thread; transactions never cross connections.
    """
    def __init__(self, factory, row_type=remote.Row, integrity=remote.IntegrityError):
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.factory, self.row_type, self.integrity = factory, row_type, integrity
        self.conn = None
        self.row_factory = None

    async def call(self, fn, *args):
        try:
            return await asyncio.get_running_loop().run_in_executor(self.pool, partial(fn, *args))
        except self.integrity as exc:
            raise storage.IntegrityError(str(exc)) from exc

    async def start(self):
        try:
            self.conn = await self.call(self.factory)
            return self
        except BaseException:
            self.pool.shutdown(wait=False, cancel_futures=True)
            raise

    def _run(self, method, *args):
        if hasattr(self.conn, "row_factory"):
            self.conn.row_factory = None
        return getattr(self.conn, method)(*args)

    def execute(self, sql, params=()):
        return Execution(self, self._run, ("execute", sql, params))

    def executemany(self, sql, params):
        return Execution(self, self._run, ("executemany", sql, params))

    def executescript(self, sql):
        return Execution(self, self._run, ("executescript", sql))

    async def commit(self):
        await self.call(self.conn.commit)

    async def rollback(self):
        await self.call(self.conn.rollback)

    async def close(self):
        try:
            await self.call(self.conn.close)
        finally:
            self.pool.shutdown(wait=False, cancel_futures=True)


def remote_connection():
    url = os.environ.get("TURSO_DATABASE_URL", "")
    token = os.environ.get("TURSO_AUTH_TOKEN", "")
    if not url or not token:
        raise RuntimeError("Turso credentials are not configured")
    if not url.startswith(("https://", "turso://", "libsql://")):
        raise RuntimeError("Turso requires a secure remote URL")
    if url.startswith("turso://"):
        return remote.connect(url, auth_token=token)
    return libsql.connect(database=url, auth_token=token)


class TursoBackend:
    def __init__(self, factory=remote_connection, row_type=remote.Row, integrity=remote.IntegrityError):
        self.factory, self.row_type, self.integrity = factory, row_type, integrity

    async def connect(self, name, *, timeout):
        if name != "revora":
            raise ValueError("Unknown hosted database")
        return await Connection(self.factory, self.row_type, self.integrity).start()

    async def check_schema(self, name):
        from revora.state import MIGRATIONS
        conn = await self.connect(name, timeout=30)
        try:
            async with conn.execute("SELECT version FROM revora_hosted_schema WHERE id=1") as cur:
                row = await cur.fetchone()
            if not row or row[0] != len(MIGRATIONS):
                raise RuntimeError("Hosted schema is not at the expected version")
        finally:
            await conn.close()

    def exists(self, name):
        return name == "revora" and bool(os.environ.get("TURSO_DATABASE_URL") and os.environ.get("TURSO_AUTH_TOKEN"))

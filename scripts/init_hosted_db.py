"""One-time bootstrap for a NEW, empty Turso database. No credentials in code.

Build the current full state schema using Revora's own existing migrations,
then transfer that fresh schema and seed data; the remote DB uses a version table.
"""
import asyncio
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from revora.state import MIGRATIONS, StateManager
from revora.turso_backend import remote_connection


async def build_seed():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'seed.db'
        await StateManager(str(path)).init_db()
        # sqlite3.Connection.__exit__ commits/rolls back but does not close.
        # Close before TemporaryDirectory cleanup (Windows locks open files).
        with closing(sqlite3.connect(path)) as db:
            dump = '\n'.join(db.iterdump())
        # The fresh, empty schema dump may contain an sqlite_sequence reset.
        # Keep it; omit SQLite's internal transaction wrappers and use our own.
        dump = '\n'.join(dump.splitlines()[1:-1])
    return ('BEGIN;\n' + dump + '\nCREATE TABLE revora_hosted_schema (id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL);\n'
            f'INSERT INTO revora_hosted_schema VALUES (1,{len(MIGRATIONS)});\nCOMMIT;')


def main():
    sql = asyncio.run(build_seed())
    conn = remote_connection()
    try:
        tables = conn.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
        if tables:
            raise SystemExit('Refusing to initialize a nonempty database. Use a fresh Revora database.')
        conn.executescript(sql)
        row = conn.execute('SELECT version FROM revora_hosted_schema WHERE id=1').fetchone()
        if row != (len(MIGRATIONS),):
            raise RuntimeError('Schema version verification failed')
        print(f'Revora hosted schema {len(MIGRATIONS)} initialized.')
    finally:
        conn.close()


if __name__ == '__main__':
    main()

"""Cross-platform regression for the seed database file handle."""
import sqlite3
from types import SimpleNamespace

import pytest

from scripts import init_hosted_db


@pytest.mark.asyncio
async def test_seed_closes_sqlite_connection_before_temp_cleanup(monkeypatch):
    conns = []

    def connect(path):
        conn = sqlite3.connect(path)
        conns.append(conn)
        return conn

    # Replace only the seed module's alias, not sqlite3 in other modules.
    monkeypatch.setattr(init_hosted_db, 'sqlite3', SimpleNamespace(connect=connect))
    try:
        sql = await init_hosted_db.build_seed()
        assert len(conns) == 1
        with pytest.raises(sqlite3.ProgrammingError, match='closed database'):
            conns[0].execute('SELECT 1')
        assert 'CREATE TABLE revora_hosted_schema' in sql
        with sqlite3.connect(':memory:') as db:
            db.executescript(sql)
            assert db.execute('SELECT version FROM revora_hosted_schema').fetchone() == (len(init_hosted_db.MIGRATIONS),)
    finally:
        for conn in conns:
            conn.close()

"""Durable model collections and upload bytes.

Postgres is authoritative: each access reads the database, not a startup cache.
A pool bounds connections; store.lock groups related writes in a transaction.
SQLite uses the same queries for local persistence tests, never a cloud fallback.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator, MutableMapping
from contextlib import contextmanager
from pathlib import Path

from pydantic import BaseModel
from pydantic_core import to_jsonable_python


class Database:
    def __init__(self, url: str):
        self.local = threading.local()
        self.sqlite = url.startswith('sqlite:///')
        self.mutex = threading.RLock()
        if self.sqlite:
            self.path = url.removeprefix('sqlite:///')
            self.pool = None
        else:
            if not url.startswith(('postgresql://', 'postgres://')):
                raise ValueError('DATABASE_URL must identify a Postgres database.')
            from psycopg_pool import ConnectionPool
            self.pool = ConnectionPool(url, min_size=1, max_size=4, timeout=15,
                                       kwargs={'connect_timeout': 10})
            self.pool.wait(timeout=20)
        with self.connection() as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS rebuild_records (
                collection TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY (collection, id))''')
            conn.execute('''CREATE TABLE IF NOT EXISTS rebuild_files (
                path TEXT PRIMARY KEY, content BYTEA NOT NULL)''')

    def sql(self, statement: str) -> str:
        return statement.replace('%s', '?') if self.sqlite else statement

    @contextmanager
    def connection(self):
        existing = getattr(self.local, 'connection', None)
        if existing is not None:
            yield existing
            return
        if self.sqlite:
            conn = sqlite3.connect(self.path, timeout=15)
            try:
                with conn:
                    yield conn
            finally:
                conn.close()
        else:
            with self.pool.connection() as conn:
                yield conn

    def __enter__(self):
        self.mutex.acquire()
        try:
            if getattr(self.local, 'depth', 0) == 0:
                context = self.connection()
                conn = context.__enter__()
                self.local.context = context
                self.local.connection = conn
                if self.sqlite:
                    conn.execute('BEGIN IMMEDIATE')
                else:
                    # Shared across service processes, not merely local threads.
                    conn.execute('SELECT pg_advisory_xact_lock(728351449)')
            self.local.depth = getattr(self.local, 'depth', 0) + 1
            return self
        except BaseException:
            context = getattr(self.local, 'context', None)
            if context:
                import sys
                self.local.connection = None
                context.__exit__(*sys.exc_info())
                self.local.context = None
            self.mutex.release()
            raise

    def __exit__(self, exc_type, exc, tb):
        try:
            self.local.depth -= 1
            if self.local.depth == 0:
                context = self.local.context
                self.local.connection = None
                self.local.context = None
                return context.__exit__(exc_type, exc, tb)
        finally:
            self.mutex.release()

    def close(self):
        if self.pool:
            self.pool.close()

    def save_file(self, path: str, content: bytes):
        with self.connection() as conn:
            conn.execute(self.sql('''INSERT INTO rebuild_files (path, content) VALUES (%s, %s)
                ON CONFLICT (path) DO UPDATE SET content = excluded.content'''), (path, content))

    def restore_file(self, path: str, destination: Path) -> bool:
        with self.connection() as conn:
            row = conn.execute(self.sql('SELECT content FROM rebuild_files WHERE path = %s'), (path,)).fetchone()
        if not row:
            return False
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Atomic replacement prevents concurrent readers from seeing partial bytes.
        import tempfile
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as out:
            out.write(bytes(row[0]))
            temporary = Path(out.name)
        temporary.replace(destination)
        return True

    def healthy(self) -> bool:
        with self.connection() as conn:
            return conn.execute('SELECT 1').fetchone()[0] == 1


class ModelCollection(MutableMapping):
    def __init__(self, database: Database, name: str, model: type[BaseModel]):
        self.database, self.name, self.model = database, name, model

    def __getitem__(self, key):
        with self.database.connection() as conn:
            row = conn.execute(self.database.sql('SELECT payload FROM rebuild_records WHERE collection = %s AND id = %s'), (self.name, key)).fetchone()
        if row is None:
            raise KeyError(key)
        return self.model.model_validate_json(row[0])

    def __setitem__(self, key, value):
        if not isinstance(value, self.model) or value.id != key:
            raise ValueError('Record type or ID does not match its collection key.')
        # API-excluded fields (stored_path, raw agent result) MUST persist too.
        payload = json.dumps({name: to_jsonable_python(getattr(value, name))
                              for name in type(value).model_fields})
        with self.database.connection() as conn:
            conn.execute(self.database.sql('''INSERT INTO rebuild_records (collection, id, payload) VALUES (%s, %s, %s)
                ON CONFLICT (collection, id) DO UPDATE SET payload = excluded.payload'''), (self.name, key, payload))

    def __delitem__(self, key):
        with self.database.connection() as conn:
            result = conn.execute(self.database.sql('DELETE FROM rebuild_records WHERE collection = %s AND id = %s'), (self.name, key))
            if result.rowcount == 0:
                raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        with self.database.connection() as conn:
            rows = conn.execute(self.database.sql('SELECT id FROM rebuild_records WHERE collection = %s ORDER BY id'), (self.name,)).fetchall()
        return iter(row[0] for row in rows)

    def __len__(self):
        with self.database.connection() as conn:
            return conn.execute(self.database.sql('SELECT COUNT(*) FROM rebuild_records WHERE collection = %s'), (self.name,)).fetchone()[0]

    def values(self):
        with self.database.connection() as conn:
            rows = conn.execute(self.database.sql('SELECT payload FROM rebuild_records WHERE collection = %s ORDER BY id'), (self.name,)).fetchall()
        return [self.model.model_validate_json(row[0]) for row in rows]

    def clear(self):
        with self.database.connection() as conn:
            conn.execute(self.database.sql('DELETE FROM rebuild_records WHERE collection = %s'), (self.name,))

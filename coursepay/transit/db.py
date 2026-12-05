"""SQLite storage for the independent transit (班车) service.

Same shape as :mod:`coursepay.db` but the schema lives next to this package:
the transit side is operated as its own process with its own database file.
One short-lived connection per call, WAL for durability, every mutation inside
``BEGIN IMMEDIATE`` so concurrent booking requests serialise and no seat on any
segment is ever sold twice.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = (Path(__file__).with_name("schema.sql")).read_text(encoding="utf-8")


class TransitDB:
    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with self._raw() as conn:
            conn.executescript(SCHEMA)

    def _raw(self):
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        if self.path != ":memory:":
            conn.execute("PRAGMA journal_mode=WAL")
        return conn

    @contextmanager
    def write(self):
        conn = self._raw()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            finally:
                pass
            raise
        finally:
            conn.close()

    @contextmanager
    def read(self):
        conn = self._raw()
        try:
            yield conn
        finally:
            conn.close()

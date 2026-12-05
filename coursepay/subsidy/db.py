"""SQLite storage for independent subsidy ledgers.

Mirrors :mod:`coursepay.db`: one short-lived connection per call, WAL for
durability, every mutation inside ``BEGIN IMMEDIATE`` so concurrent requests
on the same ledger serialise and cannot double-spend.  Unlike the shared
course-pay database, each subsidy ledger owns a separate file:

* county: one reconciler database;
* schools: ``<node-dir>/<project-id>__<school-id>.db`` - one independent
  local ledger per project per school, as required.

The schema text is injected so the same class serves both kinds of ledger.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path


class LedgerDB:
    def __init__(self, path: str, schema_path: str):
        self.path = path
        self.schema_path = schema_path
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        schema = Path(schema_path).read_text(encoding="utf-8")
        with self._raw() as conn:
            conn.executescript(schema)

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

    @staticmethod
    def school_ledger_path(node_dir: str, project_id: str, school: str) -> str:
        safe_project = project_id.replace(os.sep, "_")
        safe_school = school.replace(os.sep, "_")
        return os.path.join(node_dir, f"{safe_project}__{safe_school}.db")

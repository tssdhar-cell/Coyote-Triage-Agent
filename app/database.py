"""SQLite storage for everything the assistant generates. Uniqueness rules live in the schema, not only in code."""
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS assessments(
  assessment_id TEXT PRIMARY KEY, scenario_id TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
  stage TEXT, report TEXT NOT NULL, early_warning TEXT, assessment TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS evidence(
  assessment_id TEXT NOT NULL REFERENCES assessments, evidence_id TEXT NOT NULL, body TEXT NOT NULL,
  PRIMARY KEY(assessment_id, evidence_id));
CREATE TABLE IF NOT EXISTS trace(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, assessment_id TEXT NOT NULL, ts TEXT NOT NULL, stage TEXT NOT NULL,
  event TEXT NOT NULL, status TEXT NOT NULL, duration_ms INTEGER, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tickets(
  ticket_id TEXT PRIMARY KEY, assessment_id TEXT NOT NULL UNIQUE REFERENCES assessments, created_at TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS actions(
  action_id TEXT PRIMARY KEY, assessment_id TEXT NOT NULL REFERENCES assessments, action_type TEXT NOT NULL,
  params TEXT NOT NULL, params_hash TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
  approved_by TEXT, approved_at TEXT, result TEXT);
-- An action type can run at most once per assessment, however many proposals exist.
CREATE UNIQUE INDEX IF NOT EXISTS one_execution ON actions(assessment_id, action_type) WHERE status IN ('executing','executed');
"""
_JSON = {"report", "early_warning", "assessment", "body", "detail", "params", "result"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Database:
    def __init__(self, path: Path | str | None = None):
        self.path = str(path or config.DB_PATH)
        with self.connect() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous=NORMAL")  # safe with WAL and much faster
        try:
            with conn:  # commit on success, roll back on error
                yield conn
        finally:
            conn.close()

    def execute(self, sql: str, params: tuple = ()) -> int:
        with self.connect() as c:
            return c.execute(sql, params).rowcount

    def rows(self, sql: str, params: tuple = ()) -> list[dict]:
        with self.connect() as c:
            return [{k: json.loads(r[k]) if k in _JSON and r[k] else r[k] for k in r.keys()} for r in c.execute(sql, params)]

    def row(self, sql: str, params: tuple = ()) -> dict | None:
        return next(iter(self.rows(sql, params)), None)

    def add_trace(self, aid: str, stage: str, event: str, status: str, duration_ms: int | None, detail: dict) -> None:
        self.execute("INSERT INTO trace(assessment_id,ts,stage,event,status,duration_ms,detail) VALUES(?,?,?,?,?,?,?)",
                     (aid, now(), stage, event, status, duration_ms, json.dumps(detail)))

"""SQLite persistence. One connection, autocommit, stdlib only."""

import json
import sqlite3
import uuid
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS threads (
  id TEXT PRIMARY KEY,
  title TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY,
  thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
  data TEXT NOT NULL,  -- OpenAI chat message as JSON
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread_id, id);
CREATE TABLE IF NOT EXISTS settings (
  id INTEGER PRIMARY KEY CHECK (id = 1),  -- one row: app-wide settings
  data TEXT NOT NULL  -- JSON: {model, max_turns, max_tool_calls}
);
"""

conn: sqlite3.Connection


def connect(path) -> None:
    global conn
    # Only the event loop thread touches this; FastAPI runs our sync helpers inline from async routes.
    conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def create_thread() -> dict:
    now = _now()
    thread = {"id": uuid.uuid4().hex, "title": None, "created_at": now, "updated_at": now}
    conn.execute("INSERT INTO threads VALUES (:id, :title, :created_at, :updated_at)", thread)
    return thread


def list_threads() -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM threads ORDER BY updated_at DESC")]


def get_thread(thread_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
    return dict(row) if row else None


def set_title(thread_id: str, title: str) -> None:
    conn.execute("UPDATE threads SET title = ? WHERE id = ?", (title, thread_id))


def delete_thread(thread_id: str) -> None:
    conn.execute("DELETE FROM threads WHERE id = ?", (thread_id,))


def get_messages(thread_id: str) -> list[dict]:
    rows = conn.execute("SELECT data FROM messages WHERE thread_id = ? ORDER BY id", (thread_id,))
    return [json.loads(r["data"]) for r in rows]


def add_message(thread_id: str, message: dict) -> None:
    now = _now()
    conn.execute(
        "INSERT INTO messages (thread_id, data, created_at) VALUES (?, ?, ?)",
        (thread_id, json.dumps(message), now),
    )
    conn.execute("UPDATE threads SET updated_at = ? WHERE id = ?", (now, thread_id))


def get_settings() -> dict:
    row = conn.execute("SELECT data FROM settings WHERE id = 1").fetchone()
    return json.loads(row["data"]) if row else {}


def save_settings(settings: dict) -> None:
    conn.execute(
        "INSERT INTO settings (id, data) VALUES (1, ?) ON CONFLICT (id) DO UPDATE SET data = excluded.data",
        (json.dumps(settings),),
    )

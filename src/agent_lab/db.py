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
  created_at TEXT NOT NULL,
  reasoning TEXT  -- the model's thinking for an assistant message, shown in the UI only
);
CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread_id, id);
CREATE TABLE IF NOT EXISTS settings (
  id INTEGER PRIMARY KEY CHECK (id = 1),  -- one row: app-wide settings
  data TEXT NOT NULL  -- JSON: {model, max_turns, max_tool_calls, thinking}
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
    # Columns added after a database was created. No migration tool: one guarded ALTER each.
    if "reasoning" not in {r["name"] for r in conn.execute("PRAGMA table_info(messages)")}:
        conn.execute("ALTER TABLE messages ADD COLUMN reasoning TEXT")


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


def get_messages(thread_id: str, for_ui: bool = False) -> list[dict]:
    """The chat messages. for_ui adds `created_at`, and `reasoning` where there is some;
    leave it off for anything sent to a model."""
    rows = conn.execute("SELECT data, reasoning, created_at FROM messages WHERE thread_id = ? ORDER BY id", (thread_id,))
    if not for_ui:
        return [json.loads(r["data"]) for r in rows]
    return [
        {**json.loads(r["data"]), "created_at": r["created_at"], **({"reasoning": r["reasoning"]} if r["reasoning"] else {})}
        for r in rows
    ]


def add_message(thread_id: str, message: dict, reasoning: str | None = None) -> None:
    now = _now()
    conn.execute(
        "INSERT INTO messages (thread_id, data, created_at, reasoning) VALUES (?, ?, ?, ?)",
        (thread_id, json.dumps(message), now, reasoning),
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

import os
import sqlite3
from contextlib import contextmanager
from typing import Generator

DB_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "loqui_studio.db"))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id              TEXT PRIMARY KEY,
    character_id    TEXT NOT NULL,
    character_name  TEXT NOT NULL,
    character_avatar TEXT,
    current_node_id TEXT NOT NULL DEFAULT 'start',
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS messages (
    id              TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role            TEXT NOT NULL CHECK(role IN ('user', 'character')),
    content         TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
"""

@contextmanager
def get_connection() -> Generator[sqlite3.Connection, None, None]:
    """Open a connection, commit (or roll back on error), and always close it."""
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        with conn:
            yield conn
    finally:
        conn.close()

def init_db() -> None:
    with get_connection() as conn:
        conn.executescript(_SCHEMA)

"""SQLite persistence: Telegram message id -> Orca bot map, poll offsets and the
inbound delivery queue. The CLI (sender) and the daemon (poller) share one
database file; WAL mode lets them write concurrently.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    gateway     TEXT    NOT NULL,
    chat_id     INTEGER NOT NULL,
    message_id  INTEGER NOT NULL,
    bot         TEXT    NOT NULL,
    orca_chat   TEXT,
    direction   TEXT    NOT NULL,   -- 'out' (gateway sent it) or 'in' (owner sent it)
    kind        TEXT    NOT NULL,
    excerpt     TEXT    NOT NULL DEFAULT '',
    created     REAL    NOT NULL,
    PRIMARY KEY (gateway, chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS offsets (
    gateway     TEXT PRIMARY KEY,
    next_offset INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS inbound (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    gateway     TEXT    NOT NULL,
    update_id   INTEGER NOT NULL,
    bot         TEXT    NOT NULL,
    orca_chat   TEXT,
    chat_id     INTEGER NOT NULL,
    message_id  INTEGER NOT NULL,
    subject     TEXT    NOT NULL,
    body        TEXT    NOT NULL,
    status      TEXT    NOT NULL DEFAULT 'pending',  -- pending | delivered | failed
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT,
    created     REAL    NOT NULL,
    UNIQUE (gateway, update_id)
);
"""

EXCERPT_LEN = 300


@dataclass
class MessageRef:
    gateway: str
    chat_id: int
    message_id: int
    bot: str
    orca_chat: str | None
    direction: str
    kind: str
    excerpt: str
    created: float


@dataclass
class Inbound:
    id: int
    gateway: str
    update_id: int
    bot: str
    orca_chat: str | None
    chat_id: int
    message_id: int
    subject: str
    body: str
    status: str
    attempts: int
    last_error: str | None


class Store:
    def __init__(self, path: Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.executescript(SCHEMA)
        try:
            path.chmod(0o600)
        except OSError:
            pass

    def close(self) -> None:
        self.db.close()

    # -- message map -----------------------------------------------------
    def record(self, gateway: str, chat_id: int, message_id: int, bot: str, *, direction: str = "out",
               kind: str = "text", excerpt: str = "", orca_chat: str | None = None) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?,?,?,?,?)",
            (gateway, chat_id, message_id, bot, orca_chat, direction, kind, (excerpt or "")[:EXCERPT_LEN],
             time.time()),
        )

    def lookup(self, gateway: str, chat_id: int, message_id: int) -> MessageRef | None:
        row = self.db.execute(
            "SELECT * FROM messages WHERE gateway=? AND chat_id=? AND message_id=?", (gateway, chat_id, message_id)
        ).fetchone()
        return MessageRef(*row) if row else None

    def recent(self, limit: int = 20) -> list[MessageRef]:
        rows = self.db.execute("SELECT * FROM messages ORDER BY created DESC LIMIT ?", (limit,)).fetchall()
        return [MessageRef(*r) for r in rows]

    def last_for_bot(self, gateway: str, bot: str) -> MessageRef | None:
        row = self.db.execute(
            "SELECT * FROM messages WHERE gateway=? AND bot=? ORDER BY created DESC LIMIT 1", (gateway, bot)
        ).fetchone()
        return MessageRef(*row) if row else None

    # -- offsets ----------------------------------------------------------
    def get_offset(self, gateway: str) -> int:
        row = self.db.execute("SELECT next_offset FROM offsets WHERE gateway=?", (gateway,)).fetchone()
        return row[0] if row else 0

    def set_offset(self, gateway: str, offset: int) -> None:
        self.db.execute("INSERT OR REPLACE INTO offsets VALUES (?,?)", (gateway, offset))

    # -- inbound queue ------------------------------------------------------
    def enqueue(self, gateway: str, update_id: int, bot: str, orca_chat: str | None, chat_id: int,
                message_id: int, subject: str, body: str) -> int | None:
        cur = self.db.execute(
            "INSERT OR IGNORE INTO inbound (gateway, update_id, bot, orca_chat, chat_id, message_id, subject, body,"
            " created) VALUES (?,?,?,?,?,?,?,?,?)",
            (gateway, update_id, bot, orca_chat, chat_id, message_id, subject, body, time.time()),
        )
        return cur.lastrowid if cur.rowcount else None

    def pending(self, gateway: str) -> list[Inbound]:
        rows = self.db.execute(
            "SELECT id, gateway, update_id, bot, orca_chat, chat_id, message_id, subject, body, status, attempts,"
            " last_error FROM inbound WHERE gateway=? AND status='pending' ORDER BY id",
            (gateway,),
        ).fetchall()
        return [Inbound(*r) for r in rows]

    def mark(self, inbound_id: int, status: str, error: str | None = None) -> None:
        self.db.execute(
            "UPDATE inbound SET status=?, attempts=attempts+1, last_error=? WHERE id=?", (status, error, inbound_id)
        )

    def stats(self) -> dict:
        out = {"messages": self.db.execute("SELECT count(*) FROM messages").fetchone()[0]}
        for status, n in self.db.execute("SELECT status, count(*) FROM inbound GROUP BY status"):
            out[f"inbound_{status}"] = n
        return out


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)

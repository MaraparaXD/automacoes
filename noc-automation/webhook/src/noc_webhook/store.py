"""Fila durável de eventos recebidos (SQLite). Sobrevive a reinícios e ao computador desligado."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

from noc_webhook.parser import Event

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    provider_message_id TEXT,
    status TEXT,
    occurred_at INTEGER NOT NULL,
    received_at INTEGER NOT NULL,
    error_code TEXT,
    error_title TEXT,
    sender_hash TEXT,
    text TEXT,
    acked_at INTEGER
);
CREATE INDEX IF NOT EXISTS events_pending ON events (seq) WHERE acked_at IS NULL;
"""
_COLUMNS = (
    "seq, event_id, kind, provider_message_id, status, occurred_at, received_at, "
    "error_code, error_title, sender_hash, text"
)


class EventStore:
    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA busy_timeout=30000")
        if self.path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=FULL")  # o evento não pode se perder
        self._db.executescript(_SCHEMA)
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(events)")}
        if "text" not in columns:  # fila criada antes de a resposta do cliente ser guardada
            self._db.execute("ALTER TABLE events ADD COLUMN text TEXT")

    def add(self, events: list[Event]) -> int:
        """Grava os eventos de uma só vez. Devolve quantos eram novos (os repetidos somem)."""
        now = int(time.time())
        added = 0
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for event in events:
                    cursor = self._db.execute(
                        "INSERT OR IGNORE INTO events (event_id, kind, provider_message_id, status,"
                        " occurred_at, received_at, error_code, error_title, sender_hash, text)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            event.event_id,
                            event.kind,
                            event.provider_message_id,
                            event.status,
                            event.occurred_at,
                            now,
                            event.error_code,
                            event.error_title,
                            event.sender_hash,
                            event.text,
                        ),
                    )
                    added += cursor.rowcount
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return added

    def pending(self, limit: int = 100) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                f"SELECT {_COLUMNS} FROM events WHERE acked_at IS NULL ORDER BY seq LIMIT ?",  # nosec B608 (colunas constantes do modulo)
                (max(1, min(limit, 500)),),
            ).fetchall()
        return [dict(row) for row in rows]

    def ack(self, seqs: list[int]) -> int:
        """Marca como processados. Repetir a confirmação é inofensivo."""
        if not seqs:
            return 0
        now = int(time.time())
        with self._lock:
            cursor = self._db.executemany(
                "UPDATE events SET acked_at = ? WHERE seq = ? AND acked_at IS NULL",
                [(now, int(seq)) for seq in seqs],
            )
        return cursor.rowcount

    def purge(self, older_than_seconds: int) -> int:
        """Remove somente eventos já confirmados e antigos."""
        limit = int(time.time()) - older_than_seconds
        with self._lock:
            cursor = self._db.execute(
                "DELETE FROM events WHERE acked_at IS NOT NULL AND acked_at < ?", (limit,)
            )
        return cursor.rowcount

    def stats(self) -> dict[str, int | None]:
        with self._lock:
            row = self._db.execute(
                "SELECT COUNT(*) AS total, SUM(acked_at IS NULL) AS pending,"
                " MAX(received_at) AS last_received_at FROM events"
            ).fetchone()
        return {
            "total": row["total"],
            "pending": row["pending"] or 0,
            "last_received_at": row["last_received_at"],
        }

    def close(self) -> None:
        with self._lock:
            self._db.close()

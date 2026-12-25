from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .domain import BotState


class StorageError(RuntimeError):
    pass


class StateStorage:
    """Хранит состояние бота в SQLite в виде одной JSON-записи."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bot_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    payload TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )

    def load(self) -> BotState:
        try:
            with self._connect() as conn:
                row = conn.execute("SELECT payload FROM bot_state WHERE id = 1").fetchone()
        except sqlite3.Error as exc:
            raise StorageError(f"Не удалось прочитать состояние из БД: {exc}") from exc
        if not row:
            return BotState()
        try:
            return BotState.from_dict(json.loads(row[0]))
        except (ValueError, TypeError) as exc:
            raise StorageError("Повреждено состояние бота в БД") from exc

    def save(self, state: BotState) -> None:
        payload = json.dumps(state.to_dict(), ensure_ascii=False, separators=(",", ":"))
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO bot_state (id, payload, updated_at)
                    VALUES (1, ?, datetime('now'))
                    ON CONFLICT(id) DO UPDATE SET
                        payload = excluded.payload,
                        updated_at = excluded.updated_at
                    """,
                    (payload,),
                )
        except sqlite3.Error as exc:
            raise StorageError(f"Не удалось сохранить состояние в БД: {exc}") from exc

    def healthcheck(self) -> bool:
        try:
            with self._connect() as conn:
                conn.execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:
            return False

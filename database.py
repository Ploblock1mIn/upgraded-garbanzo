import sqlite3
from contextlib import closing
from pathlib import Path


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        return connection

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection, connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    request_id TEXT NOT NULL UNIQUE,
                    service TEXT NOT NULL,
                    name TEXT NOT NULL,
                    phone TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    username TEXT,
                    telegram_name TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    notified INTEGER NOT NULL DEFAULT 0 CHECK (notified IN (0, 1))
                )
            """)
            connection.execute(
                "CREATE INDEX IF NOT EXISTS requests_pending ON requests(notified, id)"
            )

    def save(self, data: dict) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute("""
                INSERT INTO requests (
                    request_id, service, name, phone, user_id, username, telegram_name, created_at
                ) VALUES (
                    :request_id, :service, :name, :phone, :user_id, :username, :telegram_name, :created_at
                ) ON CONFLICT(request_id) DO NOTHING
            """, data)

    def page(self, number: int, size: int = 3) -> tuple[int, list[dict]]:
        with closing(self._connect()) as connection:
            total = connection.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
            rows = connection.execute(
                "SELECT * FROM requests ORDER BY id DESC LIMIT ? OFFSET ?",
                (size, (number - 1) * size),
            ).fetchall()
            return total, [dict(row) for row in rows]

    def pending(self, limit: int = 20) -> list[dict]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM requests WHERE notified = 0 ORDER BY id LIMIT ?", (limit,)
            ).fetchall()
            return [dict(row) for row in rows]

    def mark_notified(self, request_id: str) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "UPDATE requests SET notified = 1 WHERE request_id = ?", (request_id,)
            )

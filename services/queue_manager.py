from contextlib import contextmanager
from enum import Enum
import json
import logging
import sqlite3
from typing import Callable, Optional

logger = logging.getLogger("ZumbiBot")

DB_PATH = "queue.db"


class QueueStatus(str, Enum):
    PENDING = "pending"
    DOWNLOADING = "downloading"
    COMPLETED = "completed"
    FAILED = "failed"


class QueueRepository:
    """Repositório SQLite para a fila persistente de downloads."""

    _MIGRATIONS = (
        "ALTER TABLE download_queue ADD COLUMN retries INTEGER DEFAULT 0",
        "ALTER TABLE download_queue ADD COLUMN group_id TEXT DEFAULT NULL",
        "ALTER TABLE download_queue ADD COLUMN is_archive INTEGER DEFAULT 0",
        "ALTER TABLE download_queue ADD COLUMN archive_type TEXT DEFAULT NULL",
    )

    def __init__(self, db_path_provider: Callable[[], str]):
        self._get_db_path = db_path_provider

    @contextmanager
    def _connection(self):
        conn = sqlite3.connect(self._get_db_path(), timeout=10)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def init_db(self) -> None:
        with self._connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS download_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER,
                    message_id INTEGER,
                    info TEXT,
                    status TEXT DEFAULT 'pending',
                    retries INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            for migration in self._MIGRATIONS:
                try:
                    conn.execute(migration)
                except sqlite3.OperationalError:
                    pass
            conn.execute(
                "UPDATE download_queue SET status = ? WHERE status = ?",
                (QueueStatus.PENDING, QueueStatus.DOWNLOADING),
            )
        logger.info("✅ Banco de dados inicializado (WAL mode ativo).")

    def add(
        self,
        chat_id: int,
        message_id: int,
        info: dict,
        group_id: Optional[str] = None,
        is_archive: bool = False,
        archive_type: Optional[str] = None,
    ) -> int:
        with self._connection() as conn:
            cursor = conn.execute(
                "INSERT INTO download_queue (chat_id, message_id, info, group_id, is_archive, archive_type) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (chat_id, message_id, json.dumps(info), group_id, int(is_archive), archive_type),
            )
            return cursor.lastrowid

    def get_next_pending(self) -> Optional[dict]:
        with self._connection() as conn:
            cursor = conn.execute(
                "SELECT id, chat_id, message_id, info, group_id, is_archive, archive_type "
                "FROM download_queue WHERE status = ? ORDER BY id ASC LIMIT 1",
                (QueueStatus.PENDING,),
            )
            row = cursor.fetchone()
        if not row:
            return None
        return {
            "id": row[0],
            "chat_id": row[1],
            "message_id": row[2],
            "info": json.loads(row[3]),
            "group_id": row[4],
            "is_archive": bool(row[5]),
            "archive_type": row[6],
        }

    def update_status(self, queue_id: int, status: str) -> None:
        with self._connection() as conn:
            conn.execute("UPDATE download_queue SET status = ? WHERE id = ?", (status, queue_id))

    def update_info(self, queue_id: int, info: dict) -> None:
        """Persiste info enriquecido no banco para evitar re-consulta em retries."""
        with self._connection() as conn:
            conn.execute(
                "UPDATE download_queue SET info = ? WHERE id = ?",
                (json.dumps(info), queue_id),
            )

    def increment_retries(self, queue_id: int) -> None:
        with self._connection() as conn:
            conn.execute(
                "UPDATE download_queue SET retries = retries + 1 WHERE id = ?",
                (queue_id,),
            )

    def get_retry_count(self, queue_id: int) -> int:
        with self._connection() as conn:
            cursor = conn.execute(
                "SELECT retries FROM download_queue WHERE id = ?",
                (queue_id,),
            )
            row = cursor.fetchone()
        return row[0] if row else 0

    def get_group_parts(self, group_id: str) -> list[dict]:
        """Retorna todas as partes de um grupo com id, status e info."""
        with self._connection() as conn:
            cursor = conn.execute(
                "SELECT id, status, info FROM download_queue WHERE group_id = ? ORDER BY id ASC",
                (group_id,),
            )
            return [
                {"id": r[0], "status": r[1], "info": json.loads(r[2])}
                for r in cursor.fetchall()
            ]

    def all_parts_downloaded(self, group_id: str) -> bool:
        """True se todas as entradas do grupo têm status 'completed'."""
        parts = self.get_group_parts(group_id)
        return bool(parts) and all(p["status"] == QueueStatus.COMPLETED for p in parts)

    def get_stats(self) -> dict[str, int]:
        with self._connection() as conn:
            cursor = conn.execute("SELECT status, COUNT(*) FROM download_queue GROUP BY status")
            return dict(cursor.fetchall())

    def get_full_queue(self, pending_limit: int = 10) -> tuple[list[dict], list[dict]]:
        with self._connection() as conn:
            cursor = conn.execute(
                "SELECT id, info FROM download_queue WHERE status = ? ORDER BY id ASC",
                (QueueStatus.DOWNLOADING,),
            )
            downloading = [{"id": r[0], "info": json.loads(r[1])} for r in cursor.fetchall()]

            cursor = conn.execute(
                "SELECT id, info FROM download_queue WHERE status = ? ORDER BY id ASC LIMIT ?",
                (QueueStatus.PENDING, pending_limit),
            )
            pending = [{"id": r[0], "info": json.loads(r[1])} for r in cursor.fetchall()]

        return downloading, pending


# Instância padrão (lê DB_PATH dinamicamente para preservar compatibilidade com testes)
queue_repo = QueueRepository(lambda: DB_PATH)


def init_db() -> None:
    queue_repo.init_db()


def add_to_queue(
    chat_id: int,
    message_id: int,
    info: dict,
    group_id: Optional[str] = None,
    is_archive: bool = False,
    archive_type: Optional[str] = None,
) -> int:
    return queue_repo.add(chat_id, message_id, info, group_id, is_archive, archive_type)


def get_next_pending() -> Optional[dict]:
    return queue_repo.get_next_pending()


def update_status(queue_id: int, status: str) -> None:
    queue_repo.update_status(queue_id, status)


def update_info(queue_id: int, info: dict) -> None:
    queue_repo.update_info(queue_id, info)


def increment_retries(queue_id: int) -> None:
    queue_repo.increment_retries(queue_id)


def get_retry_count(queue_id: int) -> int:
    return queue_repo.get_retry_count(queue_id)


def get_group_parts(group_id: str) -> list[dict]:
    return queue_repo.get_group_parts(group_id)


def all_parts_downloaded(group_id: str) -> bool:
    return queue_repo.all_parts_downloaded(group_id)


def get_queue_stats() -> dict[str, int]:
    return queue_repo.get_stats()


def get_full_queue() -> tuple[list[dict], list[dict]]:
    return queue_repo.get_full_queue()

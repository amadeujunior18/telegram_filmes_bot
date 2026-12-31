from contextlib import contextmanager
import sqlite3
from typing import Callable


class BaseSQLiteRepository:
    """Classe base para repositórios SQLite com WAL, Foreign Keys e fechamento explícito."""

    def __init__(
        self,
        db_path_provider: Callable[[], str],
        *,
        timeout: int = 15,
        use_row_factory: bool = False,
        foreign_keys: bool = False,
    ):
        self._get_db_path = db_path_provider
        self._timeout = timeout
        self._use_row_factory = use_row_factory
        self._foreign_keys = foreign_keys

    @contextmanager
    def _connection(self):
        conn = sqlite3.connect(self._get_db_path(), timeout=self._timeout)
        if self._use_row_factory:
            conn.row_factory = sqlite3.Row
        try:
            if self._foreign_keys:
                conn.execute("PRAGMA foreign_keys=ON")
            with conn:
                yield conn
        finally:
            conn.close()

    @contextmanager
    def batch_session(self):
        """Mantém uma única conexão/transação SQLite para operações em lote."""
        with self._connection() as conn:
            yield conn

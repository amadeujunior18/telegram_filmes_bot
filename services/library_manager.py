from contextlib import contextmanager
import logging
import os
import re
import sqlite3
from typing import Callable, Optional

from rapidfuzz import fuzz

from config.settings import DOWNLOAD_DIR, LIBRARY_DB_PATH, LIBRARY_DIRS
from utils.text_tools import extract_season_episode, normalize_title

logger = logging.getLogger("ZumbiBot")

DB_PATH = LIBRARY_DB_PATH
FUZZY_MATCH_THRESHOLD = 88

_SEASON_DIR_RE = re.compile(r"^Season\s*\d+$", re.IGNORECASE)


def _canonical_media_type(raw_type: Optional[str]) -> str:
    if raw_type in ("movie", "serie"):
        return raw_type
    return "other"


class LibraryRepository:
    """Repositório SQLite para o catálogo de mídia (filmes, séries e arquivos)."""

    def __init__(self, db_path_provider: Callable[[], str]):
        self._get_db_path = db_path_provider

    @contextmanager
    def _connection(self):
        conn = sqlite3.connect(self._get_db_path(), timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            with conn:
                yield conn
        finally:
            conn.close()

    @contextmanager
    def batch_session(self):
        """Mantém uma única conexão/transação SQLite para operações em lote (ex: scan)."""
        with self._connection() as conn:
            yield conn

    def get_existing_file_paths(
        self,
        root_dirs: Optional[tuple[str, ...]] = None,
        conn: Optional[sqlite3.Connection] = None,
    ) -> set[str]:
        """Retorna o conjunto de file_paths já indexados (opcionalmente filtrado por root_dirs)."""
        def _query(c: sqlite3.Connection) -> set[str]:
            if root_dirs:
                norm_roots = [os.path.normpath(r) for r in root_dirs]
                placeholders = ",".join("?" for _ in norm_roots)
                rows = c.execute(
                    f"""
                    SELECT mf.file_path
                    FROM media_files mf
                    JOIN media_items mi ON mi.id = mf.media_item_id
                    WHERE mi.root_dir IN ({placeholders})
                    """,
                    norm_roots,
                ).fetchall()
            else:
                rows = c.execute("SELECT file_path FROM media_files").fetchall()
            return {row["file_path"] for row in rows}

        if conn is not None:
            return _query(conn)
        with self._connection() as c:
            return _query(c)

    def init_db(self) -> None:
        with self._connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS media_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    media_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    normalized_title TEXT NOT NULL,
                    year TEXT DEFAULT NULL,
                    tmdb_id INTEGER DEFAULT NULL,
                    folder_path TEXT NOT NULL UNIQUE,
                    root_dir TEXT NOT NULL,
                    scan_token TEXT DEFAULT NULL,
                    last_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_media_items_tmdb ON media_items(tmdb_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_media_items_norm_type "
                "ON media_items(media_type, normalized_title)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS media_files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    media_item_id INTEGER NOT NULL,
                    file_path TEXT NOT NULL UNIQUE,
                    file_name TEXT NOT NULL,
                    season INTEGER DEFAULT NULL,
                    episode INTEGER DEFAULT NULL,
                    size_bytes INTEGER DEFAULT 0,
                    scan_token TEXT DEFAULT NULL,
                    last_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (media_item_id) REFERENCES media_items(id) ON DELETE CASCADE
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_media_files_item_ep "
                "ON media_files(media_item_id, season, episode)"
            )
        logger.info("✅ Catálogo da biblioteca inicializado (library.db / WAL mode).")

    def upsert_item(
        self,
        media_type: str,
        title: str,
        folder_path: str,
        root_dir: str,
        year: Optional[str] = None,
        tmdb_id: Optional[int] = None,
        scan_token: Optional[str] = None,
        conn: Optional[sqlite3.Connection] = None,
    ) -> int:
        norm_path = os.path.normpath(folder_path)
        norm_root = os.path.normpath(root_dir)
        norm_title = normalize_title(title)
        mtype = _canonical_media_type(media_type)

        def _exec(c: sqlite3.Connection) -> int:
            c.execute(
                """
                INSERT INTO media_items (
                    media_type, title, normalized_title, year, tmdb_id,
                    folder_path, root_dir, scan_token, last_seen_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT(folder_path) DO UPDATE SET
                    media_type = excluded.media_type,
                    title = excluded.title,
                    normalized_title = excluded.normalized_title,
                    year = COALESCE(excluded.year, media_items.year),
                    tmdb_id = COALESCE(excluded.tmdb_id, media_items.tmdb_id),
                    root_dir = excluded.root_dir,
                    scan_token = COALESCE(excluded.scan_token, media_items.scan_token),
                    last_seen_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (mtype, title, norm_title, year, tmdb_id, norm_path, norm_root, scan_token),
            )
            row = c.execute(
                "SELECT id FROM media_items WHERE folder_path = ?",
                (norm_path,),
            ).fetchone()
            return int(row["id"])

        if conn is not None:
            return _exec(conn)
        with self._connection() as c:
            return _exec(c)

    def upsert_file(
        self,
        media_item_id: int,
        file_path: str,
        file_name: Optional[str] = None,
        season: Optional[int] = None,
        episode: Optional[int] = None,
        size_bytes: int = 0,
        scan_token: Optional[str] = None,
        conn: Optional[sqlite3.Connection] = None,
    ) -> None:
        norm_path = os.path.normpath(file_path)
        fname = file_name or os.path.basename(norm_path)

        def _exec(c: sqlite3.Connection) -> None:
            c.execute(
                """
                INSERT INTO media_files (
                    media_item_id, file_path, file_name, season, episode,
                    size_bytes, scan_token, last_seen_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(file_path) DO UPDATE SET
                    media_item_id = excluded.media_item_id,
                    file_name = excluded.file_name,
                    season = COALESCE(excluded.season, media_files.season),
                    episode = COALESCE(excluded.episode, media_files.episode),
                    size_bytes = excluded.size_bytes,
                    scan_token = COALESCE(excluded.scan_token, media_files.scan_token),
                    last_seen_at = CURRENT_TIMESTAMP
                """,
                (media_item_id, norm_path, fname, season, episode, size_bytes, scan_token),
            )

        if conn is not None:
            _exec(conn)
            return
        with self._connection() as c:
            _exec(c)

    def delete_item(self, item_id: int) -> None:
        with self._connection() as conn:
            conn.execute("DELETE FROM media_items WHERE id = ?", (item_id,))

    def delete_file(self, file_id: int) -> None:
        with self._connection() as conn:
            conn.execute("DELETE FROM media_files WHERE id = ?", (file_id,))

    def prune_stale_entries(
        self,
        scanned_roots: list[str],
        scan_token: str,
        conn: Optional[sqlite3.Connection] = None,
    ) -> tuple[int, int]:
        """Remove arquivos e itens não vistos no scan atual (apenas dos roots acessíveis)."""
        if not scanned_roots:
            return 0, 0

        norm_roots = [os.path.normpath(r) for r in scanned_roots]
        placeholders = ",".join("?" for _ in norm_roots)

        def _exec(c: sqlite3.Connection) -> tuple[int, int]:
            cur_files = c.execute(
                f"""
                DELETE FROM media_files
                WHERE media_item_id IN (
                    SELECT id FROM media_items WHERE root_dir IN ({placeholders})
                )
                AND (scan_token IS NULL OR scan_token != ?)
                """,
                (*norm_roots, scan_token),
            )
            removed_files = cur_files.rowcount

            cur_items = c.execute(
                f"""
                DELETE FROM media_items
                WHERE root_dir IN ({placeholders})
                AND (scan_token IS NULL OR scan_token != ?)
                """,
                (*norm_roots, scan_token),
            )
            removed_items = cur_items.rowcount
            return removed_items, removed_files

        if conn is not None:
            return _exec(conn)
        with self._connection() as c:
            return _exec(c)

    def _validate_item_on_disk(self, row: sqlite3.Row) -> Optional[dict]:
        item = dict(row)
        if os.path.isdir(item["folder_path"]):
            return item
        logger.info(f"🧹 Removendo pasta ausente do catálogo: {item['folder_path']}")
        self.delete_item(item["id"])
        return None

    @staticmethod
    def _year_compatible(media_type: str, info_year: Optional[str], item_year: Optional[str]) -> bool:
        if media_type == "movie" and info_year and item_year:
            return str(info_year) == str(item_year)
        return True

    def find_best_match(self, info: dict) -> Optional[dict]:
        """
        Procura a pasta existente na biblioteca em 3 camadas:
        1. tmdb_id exato
        2. normalized_title exato
        3. fuzzy matching (>= 88%)
        """
        media_type = _canonical_media_type(info.get("type"))
        tmdb_id = info.get("tmdb_id")
        info_year = info.get("year")
        norm_title = normalize_title(info.get("name", ""))

        with self._connection() as conn:
            # 1. Match por TMDb ID
            if tmdb_id:
                rows = conn.execute(
                    "SELECT * FROM media_items WHERE media_type = ? AND tmdb_id = ?",
                    (media_type, tmdb_id),
                ).fetchall()
                for row in rows:
                    valid = self._validate_item_on_disk(row)
                    if valid:
                        return valid

            if not norm_title:
                return None

            # 2. Match exato por título normalizado
            rows = conn.execute(
                "SELECT * FROM media_items WHERE media_type = ? AND normalized_title = ?",
                (media_type, norm_title),
            ).fetchall()
            for row in rows:
                if not self._year_compatible(media_type, info_year, row["year"]):
                    continue
                valid = self._validate_item_on_disk(row)
                if valid:
                    return valid

            # 3. Fuzzy matching sobre candidatos do mesmo tipo
            candidates = conn.execute(
                "SELECT * FROM media_items WHERE media_type = ?",
                (media_type,),
            ).fetchall()

        scored: list[tuple[float, sqlite3.Row]] = []
        for row in candidates:
            if not self._year_compatible(media_type, info_year, row["year"]):
                continue
            score = fuzz.token_sort_ratio(norm_title, row["normalized_title"])
            if score >= FUZZY_MATCH_THRESHOLD:
                scored.append((score, row))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        for score, row in scored:
            valid = self._validate_item_on_disk(row)
            if valid:
                logger.info(
                    f"📚 Match na biblioteca ({score:.0f}%): '{info.get('name')}' → {valid['folder_path']}"
                )
                return valid

        return None

    def find_existing_file(self, info: dict) -> Optional[dict]:
        """
        Verifica se o filme ou episódio já existe no catálogo E fisicamente no disco.
        Remove registros órfãos automaticamente caso o arquivo tenha sido deletado.
        """
        item = self.find_best_match(info)
        if not item:
            return None

        media_type = item["media_type"]

        with self._connection() as conn:
            if media_type == "serie":
                season, episode = extract_season_episode(info.get("episode"))
                if season is None:
                    season = info.get("season")
                if season is None or episode is None:
                    return None
                rows = conn.execute(
                    "SELECT * FROM media_files WHERE media_item_id = ? AND season = ? AND episode = ?",
                    (item["id"], season, episode),
                ).fetchall()
            elif media_type == "movie":
                rows = conn.execute(
                    "SELECT * FROM media_files WHERE media_item_id = ?",
                    (item["id"],),
                ).fetchall()
            else:
                return None

        for row in rows:
            file_path = row["file_path"]
            if os.path.isfile(file_path):
                return {
                    "item_id": item["id"],
                    "title": item["title"],
                    "media_type": media_type,
                    "folder_path": item["folder_path"],
                    "file_path": file_path,
                    "file_name": row["file_name"],
                    "season": row["season"],
                    "episode": row["episode"],
                }
            logger.info(f"🧹 Removendo arquivo ausente do catálogo: {file_path}")
            self.delete_file(row["id"])

        return None

    def register_downloaded_file(
        self,
        file_path: str,
        info: dict,
        library_dirs: Optional[tuple[str, ...]] = None,
    ) -> None:
        """Atualiza o catálogo incrementalmente após concluir um download."""
        norm_file = os.path.normpath(file_path)
        parent_dir = os.path.dirname(norm_file)
        media_type = _canonical_media_type(info.get("type"))

        # Para séries salvas em .../Serie/Season 01/ep.mkv, a pasta do item é .../Serie
        if media_type == "serie" and _SEASON_DIR_RE.match(os.path.basename(parent_dir)):
            folder_path = os.path.dirname(parent_dir)
        else:
            folder_path = parent_dir

        roots = library_dirs if library_dirs is not None else LIBRARY_DIRS
        root_dir = self._resolve_root_dir(folder_path, roots)

        title = info.get("name") or os.path.basename(folder_path)
        year = str(info["year"]) if info.get("year") else None
        tmdb_id = info.get("tmdb_id")

        item_id = self.upsert_item(
            media_type=media_type,
            title=title,
            folder_path=folder_path,
            root_dir=root_dir,
            year=year,
            tmdb_id=tmdb_id,
        )

        season, episode = (None, None)
        if media_type == "serie":
            season, episode = extract_season_episode(info.get("episode"))
            if season is None and info.get("season") is not None:
                season = int(info["season"])

        size_bytes = os.path.getsize(norm_file) if os.path.isfile(norm_file) else 0
        self.upsert_file(
            media_item_id=item_id,
            file_path=norm_file,
            file_name=os.path.basename(norm_file),
            season=season,
            episode=episode,
            size_bytes=size_bytes,
        )
        logger.info(f"📚 Biblioteca atualizada: {title} ({os.path.basename(norm_file)})")

    @staticmethod
    def _resolve_root_dir(folder_path: str, roots: tuple[str, ...]) -> str:
        norm_folder = os.path.normcase(os.path.abspath(folder_path))
        for root in sorted(roots, key=len, reverse=True):
            norm_root = os.path.normpath(root)
            try:
                if os.path.commonpath([norm_folder, os.path.normcase(os.path.abspath(norm_root))]) == os.path.normcase(os.path.abspath(norm_root)):
                    return norm_root
            except ValueError:
                continue
        return os.path.normpath(DOWNLOAD_DIR)

    def get_stats(self) -> dict[str, int]:
        with self._connection() as conn:
            type_rows = conn.execute(
                "SELECT media_type, COUNT(*) as total FROM media_items GROUP BY media_type"
            ).fetchall()
            counts = {row["media_type"]: int(row["total"]) for row in type_rows}
            files_row = conn.execute("SELECT COUNT(*) as total FROM media_files").fetchone()

        return {
            "movies": counts.get("movie", 0),
            "series": counts.get("serie", 0),
            "others": counts.get("other", 0),
            "files": int(files_row["total"]) if files_row else 0,
        }


# Instância padrão (lê DB_PATH dinamicamente para facilitar isolamento em testes)
library_repo = LibraryRepository(lambda: DB_PATH)


def init_library_db() -> None:
    library_repo.init_db()

import asyncio
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Optional
import uuid

from config.settings import LIBRARY_DIRS
from services.archive_handler import VIDEO_EXTS
from services.library_manager import LibraryRepository, library_repo
from services.parser import parse_filename
from utils.telegram_helpers import safe_edit
from utils.text_tools import extract_season_episode

logger = logging.getLogger("ZumbiBot")

PROGRESS_EDIT_INTERVAL_SEC = 2.0
MAX_NEW_FILES_IN_MESSAGE = 15

_TMDB_ID_RE = re.compile(r"\{tmdb-(\d+)\}", re.IGNORECASE)
_YEAR_RE = re.compile(r"\((\d{4})\)")
_SEASON_FOLDER_RE = re.compile(r"(?:Season|Temporada|Temp|S)\s*(\d{1,2})", re.IGNORECASE)

_CATEGORY_MAP = {
    "filmes": "movie",
    "movies": "movie",
    "series": "serie",
    "séries": "serie",
    "tv": "serie",
    "animes": "serie",
    "outros": "other",
    "others": "other",
}


@dataclass
class ScanProgress:
    running: bool = False
    current_root: str = ""
    current_folder: str = ""
    movies: int = 0
    series: int = 0
    others: int = 0
    files: int = 0
    new_files_count: int = 0
    started_at: float = 0.0

    def reset(self) -> None:
        self.running = True
        self.current_root = ""
        self.current_folder = ""
        self.movies = 0
        self.series = 0
        self.others = 0
        self.files = 0
        self.new_files_count = 0
        self.started_at = time.monotonic()

    def format_live_text(self) -> str:
        elapsed = time.monotonic() - self.started_at if self.started_at else 0.0
        lines = [f"🔍 **Escaneando biblioteca...** (`{elapsed:.1f}s`)"]
        if self.current_root:
            lines.append(f"📂 Disco: `{self.current_root}`")
        if self.current_folder:
            lines.append(f"📁 Pasta: `{self.current_folder}`")
        lines.append(
            f"🎬 Filmes: **{self.movies}** | 📺 Séries: **{self.series}** | "
            f"🎞️ Arquivos: **{self.files}** | 🆕 Novos: **{self.new_files_count}**"
        )
        return "\n".join(lines)


@dataclass
class ScanResult:
    movies: int = 0
    series: int = 0
    others: int = 0
    files: int = 0
    removed_items: int = 0
    removed_files: int = 0
    duration_sec: float = 0.0
    scanned_dirs: list[str] = field(default_factory=list)
    skipped_dirs: list[str] = field(default_factory=list)
    new_files: list[dict] = field(default_factory=list)
    had_existing_data: bool = False


def format_scan_summary(
    result: ScanResult,
    header: str = "📚 **Scan da Biblioteca Concluído!**",
) -> str:
    """Formata o resumo do scan para exibição no Telegram."""
    lines = [
        f"{header}\n",
        f"🎬 Filmes: **{result.movies}**",
        f"📺 Séries: **{result.series}**",
    ]
    if result.others:
        lines.append(f"📁 Outros: **{result.others}**")
    lines.append(f"🎞️ Total de arquivos: **{result.files}**")
    lines.append(f"⏱️ Duração: `{result.duration_sec:.1f}s`")

    if result.new_files:
        lines.append(f"\n🆕 **Novos encontrados ({len(result.new_files)}):**")
        for item in result.new_files[:MAX_NEW_FILES_IN_MESSAGE]:
            icon = {"movie": "🎬", "serie": "📺"}.get(item["media_type"], "📁")
            if item["media_type"] == "serie":
                lines.append(f"• {icon} `{item['title']}` — `{item['file_name']}`")
            else:
                lines.append(f"• {icon} `{item['title']}`")
        remaining = len(result.new_files) - MAX_NEW_FILES_IN_MESSAGE
        if remaining > 0:
            lines.append(f"_...e mais {remaining} arquivo(s) novo(s)._")
    else:
        lines.append("\n✨ _Nenhum arquivo novo encontrado._")

    if result.removed_items or result.removed_files:
        lines.append(
            f"\n🧹 Removidos (ausentes no disco): {result.removed_items} pasta(s), "
            f"{result.removed_files} arquivo(s)"
        )
    if result.skipped_dirs:
        skipped = ", ".join(f"`{d}`" for d in result.skipped_dirs)
        lines.append(f"⚠️ Diretórios inacessíveis: {skipped}")

    return "\n".join(lines)


def _parse_folder_metadata(folder_name: str) -> tuple[str, Optional[str], Optional[int]]:
    """Extrai (title, year, tmdb_id) do nome de uma pasta no padrão Jellyfin ou simples."""
    tmdb_match = _TMDB_ID_RE.search(folder_name)
    tmdb_id = int(tmdb_match.group(1)) if tmdb_match else None

    year_match = _YEAR_RE.search(folder_name)
    year = year_match.group(1) if year_match else None

    title = _TMDB_ID_RE.sub("", folder_name)
    title = _YEAR_RE.sub("", title)
    title = re.sub(r"\s+", " ", title).strip(" -_")
    return title or folder_name, year, tmdb_id


def _is_video_file(filename: str) -> bool:
    return Path(filename).suffix.lower() in VIDEO_EXTS


def _extract_episode_from_video(video_path: str) -> tuple[Optional[int], Optional[int]]:
    """Extrai (season, episode) do nome do arquivo ou da pasta pai 'Season XX'."""
    fname = os.path.basename(video_path)
    season, episode = extract_season_episode(fname)

    if season is None or episode is None:
        parsed = parse_filename(fname, "")
        if parsed.get("type") == "serie":
            p_season, p_ep = extract_season_episode(parsed.get("episode"))
            season = season if season is not None else p_season
            episode = episode if episode is not None else p_ep

    if season is None:
        parent_name = os.path.basename(os.path.dirname(video_path))
        s_match = _SEASON_FOLDER_RE.search(parent_name)
        if s_match:
            season = int(s_match.group(1))

    return season, episode


class LibraryScanner:
    """Varre os diretórios de mídia em lote SQLite com progresso em tempo real."""

    def __init__(self, repository: LibraryRepository):
        self.repo = repository
        self.progress = ScanProgress()
        self._lock = asyncio.Lock()

    async def _report_progress_loop(self, status_msg: Any) -> None:
        last_text = ""
        try:
            while self.progress.running:
                await asyncio.sleep(PROGRESS_EDIT_INTERVAL_SEC)
                if not self.progress.running:
                    break
                text = self.progress.format_live_text()
                if text != last_text:
                    last_text = text
                    await safe_edit(status_msg, text)
        except asyncio.CancelledError:
            pass

    async def scan(
        self,
        library_dirs: Optional[tuple[str, ...]] = None,
        status_msg: Any = None,
    ) -> ScanResult:
        dirs = library_dirs if library_dirs is not None else LIBRARY_DIRS
        progress_task: Optional[asyncio.Task] = None

        if status_msg is not None and self._lock.locked():
            await safe_edit(status_msg, "⏳ Já há um scan em andamento — acompanhando progresso...")
            progress_task = asyncio.create_task(self._report_progress_loop(status_msg))

        async with self._lock:
            self.progress.reset()
            if status_msg is not None and progress_task is None:
                progress_task = asyncio.create_task(self._report_progress_loop(status_msg))
            try:
                return await asyncio.to_thread(self._scan_sync, dirs)
            finally:
                self.progress.running = False
                if progress_task is not None:
                    progress_task.cancel()
                    try:
                        await progress_task
                    except asyncio.CancelledError:
                        pass

    def _scan_sync(self, library_dirs: tuple[str, ...]) -> ScanResult:
        started = time.monotonic()
        scan_token = uuid.uuid4().hex
        result = ScanResult()

        logger.info(f"🔍 Iniciando scan da biblioteca em {len(library_dirs)} diretório(s)...")

        with self.repo.batch_session() as conn:
            existing_paths = self.repo.get_existing_file_paths(conn=conn)
            result.had_existing_data = bool(existing_paths)

            for root_dir in library_dirs:
                norm_root = os.path.normpath(root_dir)
                if not os.path.isdir(norm_root):
                    logger.warning(f"⚠️ Diretório da biblioteca inacessível (pulando): {norm_root}")
                    result.skipped_dirs.append(norm_root)
                    continue

                self.progress.current_root = norm_root
                result.scanned_dirs.append(norm_root)
                self._scan_root(norm_root, scan_token, existing_paths, result, conn)

            removed_items, removed_files = self.repo.prune_stale_entries(
                result.scanned_dirs, scan_token, conn=conn
            )
            result.removed_items = removed_items
            result.removed_files = removed_files

        result.duration_sec = time.monotonic() - started
        logger.info(
            f"✅ Scan concluído em {result.duration_sec:.2f}s — "
            f"{result.movies} filme(s), {result.series} série(s), {result.others} outro(s), "
            f"{result.files} arquivo(s) | novos: {len(result.new_files)} | "
            f"removidos: {result.removed_items} pasta(s), {result.removed_files} arquivo(s)."
        )
        return result

    def _scan_root(
        self,
        root_dir: str,
        scan_token: str,
        existing_paths: set[str],
        result: ScanResult,
        conn: sqlite3.Connection,
    ) -> None:
        try:
            entries = sorted(os.scandir(root_dir), key=lambda e: e.name.lower())
        except OSError as e:
            logger.warning(f"⚠️ Erro ao listar {root_dir}: {e}")
            return

        for entry in entries:
            if not entry.is_dir():
                continue
            category = _CATEGORY_MAP.get(entry.name.lower())
            if category:
                self._scan_category_dir(
                    entry.path, root_dir, category, scan_token, existing_paths, result, conn
                )

    def _scan_category_dir(
        self,
        category_dir: str,
        root_dir: str,
        media_type: str,
        scan_token: str,
        existing_paths: set[str],
        result: ScanResult,
        conn: sqlite3.Connection,
    ) -> None:
        try:
            entries = sorted(os.scandir(category_dir), key=lambda e: e.name.lower())
        except OSError as e:
            logger.warning(f"⚠️ Erro ao listar {category_dir}: {e}")
            return

        for entry in entries:
            if entry.is_dir():
                self.progress.current_folder = entry.name
                videos = self._collect_videos(entry.path)
                if not videos:
                    continue
                self._index_media_folder(
                    entry.path,
                    entry.name,
                    root_dir,
                    media_type,
                    videos,
                    scan_token,
                    existing_paths,
                    result,
                    conn,
                )
            elif entry.is_file() and _is_video_file(entry.name):
                self.progress.current_folder = entry.name
                stem = Path(entry.name).stem
                title, year, tmdb_id = _parse_folder_metadata(stem)
                item_id = self.repo.upsert_item(
                    media_type=media_type,
                    title=title,
                    folder_path=category_dir,
                    root_dir=root_dir,
                    year=year,
                    tmdb_id=tmdb_id,
                    scan_token=scan_token,
                    conn=conn,
                )
                self._index_video_file(
                    item_id, entry.path, title, media_type, scan_token, existing_paths, result, conn
                )
                self._increment_type_counter(media_type, result)

    def _index_media_folder(
        self,
        folder_path: str,
        folder_name: str,
        root_dir: str,
        media_type: str,
        videos: list[str],
        scan_token: str,
        existing_paths: set[str],
        result: ScanResult,
        conn: sqlite3.Connection,
    ) -> None:
        title, year, tmdb_id = _parse_folder_metadata(folder_name)
        item_id = self.repo.upsert_item(
            media_type=media_type,
            title=title,
            folder_path=folder_path,
            root_dir=root_dir,
            year=year,
            tmdb_id=tmdb_id,
            scan_token=scan_token,
            conn=conn,
        )

        for video_path in videos:
            self._index_video_file(
                item_id, video_path, title, media_type, scan_token, existing_paths, result, conn
            )

        self._increment_type_counter(media_type, result)

    def _index_video_file(
        self,
        item_id: int,
        video_path: str,
        title: str,
        media_type: str,
        scan_token: str,
        existing_paths: set[str],
        result: ScanResult,
        conn: sqlite3.Connection,
    ) -> None:
        season, episode = (None, None)
        if media_type == "serie":
            season, episode = _extract_episode_from_video(video_path)

        try:
            size_bytes = os.path.getsize(video_path)
        except OSError:
            size_bytes = 0

        norm_video = os.path.normpath(video_path)
        fname = os.path.basename(norm_video)

        self.repo.upsert_file(
            media_item_id=item_id,
            file_path=norm_video,
            file_name=fname,
            season=season,
            episode=episode,
            size_bytes=size_bytes,
            scan_token=scan_token,
            conn=conn,
        )
        result.files += 1
        self.progress.files += 1

        if norm_video not in existing_paths:
            result.new_files.append(
                {
                    "media_type": media_type,
                    "title": title,
                    "file_name": fname,
                    "file_path": norm_video,
                }
            )
            self.progress.new_files_count += 1

    @staticmethod
    def _collect_videos(folder_path: str) -> list[str]:
        found: list[str] = []
        for root, _, files in os.walk(folder_path):
            for fname in files:
                if _is_video_file(fname):
                    found.append(os.path.join(root, fname))
        return sorted(found)

    def _increment_type_counter(self, media_type: str, result: ScanResult) -> None:
        if media_type == "movie":
            result.movies += 1
            self.progress.movies += 1
        elif media_type == "serie":
            result.series += 1
            self.progress.series += 1
        else:
            result.others += 1
            self.progress.others += 1


library_scanner = LibraryScanner(library_repo)


async def scan_library(
    library_dirs: Optional[tuple[str, ...]] = None,
    status_msg: Any = None,
) -> ScanResult:
    """Executa scan completo da biblioteca de forma assíncrona."""
    return await library_scanner.scan(library_dirs, status_msg=status_msg)


async def scan_library_startup(client: Any = None, chat_id: Optional[int] = None) -> None:
    """Task de startup: indexa a biblioteca em background e notifica se houver novos arquivos."""
    try:
        result = await scan_library()
        if client and chat_id and result.had_existing_data and result.new_files:
            msg = format_scan_summary(
                result, header="🆕 **Novos arquivos detectados na biblioteca!**"
            )
            await client.send_message(chat_id, msg)
    except Exception as e:
        logger.error(f"❌ Erro no scan inicial da biblioteca: {e}", exc_info=True)

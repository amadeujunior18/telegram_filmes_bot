import asyncio
from dataclasses import dataclass
import io
import logging
import os
import shutil
import time
from typing import Any, Optional

import aiofiles

from config.settings import DOWNLOAD_DIR, WORKERS
from services.disk_manager import ensure_temp_space, select_disk_for_path
from services.library_manager import library_repo
from utils.telegram_helpers import extract_filename, safe_edit
from utils.text_tools import format_speed, format_time, sanitize_filename

logger = logging.getLogger("ZumbiBot")

CHUNK_SIZE_BYTES = 16 * 1024 * 1024
REQUEST_SIZE_BYTES = 1024 * 1024
SMALL_FILE_THRESHOLD_BYTES = 20 * 1024 * 1024
MAX_CHUNK_RETRIES = 3
PROGRESS_UPDATE_INTERVAL_SEC = 3


@dataclass
class DownloadProgress:
    percent: int = 0
    speed_kb: float = 0.0
    etr: str = "--:--"
    active: bool = False

    def update(self, percent: int, speed_kb: float, etr: str) -> None:
        self.percent = percent
        self.speed_kb = speed_kb
        self.etr = etr
        self.active = True

    def reset(self) -> None:
        self.percent = 0
        self.speed_kb = 0.0
        self.etr = "--:--"
        self.active = False


# Estado encapsulado de progresso — lido pelo handler /fila
current_download_progress = DownloadProgress()


def _preallocate_file(path: str, size: int) -> None:
    with open(path, "wb") as f:
        f.seek(size - 1)
        f.write(b"\0")


async def _validate_file(path: str, expected_size: int) -> None:
    """Valida integridade do arquivo em duas camadas: tamanho e ffprobe."""
    actual_size = os.path.getsize(path)
    if actual_size != expected_size:
        raise ValueError(
            f"Arquivo corrompido: esperado {expected_size} bytes, "
            f"obtido {actual_size} bytes ({actual_size / expected_size * 100:.1f}%)"
        )

    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe",
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0 or stderr.strip():
            raise ValueError(f"ffprobe detectou corrupção: {stderr.decode(errors='ignore').strip()}")
        logger.info(f"✅ ffprobe: arquivo íntegro — {os.path.basename(path)}")
    except FileNotFoundError:
        logger.warning("⚠️ ffprobe não encontrado no PATH — validação de container ignorada.")


async def fast_download(
    client: Any,
    msg: Any,
    file: Any,
    target_path: str,
    status_msg: Any,
    progress_callback=None,
) -> str:
    """Realiza o download paralelo com workers assíncronos e retry por chunk."""
    file_size = file.size
    if file_size < SMALL_FILE_THRESHOLD_BYTES:
        return await client.download_media(msg, target_path, progress_callback=progress_callback)

    await asyncio.to_thread(_preallocate_file, target_path, file_size)
    logger.info(f"Iniciando Fast Download: {file_size / 1024 / 1024:.2f} MB com {WORKERS} workers.")

    queue: asyncio.Queue[int] = asyncio.Queue()
    write_lock = asyncio.Lock()

    for offset in range(0, file_size, CHUNK_SIZE_BYTES):
        queue.put_nowait(offset)

    downloaded_bytes = 0

    async def worker(worker_id: int) -> None:
        nonlocal downloaded_bytes

        while not queue.empty():
            offset = await queue.get()
            limit = min(CHUNK_SIZE_BYTES, file_size - offset)

            for attempt in range(MAX_CHUNK_RETRIES):
                chunk_buffer = io.BytesIO()
                bytes_in_chunk = 0
                try:
                    async for chunk in client.iter_download(
                        file,
                        offset=offset,
                        limit=limit,
                        chunk_size=None,
                        request_size=REQUEST_SIZE_BYTES,
                    ):
                        chunk_buffer.write(chunk)
                        chunk_len = len(chunk)
                        bytes_in_chunk += chunk_len
                        downloaded_bytes += chunk_len

                        if progress_callback:
                            await progress_callback(downloaded_bytes, file_size)

                        if bytes_in_chunk >= limit:
                            break

                    async with write_lock:
                        async with aiofiles.open(target_path, "r+b") as f:
                            await f.seek(offset)
                            await f.write(chunk_buffer.getvalue())

                    chunk_buffer.close()
                    break

                except Exception as e:
                    chunk_buffer.close()
                    # Reverte contagem parcial para evitar progresso > 100% em retries
                    downloaded_bytes = max(0, downloaded_bytes - bytes_in_chunk)
                    if attempt < MAX_CHUNK_RETRIES - 1:
                        wait = 5 * (attempt + 1)
                        logger.warning(
                            f"⚠️ Worker {worker_id} timeout no offset {offset} "
                            f"(tentativa {attempt + 1}/{MAX_CHUNK_RETRIES}). Aguardando {wait}s..."
                        )
                        await asyncio.sleep(wait)
                    else:
                        logger.error(f"❌ Worker {worker_id} falhou definitivamente no offset {offset}: {e}")
                        queue.task_done()
                        raise

            queue.task_done()

    tasks = [asyncio.create_task(worker(i)) for i in range(WORKERS)]
    await queue.join()

    for task in tasks:
        if not task.cancelled() and task.exception():
            raise task.exception()

    return target_path


def _jellyfin_folder(name: str, year: Optional[str] = None, tmdb_id: Optional[int] = None) -> str:
    """Monta nome de pasta no formato que o Jellyfin reconhece automaticamente."""
    folder = name
    if year and f"({year})" not in folder:
        folder = f"{folder} ({year})"
    if tmdb_id:
        folder = f"{folder} {{tmdb-{tmdb_id}}}"
    return folder


def _write_info_txt(target_dir: str, info: dict) -> None:
    """Cria info.txt com metadados junto ao arquivo baixado."""
    if not info.get("synopsis") and not info.get("genres"):
        return
    try:
        type_label = {"movie": "FILME", "serie": "SÉRIE"}.get(info.get("type", ""), "OUTRO")
        lines = [f"Nome: {info.get('name', '')}", f"Tipo: {type_label}"]
        if info.get("year"):
            lines.append(f"Ano: {info['year']}")
        if info.get("genres"):
            lines.append(f"Gêneros: {info['genres']}")
        if info.get("synopsis"):
            lines.append(f"\nSinopse:\n{info['synopsis']}")

        info_path = os.path.join(target_dir, "info.txt")
        with open(info_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        logger.info(f"📝 info.txt criado: {info_path}")
    except Exception as e:
        logger.warning(f"⚠️ Não foi possível criar info.txt: {e}")


def build_final_path(info: dict, file_name: str) -> tuple[str, str, str]:
    """
    Retorna (target_dir, final_file_path, final_name) com base no tipo de mídia.
    Consulta o catálogo (library.db) para reutilizar pastas já existentes na biblioteca.
    """
    tmdb_id = info.get("tmdb_id")
    year = info.get("year")
    name = info["name"]
    ext = os.path.splitext(file_name)[1] or ".mp4"

    existing_item = library_repo.find_best_match(info)

    if info["type"] == "movie":
        if existing_item:
            target_dir = existing_item["folder_path"]
        else:
            folder = _jellyfin_folder(name, year, tmdb_id)
            target_dir = os.path.join(DOWNLOAD_DIR, "Filmes", folder)
        final_name = sanitize_filename(f"{name}{ext}")
    elif info["type"] == "serie":
        season = info.get("season", 1)
        if existing_item:
            base_show_dir = existing_item["folder_path"]
        else:
            show_folder = _jellyfin_folder(name, year, tmdb_id)
            base_show_dir = os.path.join(DOWNLOAD_DIR, "Series", show_folder)
        target_dir = os.path.join(base_show_dir, f"Season {season:02d}")
        ep_str = info.get("episode", "Episodio")
        final_name = sanitize_filename(f"{name} - {ep_str}{ext}")
    else:
        target_dir = existing_item["folder_path"] if existing_item else os.path.join(DOWNLOAD_DIR, "Outros", name)
        final_name = sanitize_filename(f"{name}{ext}")

    return target_dir, os.path.join(target_dir, final_name), final_name


async def move_video_to_library(
    video_path: str,
    info: dict,
    status_msg: Any,
    subtitle_paths: Optional[list[str]] = None,
) -> str:
    """Move um vídeo (e legendas associadas) para a estrutura de biblioteca correta."""
    file_name = os.path.basename(video_path)
    target_dir, final_file_path, final_name = build_final_path(info, file_name)

    video_size = os.path.getsize(video_path) if os.path.isfile(video_path) else 0
    resolved_dir, switched, notice = select_disk_for_path(target_dir, video_size)
    if switched:
        target_dir = resolved_dir
        final_file_path = os.path.join(target_dir, final_name)
        await safe_edit(status_msg, notice)

    os.makedirs(target_dir, exist_ok=True)

    if os.path.exists(final_file_path):
        logger.warning(f"⚠️ Arquivo já existe: {final_file_path}")
        await safe_edit(status_msg, f"⚠️ Arquivo já existe: `{final_name}`")
        return final_file_path

    await safe_edit(status_msg, f"📦 Movendo para a biblioteca...\n`{final_name}`")
    try:
        await asyncio.to_thread(shutil.move, video_path, final_file_path)
    except Exception:
        if os.path.exists(final_file_path):
            try:
                os.remove(final_file_path)
            except OSError:
                pass
        raise

    if subtitle_paths:
        video_stem = os.path.splitext(final_name)[0]
        for idx, sub_path in enumerate(subtitle_paths):
            if not os.path.isfile(sub_path):
                continue
            sub_ext = os.path.splitext(sub_path)[1].lower()
            suffix = "" if idx == 0 else f".{idx}"
            sub_dest = os.path.join(target_dir, sanitize_filename(f"{video_stem}{suffix}{sub_ext}"))
            if not os.path.exists(sub_dest):
                await asyncio.to_thread(shutil.move, sub_path, sub_dest)
                logger.info(f"💬 Legenda movida: {sub_dest}")

    _write_info_txt(target_dir, info)
    library_repo.register_downloaded_file(final_file_path, info)

    logger.info(f"✅ Vídeo movido para biblioteca: {final_file_path}")
    return final_file_path


async def perform_download(
    status_msg: Any,
    original_msg: Any,
    info: dict,
    archive_dest_dir: Optional[str] = None,
) -> None:
    """Orquestra staging no SSD, download paralelo, validação e movimentação final."""
    file_name = extract_filename(original_msg, default="video_sem_nome.mp4")
    file_size = original_msg.media.document.size
    is_archive_mode = archive_dest_dir is not None
    failover_notice = ""

    if is_archive_mode:
        target_dir = archive_dest_dir
        os.makedirs(target_dir, exist_ok=True)
        final_file_path = os.path.join(target_dir, sanitize_filename(file_name))
        final_name = os.path.basename(final_file_path)
    else:
        target_dir, final_file_path, final_name = build_final_path(info, file_name)
        resolved_dir, switched, notice = select_disk_for_path(target_dir, file_size)
        if switched:
            target_dir = resolved_dir
            final_file_path = os.path.join(target_dir, final_name)
            failover_notice = f"\n{notice}"
        os.makedirs(target_dir, exist_ok=True)

    if os.path.exists(final_file_path):
        await safe_edit(status_msg, f"⚠️ Arquivo já existe: `{final_name}`")
        return

    temp_dir = os.getenv("TEMP") or "/tmp"
    ensure_temp_space(temp_dir, file_size)
    temp_file_path = os.path.join(temp_dir, f"telegram_down_{int(time.time() * 1000)}_{final_name}")
    await safe_edit(status_msg, f"⬇️ Baixando no SSD: `{final_name}`\n📂 Temp: `{temp_dir}`{failover_notice}")
    start_time = time.monotonic()
    last_update = 0.0

    async def progress(current: int, total: int) -> None:
        nonlocal last_update
        now = time.monotonic()

        percent = min(int(current * 100 / total), 100) if total > 0 else 0
        elapsed = now - start_time
        speed_kb = current / elapsed / 1024 if elapsed > 0 else 0.0
        etr = format_time((total - current) / (speed_kb * 1024)) if speed_kb > 0 else "--:--"

        current_download_progress.update(percent, speed_kb, etr)

        if now - last_update < PROGRESS_UPDATE_INTERVAL_SEC:
            return
        last_update = now

        await safe_edit(
            status_msg,
            f"⬇️ Baixando `{final_name}`\n"
            f"🚀 SSD Turbo: {percent}% | {format_speed(speed_kb)} | ⏳ {etr}",
        )

    try:
        await fast_download(
            original_msg.client,
            original_msg,
            original_msg.media.document,
            temp_file_path,
            status_msg,
            progress_callback=progress,
        )

        if is_archive_mode:
            await safe_edit(status_msg, f"📦 Parte baixada: `{final_name}`")
            await asyncio.to_thread(shutil.move, temp_file_path, final_file_path)
            logger.info(f"📦 Parte archive salva em: {final_file_path}")
        else:
            await safe_edit(status_msg, "🔍 Validando arquivo...")
            await _validate_file(temp_file_path, file_size)

            await safe_edit(status_msg, f"📦 Movendo para o HDD...\nDe: SSD\nPara: `{target_dir}`")
            try:
                await asyncio.to_thread(shutil.move, temp_file_path, final_file_path)
            except Exception:
                if os.path.exists(final_file_path):
                    try:
                        os.remove(final_file_path)
                    except OSError:
                        pass
                raise

            _write_info_txt(target_dir, info)
            library_repo.register_downloaded_file(final_file_path, info)
            await safe_edit(status_msg, f"✅ Concluído: `{final_name}`")
            logger.info(f"Download finalizado e movido para: {final_file_path}")

    except Exception as e:
        logger.error(f"Erro no download: {e}", exc_info=True)
        if os.path.exists(temp_file_path):
            try:
                os.remove(temp_file_path)
            except Exception:
                pass
        await safe_edit(status_msg, f"❌ Erro: {e}")
        raise
    finally:
        current_download_progress.reset()

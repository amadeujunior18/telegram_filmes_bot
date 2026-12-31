import asyncio
from dataclasses import dataclass
import io
import logging
import os
import time
from typing import Any, Optional

import aiofiles

from config.settings import DOWNLOAD_DIR, TEMP_DIR, WORKERS
from models.types import MediaInfo
from services.disk_manager import ensure_temp_space, select_disk_for_path
from services.library_manager import library_repo
from services.media_organizer import (
    build_final_path as _build_final_path,
    move_video_to_library,
    write_info_txt,
)
from utils.path_tools import safe_move_async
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


def build_final_path(info: MediaInfo, file_name: str) -> tuple[str, str, str]:
    """Re-export retrocompatível delegando para services/media_organizer.py."""
    return _build_final_path(info, file_name, download_dir=DOWNLOAD_DIR)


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
    """
    Realiza o download paralelo com workers assíncronos e retry por chunk.
    Usa `cancel_event` + `asyncio.gather` para falhar rapidamente sem deadlock.
    """
    file_size = file.size
    if file_size < SMALL_FILE_THRESHOLD_BYTES:
        return await client.download_media(msg, target_path, progress_callback=progress_callback)

    await asyncio.to_thread(_preallocate_file, target_path, file_size)
    logger.info(f"Iniciando Fast Download: {file_size / 1024 / 1024:.2f} MB com {WORKERS} workers.")

    offsets: asyncio.Queue[int] = asyncio.Queue()
    for offset in range(0, file_size, CHUNK_SIZE_BYTES):
        offsets.put_nowait(offset)

    write_lock = asyncio.Lock()
    cancel_event = asyncio.Event()
    downloaded_bytes = 0

    async def worker(worker_id: int) -> None:
        nonlocal downloaded_bytes

        while not cancel_event.is_set():
            try:
                offset = offsets.get_nowait()
            except asyncio.QueueEmpty:
                return

            limit = min(CHUNK_SIZE_BYTES, file_size - offset)

            for attempt in range(MAX_CHUNK_RETRIES):
                if cancel_event.is_set():
                    return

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
                        if cancel_event.is_set():
                            return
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
                    break

                except Exception as e:
                    downloaded_bytes = max(0, downloaded_bytes - bytes_in_chunk)
                    if attempt < MAX_CHUNK_RETRIES - 1 and not cancel_event.is_set():
                        wait = 5 * (attempt + 1)
                        logger.warning(
                            f"⚠️ Worker {worker_id} timeout no offset {offset} "
                            f"(tentativa {attempt + 1}/{MAX_CHUNK_RETRIES}). Aguardando {wait}s..."
                        )
                        await asyncio.sleep(wait)
                    else:
                        logger.error(f"❌ Worker {worker_id} falhou definitivamente no offset {offset}: {e}")
                        cancel_event.set()
                        raise
                finally:
                    chunk_buffer.close()

    tasks = [asyncio.create_task(worker(i)) for i in range(WORKERS)]
    await asyncio.gather(*tasks)
    return target_path


async def perform_download(
    status_msg: Any,
    original_msg: Any,
    info: MediaInfo,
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

    ensure_temp_space(TEMP_DIR, file_size)
    temp_file_path = os.path.join(TEMP_DIR, f"telegram_down_{int(time.time() * 1000)}_{final_name}")
    await safe_edit(status_msg, f"⬇️ Baixando no SSD: `{final_name}`\n📂 Temp: `{TEMP_DIR}`{failover_notice}")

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
            await safe_move_async(temp_file_path, final_file_path)
            logger.info(f"📦 Parte archive salva em: {final_file_path}")
        else:
            await safe_edit(status_msg, "🔍 Validando arquivo...")
            await _validate_file(temp_file_path, file_size)

            await safe_edit(status_msg, f"📦 Movendo para o HDD...\nDe: SSD\nPara: `{target_dir}`")
            await safe_move_async(temp_file_path, final_file_path)

            write_info_txt(target_dir, info)
            library_repo.register_downloaded_file(final_file_path, info)
            await safe_edit(status_msg, f"✅ Concluído: `{final_name}`")
            logger.info(f"Download finalizado e movido para: {final_file_path}")

    except Exception as e:
        logger.error(f"Erro no download: {e}", exc_info=True)
        if os.path.exists(temp_file_path):
            try:
                os.remove(temp_file_path)
            except OSError:
                pass
        await safe_edit(status_msg, f"❌ Erro: {e}")
        raise
    finally:
        current_download_progress.reset()


__all__ = [
    "DownloadProgress",
    "build_final_path",
    "current_download_progress",
    "fast_download",
    "move_video_to_library",
    "perform_download",
]

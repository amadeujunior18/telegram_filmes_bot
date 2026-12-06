import asyncio
import logging
import os
from pathlib import Path
import shutil
import time
from typing import Any

from config.session import client
from config.settings import ENABLE_TMDB, TMDB_API_KEY
from services.archive_handler import (
    ExtractionError,
    IncompleteArchiveError,
    find_subtitles_in_dir,
    get_temp_group_dir,
    try_extract,
)
from services.disk_manager import InsufficientDiskSpaceError
from services.downloader import move_video_to_library, perform_download
from services.library_manager import library_repo
from services.metadata_fetcher import enrich_media_info
from services.parser import parse_filename
from services.queue_manager import QueueRepository, QueueStatus, queue_repo
from services.transcoder import get_video_info, is_4k, transcode_to_1080p
from utils.telegram_helpers import safe_edit

logger = logging.getLogger("ZumbiBot")

MAX_RETRIES = 3
POLL_INTERVAL_SECONDS = 5
POST_TASK_DELAY_SECONDS = 2
RETRY_BASE_DELAY_SECONDS = 30
TRANSCODE_STATUS_INTERVAL_SECONDS = 5


class DownloadWorker:
    """Consome a fila de downloads sequencialmente com suporte a archives e transcode 4K."""

    def __init__(self, telegram_client: Any, repository: QueueRepository):
        self.client = telegram_client
        self.repo = repository

    async def run(self) -> None:
        logger.info("🚀 Worker de Download Iniciado (Modo Sequencial)")

        while True:
            task = self.repo.get_next_pending()
            if not task:
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
                continue

            await self._process_task(task)
            await asyncio.sleep(POST_TASK_DELAY_SECONDS)

    async def _process_task(self, task: dict) -> None:
        queue_id = task["id"]
        chat_id = task["chat_id"]
        message_id = task["message_id"]
        info = task["info"]
        is_archive = task.get("is_archive", False)
        archive_type = task.get("archive_type")
        group_id = task.get("group_id")

        if (
            not is_archive
            and ENABLE_TMDB
            and TMDB_API_KEY
            and info.get("type") in ("movie", "unknown")
            and not info.get("tmdb_id")
        ):
            if await enrich_media_info(info, api_key=TMDB_API_KEY):
                self.repo.update_info(queue_id, info)
                logger.info(f"🔄 Info enriquecido no worker: {info['name']}")

        logger.info(f"⚡ Iniciando download da fila: {info['name']} (ID: {queue_id})")
        self.repo.update_status(queue_id, QueueStatus.DOWNLOADING)

        try:
            msg = await self.client.get_messages(chat_id, ids=message_id)
            if not msg or not msg.media:
                logger.error(f"❌ Mensagem {message_id} não encontrada ou sem mídia.")
                await self._handle_failure(
                    queue_id, chat_id, info, "Arquivo não encontrado ou já deletado."
                )
                return

            if is_archive and group_id:
                await self._download_archive_part(
                    queue_id, chat_id, message_id, msg, info, group_id, archive_type
                )
            else:
                await self._download_video(queue_id, chat_id, message_id, msg, info)

        except InsufficientDiskSpaceError as e:
            logger.error(f"💾 Sem espaço em disco (Fila ID: {queue_id}): {e}")
            self.repo.update_status(queue_id, QueueStatus.FAILED)
            try:
                await self.client.send_message(
                    chat_id,
                    f"🚨 **Download cancelado — Disco cheio!**\n"
                    f"📌 `{info.get('name', 'Desconhecido')}` (Fila ID: `{queue_id}`)\n\n"
                    f"{e}",
                )
            except Exception:
                pass
        except Exception as e:
            logger.error(f"❌ Erro no worker (Fila ID: {queue_id}): {e}", exc_info=True)
            await self._handle_failure(queue_id, chat_id, info, str(e))

    async def _download_video(
        self, queue_id: int, chat_id: int, message_id: int, msg: Any, info: dict
    ) -> None:
        status_msg = await self.client.send_message(
            chat_id,
            f"📂 Iniciando download sequencial da fila...\n"
            f"📌 `{info['name']}`\n"
            f"🔢 Fila ID: {queue_id}",
            reply_to=message_id,
        )
        await perform_download(status_msg, msg, info)
        self.repo.update_status(queue_id, QueueStatus.COMPLETED)
        logger.info(f"✅ Download {queue_id} concluído com sucesso.")

    async def _download_archive_part(
        self,
        queue_id: int,
        chat_id: int,
        message_id: int,
        msg: Any,
        info: dict,
        group_id: str,
        archive_type: str,
    ) -> None:
        archive_dest = get_temp_group_dir(group_id)
        os.makedirs(archive_dest, exist_ok=True)

        status_msg = await self.client.send_message(
            chat_id,
            f"📦 Baixando parte do arquivo compactado...\n"
            f"📌 `{info['name']}`\n"
            f"🔢 Fila ID: {queue_id}",
            reply_to=message_id,
        )
        await perform_download(status_msg, msg, info, archive_dest_dir=archive_dest)
        self.repo.update_status(queue_id, QueueStatus.COMPLETED)
        logger.info(f"✅ Parte archive {queue_id} baixada.")

        if self.repo.all_parts_downloaded(group_id):
            logger.info(f"🗜️ Todas as partes do grupo {group_id[:8]} baixadas. Iniciando extração...")
            await self._process_archive_group(group_id, archive_type, info, status_msg)
        else:
            await safe_edit(
                status_msg,
                f"✅ Parte baixada!\n📌 `{info['name']}`\n"
                f"_Aguardando demais partes do grupo..._",
            )

    async def _process_archive_group(
        self, group_id: str, archive_type: str, base_info: dict, status_msg: Any
    ) -> None:
        try:
            await safe_edit(status_msg, "📦 Extraindo arquivo compactado...")
            video_files = await try_extract(group_id, archive_type, status_msg)
        except IncompleteArchiveError as e:
            logger.info(f"⏳ Grupo {group_id[:8]} aguardando demais partes: {e}")
            await safe_edit(
                status_msg,
                f"⏳ **Parte baixada!** Aguardando as demais partes do arquivo compactado...\n"
                f"📌 `{base_info.get('name', 'Archive')}`",
            )
            return
        except ExtractionError as e:
            logger.error(f"❌ Extração falhou para grupo {group_id[:8]}: {e}")
            await safe_edit(status_msg, f"❌ Erro na extração: {e}")
            return

        extract_dir = os.path.join(get_temp_group_dir(group_id), "extracted")
        all_subtitles = find_subtitles_in_dir(extract_dir)

        for video_path in video_files:
            matched_subs = self._match_subtitles_for_video(video_path, all_subtitles, len(video_files))
            await self._process_extracted_video(video_path, base_info, status_msg, matched_subs)

        group_dir = get_temp_group_dir(group_id)
        await asyncio.to_thread(shutil.rmtree, group_dir, True)
        logger.info(f"🧹 Pasta temporária do grupo removida: {group_dir}")

    @staticmethod
    def _match_subtitles_for_video(
        video_path: str, all_subtitles: list[str], total_videos: int
    ) -> list[str]:
        if not all_subtitles:
            return []
        if total_videos == 1:
            return all_subtitles
        video_stem = Path(video_path).stem.lower()
        video_dir = os.path.dirname(video_path)
        return [
            sub for sub in all_subtitles
            if os.path.dirname(sub) == video_dir and Path(sub).stem.lower().startswith(video_stem)
        ]

    async def _process_extracted_video(
        self,
        video_path: str,
        base_info: dict,
        status_msg: Any,
        subtitle_paths: list[str] | None = None,
    ) -> None:
        basename = os.path.basename(video_path)
        logger.info(f"🎬 Processando vídeo extraído: {basename}")

        info = parse_filename(basename, "")
        if info.get("type") == "unknown" or not info.get("name"):
            info["name"] = base_info.get("name", info.get("name", "Desconhecido"))
            info["type"] = base_info.get("type", "unknown")

        if ENABLE_TMDB and TMDB_API_KEY and info.get("type") in ("movie", "unknown"):
            await enrich_media_info(
                info,
                api_key=TMDB_API_KEY,
                fallback_query=base_info.get("name", ""),
                status_msg=status_msg,
            )

        # Verifica se o vídeo extraído já existe na biblioteca antes de transcodificar/mover
        if info.get("type") != "unknown":
            existing = library_repo.find_existing_file(info)
            if existing:
                logger.info(f"⏭️ Vídeo extraído já existe na biblioteca: {existing['file_path']}")
                await safe_edit(
                    status_msg,
                    f"✅ **Já existe na biblioteca!**\n"
                    f"📌 `{existing['title']}`\n"
                    f"📂 `{existing['file_path']}`",
                )
                return

        video_path = await self._transcode_if_4k(video_path, info, status_msg)

        try:
            final_path = await move_video_to_library(
                video_path, info, status_msg, subtitle_paths=subtitle_paths
            )
            size_gb = os.path.getsize(final_path) / (1024 ** 3)
            await safe_edit(
                status_msg,
                f"✅ **Concluído!**\n"
                f"📌 `{info['name']}`\n"
                f"📂 `{os.path.relpath(final_path)}`\n"
                f"💾 {size_gb:.2f} GB",
            )
        except Exception as e:
            logger.error(f"❌ Falha ao mover para biblioteca: {e}", exc_info=True)
            await safe_edit(status_msg, f"❌ Erro ao mover arquivo: {e}")

    async def _transcode_if_4k(self, video_path: str, info: dict, status_msg: Any) -> str:
        basename = os.path.basename(video_path)
        try:
            vid_info = await get_video_info(video_path)
            if not is_4k(vid_info["width"], vid_info["height"]):
                return video_path

            logger.info(
                f"🎬 4K detectado ({vid_info['width']}x{vid_info['height']}). Transcodificando..."
            )
            p = Path(video_path)
            out_path = str(p.parent / f"{p.stem}_1080p{p.suffix}")
            last_update = 0.0

            async def _tc_progress(percent: int, fps: float, eta: str) -> None:
                nonlocal last_update
                now = time.monotonic()
                if now - last_update < TRANSCODE_STATUS_INTERVAL_SECONDS:
                    return
                last_update = now
                fps_str = f"{fps:.0f} fps" if fps > 0 else ""
                await safe_edit(
                    status_msg,
                    f"🎬 Transcodificando para 1080p H.265\n"
                    f"📌 `{info['name']}`\n"
                    f"⏩ {percent}% | {fps_str} | ⏳ {eta}",
                )

            await transcode_to_1080p(video_path, out_path, progress_callback=_tc_progress)
            os.remove(video_path)
            logger.info(f"✅ Transcodificação concluída: {os.path.basename(out_path)}")
            return out_path
        except Exception as e:
            logger.warning(f"⚠️ Transcodificação falhou para {basename}: {e}. Continuando sem transcodificar.")
            return video_path

    async def _handle_failure(self, queue_id: int, chat_id: int, info: dict, reason: str) -> None:
        retries = self.repo.get_retry_count(queue_id)

        if retries < MAX_RETRIES:
            self.repo.increment_retries(queue_id)
            wait = RETRY_BASE_DELAY_SECONDS * (retries + 1)
            logger.warning(
                f"⚠️ Tentativa {retries + 1}/{MAX_RETRIES} falhou. "
                f"Reagendando em {wait}s. (ID: {queue_id})"
            )
            await asyncio.sleep(wait)
            self.repo.update_status(queue_id, QueueStatus.PENDING)
            return

        self.repo.update_status(queue_id, QueueStatus.FAILED)
        logger.error(f"❌ Download {queue_id} falhou após {MAX_RETRIES} tentativas.")
        try:
            await self.client.send_message(
                chat_id,
                f"❌ **Falha no download após {MAX_RETRIES} tentativas.**\n"
                f"📌 `{info.get('name', 'Desconhecido')}`\n"
                f"🔢 Fila ID: `{queue_id}`\n"
                f"_Motivo: {reason}_",
            )
        except Exception:
            pass


async def download_worker() -> None:
    """Ponto de entrada assíncrono do worker da fila."""
    await DownloadWorker(client, queue_repo).run()

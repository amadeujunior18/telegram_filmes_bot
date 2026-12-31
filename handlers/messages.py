import asyncio
import logging
from typing import Any, Optional

from telethon import events

from config.session import client
from config.settings import CHAT_ID, ENABLE_TMDB, TMDB_API_KEY
from models.types import MediaInfo, MediaType
from services.archive_handler import get_group_id, is_archive_file
from services.disk_manager import format_disks_report
from services.downloader import current_download_progress
from services.library_manager import library_repo
from services.library_scanner import scan_library
from services.metadata_fetcher import enrich_media_info
from services.parser import parse_filename
from services.queue_manager import add_to_queue, get_full_queue
from utils.formatters import format_queue_status, format_scan_summary
from utils.telegram_helpers import extract_filename, safe_edit

logger = logging.getLogger("ZumbiBot")

MANUAL_OVERRIDE_COMMANDS = frozenset({"filme", "serie", "série", "outros"})


async def _handle_archive_message(event: Any, file_name: str, arch_type: str, arch_base: str) -> None:
    group_id = get_group_id(event.chat_id, arch_base)
    info = parse_filename(arch_base, event.message.message)
    queue_id = add_to_queue(
        event.chat_id,
        event.id,
        info,
        group_id=group_id,
        is_archive=True,
        archive_type=arch_type,
    )
    await event.reply(
        f"📦 **Parte de arquivo compactado detectada!**\n"
        f"📄 Arquivo: `{file_name}`\n"
        f"🗜️ Tipo: `{arch_type.upper()}`\n"
        f"🔗 Grupo: `{group_id[:8]}...`\n"
        f"🔢 ID na fila: `{queue_id}`\n"
        f"_Aguardando todas as partes para extrair..._"
    )


async def _resolve_media_info(
    event: Any,
    file_name: str,
    raw_caption: str,
) -> tuple[MediaInfo, Optional[Any]]:
    info: MediaInfo = parse_filename(file_name, event.message.message)
    status_msg = None

    if ENABLE_TMDB and info["type"] in (MediaType.MOVIE, MediaType.UNKNOWN):
        status_msg = await event.reply("🔍 Analisando mídia e consultando banco de dados...")
        fallback_caption = raw_caption if raw_caption != "(Sem legenda)" else ""
        enriched = await enrich_media_info(
            info,
            api_key=TMDB_API_KEY,
            client=client,
            fallback_query=fallback_caption,
            status_msg=status_msg,
        )
        if enriched:
            logger.info(f"Refinado com Sucesso: {info['name']}")

    return info, status_msg


async def _notify_if_duplicate(event: Any, info: MediaInfo, status_msg: Optional[Any]) -> bool:
    if info["type"] == MediaType.UNKNOWN:
        return False

    existing = await asyncio.to_thread(library_repo.find_existing_file, info)
    if not existing:
        return False

    ep_label = f" ({info['episode']})" if info.get("episode") else ""
    msg_exists = (
        f"✅ **Já existe na biblioteca!**\n"
        f"📌 `{existing['title']}{ep_label}`\n"
        f"📂 `{existing['file_path']}`\n\n"
        f"_Download ignorado para evitar duplicação._"
    )
    logger.info(f"⏭️ Mídia já existente na biblioteca: {existing['file_path']}")
    if status_msg:
        await safe_edit(status_msg, msg_exists)
    else:
        await event.reply(msg_exists)
    return True


async def _enqueue_or_prompt(
    event: Any,
    file_name: str,
    info: MediaInfo,
    status_msg: Optional[Any],
) -> None:
    if info["type"] != MediaType.UNKNOWN:
        queue_id = add_to_queue(event.chat_id, event.id, info)
        message = (
            f"📝 **Adicionado à Fila de Download!**\n"
            f"📌 Nome: `{info['name']}`\n"
            f"🔢 Posição/ID: `{queue_id}`\n\n"
            f"_O download começará automaticamente assim que a fila estiver livre._"
        )
    else:
        message = (
            f"**Arquivo Detectado:** `{file_name}`\n"
            f"❓ Não consegui identificar se é Filme ou Série mesmo após consulta externa.\n"
            f"Responda com **Filme**, **Série** ou **Outros**."
        )

    if status_msg:
        await safe_edit(status_msg, message)
    else:
        await event.reply(message)


def register_handlers() -> None:
    """Registra os manipuladores de eventos do Telethon."""

    @client.on(events.NewMessage(pattern=r"(?i)^/fila(?:\s|$)"))
    async def queue_status_handler(event):
        if event.chat_id != CHAT_ID:
            return
        downloading, pending = get_full_queue()
        await event.reply(format_queue_status(downloading, pending, current_download_progress))

    @client.on(events.NewMessage(pattern=r"(?i)^/scan(?:\s|$)"))
    async def scan_library_handler(event):
        if event.chat_id != CHAT_ID:
            return
        status_msg = await event.reply("🔍 Iniciando scan da biblioteca...")
        result = await scan_library(status_msg=status_msg)
        await safe_edit(status_msg, format_scan_summary(result))

    @client.on(events.NewMessage(pattern=r"(?i)^/discos(?:\s|$)"))
    async def disks_status_handler(event):
        if event.chat_id != CHAT_ID:
            return
        await event.reply(format_disks_report())

    @client.on(events.NewMessage())
    async def file_handler(event):
        if event.chat_id != CHAT_ID:
            return
        if event.text and event.text.lower().strip() in MANUAL_OVERRIDE_COMMANDS:
            return
        if not (event.video or event.document):
            return

        raw_caption = event.message.message or "(Sem legenda)"
        logger.info("--- NOVA MÍDIA RECEBIDA ---")
        logger.info(f"ID Mensagem: {event.id}")
        logger.info(f"Legenda Original: '{raw_caption}'")

        file_name = extract_filename(event, default="arquivo_desconhecido.mp4")
        logger.info(f"Arquivo Original: '{file_name}'")

        is_arch, arch_type, arch_base = is_archive_file(file_name)
        if is_arch:
            await _handle_archive_message(event, file_name, arch_type, arch_base)
            return

        info, status_msg = await _resolve_media_info(event, file_name, raw_caption)
        logger.info(f"Resultado Final da Detecção: {info}")
        logger.info("---------------------------")

        if await _notify_if_duplicate(event, info, status_msg):
            return

        await _enqueue_or_prompt(event, file_name, info, status_msg)

    @client.on(events.NewMessage(chats=[CHAT_ID]))
    async def command_handler(event):
        text = event.raw_text.lower().strip()
        if text not in MANUAL_OVERRIDE_COMMANDS:
            return

        reply_msg = await event.get_reply_message()
        if not reply_msg or not reply_msg.out:
            return

        original_file_msg = await reply_msg.get_reply_message()
        if not original_file_msg:
            return

        file_name = extract_filename(original_file_msg, default="arquivo.mp4")
        info = parse_filename(file_name, original_file_msg.message)

        if text == "filme":
            info["type"] = MediaType.MOVIE
        elif text in ("serie", "série"):
            info["type"] = MediaType.SERIE
            if "season" not in info:
                info.update({"season": 1, "episode": "Extra"})
        else:
            info["type"] = MediaType.UNKNOWN

        queue_id = add_to_queue(event.chat_id, original_file_msg.id, info)
        await event.reply(f"👍 Entendido! Adicionado à fila como {info['type']} (ID: {queue_id}).")

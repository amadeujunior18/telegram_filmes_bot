import logging

from telethon import events

from config.session import client
from config.settings import CHAT_ID, ENABLE_TMDB, TMDB_API_KEY
from services.archive_handler import get_group_id, is_archive_file
from services.disk_manager import format_disks_report
from services.downloader import current_download_progress
from services.library_manager import library_repo
from services.library_scanner import format_scan_summary, scan_library
from services.metadata_fetcher import enrich_media_info
from services.parser import parse_filename
from services.queue_manager import add_to_queue, get_full_queue
from utils.telegram_helpers import extract_filename, safe_edit
from utils.text_tools import format_speed

logger = logging.getLogger("ZumbiBot")

MANUAL_OVERRIDE_COMMANDS = frozenset({"filme", "serie", "série", "outros"})


def _format_queue_item(info: dict) -> str:
    name = info.get("name", "Desconhecido")
    if info.get("type") == "serie" and info.get("episode"):
        if info["episode"] not in name:
            return f"{name} {info['episode']}"
    elif info.get("type") == "movie" and info.get("year"):
        year_str = f"({info['year']})"
        if year_str not in name:
            return f"{name} {year_str}"
    return name


def _build_queue_status_text(downloading: list[dict], pending: list[dict]) -> str:
    lines = ["📊 **Estado Atual da Fila**\n"]

    if downloading:
        lines.append("⚡ **Sendo baixado agora:**")
        for item in downloading:
            display_name = _format_queue_item(item["info"])
            if current_download_progress.active:
                speed_str = format_speed(current_download_progress.speed_kb)
                lines.append(
                    f"• `{display_name}`\n"
                    f"  └ ⏩ **{current_download_progress.percent}%** | 🚀 {speed_str} | "
                    f"⏳ {current_download_progress.etr} (ID: {item['id']})"
                )
            else:
                lines.append(f"• `{display_name}` (ID: {item['id']})")
    else:
        lines.append("💤 **Nenhum download em andamento.**")

    lines.append("\n⏳ **Próximos na fila (pendentes):**")
    if pending:
        for item in pending:
            lines.append(f"• `{_format_queue_item(item['info'])}` (ID: {item['id']})")
        if len(pending) >= 10:
            lines.append("\n_...e outros itens aguardando._")
    else:
        lines.append("_Fila vazia._")

    return "\n".join(lines)


def register_handlers() -> None:
    """Registra os manipuladores de eventos do Telethon."""

    @client.on(events.NewMessage(pattern="/fila"))
    async def queue_status_handler(event):
        if event.chat_id != CHAT_ID:
            return
        downloading, pending = get_full_queue()
        await event.reply(_build_queue_status_text(downloading, pending))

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

        # 1. Verifica se é parte de arquivo compactado
        is_arch, arch_type, arch_base = is_archive_file(file_name)
        if is_arch:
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
            return

        # 2. Classificação local via regex
        info = parse_filename(file_name, event.message.message)

        # 3. Enriquecimento externo (TMDb) para filmes e itens desconhecidos
        status_msg = None
        if ENABLE_TMDB and info["type"] in ("movie", "unknown"):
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

        logger.info(f"Resultado Final da Detecção: {info}")
        logger.info("---------------------------")

        # 4. Verifica se o filme ou episódio já existe na biblioteca
        if info["type"] != "unknown":
            existing = library_repo.find_existing_file(info)
            if existing:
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
                return

        # 5. Enfileiramento ou pedido de classificação manual
        if info["type"] != "unknown":
            queue_id = add_to_queue(event.chat_id, event.id, info)
            msg_queued = (
                f"📝 **Adicionado à Fila de Download!**\n"
                f"📌 Nome: `{info['name']}`\n"
                f"🔢 Posição/ID: `{queue_id}`\n\n"
                f"_O download começará automaticamente assim que a fila estiver livre._"
            )
            if status_msg:
                await safe_edit(status_msg, msg_queued)
            else:
                await event.reply(msg_queued)
        else:
            msg_fail = (
                f"**Arquivo Detectado:** `{file_name}`\n"
                f"❓ Não consegui identificar se é Filme ou Série mesmo após consulta externa.\n"
                f"Responda com **Filme**, **Série** ou **Outros**."
            )
            if status_msg:
                await safe_edit(status_msg, msg_fail)
            else:
                await event.reply(msg_fail)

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
            info["type"] = "movie"
        elif text in ("serie", "série"):
            info["type"] = "serie"
            if "season" not in info:
                info.update({"season": 1, "episode": "Extra"})
        else:
            info["type"] = "unknown"

        queue_id = add_to_queue(event.chat_id, original_file_msg.id, info)
        await event.reply(f"👍 Entendido! Adicionado à fila como {info['type']} (ID: {queue_id}).")

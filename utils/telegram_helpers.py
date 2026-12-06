from typing import Any, Optional


def extract_filename(msg: Any, default: str = "arquivo_desconhecido.mp4") -> str:
    """Extrai o nome do arquivo de uma mensagem/evento do Telethon."""
    file_name: Optional[str] = None

    if getattr(msg, "file", None):
        file_name = msg.file.name

    if not file_name:
        media = getattr(msg, "media", None)
        document = getattr(media, "document", None) if media else None
        if document:
            for attr in getattr(document, "attributes", ()):
                if hasattr(attr, "file_name"):
                    file_name = attr.file_name
                    break

    return file_name or default


async def safe_edit(status_msg: Any, text: str) -> None:
    """Edita uma mensagem de status ignorando falhas transitórias do Telegram."""
    if not status_msg:
        return
    try:
        await status_msg.edit(text)
    except Exception:
        pass

import logging
import os
from typing import Any, Optional

from config.settings import DOWNLOAD_DIR
from models.types import MediaInfo
from services.disk_manager import select_disk_for_path
from services.library_manager import library_repo
from utils.path_tools import safe_move_async
from utils.telegram_helpers import safe_edit
from utils.text_tools import sanitize_filename

logger = logging.getLogger("ZumbiBot")


def jellyfin_folder_name(
    name: str,
    year: Optional[str] = None,
    tmdb_id: Optional[int] = None,
) -> str:
    """Monta nome de pasta no formato reconhecido automaticamente pelo Jellyfin/Plex."""
    folder = name
    if year and f"({year})" not in folder:
        folder = f"{folder} ({year})"
    if tmdb_id:
        folder = f"{folder} {{tmdb-{tmdb_id}}}"
    return folder


def write_info_txt(target_dir: str, info: MediaInfo) -> None:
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


def build_final_path(
    info: MediaInfo,
    file_name: str,
    download_dir: Optional[str] = None,
) -> tuple[str, str, str]:
    """
    Retorna (target_dir, final_file_path, final_name) com base no tipo de mídia.
    Consulta o catálogo (library.db) para reutilizar pastas já existentes na biblioteca.
    """
    base_download_dir = download_dir or DOWNLOAD_DIR
    tmdb_id = info.get("tmdb_id")
    year = info.get("year")
    name = info["name"]
    ext = os.path.splitext(file_name)[1] or ".mp4"

    existing_item = library_repo.find_best_match(info)

    if info["type"] == "movie":
        if existing_item:
            target_dir = existing_item["folder_path"]
        else:
            folder = jellyfin_folder_name(name, year, tmdb_id)
            target_dir = os.path.join(base_download_dir, "Filmes", folder)
        final_name = sanitize_filename(f"{name}{ext}")
    elif info["type"] == "serie":
        season = info.get("season", 1)
        if existing_item:
            base_show_dir = existing_item["folder_path"]
        else:
            show_folder = jellyfin_folder_name(name, year, tmdb_id)
            base_show_dir = os.path.join(base_download_dir, "Series", show_folder)
        target_dir = os.path.join(base_show_dir, f"Season {season:02d}")
        ep_str = info.get("episode", "Episodio")
        final_name = sanitize_filename(f"{name} - {ep_str}{ext}")
    else:
        target_dir = (
            existing_item["folder_path"]
            if existing_item
            else os.path.join(base_download_dir, "Outros", name)
        )
        final_name = sanitize_filename(f"{name}{ext}")

    return target_dir, os.path.join(target_dir, final_name), final_name


async def move_video_to_library(
    video_path: str,
    info: MediaInfo,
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
    await safe_move_async(video_path, final_file_path)

    if subtitle_paths:
        video_stem = os.path.splitext(final_name)[0]
        for idx, sub_path in enumerate(subtitle_paths):
            if not os.path.isfile(sub_path):
                continue
            sub_ext = os.path.splitext(sub_path)[1].lower()
            suffix = "" if idx == 0 else f".{idx}"
            sub_dest = os.path.join(target_dir, sanitize_filename(f"{video_stem}{suffix}{sub_ext}"))
            if not os.path.exists(sub_dest):
                await safe_move_async(sub_path, sub_dest)
                logger.info(f"💬 Legenda movida: {sub_dest}")

    write_info_txt(target_dir, info)
    library_repo.register_downloaded_file(final_file_path, info)

    logger.info(f"✅ Vídeo movido para biblioteca: {final_file_path}")
    return final_file_path

import time
from typing import Any, Optional, Sequence

from utils.text_tools import format_speed

MAX_NEW_FILES_IN_MESSAGE = 15
GB = 1024 ** 3


def format_queue_item(info: dict) -> str:
    """Formata o nome de exibição de um item da fila (série com SxxExx ou filme com ano)."""
    name = info.get("name", "Desconhecido")
    if info.get("type") == "serie" and info.get("episode"):
        if info["episode"] not in name:
            return f"{name} {info['episode']}"
    elif info.get("type") == "movie" and info.get("year"):
        year_str = f"({info['year']})"
        if year_str not in name:
            return f"{name} {year_str}"
    return name


def format_queue_status(
    downloading: list[dict],
    pending: list[dict],
    progress: Any,
) -> str:
    """Formata o status atual da fila (/fila) para envio no Telegram."""
    lines = ["📊 **Estado Atual da Fila**\n"]

    if downloading:
        lines.append("⚡ **Sendo baixado agora:**")
        for item in downloading:
            display_name = format_queue_item(item["info"])
            if getattr(progress, "active", False):
                speed_str = format_speed(progress.speed_kb)
                lines.append(
                    f"• `{display_name}`\n"
                    f"  └ ⏩ **{progress.percent}%** | 🚀 {speed_str} | "
                    f"⏳ {progress.etr} (ID: {item['id']})"
                )
            else:
                lines.append(f"• `{display_name}` (ID: {item['id']})")
    else:
        lines.append("💤 **Nenhum download em andamento.**")

    lines.append("\n⏳ **Próximos na fila (pendentes):**")
    if pending:
        for item in pending:
            lines.append(f"• `{format_queue_item(item['info'])}` (ID: {item['id']})")
        if len(pending) >= 10:
            lines.append("\n_...e outros itens aguardando._")
    else:
        lines.append("_Fila vazia._")

    return "\n".join(lines)


def format_scan_live_progress(progress: Any) -> str:
    """Formata o progresso em tempo real durante o /scan."""
    elapsed = time.monotonic() - progress.started_at if progress.started_at else 0.0
    lines = [f"🔍 **Escaneando biblioteca...** (`{elapsed:.1f}s`)"]
    if progress.current_root:
        lines.append(f"📂 Disco: `{progress.current_root}`")
    if progress.current_folder:
        lines.append(f"📁 Pasta: `{progress.current_folder}`")
    lines.append(
        f"🎬 Filmes: **{progress.movies}** | 📺 Séries: **{progress.series}** | "
        f"🎞️ Arquivos: **{progress.files}** | 🆕 Novos: **{progress.new_files_count}**"
    )
    return "\n".join(lines)


def format_scan_summary(
    result: Any,
    header: str = "📚 **Scan da Biblioteca Concluído!**",
) -> str:
    """Formata o resumo final do scan da biblioteca para o Telegram."""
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


def format_disks_report_entries(
    temp_entry: Optional[tuple[str, Any]],
    disk_entries: Sequence[tuple[str, Optional[Any]]],
) -> str:
    """Formata relatório visual de uso/espaço livre dos discos para Telegram."""
    lines = ["💾 **Espaço em Disco:**"]

    if temp_entry is not None:
        temp_dir, t_usage = temp_entry
        if t_usage:
            pct = (t_usage.used / t_usage.total * 100) if t_usage.total else 0.0
            lines.append(
                f"• ⚡ Temp (`{temp_dir}`): **{t_usage.free / GB:.1f} GB livres** "
                f"({pct:.0f}% usado de {t_usage.total / GB:.0f} GB)"
            )

    for root, usage in disk_entries:
        if usage is None:
            lines.append(f"• ❌ `{root}`: _inacessível_")
            continue
        pct = (usage.used / usage.total * 100) if usage.total else 0.0
        icon = "🔴" if pct >= 90 else ("🟡" if pct >= 80 else "🟢")
        lines.append(
            f"• {icon} `{root}`: **{usage.free / GB:.1f} GB livres** "
            f"({pct:.0f}% usado de {usage.total / GB:.0f} GB)"
        )

    return "\n".join(lines)

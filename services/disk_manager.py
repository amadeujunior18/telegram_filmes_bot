import logging
import os
import shutil
from typing import Optional

from config.settings import LIBRARY_DIRS, MIN_FREE_DISK_GB

logger = logging.getLogger("ZumbiBot")

GB = 1024 ** 3
TEMP_MARGIN_GB = 2


class InsufficientDiskSpaceError(Exception):
    """Levantada quando nenhum disco disponível possui espaço suficiente."""


def _existing_ancestor(path: str) -> str:
    """Sobe na árvore até encontrar um diretório existente para consultar disk_usage."""
    cur = os.path.abspath(path)
    while cur and not os.path.exists(cur):
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return cur


def get_disk_usage(path: str) -> Optional[shutil._ntuple_diskusage]:
    """Retorna (total, used, free) para o mountpoint de `path`, ou None se inacessível."""
    try:
        return shutil.disk_usage(_existing_ancestor(path))
    except OSError:
        return None


def ensure_temp_space(
    temp_dir: str,
    required_bytes: int,
    margin_gb: int = TEMP_MARGIN_GB,
) -> None:
    """Garante que o diretório temporário (SSD) comporte o download + margem."""
    usage = get_disk_usage(temp_dir)
    if usage is None:
        return
    needed = required_bytes + margin_gb * GB
    if usage.free < needed:
        raise InsufficientDiskSpaceError(
            f"Espaço insuficiente no SSD temporário (`{temp_dir}`): "
            f"livre {usage.free / GB:.1f} GB, necessário {needed / GB:.1f} GB "
            f"(arquivo {required_bytes / GB:.2f} GB + {margin_gb} GB de margem)."
        )


def _is_within_dir(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([os.path.normcase(os.path.abspath(path)), os.path.normcase(os.path.abspath(root))]) == os.path.normcase(os.path.abspath(root))
    except ValueError:
        return False


def _find_matching_root(target_dir: str, library_dirs: tuple[str, ...]) -> Optional[str]:
    # Ordena do caminho mais longo ao mais curto para evitar colisão de prefixo (ex: Midia vs Midia2)
    for root in sorted(library_dirs, key=len, reverse=True):
        norm_root = os.path.normpath(root)
        if _is_within_dir(target_dir, norm_root):
            return norm_root
    return None


def select_disk_for_path(
    target_dir: str,
    required_bytes: int,
    library_dirs: Optional[tuple[str, ...]] = None,
    min_free_gb: Optional[int] = None,
) -> tuple[str, bool, str]:
    """
    Verifica espaço no disco de `target_dir`. Se insuficiente, faz failover automático
    para o disco de `library_dirs` com maior espaço livre preservando o caminho relativo.

    Retorna: (resolved_target_dir, switched, notice_message)
    Levanta: InsufficientDiskSpaceError se nenhum disco comportar o arquivo + margem.
    """
    roots = library_dirs if library_dirs is not None else LIBRARY_DIRS
    margin_gb = MIN_FREE_DISK_GB if min_free_gb is None else min_free_gb
    needed = required_bytes + margin_gb * GB

    current_usage = get_disk_usage(target_dir)
    if current_usage is not None and current_usage.free >= needed:
        return target_dir, False, ""

    # Calcula caminho relativo dentro da raiz original (ex: Filmes/Nome (2025))
    orig_root = _find_matching_root(target_dir, roots)
    rel_subpath = (
        os.path.relpath(target_dir, orig_root)
        if orig_root
        else os.path.basename(os.path.normpath(target_dir))
    )

    # Avalia todos os discos alternativos montados, priorizando maior espaço livre
    candidates: list[tuple[int, str]] = []
    for root in roots:
        norm_root = os.path.normpath(root)
        if orig_root and os.path.normcase(norm_root) == os.path.normcase(orig_root):
            continue
        if not os.path.isdir(norm_root):
            continue
        usage = get_disk_usage(norm_root)
        if usage is not None and usage.free >= needed:
            candidates.append((usage.free, norm_root))

    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        best_free, best_root = candidates[0]
        new_target_dir = os.path.normpath(os.path.join(best_root, rel_subpath))
        old_free_gb = current_usage.free / GB if current_usage else 0.0
        notice = (
            f"⚠️ Disco `{orig_root or target_dir}` com apenas {old_free_gb:.1f} GB livres — "
            f"redirecionado automaticamente para `{best_root}` ({best_free / GB:.1f} GB livres)."
        )
        logger.warning(notice)
        return new_target_dir, True, notice

    # Nenhum disco tem espaço suficiente
    report = format_disks_report(roots, temp_dir=None)
    raise InsufficientDiskSpaceError(
        f"Sem espaço suficiente em nenhum disco para salvar "
        f"{required_bytes / GB:.2f} GB (+ {margin_gb} GB de margem).\n\n{report}"
    )


def format_disks_report(
    library_dirs: Optional[tuple[str, ...]] = None,
    temp_dir: Optional[str] = "",
) -> str:
    """Monta relatório legível de espaço livre/usado para Telegram."""
    roots = library_dirs if library_dirs is not None else LIBRARY_DIRS
    lines = ["💾 **Espaço em Disco:**"]

    if temp_dir == "":
        temp_dir = os.getenv("TEMP") or "/tmp"

    if temp_dir:
        t_usage = get_disk_usage(temp_dir)
        if t_usage:
            pct = (t_usage.used / t_usage.total * 100) if t_usage.total else 0.0
            lines.append(
                f"• ⚡ Temp (`{temp_dir}`): **{t_usage.free / GB:.1f} GB livres** "
                f"({pct:.0f}% usado de {t_usage.total / GB:.0f} GB)"
            )

    for root in roots:
        norm_root = os.path.normpath(root)
        if not os.path.isdir(norm_root):
            lines.append(f"• ❌ `{norm_root}`: _inacessível_")
            continue
        usage = get_disk_usage(norm_root)
        if usage:
            pct = (usage.used / usage.total * 100) if usage.total else 0.0
            icon = "🔴" if pct >= 90 else ("🟡" if pct >= 80 else "🟢")
            lines.append(
                f"• {icon} `{norm_root}`: **{usage.free / GB:.1f} GB livres** "
                f"({pct:.0f}% usado de {usage.total / GB:.0f} GB)"
            )

    return "\n".join(lines)

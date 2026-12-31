import asyncio
import os
import shutil
from typing import Optional, Sequence


def is_within_dir(path: str, root: str) -> bool:
    """Retorna True se `path` está dentro de `root` (imune a colisão de prefixo)."""
    try:
        norm_path = os.path.normcase(os.path.abspath(path))
        norm_root = os.path.normcase(os.path.abspath(root))
        return os.path.commonpath([norm_path, norm_root]) == norm_root
    except ValueError:
        return False


def find_matching_root(target_dir: str, roots: Sequence[str]) -> Optional[str]:
    """Encontra a raiz mais específica em `roots` que contém `target_dir`."""
    for root in sorted(roots, key=len, reverse=True):
        norm_root = os.path.normpath(root)
        if is_within_dir(target_dir, norm_root):
            return norm_root
    return None


async def safe_move_async(src: str, dst: str) -> None:
    """
    Move `src` para `dst` fora do event loop.
    Em caso de falha (ex.: disco cheio), remove eventual arquivo parcial em `dst`.
    """
    existed_before = os.path.exists(dst)
    try:
        await asyncio.to_thread(shutil.move, src, dst)
    except Exception:
        if not existed_before and os.path.exists(dst):
            try:
                os.remove(dst)
            except OSError:
                pass
        raise

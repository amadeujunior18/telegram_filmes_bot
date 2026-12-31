"""
Testes arquiteturais da refatoração v2:
- Não-deadlock em fast_download quando workers falham definitivamente
- path_tools (is_within_dir, find_matching_root sem colisão de prefixo, safe_move_async)
- formatters (fila, scan, discos) e models/types
"""
import asyncio
from collections import namedtuple
import os
import sys
import tempfile
from unittest.mock import patch

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from models.types import MediaInfo, MediaType
from services.downloader import DownloadProgress, fast_download
from utils.formatters import format_disks_report_entries, format_queue_status, format_scan_summary
from utils.path_tools import find_matching_root, is_within_dir, safe_move_async

FakeFile = namedtuple("FakeFile", ["size"])
DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])


class _FailingClient:
    """Simula cliente Telegram cujo iter_download sempre falha."""

    async def iter_download(self, *args, **kwargs):
        raise ConnectionError("rede indisponivel")
        yield b""  # pragma: no cover


async def test_fast_download_no_deadlock() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        target = os.path.join(tmp, "video.mkv")
        # 40 MB (> 20 MB threshold → 3 chunks)
        fake_file = FakeFile(size=40 * 1024 * 1024)

        raised = False
        # Zera asyncio.sleep para o teste rodar em milissegundos
        with patch("services.downloader.asyncio.sleep", return_value=None):
            try:
                await asyncio.wait_for(
                    fast_download(_FailingClient(), None, fake_file, target, None),
                    timeout=5.0,
                )
            except ConnectionError:
                raised = True

        assert raised, "fast_download deveria propagar ConnectionError sem deadlock!"
    print("✅ 1. fast_download aborta sem deadlock em falha permanente OK")


async def test_path_tools() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        r1 = os.path.join(tmp, "Midia")
        r2 = os.path.join(tmp, "Midia2")
        os.makedirs(r1)
        os.makedirs(r2)

        sub_r2 = os.path.join(r2, "Filmes", "Matrix (1999)")
        assert is_within_dir(sub_r2, r2) is True
        assert is_within_dir(sub_r2, r1) is False
        assert find_matching_root(sub_r2, (r1, r2)) == os.path.normpath(r2)

        # safe_move_async sucesso
        src = os.path.join(r1, "a.mkv")
        dst = os.path.join(r2, "a.mkv")
        with open(src, "wb") as f:
            f.write(b"ok")
        await safe_move_async(src, dst)
        assert not os.path.exists(src) and os.path.isfile(dst)

        # safe_move_async remove parcial em caso de erro
        src2 = os.path.join(r1, "b.mkv")
        dst2 = os.path.join(r2, "b.mkv")
        with open(src2, "wb") as f:
            f.write(b"ok")

        def _failing_move(s, d):
            with open(d, "wb") as partial:
                partial.write(b"parcial")
            raise OSError("No space left on device")

        failed = False
        with patch("utils.path_tools.shutil.move", side_effect=_failing_move):
            try:
                await safe_move_async(src2, dst2)
            except OSError:
                failed = True
        assert failed and not os.path.exists(dst2), "Arquivo parcial deveria ter sido removido!"
    print("✅ 2. path_tools (prefixo seguro + safe_move_async com rollback) OK")


def test_formatters_and_types() -> None:
    info: MediaInfo = {"type": MediaType.SERIE, "name": "Fallout", "season": 2, "episode": "S02E01"}
    prog = DownloadProgress(percent=42, speed_kb=2048.0, etr="01:20", active=True)
    text = format_queue_status([{"id": 1, "info": info}], [], prog)
    assert "Fallout S02E01" in text and "42%" in text and "2.0 MB/s" in text

    FakeScan = namedtuple(
        "FakeScan",
        ["movies", "series", "others", "files", "duration_sec", "new_files", "removed_items", "removed_files", "skipped_dirs"],
    )
    scan_txt = format_scan_summary(
        FakeScan(10, 5, 0, 50, 0.2, [{"media_type": "movie", "title": "Matrix", "file_name": "Matrix.mkv"}], 0, 0, [])
    )
    assert "Novos encontrados (1)" in scan_txt and "Matrix" in scan_txt

    gb = 1024 ** 3
    disks_txt = format_disks_report_entries(
        ("/tmp", DiskUsage(100 * gb, 40 * gb, 60 * gb)),
        [("/mnt/Midia", DiskUsage(1000 * gb, 700 * gb, 300 * gb)), ("/mnt/Off", None)],
    )
    assert "60.0 GB livres" in disks_txt and "300.0 GB livres" in disks_txt and "inacessível" in disks_txt
    print("✅ 3. formatters e models/types OK")


async def main() -> None:
    print("🧪 === Testes de Arquitetura Limpa (v2) ===\n")
    await test_fast_download_no_deadlock()
    await test_path_tools()
    test_formatters_and_types()
    print("\n✅ Todos os testes arquiteturais passaram!")


if __name__ == "__main__":
    asyncio.run(main())

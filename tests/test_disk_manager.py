"""
Testes unitários para services/disk_manager.py:
- Checagem preventiva de espaço no /tmp e HD destino
- Failover automático para o disco com maior espaço livre
- Erro InsufficientDiskSpaceError quando todos os discos estão cheios
"""
from collections import namedtuple
import os
import sys
import tempfile
from unittest.mock import patch

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services.disk_manager import (
    GB,
    InsufficientDiskSpaceError,
    ensure_temp_space,
    format_disks_report,
    select_disk_for_path,
)

DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])


def run_tests() -> None:
    print("🧪 === Testes de Gerenciamento e Failover de Disco ===\n")

    with tempfile.TemporaryDirectory() as tmp:
        hd1 = os.path.join(tmp, "Midia")
        hd2 = os.path.join(tmp, "Midia2")
        hd3 = os.path.join(tmp, "Midia3")
        for d in (hd1, hd2, hd3):
            os.makedirs(d)

        roots = (hd1, hd2, hd3)

        def make_fake_usage(free_map: dict[str, int]):
            def _fake(path: str):
                norm = os.path.normcase(os.path.abspath(path))
                for root, free_gb in sorted(free_map.items(), key=lambda kv: len(kv[0]), reverse=True):
                    norm_root = os.path.normcase(os.path.abspath(root))
                    try:
                        if os.path.commonpath([norm, norm_root]) == norm_root:
                            total = 1000 * GB
                            free = free_gb * GB
                            return DiskUsage(total=total, used=total - free, free=free)
                    except ValueError:
                        continue
                return DiskUsage(total=100 * GB, used=20 * GB, free=80 * GB)
            return _fake

        # 1. Disco preferencial com espaço suficiente → mantém disco original
        target = os.path.join(hd3, "Filmes", "Oppenheimer (2023)")
        with patch("services.disk_manager.get_disk_usage", side_effect=make_fake_usage({hd1: 200, hd2: 50, hd3: 40})):
            resolved, switched, notice = select_disk_for_path(target, 10 * GB, library_dirs=roots, min_free_gb=5)
        assert not switched and resolved == target and notice == ""
        print("✅ 1. Disco preferencial com espaço suficiente mantido OK")

        # 2. Disco preferencial cheio → failover para o disco com MAIOR espaço livre (hd1: 200GB > hd2: 50GB)
        target_serie = os.path.join(hd3, "Series", "Fallout", "Season 02")
        with patch("services.disk_manager.get_disk_usage", side_effect=make_fake_usage({hd1: 200, hd2: 50, hd3: 6})):
            resolved, switched, notice = select_disk_for_path(target_serie, 4 * GB, library_dirs=roots, min_free_gb=5)
        expected = os.path.normpath(os.path.join(hd1, "Series", "Fallout", "Season 02"))
        assert switched is True, "Deveria ter feito failover!"
        assert os.path.normpath(resolved) == expected, f"Esperado {expected}, obtido {resolved}"
        assert "redirecionado automaticamente" in notice
        print(f"✅ 2. Failover automático para disco com maior espaço livre OK → {resolved}")

        # 3. Todos os discos cheios → levanta InsufficientDiskSpaceError
        raised = False
        with patch("services.disk_manager.get_disk_usage", side_effect=make_fake_usage({hd1: 3, hd2: 2, hd3: 1})):
            try:
                select_disk_for_path(target, 5 * GB, library_dirs=roots, min_free_gb=5)
            except InsufficientDiskSpaceError as e:
                raised = True
                assert "Sem espaço suficiente" in str(e)
        assert raised, "Deveria ter levantado InsufficientDiskSpaceError!"
        print("✅ 3. Alerta imediato quando todos os discos estão cheios OK")

        # 4. /tmp sem espaço suficiente → levanta InsufficientDiskSpaceError antes do download
        temp_raised = False
        with patch("services.disk_manager.get_disk_usage", return_value=DiskUsage(total=50 * GB, used=47 * GB, free=3 * GB)):
            try:
                ensure_temp_space(tmp, 4 * GB, margin_gb=2)
            except InsufficientDiskSpaceError:
                temp_raised = True
        assert temp_raised, "Deveria ter bloqueado download por falta de espaço no /tmp!"
        print("✅ 4. Bloqueio preventivo por falta de espaço no /tmp OK")

        # 5. Relatório /discos formatado
        with patch("services.disk_manager.get_disk_usage", side_effect=make_fake_usage({hd1: 230, hd2: 150, hd3: 60})):
            report = format_disks_report(roots, temp_dir=tmp)
        assert "Espaço em Disco" in report and "230.0 GB livres" in report
        print("✅ 5. Relatório /discos formatado OK")

    print("\n✅ Todos os 5 testes de disco passaram com sucesso!")


if __name__ == "__main__":
    run_tests()

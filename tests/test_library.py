"""
Testes automatizados do catálogo interno da biblioteca (library.db),
scanner multi-diretórios, matching em 3 camadas, resolução de caminhos
e prevenção de duplicatas.
"""
import asyncio
import logging
import os
import sys
import tempfile
from unittest.mock import patch

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
logging.basicConfig(level=logging.ERROR)

import services.library_manager as lm
from services.downloader import build_final_path
from services.library_scanner import LibraryScanner, format_scan_summary


def _touch(path: str, content: bytes = b"fake video data") -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(content)


async def run_all_tests() -> None:
    print("🧪 === Testes do Catálogo da Biblioteca (library.db) ===\n")

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "library_test.db")
        hd1 = os.path.join(tmp, "HD1")
        hd2 = os.path.join(tmp, "HD2")
        hd_offline = os.path.join(tmp, "HD_DESCONECTADO")

        # --- Estrutura simulada em 2 HDs ---
        # HD1: 2 filmes + 1 série + arquivo não-vídeo (deve ser ignorado)
        movie1_dir = os.path.join(hd1, "Filmes", "Oppenheimer (2023) {tmdb-872585}")
        movie1_file = os.path.join(movie1_dir, "Oppenheimer (2023).mkv")
        _touch(movie1_file)
        _touch(os.path.join(movie1_dir, "info.txt"), b"sinopse")

        movie2_dir = os.path.join(hd1, "Filmes", "Duna (2021)")
        movie2_file = os.path.join(movie2_dir, "Duna (2021).mp4")
        _touch(movie2_file)

        serie1_dir = os.path.join(hd1, "Series", "The Last of Us {tmdb-100088}")
        serie1_ep1 = os.path.join(serie1_dir, "Season 01", "The Last of Us - S01E01.mkv")
        _touch(serie1_ep1)

        # HD2: 1 série sem tmdb_id (ex: pasta antiga ou renomeada)
        serie2_dir = os.path.join(hd2, "Series", "Spy x Family")
        serie2_ep1 = os.path.join(serie2_dir, "Season 01", "Spy x Family - S01E001.mp4")
        _touch(serie2_ep1)

        # Isola DB_PATH
        original_db_path = lm.DB_PATH
        lm.DB_PATH = db_path
        try:
            lm.library_repo.init_db()
            scanner = LibraryScanner(lm.library_repo)

            # 1. Scan multi-diretórios (incluindo um HD offline)
            res = await scanner.scan((hd1, hd2, hd_offline))
            assert res.movies == 2, f"Esperado 2 filmes, obtido {res.movies}"
            assert res.series == 2, f"Esperado 2 séries, obtido {res.series}"
            assert res.files == 4, f"Esperado 4 vídeos, obtido {res.files}"
            assert len(res.skipped_dirs) == 1, f"Esperado 1 dir pulado, obtido {res.skipped_dirs}"
            assert res.had_existing_data is False, "1º scan não deveria ter dados prévios"
            assert len(res.new_files) == 4, f"Esperado 4 novos arquivos no 1º scan, obtido {len(res.new_files)}"
            print("✅ 1. Scan multi-diretórios + proteção de HD desconectado + novos arquivos OK")

            # 1b. Segundo scan sem alterações não deve reportar novos arquivos
            res_noop = await scanner.scan((hd1, hd2))
            assert res_noop.had_existing_data is True
            assert len(res_noop.new_files) == 0, f"Esperado 0 novos arquivos, obtido {res_noop.new_files}"
            summary_noop = format_scan_summary(res_noop)
            assert "Nenhum arquivo novo encontrado" in summary_noop
            print("✅ 1b. Re-scan sem novidades reporta 0 novos arquivos OK")

            # 2. Match por TMDb ID (mesmo com título em outro idioma)
            match_tmdb = lm.library_repo.find_best_match(
                {"type": "movie", "name": "Oppenheimer Filme", "tmdb_id": 872585, "year": "2023"}
            )
            assert match_tmdb is not None and match_tmdb["folder_path"] == os.path.normpath(movie1_dir)
            print("✅ 2. Match por TMDb ID OK")

            # 3. Match por título normalizado + bloqueio de colisão de ano diferente
            match_norm = lm.library_repo.find_best_match(
                {"type": "movie", "name": "duna", "year": "2021"}
            )
            assert match_norm is not None and match_norm["folder_path"] == os.path.normpath(movie2_dir)

            no_match_year = lm.library_repo.find_best_match(
                {"type": "movie", "name": "Duna", "year": "1984"}
            )
            assert no_match_year is None, "Não deveria casar filme de ano diferente!"
            print("✅ 3. Match normalizado + proteção contra ano diferente OK")

            # 4. Match fuzzy para série com nome ligeiramente diferente
            match_fuzzy = lm.library_repo.find_best_match(
                {"type": "serie", "name": "Spy x Family!", "season": 2, "episode": "S02E05"}
            )
            assert match_fuzzy is not None and match_fuzzy["folder_path"] == os.path.normpath(serie2_dir)
            print("✅ 4. Match fuzzy de série OK")

            # 5. build_final_path redireciona novo episódio para a pasta da série no HD2
            with patch("services.downloader.DOWNLOAD_DIR", hd1):
                target_dir, final_path, _ = build_final_path(
                    {"type": "serie", "name": "Spy x Family", "season": 2, "episode": "S02E05"},
                    "Spy.x.Family.S02E05.mkv",
                )
            expected_dir = os.path.normpath(os.path.join(serie2_dir, "Season 02"))
            assert os.path.normpath(target_dir) == expected_dir, f"Esperado {expected_dir}, obtido {target_dir}"
            print(f"✅ 5. build_final_path redirecionou para HD2: {target_dir}")

            # 6. Detecção de duplicatas (filme existente, episódio existente vs novo episódio)
            dup_movie = lm.library_repo.find_existing_file(
                {"type": "movie", "name": "Oppenheimer", "tmdb_id": 872585, "year": "2023"}
            )
            assert dup_movie is not None and dup_movie["file_path"] == os.path.normpath(movie1_file)

            dup_ep = lm.library_repo.find_existing_file(
                {"type": "serie", "name": "The Last of Us", "tmdb_id": 100088, "season": 1, "episode": "S01E01"}
            )
            assert dup_ep is not None and dup_ep["file_path"] == os.path.normpath(serie1_ep1)

            new_ep = lm.library_repo.find_existing_file(
                {"type": "serie", "name": "The Last of Us", "tmdb_id": 100088, "season": 1, "episode": "S01E02"}
            )
            assert new_ep is None, "S01E02 ainda não existe e não deveria ser duplicata!"
            print("✅ 6. Detecção de duplicatas (filme + episódio) OK")

            # 7. Atualização incremental após download (sem precisar reescanear)
            new_ep_path = os.path.join(serie1_dir, "Season 01", "The Last of Us - S01E02.mkv")
            _touch(new_ep_path)
            lm.library_repo.register_downloaded_file(
                new_ep_path,
                {"type": "serie", "name": "The Last of Us", "tmdb_id": 100088, "season": 1, "episode": "S01E02"},
                library_dirs=(hd1, hd2),
            )
            dup_ep2 = lm.library_repo.find_existing_file(
                {"type": "serie", "name": "The Last of Us", "tmdb_id": 100088, "season": 1, "episode": "S01E02"}
            )
            assert dup_ep2 is not None and dup_ep2["file_path"] == os.path.normpath(new_ep_path)
            print("✅ 7. Atualização incremental (register_downloaded_file) OK")

            # 8. Recuperação automática quando arquivo é apagado do disco + prune no scan
            os.remove(movie2_file)
            os.rmdir(movie2_dir)
            assert lm.library_repo.find_existing_file({"type": "movie", "name": "Duna", "year": "2021"}) is None

            res2 = await scanner.scan((hd1, hd2))
            assert res2.movies == 1, f"Esperado 1 filme após remoção, obtido {res2.movies}"
            stats = lm.library_repo.get_stats()
            assert stats["movies"] == 1 and stats["series"] == 2 and stats["files"] == 4
            print(f"✅ 8. Limpeza de órfãos e stats OK ({stats})")

            # 9. Novo arquivo adicionado manualmente no disco é detectado em new_files e formatado no resumo
            new_movie_file = os.path.join(hd2, "Filmes", "Matrix (1999)", "Matrix (1999).mkv")
            _touch(new_movie_file)
            res3 = await scanner.scan((hd1, hd2))
            assert len(res3.new_files) == 1 and res3.new_files[0]["title"] == "Matrix"
            summary_new = format_scan_summary(res3)
            assert "Novos encontrados (1)" in summary_new and "Matrix" in summary_new
            print("✅ 9. Detecção e resumo de novo arquivo adicionado manualmente OK")

        finally:
            lm.DB_PATH = original_db_path

    print("\n✅ Todos os 8 testes da biblioteca passaram com sucesso!")


if __name__ == "__main__":
    asyncio.run(run_all_tests())

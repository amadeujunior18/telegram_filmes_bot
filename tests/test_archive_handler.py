import asyncio
import os
import sys
import tarfile
import tempfile
import zipfile

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import py7zr

from services.archive_handler import (
    ExtractionError,
    SevenZipExtractor,
    TarExtractor,
    ZipExtractor,
    find_subtitles_in_dir,
    find_videos_in_dir,
    get_group_id,
    is_archive_file,
)

TEST_CASES = [
    # RAR clássico - primeiro volume
    ("filme.rar", True, "rar", "filme"),
    # RAR clássico - continuação
    ("filme.r01", True, "rar", "filme"),
    ("filme.r99", True, "rar", "filme"),
    # RAR numerado
    ("filme.part01.rar", True, "rar", "filme"),
    ("filme.part002.rar", True, "rar", "filme"),
    ("The.Movie.2024.part01.rar", True, "rar", "The.Movie.2024"),
    # RAR numerado sem 'part' (.01.rar / .02.rar)
    ("Ebenezer.2026.1080p.AMZN.WEB-DL.DDP5.1.H.264.DUAL-BiOMA.01.rar", True, "rar", "Ebenezer.2026.1080p.AMZN.WEB-DL.DDP5.1.H.264.DUAL-BiOMA"),
    ("Ebenezer.2026.1080p.AMZN.WEB-DL.DDP5.1.H.264.DUAL-BiOMA.02.rar", True, "rar", "Ebenezer.2026.1080p.AMZN.WEB-DL.DDP5.1.H.264.DUAL-BiOMA"),
    # RAR com ano de 4 dígitos (NÃO deve remover o ano)
    ("Ebenezer.2026.rar", True, "rar", "Ebenezer.2026"),
    # 7-Zip single e split
    ("filme.7z", True, "7z", "filme"),
    ("filme.7z.001", True, "7z", "filme"),
    ("filme.7z.002", True, "7z", "filme"),
    # ZIP single e split
    ("filme.zip", True, "zip", "filme"),
    ("filme.z01", True, "zip", "filme"),
    ("filme.zip.001", True, "zip", "filme"),
    ("filme.zip.002", True, "zip", "filme"),
    ("Moonwalker.1988.1080p-Emmid.zip.001", True, "zip", "Moonwalker.1988.1080p-Emmid"),
    ("Moonwalker.1988.1080p-Emmid.zip.003", True, "zip", "Moonwalker.1988.1080p-Emmid"),
    # TAR / compactados
    ("filme.tar", True, "tar", "filme"),
    ("filme.tar.gz", True, "tar", "filme"),
    ("filme.tgz", True, "tar", "filme"),
    ("filme.tar.bz2", True, "tar", "filme"),
    ("filme.tar.xz", True, "tar", "filme"),
    # Não é archive
    ("filme.mp4", False, None, None),
    ("serie.mkv", False, None, None),
    ("foto.jpg", False, None, None),
    ("documento.pdf", False, None, None),
    # Nomes com espaços e caracteres especiais
    ("Avengers Endgame.part01.rar", True, "rar", "Avengers Endgame"),
    ("Spy x Family 3.7z.001", True, "7z", "Spy x Family 3"),
]

GROUP_ID_CASES = [
    (123456, "filme", 123456, "filme", True),
    (123456, "filme", 999999, "filme", False),
    (123456, "filme", 123456, "outro", False),
    (123456, "Filme", 123456, "filme", True),
    (123456, "FILME", 123456, "filme", True),
]


async def run_extraction_tests() -> int:
    print("\n--- Testes reais de extração (ZIP, split ZIP, 7z, split 7z, TAR, Zip Slip, unrar2-cffi) ---\n")
    failed = 0

    # 1. Importação do unrar2-cffi (autocontido no venv)
    try:
        from unrar.cffi import rarfile as unrar_rarfile
        assert hasattr(unrar_rarfile, "RarFile")
        print("✅ unrar2-cffi importado com sucesso (UnRAR embutido)")
    except Exception as e:
        print(f"❌ unrar2-cffi falhou: {e}")
        failed += 1

    with tempfile.TemporaryDirectory() as tmp:
        # 2. ZIP simples com vídeo + legenda .srt
        zip_parts = os.path.join(tmp, "zip_single")
        zip_out = os.path.join(zip_parts, "extracted")
        os.makedirs(zip_out)
        with zipfile.ZipFile(os.path.join(zip_parts, "filme.zip"), "w") as zf:
            zf.writestr("Filme.2025.mp4", b"fake-video-content")
            zf.writestr("Filme.2025.srt", b"1\n00:00:01,000 --> 00:00:02,000\nOi\n")
        await ZipExtractor().extract(zip_parts, zip_out)
        assert len(find_videos_in_dir(zip_out)) == 1
        assert len(find_subtitles_in_dir(zip_out)) == 1
        print("✅ Extração ZIP simples + legenda .srt OK")

        # 3. Split ZIP (.zip.001 + .zip.002)
        szip_parts = os.path.join(tmp, "zip_split")
        szip_out = os.path.join(szip_parts, "extracted")
        os.makedirs(szip_out)
        full_zip = os.path.join(tmp, "full.zip")
        with zipfile.ZipFile(full_zip, "w") as zf:
            zf.writestr("Serie.S01E01.mkv", b"A" * 4096)
        raw = open(full_zip, "rb").read()
        mid = len(raw) // 2
        open(os.path.join(szip_parts, "serie.zip.001"), "wb").write(raw[:mid])
        open(os.path.join(szip_parts, "serie.zip.002"), "wb").write(raw[mid:])
        await ZipExtractor().extract(szip_parts, szip_out)
        assert len(find_videos_in_dir(szip_out)) == 1
        print("✅ Extração split ZIP (.zip.001/.002) OK")

        # 4. 7z simples + split (.7z.001 + .7z.002)
        src_vid = os.path.join(tmp, "Oppenheimer.2023.mkv")
        open(src_vid, "wb").write(b"B" * 4096)
        full_7z = os.path.join(tmp, "full.7z")
        with py7zr.SevenZipFile(full_7z, "w") as sz:
            sz.write(src_vid, arcname="Oppenheimer.2023.mkv")

        s7z_parts = os.path.join(tmp, "7z_split")
        s7z_out = os.path.join(s7z_parts, "extracted")
        os.makedirs(s7z_out)
        raw7 = open(full_7z, "rb").read()
        mid7 = len(raw7) // 2
        open(os.path.join(s7z_parts, "opp.7z.001"), "wb").write(raw7[:mid7])
        open(os.path.join(s7z_parts, "opp.7z.002"), "wb").write(raw7[mid7:])
        await SevenZipExtractor().extract(s7z_parts, s7z_out)
        assert len(find_videos_in_dir(s7z_out)) == 1
        print("✅ Extração split 7-Zip (.7z.001/.002) OK")

        # 5. TAR.GZ
        tar_parts = os.path.join(tmp, "tar_single")
        tar_out = os.path.join(tar_parts, "extracted")
        os.makedirs(tar_out)
        with tarfile.open(os.path.join(tar_parts, "filme.tar.gz"), "w:gz") as tf:
            tf.add(src_vid, arcname="Oppenheimer.2023.mkv")
        await TarExtractor().extract(tar_parts, tar_out)
        assert len(find_videos_in_dir(tar_out)) == 1
        print("✅ Extração TAR.GZ OK")

        # 6. Proteção contra Zip Slip (path traversal)
        slip_parts = os.path.join(tmp, "zip_slip")
        slip_out = os.path.join(slip_parts, "extracted")
        os.makedirs(slip_out)
        with zipfile.ZipFile(os.path.join(slip_parts, "evil.zip"), "w") as zf:
            zf.writestr("../../evil.mp4", b"malicious")
        blocked = False
        try:
            await ZipExtractor().extract(slip_parts, slip_out)
        except ExtractionError:
            blocked = True
        assert blocked, "Path traversal deveria ter levantado ExtractionError!"
        print("✅ Proteção contra Zip Slip (path traversal) OK")

    return failed


def run_tests() -> bool:
    print(f"--- is_archive_file: {len(TEST_CASES)} casos ---\n")
    failed = 0

    for filename, exp_is_arch, exp_type, exp_base in TEST_CASES:
        is_arch, arch_type, base_name = is_archive_file(filename)
        errors = []
        if is_arch != exp_is_arch:
            errors.append(f"is_archive: esperado {exp_is_arch}, obtido {is_arch}")
        if arch_type != exp_type:
            errors.append(f"archive_type: esperado '{exp_type}', obtido '{arch_type}'")
        if exp_base is not None and base_name != exp_base:
            errors.append(f"base_name: esperado '{exp_base}', obtido '{base_name}'")

        if errors:
            print(f"❌ '{filename}'")
            for e in errors:
                print(f"   → {e}")
            failed += 1
        else:
            print(f"✅ '{filename}' → archive={is_arch}, type={arch_type}, base='{base_name}'")

    print(f"\n--- get_group_id: {len(GROUP_ID_CASES)} casos ---\n")
    for chat1, base1, chat2, base2, expect_equal in GROUP_ID_CASES:
        ok = (get_group_id(chat1, base1) == get_group_id(chat2, base2)) == expect_equal
        if ok:
            print(f"✅ ({chat1},'{base1}') vs ({chat2},'{base2}') OK")
        else:
            print(f"❌ ({chat1},'{base1}') vs ({chat2},'{base2}') FALHOU")
            failed += 1

    failed += asyncio.run(run_extraction_tests())

    total = len(TEST_CASES) + len(GROUP_ID_CASES) + 6
    print(f"\nResultado: {total - failed}/{total} passaram.")
    return failed == 0


if __name__ == "__main__":
    success = run_tests()
    sys.exit(0 if success else 1)

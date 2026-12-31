from abc import ABC, abstractmethod
import asyncio
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import tarfile
from typing import Any, Optional
import zipfile

from config.settings import TEMP_DIR
from utils.telegram_helpers import safe_edit

logger = logging.getLogger("ZumbiBot")

VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".ts", ".m4v", ".mov", ".wmv", ".flv"}
SUBTITLE_EXTS = {".srt", ".ass", ".ssa", ".sub", ".vtt"}
COPY_BUFFER_BYTES = 16 * 1024 * 1024

# Padrões (regex, tipo). Testados em ordem; primeiro match ganha.
_PATTERNS = (
    # RAR numerado com 'part': filme.part01.rar, filme_part01.rar, filme - part 1.rar
    (re.compile(r"^(.+?)(?:[._\- ]+part\s*\d+)\.rar$", re.IGNORECASE), "rar"),
    # RAR numerado sem 'part' (1-3 dígitos para não confundir com anos de 4 dígitos como 2026.rar):
    # ex: filme.01.rar, filme.02.rar, filme.001.rar
    (re.compile(r"^(.+?)[._\- ]+\d{1,3}\.rar$", re.IGNORECASE), "rar"),
    # RAR clássico: filme.rar
    (re.compile(r"^(.+?)\.rar$", re.IGNORECASE), "rar"),
    # RAR continuação: filme.r00 ... filme.r99
    (re.compile(r"^(.+?)\.r\d{2,3}$", re.IGNORECASE), "rar"),
    # 7-Zip single ou split: filme.7z / filme.7z.001
    (re.compile(r"^(.+?)\.7z(?:\.\d+)?$", re.IGNORECASE), "7z"),
    # ZIP numerado: filme.zip.001, filme.zip.002
    (re.compile(r"^(.+?)\.zip\.\d+$", re.IGNORECASE), "zip"),
    # ZIP clássico ou split: filme.zip, filme.z01
    (re.compile(r"^(.+?)\.z(?:ip|\d+)$", re.IGNORECASE), "zip"),
    # TAR compactado ou simples: .tar.gz, .tgz, .tar.bz2, .tbz2, .tar.xz, .txz, .tar
    (re.compile(r"^(.+?)\.(?:tar(?:\.(?:gz|bz2|xz))?|tgz|tbz2|txz)$", re.IGNORECASE), "tar"),
)


class IncompleteArchiveError(Exception):
    pass


class ExtractionError(Exception):
    pass


def is_archive_file(filename: str) -> tuple[bool, Optional[str], Optional[str]]:
    """Retorna (is_archive, archive_type, base_name)."""
    name = Path(filename).name
    for pattern, arch_type in _PATTERNS:
        match = pattern.match(name)
        if match:
            base = match.group(1).rstrip("._- ")
            return True, arch_type, base
    return False, None, None


def get_group_id(chat_id: int, base_name: str) -> str:
    """Gera ID estável para um grupo de partes a partir do chat + base name."""
    key = f"{chat_id}:{base_name.lower().strip()}"
    return hashlib.md5(key.encode()).hexdigest()


def get_temp_group_dir(group_id: str) -> str:
    """Retorna o caminho da pasta temporária para as partes de um grupo."""
    return os.path.join(TEMP_DIR, f"telegram_group_{group_id}")


def _find_files_by_exts(directory: str, exts: set[str]) -> list[str]:
    found = [
        os.path.join(root, fname)
        for root, _, files in os.walk(directory)
        for fname in files
        if Path(fname).suffix.lower() in exts
    ]
    return sorted(found)


def find_videos_in_dir(directory: str) -> list[str]:
    """Varre recursivamente e retorna caminhos absolutos de arquivos de vídeo."""
    return _find_files_by_exts(directory, VIDEO_EXTS)


def find_subtitles_in_dir(directory: str) -> list[str]:
    """Varre recursivamente e retorna caminhos absolutos de arquivos de legenda."""
    return _find_files_by_exts(directory, SUBTITLE_EXTS)


def _validate_member_path(extract_dir: str, member_name: str) -> str:
    """
    Resolve e valida o caminho de destino de um membro de archive,
    bloqueando ataques de path traversal (Zip Slip).
    """
    normalized = member_name.replace("\\", "/").lstrip("/")
    base_real = os.path.realpath(extract_dir)
    target_real = os.path.realpath(os.path.join(base_real, normalized))
    if os.path.commonpath([base_real, target_real]) != base_real:
        raise ExtractionError(f"Caminho inseguro detectado no archive: '{member_name}'")
    return target_real


def _concatenate_parts(files: list[str], combined_path: str, label: str) -> None:
    """Concatena segmentos divididos (.001, .002...) em um arquivo único."""
    total_bytes = sum(os.path.getsize(f) for f in files)
    logger.info(f"🔗 Concatenando {len(files)} parte(s) {label} ({total_bytes / 1024**3:.2f} GB)...")
    try:
        with open(combined_path, "wb") as out:
            for part in files:
                logger.info(f"   + {os.path.basename(part)}")
                with open(part, "rb") as src:
                    shutil.copyfileobj(src, out, length=COPY_BUFFER_BYTES)
    except Exception as e:
        if os.path.exists(combined_path):
            os.remove(combined_path)
        raise ExtractionError(f"Falha ao concatenar partes {label}: {e}") from e


# ---------------------------------------------------------------------------
# Strategy Pattern para extratores de archive (100% autocontidos no venv)
# ---------------------------------------------------------------------------

class ArchiveExtractor(ABC):
    """Interface Strategy para extração de arquivos compactados."""

    @abstractmethod
    async def extract(self, parts_dir: str, extract_dir: str, status_msg: Any = None) -> None:
        """Extrai o archive de `parts_dir` para `extract_dir`."""


class RarExtractor(ArchiveExtractor):
    """Extrator RAR (RAR4/RAR5/multi-volume) via unrar2-cffi (sem binário no SO)."""

    # Constantes do SDK oficial UnRAR (dll.hpp)
    _UCM_CHANGEVOLUME = 0
    _UCM_NEEDPASSWORD = 2
    _UCM_CHANGEVOLUMEW = 3
    _UCM_NEEDPASSWORDW = 4
    _RAR_VOL_ASK = 0

    @staticmethod
    def _find_first_rar(parts_dir: str) -> Optional[str]:
        files = sorted(os.listdir(parts_dir))
        # Preferência 1: .part01.rar / _part1.rar / .01.rar / .001.rar
        for f in files:
            if re.search(r"(?:[._\- ]+part\s*0*1|[._\- ]+0*1)\.rar$", f, re.IGNORECASE):
                return os.path.join(parts_dir, f)
        # Fallback: qualquer .rar que não seja continuação .r00
        for f in files:
            if re.search(r"\.rar$", f, re.IGNORECASE) and not re.search(r"\.r\d+$", f, re.IGNORECASE):
                return os.path.join(parts_dir, f)
        return None

    def _extract_member(self, header: Any, target_path: str, fname: str, ul: Any, unrar_rarfile: Any) -> None:
        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        missing_volume = False
        needs_password = False

        with open(target_path, "wb", buffering=COPY_BUFFER_BYTES) as dst:
            def _callback(msg, p1, p2):
                nonlocal missing_volume, needs_password
                if msg == ul.UCM_PROCESSDATA:
                    chunk = ul.ffi.buffer(ul.ffi.cast("char *", p1), p2)
                    dst.write(bytes(chunk))
                    return 1
                if msg in (self._UCM_CHANGEVOLUME, self._UCM_CHANGEVOLUMEW) and p2 == self._RAR_VOL_ASK:
                    missing_volume = True
                    return -1
                if msg in (self._UCM_NEEDPASSWORD, self._UCM_NEEDPASSWORDW):
                    needs_password = True
                    return -1
                return 1

            user_data = ul.ffi.new_handle(_callback)
            ul.RARSetCallbackPtr(header.handle, ul.PyUNRARCALLBACKStub, user_data)
            try:
                result = ul.RARProcessFileW(header.handle, ul.C_RAR_TEST, ul.ffi.NULL, ul.ffi.NULL)
            finally:
                ul.RARSetCallbackPtr(header.handle, ul.ffi.NULL, ul.ffi.NULL)

        if needs_password:
            raise ExtractionError("Archive RAR protegido por senha — não suportado.")
        if missing_volume:
            raise IncompleteArchiveError(f"Volume seguinte ausente ao extrair '{fname}'.")
        if result != ul.C_ERAR_SUCCESS:
            raise unrar_rarfile.BadRarFile(result, f"Erro UnRAR código {result} em '{fname}'")

    async def extract(self, parts_dir: str, extract_dir: str, status_msg: Any = None) -> None:
        try:
            from unrar.cffi import rarfile as unrar_rarfile
            from unrar.cffi import unrarlib as ul
        except ImportError as exc:
            raise ExtractionError("unrar2-cffi não instalado. Execute: pip install unrar2-cffi") from exc

        first = self._find_first_rar(parts_dir)
        if not first:
            raise IncompleteArchiveError("Primeiro volume RAR não encontrado ainda.")

        await safe_edit(status_msg, "📦 Extraindo RAR...")

        def _do_extract():
            try:
                with unrar_rarfile.RarArchive.open_for_processing(first) as archive:
                    for header in archive.iterate_headers():
                        if header.Flags & unrar_rarfile.FLAGS_RHDF_DIRECTORY:
                            header.skip()
                            continue
                        fname = header.FileNameW
                        if not fname or fname.endswith(("/", "\\")):
                            header.skip()
                            continue
                        target_path = _validate_member_path(extract_dir, fname)
                        self._extract_member(header, target_path, fname, ul, unrar_rarfile)
            except (IncompleteArchiveError, ExtractionError):
                raise
            except (unrar_rarfile.BadRarFile, unrar_rarfile.RarFileError, RuntimeError, OSError) as e:
                err = str(e).lower()
                if any(tok in err for tok in ("password", "encrypted")):
                    raise ExtractionError("Archive RAR protegido por senha — não suportado.") from e
                if any(tok in err for tok in ("missing", "volume", "next", "incomplete", "cannot open", "end of archive", "código 15", "código 12")):
                    raise IncompleteArchiveError(f"Volumes RAR incompletos: {e}") from e
                raise ExtractionError(f"Erro ao extrair RAR: {e}") from e

        await asyncio.to_thread(_do_extract)
        logger.info(f"✅ RAR extraído: {first} → {extract_dir}")


class SevenZipExtractor(ArchiveExtractor):
    """Extrator 7-Zip (single e split .7z.001+) via py7zr."""

    async def extract(self, parts_dir: str, extract_dir: str, status_msg: Any = None) -> None:
        try:
            import py7zr
        except ImportError as exc:
            raise ExtractionError("py7zr não instalado. Execute: pip install py7zr") from exc

        files = sorted(
            os.path.join(parts_dir, f)
            for f in os.listdir(parts_dir)
            if re.search(r"\.7z(?:\.\d+)?$", f, re.IGNORECASE) and "extracted" not in f
        )
        if not files:
            raise IncompleteArchiveError("Nenhum arquivo .7z encontrado ainda.")

        is_split = len(files) > 1 or bool(re.search(r"\.7z\.\d+$", files[0], re.IGNORECASE))
        label = f"📦 Extraindo 7-Zip ({len(files)} parte(s))..." if is_split else "📦 Extraindo 7-Zip..."
        await safe_edit(status_msg, label)

        def _do_extract():
            combined: Optional[str] = None
            archive_path = files[0]
            if is_split:
                combined = os.path.join(parts_dir, "_combined.7z")
                _concatenate_parts(files, combined, "7-Zip")
                archive_path = combined

            try:
                with py7zr.SevenZipFile(archive_path, mode="r") as archive:
                    for name in archive.getnames():
                        _validate_member_path(extract_dir, name)
                    archive.extractall(path=extract_dir)
            except py7zr.exceptions.PasswordRequired as e:
                raise ExtractionError("Archive 7z protegido por senha — não suportado.") from e
            except py7zr.exceptions.Bad7zFile as e:
                if is_split:
                    raise IncompleteArchiveError(f"Volumes 7z incompletos ou corrompidos: {e}") from e
                raise ExtractionError(f"7z corrompido: {e}") from e
            except py7zr.exceptions.ArchiveError as e:
                if "missing" in str(e).lower() or "incomplete" in str(e).lower():
                    raise IncompleteArchiveError(f"Volumes 7z incompletos: {e}") from e
                raise ExtractionError(f"Erro ao extrair 7z: {e}") from e
            finally:
                if combined and os.path.exists(combined):
                    os.remove(combined)

        await asyncio.to_thread(_do_extract)
        logger.info(f"✅ 7z extraído → {extract_dir}")


class ZipExtractor(ArchiveExtractor):
    """Extrator ZIP (single e split .zip.001/.z01) via zipfile (stdlib)."""

    @staticmethod
    def _concat_and_extract(files: list[str], parts_dir: str, extract_dir: str, is_split: bool) -> None:
        combined: Optional[str] = None
        if is_split:
            combined = os.path.join(parts_dir, "_combined.zip")
            _concatenate_parts(files, combined, "ZIP")
            zip_file = combined
        else:
            zip_file = files[0]

        try:
            with zipfile.ZipFile(zip_file, "r") as zf:
                for member in zf.infolist():
                    if member.is_dir():
                        continue
                    target_path = _validate_member_path(extract_dir, member.filename)
                    os.makedirs(os.path.dirname(target_path), exist_ok=True)
                    with zf.open(member) as src, open(target_path, "wb") as dst:
                        shutil.copyfileobj(src, dst, length=COPY_BUFFER_BYTES)
        except RuntimeError as e:
            if "encrypted" in str(e).lower() or "password" in str(e).lower():
                raise ExtractionError("Archive ZIP protegido por senha — não suportado.") from e
            raise ExtractionError(f"Erro ao extrair ZIP: {e}") from e
        except zipfile.BadZipFile as e:
            if is_split:
                raise IncompleteArchiveError(f"ZIP incompleto (aguardando partes): {e}") from e
            raise ExtractionError(f"ZIP corrompido: {e}") from e
        finally:
            if combined and os.path.exists(combined):
                os.remove(combined)

    async def extract(self, parts_dir: str, extract_dir: str, status_msg: Any = None) -> None:
        files = sorted(
            os.path.join(parts_dir, f)
            for f in os.listdir(parts_dir)
            if re.search(r"\.z(?:ip(?:\.\d+)?|\d+)$", f, re.IGNORECASE) and "extracted" not in f
        )
        if not files:
            raise IncompleteArchiveError("Nenhum arquivo .zip encontrado ainda.")

        is_split = len(files) > 1 or bool(re.search(r"\.zip\.\d+$", files[0], re.IGNORECASE))
        label = f"📦 Extraindo ZIP ({len(files)} parte(s))..." if is_split else "📦 Extraindo ZIP..."
        await safe_edit(status_msg, label)

        await asyncio.to_thread(self._concat_and_extract, files, parts_dir, extract_dir, is_split)
        logger.info(f"✅ ZIP extraído → {extract_dir}")


class TarExtractor(ArchiveExtractor):
    """Extrator TAR (.tar, .tar.gz, .tgz, .tar.bz2, .tar.xz) via tarfile (stdlib)."""

    async def extract(self, parts_dir: str, extract_dir: str, status_msg: Any = None) -> None:
        files = sorted(
            os.path.join(parts_dir, f)
            for f in os.listdir(parts_dir)
            if re.search(r"\.(?:tar(?:\.(?:gz|bz2|xz))?|tgz|tbz2|txz)$", f, re.IGNORECASE)
            and "extracted" not in f
        )
        if not files:
            raise IncompleteArchiveError("Nenhum arquivo .tar encontrado ainda.")

        await safe_edit(status_msg, "📦 Extraindo TAR...")

        def _do_extract():
            try:
                with tarfile.open(files[0], mode="r:*") as tf:
                    for member in tf.getmembers():
                        if not member.isfile():
                            continue
                        target_path = _validate_member_path(extract_dir, member.name)
                        os.makedirs(os.path.dirname(target_path), exist_ok=True)
                        src = tf.extractfile(member)
                        if src is not None:
                            with src, open(target_path, "wb") as dst:
                                shutil.copyfileobj(src, dst, length=COPY_BUFFER_BYTES)
            except tarfile.TarError as e:
                raise ExtractionError(f"TAR corrompido ou inválido: {e}") from e

        await asyncio.to_thread(_do_extract)
        logger.info(f"✅ TAR extraído → {extract_dir}")


_EXTRACTORS: dict[str, ArchiveExtractor] = {
    "rar": RarExtractor(),
    "7z": SevenZipExtractor(),
    "zip": ZipExtractor(),
    "tar": TarExtractor(),
}


async def try_extract(group_id: str, archive_type: str, status_msg: Any = None) -> list[str]:
    """
    Extrai os arquivos do grupo usando a estratégia correspondente.
    Retorna lista de caminhos de vídeo encontrados após extração.
    """
    extractor = _EXTRACTORS.get(archive_type)
    if extractor is None:
        raise ExtractionError(f"Tipo de archive desconhecido: {archive_type}")

    parts_dir = get_temp_group_dir(group_id)
    extract_dir = os.path.join(parts_dir, "extracted")
    os.makedirs(extract_dir, exist_ok=True)

    await extractor.extract(parts_dir, extract_dir, status_msg)

    videos = find_videos_in_dir(extract_dir)
    if not videos:
        raise ExtractionError("Nenhum arquivo de vídeo encontrado após extração.")

    logger.info(f"✅ Extração concluída: {len(videos)} vídeo(s) encontrado(s) em {extract_dir}")
    return videos

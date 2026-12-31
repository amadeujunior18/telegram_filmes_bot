from dataclasses import dataclass
import logging
import logging.handlers
import os
import sys

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    api_id: int
    api_hash: str
    session_name: str
    chat_id: int
    download_dir: str
    library_dirs: tuple[str, ...]
    library_db_path: str
    min_free_disk_gb: int
    temp_dir: str
    enable_tmdb: bool
    tmdb_api_key: str
    workers: int


def _parse_library_dirs(raw_dirs: str, download_dir: str) -> tuple[str, ...]:
    """Faz parse de LIBRARY_DIRS (separado por ';'), garantindo DOWNLOAD_DIR incluso."""
    dirs: list[str] = []
    seen: set[str] = set()

    candidates = [d.strip() for d in raw_dirs.split(";") if d.strip()] if raw_dirs else []
    candidates.append(download_dir)

    for path in candidates:
        norm = os.path.normpath(path)
        key = os.path.normcase(norm)
        if key not in seen:
            seen.add(key)
            dirs.append(norm)

    return tuple(dirs)


def _load_settings() -> Settings:
    required = {
        "API_ID": os.getenv("API_ID"),
        "API_HASH": os.getenv("API_HASH"),
        "CHAT_ID": os.getenv("CHAT_ID"),
        "DOWNLOAD_DIR": os.getenv("DOWNLOAD_DIR"),
    }
    missing = [key for key, val in required.items() if not val]
    if missing:
        print(f"❌ Variáveis obrigatórias ausentes no .env: {', '.join(missing)}")
        sys.exit(1)

    download_dir = required["DOWNLOAD_DIR"]
    os.makedirs(download_dir, exist_ok=True)
    library_dirs = _parse_library_dirs(os.getenv("LIBRARY_DIRS", ""), download_dir)

    return Settings(
        api_id=int(required["API_ID"]),
        api_hash=required["API_HASH"],
        session_name=os.getenv("SESSION_NAME", "ZumbiBot"),
        chat_id=int(required["CHAT_ID"]),
        download_dir=download_dir,
        library_dirs=library_dirs,
        library_db_path=os.getenv("LIBRARY_DB_PATH", "library.db"),
        min_free_disk_gb=int(os.getenv("MIN_FREE_DISK_GB", "5")),
        temp_dir=os.getenv("TEMP") or "/tmp",
        enable_tmdb=os.getenv("ENABLE_TMDB", "True").lower() == "true",
        tmdb_api_key=os.getenv("TMDB_API_KEY", ""),
        workers=int(os.getenv("WORKERS", "4")),
    )


def _configure_logger(log_dir: str = "log") -> logging.Logger:
    os.makedirs(log_dir, exist_ok=True)

    app_logger = logging.getLogger("ZumbiBot")
    app_logger.setLevel(logging.INFO)

    if app_logger.handlers:
        return app_logger

    formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
    log_file = os.path.join(log_dir, "bot.log")
    try:
        file_handler = logging.handlers.TimedRotatingFileHandler(
            log_file, when="midnight", interval=1, backupCount=30, encoding="utf-8"
        )
        file_handler.setFormatter(formatter)
        app_logger.addHandler(file_handler)
    except Exception as e:
        print(f"⚠️ Não foi possível criar log em arquivo: {e}. Usando apenas console.")

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    app_logger.addHandler(console_handler)

    logging.getLogger("telethon").setLevel(logging.ERROR)
    return app_logger


settings = _load_settings()

# Exports retrocompatíveis
API_ID = settings.api_id
API_HASH = settings.api_hash
SESSION_NAME = settings.session_name
CHAT_ID = settings.chat_id
DOWNLOAD_DIR = settings.download_dir
LIBRARY_DIRS = settings.library_dirs
LIBRARY_DB_PATH = settings.library_db_path
MIN_FREE_DISK_GB = settings.min_free_disk_gb
TEMP_DIR = settings.temp_dir
ENABLE_TMDB = settings.enable_tmdb
TMDB_API_KEY = settings.tmdb_api_key
WORKERS = settings.workers

LOG_DIR = "log"
logger = _configure_logger(LOG_DIR)


def get_logger() -> logging.Logger:
    return logger

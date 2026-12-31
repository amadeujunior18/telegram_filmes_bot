# CLAUDE.md

This file provides guidance to AI assistants working in this repository.

## Commands

```bash
# Setup
python -m venv venv
.\venv\Scripts\activate
pip install -r requirements.txt

# Run the bot
python bot.py

# Run test suite (Python 3.10+ compatible)
python tests/test_clean_architecture.py
python tests/test_parser.py
python tests/test_queue_logic.py
python tests/test_archive_handler.py
python tests/test_library.py
python tests/test_disk_manager.py
python tests/test_tmdb_api.py

# Utilities
python tools/check_chats.py
```

## Environment Variables (`.env`)

| Variable | Description |
|---|---|
| `API_ID` / `API_HASH` | Telegram API credentials from `my.telegram.org` |
| `SESSION_NAME` | Telethon session filename (default `ZumbiBot`) |
| `CHAT_ID` | Telegram chat/group ID to monitor |
| `DOWNLOAD_DIR` | Default media library root path |
| `LIBRARY_DIRS` | Optional `;`-separated list of media roots (`DOWNLOAD_DIR` is auto-included) |
| `MIN_FREE_DISK_GB` | Minimum free disk margin (GB) before automatic failover (default `5`) |
| `ENABLE_TMDB` | `True`/`False` — enables TMDb metadata enrichment |
| `TMDB_API_KEY` | TMDb API v3 key (falls back to `@tmdbinfobot` if empty) |
| `WORKERS` | Parallel download workers per file (default `4`, recommended `4–10`) |

## Architecture

Telethon **userbot** running on Python 3.10+ with modular layered architecture:

- **Presentation:** `handlers/messages.py` (`/fila`, `/scan`, `/discos`, media ingestion, manual overrides) + `utils/formatters.py`.
- **Domain / Use Cases:** `models/types.py` (`MediaInfo`, `MediaType`), `services/parser.py`, `services/metadata_fetcher.py` (Strategy: `TmdbApiProvider`, `TmdbBotProvider`), `services/media_organizer.py`, `services/queue_worker.py` (`DownloadWorker`).
- **Infrastructure:**
  - `services/sqlite_base.py` (`BaseSQLiteRepository`, WAL mode, `batch_session`).
  - `services/queue_manager.py` (`QueueRepository` → `queue.db`).
  - `services/library_manager.py` (`LibraryRepository` → `library.db`, 3-tier matching: `tmdb_id` → `normalized_title` → fuzzy ≥ 88%).
  - `services/library_scanner.py` (`LibraryScanner` — batch SQLite scan with live progress & new-file tracking).
  - `services/disk_manager.py` (pre-download `/tmp` & target checks, automatic failover across `LIBRARY_DIRS`).
  - `services/downloader.py` (parallel 16 MB chunk engine with `cancel_event`, `ffprobe` validation, SSD staging).
  - `services/archive_handler.py` (Strategy: `RarExtractor` via self-contained `unrar2-cffi` streaming callback, `SevenZipExtractor` with split concat, `ZipExtractor`, `TarExtractor`, Zip Slip protection, subtitle discovery).
  - `services/transcoder.py` (automatic 4K → 1080p H.265 transcoding via `ffmpeg`).

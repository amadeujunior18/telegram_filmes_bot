import os
import sys

# --- Configuração de Cache Centralizado ---
base_dir = os.path.dirname(os.path.abspath(__file__))
py_cache_dir = os.path.join(base_dir, ".py_cache")
os.makedirs(py_cache_dir, exist_ok=True)
sys.pycache_prefix = py_cache_dir
# ------------------------------------------

import shutil
import time

from config.session import client
from config.settings import CHAT_ID, TEMP_DIR, logger
from handlers.messages import register_handlers
from services.library_manager import init_library_db
from services.library_scanner import scan_library_startup
from services.queue_manager import init_db
from services.queue_worker import download_worker


def _cleanup_orphan_temp_files() -> None:
    """Remove arquivos e pastas temporárias de downloads/extrações incompletos anteriores."""
    now = time.time()
    removed = 0
    try:
        for fname in os.listdir(TEMP_DIR):
            fpath = os.path.join(TEMP_DIR, fname)
            if fname.startswith("telegram_down_") and os.path.isfile(fpath):
                if (now - os.path.getmtime(fpath)) > 3600:
                    os.remove(fpath)
                    removed += 1
            elif fname.startswith("telegram_group_") and os.path.isdir(fpath):
                if (now - os.path.getmtime(fpath)) > 86400:
                    shutil.rmtree(fpath, ignore_errors=True)
                    removed += 1
        if removed:
            logger.info(f"🧹 {removed} item(ns) temporário(s) órfão(s) removido(s) de {TEMP_DIR}")
    except Exception as e:
        logger.warning(f"⚠️ Erro ao limpar arquivos temporários: {e}")


def main() -> None:
    logger.info("🤖 Bot iniciando (Arquitetura Modular com Fila Sequencial)...")
    logger.info(f"📂 Cache Python redirecionado para: {py_cache_dir}")

    # 1. Limpeza de arquivos temporários órfãos
    _cleanup_orphan_temp_files()

    # 2. Inicializa Bancos de Dados (Fila + Catálogo da Biblioteca)
    init_db()
    init_library_db()

    # 3. Registra os manipuladores de eventos
    register_handlers()

    # 4. Inicia o cliente, scan inicial da biblioteca e o worker
    client.start()

    logger.info("Bot conectado! Iniciando Worker de Download e Scan da Biblioteca...")

    client.loop.create_task(scan_library_startup(client=client, chat_id=CHAT_ID))
    client.loop.create_task(download_worker())

    logger.info("Bot rodando e Worker ativo! Aguardando arquivos...")
    client.run_until_disconnected()


if __name__ == "__main__":
    main()

# Telegram Filmes & Séries Downloader Bot

Bot de automação de alta performance para o Telegram desenvolvido em **Python** com **Telethon**. Atua como *Userbot* para monitorar chats/canais, identificar filmes, séries e arquivos compactados, manter um catálogo local em SQLite e organizar tudo automaticamente em formato compatível com **Jellyfin/Plex**.

---

## 🚀 Funcionalidades

- **Fila de Download Sequencial (`queue.db` — SQLite WAL):** baixa um arquivo por vez preservando o HDD. Itens interrompidos por queda ou reinício do bot são retomados automaticamente.
- **Catálogo Interno da Biblioteca (`library.db` — SQLite WAL):**
  - Indexa múltiplos discos/pastas (`LIBRARY_DIRS`) em lote SQLite.
  - Evita downloads duplicados verificando no catálogo e confirmando a existência física no disco.
  - Redireciona novos episódios automaticamente para a pasta onde a série já existe (matching em 3 camadas: `tmdb_id` → título normalizado → fuzzy ≥ 88%).
  - Atualiza o catálogo incrementalmente ao concluir cada download.
- **Engine Turbo (SSD Staging + Chunks Paralelos):**
  - Baixa arquivos > 20 MB em chunks paralelos de 16 MB no SSD temporário (`TEMP_DIR`) com retry por chunk e proteção contra deadlock (`cancel_event`).
  - Valida tamanho exato + integridade do container via `ffprobe`.
  - Move atomicamente para o HDD com limpeza automática de arquivo parcial em caso de falha.
- **Failover Automático de Disco:** verifica espaço livre no SSD e no HD de destino antes de baixar (`MIN_FREE_DISK_GB`); se o disco principal atingir o limite, redireciona automaticamente para o disco em `LIBRARY_DIRS` com maior espaço livre e avisa no Telegram.
- **Extração Autocontida de Arquivos Compactados (Zero Pacotes no SO):**
  - **RAR** (RAR4, RAR5 e multi-volume `.part01.rar` / `.r00`) via `unrar2-cffi` (streaming direto para disco com baixo uso de RAM, sem precisar instalar `unrar` no sistema).
  - **7-Zip** (`.7z` single e `.7z.001+` split) via `py7zr`.
  - **ZIP** (`.zip`, `.zip.001+`, `.z01+`) e **TAR** (`.tar`, `.tar.gz`, `.tgz`, `.tar.bz2`, `.tar.xz`) nativos do Python.
  - Preserva legendas (`.srt`, `.ass`, `.ssa`, `.sub`, `.vtt`) acompanhando o vídeo e protege contra *path traversal* (*Zip Slip*).
- **Transcodificação Automática 4K → 1080p:** vídeos extraídos em 4K (`>= 3840x2160`) são convertidos automaticamente para 1080p H.265 (`libx265`, CRF 22, AAC 192k) via `ffmpeg`.
- **Metadados TMDb (API Direta + Fallback):** busca via `api.themoviedb.org/3` em PT-BR (fallback EN + legenda), nomeando pastas no padrão Jellyfin `Nome (Ano) {tmdb-XXXXX}` e gerando `info.txt`.
- **Comandos em Tempo Real:** `/fila`, `/scan` (com progresso ao vivo e lista de novos arquivos) e `/discos`.

---

## 🛠️ Pré-requisitos

- Python **3.10 ou superior**
- `ffmpeg` e `ffprobe` no `PATH` (validação de integridade e transcodificação 4K)
- SSD recomendado para cache temporário (`TEMP` / `/tmp`)
- Conta no [TMDb](https://www.themoviedb.org/) para API key gratuita *(opcional — sem ela usa `@tmdbinfobot` como fallback)*

---

## 🔑 Obtendo Credenciais da API Telegram

1. Acesse [my.telegram.org](https://my.telegram.org) → **API development tools**
2. Crie uma aplicação e copie `App api_id` e `App api_hash` para o `.env`
3. Use `python tools/check_chats.py` para descobrir o `CHAT_ID` do chat/grupo desejado

> 📺 **Dúvidas?** Assista a este [vídeo passo a passo no YouTube](https://www.youtube.com/watch?v=s7Ys5reuxHc)

---

## 📦 Instalação e Configuração

### 1. Clonar e Instalar
```bash
git clone <url-do-repositorio>
cd telegram_filmes_bot

python -m venv venv
.\venv\Scripts\activate   # Windows
source venv/bin/activate  # Linux/Mac

pip install -r requirements.txt
```

### 2. Configurar `.env`
Copie `.env-example` para `.env` e preencha:

```env
# Credenciais do Telegram (my.telegram.org)
API_ID=1234567
API_HASH=abcdef1234567890abcdef
SESSION_NAME=ZumbiBot

# ID do Chat/Grupo monitorado (descubra com: python tools/check_chats.py)
CHAT_ID=-100xxxxxxxxxx

# Pasta principal de destino (HDD)
DOWNLOAD_DIR=D:\Midia

# Múltiplos discos/pastas indexados no library.db e usados no failover (separados por ';')
# DOWNLOAD_DIR é incluído automaticamente se omitido.
LIBRARY_DIRS=D:\Midia;E:\Midia2

# Margem mínima livre (em GB) preservada em cada HD antes do failover automático
MIN_FREE_DISK_GB=5

# Metadados TMDb (gratuita em themoviedb.org → Settings → API → Developer)
ENABLE_TMDB=True
TMDB_API_KEY=sua_chave_aqui

# Conexões paralelas por arquivo (recomendado: 4–10)
WORKERS=10
```

### 3. Executar
```bash
python bot.py
```
Na primeira execução, o Telethon pedirá login com número de telefone e código de verificação.

---

## 📁 Estrutura de Pastas de Destino (Jellyfin/Plex)

```text
Midia/
├── Filmes/
│   └── Oppenheimer (2023) {tmdb-872585}/
│       ├── Oppenheimer (2023).mkv
│       ├── Oppenheimer (2023).srt       # (quando extraído de archive com legenda)
│       └── info.txt
├── Series/
│   └── The Last of Us {tmdb-100088}/
│       └── Season 01/
│           ├── The Last of Us - S01E01.mkv
│           └── info.txt
└── Outros/
    └── Nome do Arquivo/
        └── Nome do Arquivo.mp4
```

O identificador `{tmdb-XXXXX}` no nome da pasta permite reconhecimento automático e sem ambiguidade no **Jellyfin** e **Plex**.

---

## 🧠 Como Funciona o Pipeline

1. **Recepção (`handlers/messages.py`):** detecta vídeos e arquivos compactados (agrupando partes multi-volume pelo `group_id`).
2. **Parser + TMDb (`services/parser.py`, `services/metadata_fetcher.py`):** extrai título, temporada/episódio ou ano via regex e enriquece metadados PT-BR via API do TMDb.
3. **Detecção de Duplicatas (`services/library_manager.py`):** consulta `library.db` + confirmação no disco antes de enfileirar; se o filme ou episódio já existir, avisa o caminho e ignora o download.
4. **Failover de Disco (`services/disk_manager.py`):** valida espaço no `/tmp` e no disco de destino (`tamanho + MIN_FREE_DISK_GB`), redirecionando automaticamente para outro disco de `LIBRARY_DIRS` se necessário.
5. **Download Turbo + Validação (`services/downloader.py`):** baixa no SSD em chunks paralelos de 16 MB, valida tamanho e `ffprobe`, e move com rollback automático de parcial em caso de erro.
6. **Pós-processamento de Archives (`services/archive_handler.py`, `services/transcoder.py`):** extrai RAR/7z/ZIP/TAR com segurança, transcodifica 4K → 1080p H.265 se necessário, move vídeo + legendas (`services/media_organizer.py`) e registra no `library.db`.

---

## 🎮 Comandos no Telegram

| Comando | Descrição |
|---|---|
| `/fila` | Progresso em tempo real (`%`, velocidade, ETA) + itens pendentes |
| `/scan` | Reescaneia `LIBRARY_DIRS` com progresso ao vivo e lista novos arquivos encontrados |
| `/discos` | Exibe espaço livre e usado do SSD temporário e de cada disco em `LIBRARY_DIRS` |
| Resposta `Filme` / `Série` / `Outros` | Classificação manual quando o bot não identifica automaticamente |

### Exemplos de saída
```text
📚 Scan da Biblioteca Concluído!
🎬 Filmes: 156 | 📺 Séries: 52 | 🎞️ Total de arquivos: 640 | ⏱️ Duração: 0.2s
🆕 Novos encontrados (1):
• 🎬 Oppenheimer (2023)
```
```text
💾 Espaço em Disco:
• ⚡ Temp (/tmp): 78.4 GB livres (59% usado de 216 GB)
• 🟢 /mnt/Midia: 231.9 GB livres (75% usado de 916 GB)
• 🔴 /mnt/Midia2: 46.2 GB livres (95% usado de 916 GB)
```

---

## 📁 Estrutura Técnica

```text
├── bot.py                          # Ponto de entrada, limpeza de órfãos e startup
├── config/
│   ├── session.py                  # Instância TelegramClient
│   └── settings.py                 # Settings imutável (.env) + logger rotativo
├── models/
│   └── types.py                    # MediaType e MediaInfo (TypedDict)
├── handlers/
│   └── messages.py                 # /fila, /scan, /discos, ingestão e overrides
├── services/
│   ├── sqlite_base.py              # BaseSQLiteRepository (WAL, conexões, batch)
│   ├── queue_manager.py            # QueueRepository (queue.db)
│   ├── queue_worker.py             # DownloadWorker sequencial com retry
│   ├── library_manager.py          # LibraryRepository (library.db, matching 3 camadas)
│   ├── library_scanner.py          # LibraryScanner multi-HD em lote SQLite
│   ├── disk_manager.py             # Checagem preventiva e failover automático
│   ├── media_organizer.py          # Pastas Jellyfin, info.txt, move + legendas
│   ├── downloader.py               # Fast download paralelo + ffprobe
│   ├── archive_handler.py          # Strategy Pattern (RAR/7z/ZIP/TAR autocontido)
│   ├── transcoder.py               # Transcodificação automática 4K → 1080p H.265
│   ├── parser.py                   # Parser regex (stateless)
│   └── metadata_fetcher.py         # Strategy Pattern (TMDb API + @tmdbinfobot)
├── utils/
│   ├── formatters.py               # Formatação de mensagens Telegram
│   ├── path_tools.py               # commonpath seguro e safe_move_async
│   ├── telegram_helpers.py         # extract_filename e safe_edit
│   └── text_tools.py               # Normalização de títulos, release tags, ETA
├── tools/
│   ├── check_chats.py              # Descobre CHAT_ID dos seus chats/grupos
│   └── debug_imdb.py               # Debug de conversa com bots de metadados
└── tests/                          # Suíte de testes unitários
```

---

## 🧪 Testes

```bash
python tests/test_clean_architecture.py
python tests/test_parser.py
python tests/test_queue_logic.py
python tests/test_archive_handler.py
python tests/test_library.py
python tests/test_disk_manager.py
python tests/test_tmdb_api.py
```

---

## ⚖️ Licença

Este projeto é para fins educacionais. Respeite as leis de direitos autorais da sua região.

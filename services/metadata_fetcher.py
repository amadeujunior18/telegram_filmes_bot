from abc import ABC, abstractmethod
import asyncio
import logging
import re
from typing import Any, Optional

import aiohttp
from rapidfuzz import fuzz
from telethon import TelegramClient
from telethon.tl.types import KeyboardButtonCallback, Message

from utils.telegram_helpers import safe_edit
from utils.text_tools import clean_query_text, sanitize_filename

logger = logging.getLogger("ZumbiBot")

METADATA_BOT_USER = "@tmdbinfobot"
TMDB_BASE_URL = "https://api.themoviedb.org/3"
TMDB_MIN_FUZZY_SCORE = 60
BOT_MIN_FUZZY_SCORE = 80

_YEAR_PARENS_RE = re.compile(r"\((\d{4})\)")
_VIDEO_EXT_RE = re.compile(r"\.(mp4|mkv|avi|ts|m4v)$", re.IGNORECASE)
_BTN_TITLE_YEAR_RE = re.compile(r"^(.*)\s\((\d{4})\)$")
_HEADER_RE = re.compile(r"\*\*?(.*?)\s\((\d{4})\)\*\*?")
_GENRES_RE = re.compile(r"🎭 \*\*Gêneros:\*\* (.*)")


class MetadataProvider(ABC):
    """Interface Strategy para provedores de metadados de mídia."""

    @abstractmethod
    async def fetch(
        self,
        query_name: str,
        media_type: str,
        status_msg: Any = None,
    ) -> Optional[dict]:
        """Retorna metadados normalizados ou None se não encontrado."""


class TmdbApiProvider(MetadataProvider):
    """Provedor que consulta a API REST oficial do TMDb via aiohttp."""

    def __init__(self, api_key: str, timeout: int = 10):
        self.api_key = api_key
        self.timeout = timeout

    async def fetch(
        self,
        query_name: str,
        media_type: str,
        status_msg: Any = None,
    ) -> Optional[dict]:
        if not query_name or len(query_name) < 3:
            return None

        year_match = _YEAR_PARENS_RE.search(query_name)
        query_year = year_match.group(1) if year_match else None
        query_clean = clean_query_text(_YEAR_PARENS_RE.sub("", query_name))
        search_type = "tv" if media_type == "serie" else "movie"

        await safe_edit(status_msg, f"🔎 Consultando TMDb: `{query_clean}`...")
        logger.info(
            f"🌐 TMDb API: buscando '{query_clean}' como {search_type}"
            + (f" ({query_year})" if query_year else "")
        )

        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout)
            ) as session:
                result = await self._search(session, search_type, query_clean, "pt-BR", query_year)
                if not result:
                    result = await self._search(session, search_type, query_clean, "en-US", query_year)
                if not result:
                    logger.warning(f"⚠️ TMDb: nenhum resultado para '{query_clean}'")
                    return None

                if not self._is_valid_match(query_clean, result, search_type):
                    return None

                tmdb_id = result["id"]
                details = await self._fetch_details(session, search_type, tmdb_id, "pt-BR") or result
                return self._build_metadata(result, details, search_type, media_type, tmdb_id)

        except asyncio.TimeoutError:
            logger.warning(f"⚠️ TMDb API: timeout após {self.timeout}s para '{query_clean}'")
            return None
        except aiohttp.ClientResponseError as e:
            if e.status == 401:
                logger.error("❌ TMDb API: chave inválida (HTTP 401). Verifique TMDB_API_KEY no .env")
            else:
                logger.error(f"❌ TMDb API: erro HTTP {e.status} para '{query_clean}'")
            return None
        except Exception as e:
            logger.error(f"❌ TMDb API: {type(e).__name__}: {e}")
            return None

    def _is_valid_match(self, query_clean: str, result: dict, search_type: str) -> bool:
        title_field = "name" if search_type == "tv" else "title"
        original_field = "original_name" if search_type == "tv" else "original_title"
        found_title = result.get(title_field, "")
        original_title = result.get(original_field, "")

        score = max(
            fuzz.token_sort_ratio(query_clean.lower(), found_title.lower()),
            fuzz.token_sort_ratio(query_clean.lower(), original_title.lower()),
        )
        if score < TMDB_MIN_FUZZY_SCORE:
            logger.warning(
                f"⚠️ TMDb: match fraco ({score}%) entre '{query_clean}' e '{found_title}' / '{original_title}'"
            )
            return False

        logger.info(f"✅ TMDb: encontrado '{found_title}' (original: '{original_title}', score {score}%)")
        return True

    def _build_metadata(
        self,
        result: dict,
        details: dict,
        search_type: str,
        media_type: str,
        tmdb_id: int,
    ) -> dict:
        if search_type == "movie":
            title = details.get("title") or result.get("title", "")
            date_field = details.get("release_date") or result.get("release_date", "")
        else:
            title = details.get("name") or result.get("name", "")
            date_field = details.get("first_air_date") or result.get("first_air_date", "")

        year = date_field[:4] if date_field else None
        synopsis = details.get("overview") or result.get("overview", "")
        genres_list = details.get("genres", [])
        genres = ", ".join(g["name"] for g in genres_list) if genres_list else ""

        official_name = sanitize_filename(title)
        final_name = f"{official_name} ({year})" if media_type == "movie" and year else official_name

        return {
            "official_name": official_name,
            "year": year,
            "final_name": final_name,
            "genres": genres,
            "synopsis": synopsis,
            "type": media_type,
            "tmdb_id": tmdb_id,
        }

    async def _search(
        self,
        session: aiohttp.ClientSession,
        search_type: str,
        query: str,
        language: str,
        year: Optional[str] = None,
    ) -> Optional[dict]:
        url = f"{TMDB_BASE_URL}/search/{search_type}"
        params = {"api_key": self.api_key, "query": query, "language": language, "page": 1}
        if year:
            params["first_air_date_year" if search_type == "tv" else "primary_release_year"] = year
        async with session.get(url, params=params) as resp:
            resp.raise_for_status()
            data = await resp.json()
        results = data.get("results", [])
        return results[0] if results else None

    async def _fetch_details(
        self,
        session: aiohttp.ClientSession,
        search_type: str,
        tmdb_id: int,
        language: str,
    ) -> Optional[dict]:
        url = f"{TMDB_BASE_URL}/{search_type}/{tmdb_id}"
        params = {"api_key": self.api_key, "language": language}
        try:
            async with session.get(url, params=params) as resp:
                resp.raise_for_status()
                return await resp.json()
        except Exception:
            return None


class TmdbBotProvider(MetadataProvider):
    """Provedor fallback via conversa privada com @tmdbinfobot."""

    def __init__(self, client: TelegramClient, timeout: int = 15):
        self.client = client
        self.timeout = timeout

    async def fetch(
        self,
        query_name: str,
        media_type: str,
        status_msg: Any = None,
    ) -> Optional[dict]:
        if not query_name or len(query_name) < 3:
            return None

        query_clean = clean_query_text(query_name)
        cmd_prefix = "/serie" if media_type == "serie" else "/filme"

        logger.info(f"🔎 Consultando bot externo: {cmd_prefix} {query_clean}")
        await safe_edit(status_msg, f"🔎 Consultando TMDb via bot: `{query_clean}`...")

        try:
            async with self.client.conversation(METADATA_BOT_USER, timeout=self.timeout) as conv:
                await conv.send_message(f"{cmd_prefix} {query_clean}")
                response: Message = await conv.get_response()

                if not response.reply_markup:
                    return None

                best_btn, score, backup_title, backup_year = self._find_best_button(
                    response.reply_markup, query_clean
                )
                if not best_btn or score < BOT_MIN_FUZZY_SCORE:
                    return None

                logger.info(f"🖱️ Clicando em: {best_btn.text} (Score: {score})")
                await response.click(text=best_btn.text)

                try:
                    details_msg = await conv.get_response(timeout=10)
                    details_text = details_msg.text
                except asyncio.TimeoutError:
                    updated = await self.client.get_messages(METADATA_BOT_USER, ids=response.id)
                    details_text = updated.text

                return parse_details(details_text, media_type, backup_title, backup_year)

        except asyncio.TimeoutError:
            logger.warning(
                f"⚠️ @tmdbinfobot não respondeu dentro do timeout de {self.timeout}s para: {query_clean}"
            )
            return None
        except Exception as e:
            logger.error(f"❌ Erro ao consultar @tmdbinfobot: {type(e).__name__}: {e}")
            return None

    @staticmethod
    def _find_best_button(reply_markup: Any, query_clean: str):
        best_btn = None
        highest_score = 0
        backup_title = ""
        backup_year = None

        for row in reply_markup.rows:
            for button in row.buttons:
                if isinstance(button, KeyboardButtonCallback) and button.data != b"ignore":
                    clean_btn_text = button.text.replace("📺", "").replace("🎬", "").strip()
                    match = _BTN_TITLE_YEAR_RE.match(clean_btn_text)
                    title_found = match.group(1).strip() if match else clean_btn_text
                    year_found = match.group(2) if match else None

                    score = fuzz.token_sort_ratio(query_clean.lower(), title_found.lower())
                    if score > highest_score:
                        highest_score = score
                        best_btn = button
                        backup_title = title_found
                        backup_year = year_found

        return best_btn, highest_score, backup_title, backup_year


# ---------------------------------------------------------------------------
# Helpers de aplicação e fachada retrocompatível
# ---------------------------------------------------------------------------

def apply_metadata_to_info(info: dict, meta: dict) -> dict:
    """Aplica metadados retornados pelo TMDb ao dicionário de mídia."""
    info["name"] = meta["final_name"]
    for key in ("year", "synopsis", "genres", "tmdb_id"):
        if meta.get(key):
            info[key] = meta[key]
    if info.get("type") == "unknown" and meta.get("type"):
        info["type"] = meta["type"]
    return info


async def enrich_media_info(
    info: dict,
    *,
    api_key: str = "",
    client: Optional[TelegramClient] = None,
    fallback_query: str = "",
    status_msg: Any = None,
) -> bool:
    """
    Enriquece `info` in-place usando API do TMDb (preferencial) ou @tmdbinfobot.
    Retorna True se houve enriquecimento.
    """
    search_name = info.get("name", "")
    if "arquivo" in search_name.lower() or "desconhecido" in search_name.lower():
        if fallback_query:
            search_name = fallback_query.replace("\n", " ").strip()
    search_name = _VIDEO_EXT_RE.sub("", search_name).strip()

    search_type = info["type"] if info.get("type") not in (None, "unknown") else "movie"

    provider: Optional[MetadataProvider] = None
    if api_key:
        provider = TmdbApiProvider(api_key)
    elif client is not None:
        provider = TmdbBotProvider(client)

    if provider is None:
        return False

    meta = await provider.fetch(search_name, search_type, status_msg=status_msg)

    # Fallback: tenta a 1ª linha da legenda/nome alternativo se a primeira busca falhou
    if meta is None and api_key and fallback_query:
        alt_query = fallback_query.split("\n")[0].strip()
        if len(alt_query) >= 3 and alt_query.lower() != search_name.lower():
            logger.info(f"🔄 Fallback TMDb: buscando por '{alt_query}'")
            meta = await provider.fetch(alt_query, search_type, status_msg=status_msg)

    if not meta:
        return False

    apply_metadata_to_info(info, meta)
    return True


async def fetch_metadata_tmdb(
    query_name: str,
    media_type: str,
    api_key: str,
    timeout: int = 10,
    status_msg: Any = None,
) -> Optional[dict]:
    """Fachada para consulta direta na API do TMDb."""
    return await TmdbApiProvider(api_key, timeout=timeout).fetch(
        query_name, media_type, status_msg=status_msg
    )


async def fetch_metadata(
    client: TelegramClient,
    query_name: str,
    media_type: str,
    timeout: int = 15,
    status_msg: Any = None,
) -> Optional[dict]:
    """Fachada para consulta via @tmdbinfobot."""
    return await TmdbBotProvider(client, timeout=timeout).fetch(
        query_name, media_type, status_msg=status_msg
    )


def parse_details(
    text: str,
    media_type: str,
    fallback_title: str = "",
    fallback_year: Optional[str] = None,
) -> dict:
    """Extrai informações do texto da ficha técnica do @tmdbinfobot."""
    header_match = _HEADER_RE.search(text)

    title = header_match.group(1).strip() if header_match else fallback_title
    year = header_match.group(2) if header_match else fallback_year
    title = title.replace("[", "").replace("]", "").replace("*", "").strip()

    genres_match = _GENRES_RE.search(text)
    genres = genres_match.group(1).strip() if genres_match else ""

    synopsis = text.split("Sinopse:")[-1].strip() if "Sinopse:" in text else ""

    official_name = sanitize_filename(title if title else fallback_title)
    final_year = year if year else fallback_year
    final_name = f"{official_name} ({final_year})" if media_type == "movie" and final_year else official_name

    return {
        "official_name": official_name,
        "year": final_year,
        "final_name": final_name,
        "genres": genres,
        "synopsis": synopsis,
        "type": media_type,
    }

import logging
import re
from typing import Optional

from utils.text_tools import clean_release_name, sanitize_filename

logger = logging.getLogger("ZumbiBot")

_LEADING_HASHTAG_RE = re.compile(r"^#\w+\s*")
_DOT_UNDERSCORE_RE = re.compile(r"[._]+")
_SERIE_PATTERNS = (
    re.compile(r"(?:S|Season|Temp)\s?(\d{1,2}).{0,3}(?:E|Ep|Episode|Episodio)\s?(\d{1,3})", re.IGNORECASE),
    re.compile(r"\b(\d{1,2})x(\d{1,3})\b", re.IGNORECASE),
)
_LEADING_NUMBER_RE = re.compile(r"^\s*(\d{1,4})")
_TRAILING_SEASON_RE = re.compile(r"\s(?:Part|Season|S|Vol)?\s*(\d{1,2})$", re.IGNORECASE)
_EP_FALLBACK_RE = re.compile(r"\b(?:EP|EPISODIO|EPISÓDIO|EPISODE)[.\- ]*(\d{1,4})", re.IGNORECASE)
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")

_BAD_NAME_TOKENS = ("Desconhecido", "Desconhecida", "Temporada", "Season")


def _extract_trailing_season(raw_name: str) -> tuple[str, int]:
    """Extrai temporada implícita no final do título (ex: 'Dr Stone Part 2')."""
    match = _TRAILING_SEASON_RE.search(raw_name)
    if match:
        return raw_name[:match.start()].strip(), int(match.group(1))
    return raw_name, 1


def _match_standard_series(raw_text: str, clean_text: str) -> Optional[dict]:
    """Detecta séries no formato padrão (S01E01, 1x01, Temp 1 Ep 2)."""
    for pattern in _SERIE_PATTERNS:
        match = pattern.search(clean_text) or pattern.search(raw_text)
        if match:
            season = int(match.group(1))
            episode = int(match.group(2))
            clean_title = clean_release_name(raw_text[:match.start()])
            name = sanitize_filename(clean_title or "Serie Desconhecida")
            return {
                "type": "serie",
                "name": name,
                "season": season,
                "episode": f"S{season:02d}E{episode:02d}",
            }
    return None


def _match_anime_dash(clean_text: str) -> Optional[dict]:
    """Detecta animes/episódios separados por ' - ' (ex: 'Spy x Family 3 - 08')."""
    if " - " not in clean_text:
        return None

    part_name, _, part_episode = clean_text.rpartition(" - ")
    ep_match = _LEADING_NUMBER_RE.match(part_episode.strip())
    if not ep_match:
        return None

    episode = int(ep_match.group(1))
    raw_name, season = _extract_trailing_season(part_name.strip())
    clean_title = clean_release_name(raw_name)
    name = sanitize_filename(clean_title or "Anime Desconhecido")
    return {
        "type": "serie",
        "name": name,
        "season": season,
        "episode": f"S{season:02d}E{episode:03d}",
    }


def _match_episode_fallback(raw_text: str) -> Optional[dict]:
    """Fallback para padrões 'EP 01', 'Episódio 19', etc."""
    ep_match = _EP_FALLBACK_RE.search(raw_text)
    if not ep_match:
        return None

    episode = int(ep_match.group(1))
    raw_title = raw_text[:ep_match.start()]
    if not raw_title.strip():
        raw_title = raw_text[ep_match.end():]

    clean_title, season = _extract_trailing_season(clean_release_name(raw_title))
    name = sanitize_filename(clean_title or "Anime Desconhecido")
    return {
        "type": "serie",
        "name": name,
        "season": season,
        "episode": f"S{season:02d}E{episode:03d}",
    }


def _match_movie_by_year(raw_text: str, clean_text: str) -> Optional[dict]:
    """Detecta filmes pela presença de um ano (19xx / 20xx)."""
    year_match = _YEAR_RE.search(clean_text) or _YEAR_RE.search(raw_text)
    if not year_match:
        return None

    year = year_match.group(1)
    clean_title = clean_release_name(raw_text[:year_match.start()])
    name = sanitize_filename(f"{clean_title} ({year})" if clean_title else f"Filme Desconhecido ({year})")
    return {"type": "movie", "name": name, "year": year}


def _analyze_text(text_to_analyze: str, fallback_filename: str) -> dict:
    """Executa a cadeia de detecção em ordem de prioridade sobre um texto."""
    if not text_to_analyze:
        return {"type": "unknown", "name": "", "year": None}

    normalized = _LEADING_HASHTAG_RE.sub("", text_to_analyze).replace("#", "")
    clean_text = _DOT_UNDERSCORE_RE.sub(" ", normalized)

    for matcher in (
        lambda: _match_standard_series(normalized, clean_text),
        lambda: _match_anime_dash(clean_text),
        lambda: _match_episode_fallback(normalized),
        lambda: _match_movie_by_year(normalized, clean_text),
    ):
        result = matcher()
        if result is not None:
            return result

    clean_title = clean_release_name(normalized)
    return {
        "type": "unknown",
        "name": sanitize_filename(clean_title if clean_title else fallback_filename),
        "year": None,
    }


def _is_low_quality_result(result: dict) -> bool:
    """Indica se o nome extraído é vazio, genérico ou ruidoso."""
    name = result["name"].strip()
    return (
        not name
        or len(name) < 3
        or name.isdigit()
        or "\n" in name
        or any(token in name for token in _BAD_NAME_TOKENS)
    )


def parse_filename(filename: str, message_text: str = "") -> dict:
    """Detecta se a mídia é Filme ou Série comparando legenda e nome do arquivo."""
    res_msg = _analyze_text(message_text or "", filename)
    res_file = _analyze_text(filename or "", filename)

    # 1. Legenda com classificação concreta e nome válido tem prioridade
    if res_msg["type"] != "unknown" and not _is_low_quality_result(res_msg):
        logger.info(f"Legenda Identificada: {res_msg}")
        return res_msg

    # 2. Nome do arquivo com classificação concreta e nome válido
    if res_file["type"] != "unknown" and not _is_low_quality_result(res_file):
        logger.info(f"Arquivo Identificado: {res_file}")
        return res_file

    # 3. Ambos unknown: prefere a legenda se tiver nome limpo
    if not _is_low_quality_result(res_msg):
        logger.info(f"Ambos unknown. Usando nome da legenda: {res_msg['name']}")
        return res_msg

    logger.info(f"Usando fallback final (Arquivo): {res_file}")
    return res_file

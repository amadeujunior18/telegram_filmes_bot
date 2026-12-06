import re
import unicodedata
from typing import Optional

_SEPARATOR_RE = re.compile(r"[._:]+")
_MENTION_RE = re.compile(r"@\w+")
_BRACKETS_RE = re.compile(r"[\[\]\(\)\{\}]")
_DASH_SEP_RE = re.compile(r"\s+-\s+")
_MULTI_SPACE_RE = re.compile(r"\s+")
_INVALID_WIN_CHARS_RE = re.compile(r'[<>:"/\\|?*]')
_QUERY_CLEAN_RE = re.compile(r"[^a-zA-Z0-9áéíóúâêîôûãõçÁÉÍÓÚÂÊÎÔÛÃÕÇ ]+")
_TMDB_TAG_RE = re.compile(r"\{tmdb-\d+\}", re.IGNORECASE)
_YEAR_PARENS_RE = re.compile(r"\(\d{4}\)")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9 ]+")
_SEASON_EP_RE = re.compile(r"S(\d{1,2})E(\d{1,4})", re.IGNORECASE)

_RELEASE_TAG_PATTERNS = [
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\b(?:19|20)\d{2}\b",
        r"\b(1080p|720p|480p|2160p|4k|8k)\b",
        r"\b(x264|x265|h264|h265|hevc|av1|divx|xvid)\b",
        r"\b(web-?dl|web-?rip|bluray|bdrip|brrip|hdtv|dvdrip|camrip|ts|tc)\b",
        r"\b(aac|ac3|dts|eac3|atmos|truehd|flac|mp3)\b",
        r"\b(dual|audio|dublado|legendado|sub|multi|pt-br|org)\b",
        r"\b(repack|proper|extended|director'?s cut|uncut)\b",
        r"\b(FHD|HD|SD)\b",
    )
]


def format_time(seconds: float) -> str:
    """Formata segundos em HH:MM:SS ou MM:SS."""
    if seconds <= 0:
        return "--:--"
    total = int(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}" if hours > 0 else f"{minutes:02d}:{secs:02d}"


def format_speed(speed_kb: float) -> str:
    """Formata velocidade em KB/s ou MB/s."""
    if speed_kb >= 1024:
        return f"{speed_kb / 1024:.1f} MB/s"
    return f"{speed_kb:.0f} KB/s"


def sanitize_filename(name: str) -> str:
    """Remove caracteres proibidos no Windows."""
    result = _INVALID_WIN_CHARS_RE.sub("", name).strip()
    return result if result else "arquivo"


def clean_query_text(text: str) -> str:
    """Remove pontuação/símbolos mantendo letras acentuadas e números para busca."""
    cleaned = _QUERY_CLEAN_RE.sub(" ", text)
    return _MULTI_SPACE_RE.sub(" ", cleaned).strip()


def normalize_title(text: str) -> str:
    """Normaliza título para comparação/indexação (sem acentos, ano, {tmdb-...} ou pontuação)."""
    if not text:
        return ""
    cleaned = _TMDB_TAG_RE.sub(" ", text)
    cleaned = _YEAR_PARENS_RE.sub(" ", cleaned)
    decomposed = unicodedata.normalize("NFKD", cleaned)
    ascii_only = decomposed.encode("ascii", "ignore").decode("ascii").lower()
    alnum = _NON_ALNUM_RE.sub(" ", ascii_only)
    return _MULTI_SPACE_RE.sub(" ", alnum).strip()


def extract_season_episode(episode_str: Optional[str]) -> tuple[Optional[int], Optional[int]]:
    """Extrai (season, episode) de strings como 'S01E06' ou 'S02E012'."""
    if not episode_str:
        return None, None
    match = _SEASON_EP_RE.search(str(episode_str))
    if not match:
        return None, None
    return int(match.group(1)), int(match.group(2))


def clean_release_name(text: str) -> str:
    """Limpa tags de release scene, mantendo o título legível."""
    if not text:
        return ""

    text = _SEPARATOR_RE.sub(" ", text)
    text = _MENTION_RE.sub("", text)
    text = text.replace("#", "")

    for pattern in _RELEASE_TAG_PATTERNS:
        text = pattern.sub("", text)

    text = _BRACKETS_RE.sub("", text)
    text = _DASH_SEP_RE.sub(" ", text)
    text = _MULTI_SPACE_RE.sub(" ", text)

    return text.strip()

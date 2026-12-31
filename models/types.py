from enum import Enum
from typing import Optional, TypedDict


class MediaType(str, Enum):
    MOVIE = "movie"
    SERIE = "serie"
    UNKNOWN = "unknown"


class MediaInfo(TypedDict, total=False):
    type: str
    name: str
    year: Optional[str]
    season: int
    episode: str
    tmdb_id: int
    genres: str
    synopsis: str

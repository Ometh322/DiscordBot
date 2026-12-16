"""Слой SoundCloud: поиск треков (yt-dlp, scsearch) с фильтром GACHI/ГАЧИ
и свежие ссылки на аудиопоток перед проигрыванием.

Токены не нужны: yt-dlp работает с публичным веб-клиентом SoundCloud и
поддерживает его годами. Клиент синхронный — из asyncio вызывать через
asyncio.to_thread.
"""

import logging
import os
import random
import re
from dataclasses import dataclass
from typing import List, Optional

import yt_dlp

log = logging.getLogger(__name__)

GACHI_RE = re.compile(r"gachi|гачи|right version", re.IGNORECASE)

# Вариации запросов для случайной выборки по языку
SEARCH_QUERIES = {
    "ru": [
        "гачи", "гачи ремикс", "гачи микс", "гачи музыка", "гачи фонк",
        "гачи right version", "гачимучи ремикс", "гачи трек", "right version",
    ],
    "ang": [
        "gachi", "gachi remix", "gachimuchi", "gachi mix",
        "gachi mashup", "gachi phonk", "gachi bass boosted",
        "right version", "right version remix", "gachi edit",
        "van darkholme remix", "billy herrington remix",
    ],
}

YDL_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noprogress": True,
    "socket_timeout": 20,
    "retries": 2,
}

# Плоский поиск: один API-запрос, без извлечения потоков для каждого трека
# (полное извлечение происходит только в fresh_url для играющего трека)
YDL_SEARCH_OPTS = {**YDL_OPTS, "extract_flat": "in_playlist"}

# ytsearch не умеет offset — берём страницу побольше и режем случайное окно
YT_SEARCH_PAGE = 40

# YouTube player client (через .env YTDLP_PLAYER_CLIENT, напр. "tv,web_safari").
# Датацентровые IP часто ловят 403 на дефолтных клиентах — client можно поменять.
PLAYER_CLIENT = [c.strip() for c in os.getenv("YTDLP_PLAYER_CLIENT", "").split(",")
                 if c.strip()]


def _ydl_opts_stream() -> dict:
    opts = {**YDL_OPTS, "format": "bestaudio/best"}
    if PLAYER_CLIENT:
        opts["extractor_args"] = {"youtube": {"player_client": PLAYER_CLIENT}}
    return opts


class SoundCloudError(Exception):
    """Базовая ошибка обращения к SoundCloud."""


class ScUnavailable(SoundCloudError):
    pass


class TrackUnavailable(SoundCloudError):
    pass


@dataclass
class Track:
    track_id: str
    title: str = ""
    artist: str = ""  # uploader
    duration: int = 0  # секунды
    page_url: str = ""
    source: str = "sc"  # sc | yt

    @property
    def full_id(self) -> str:
        # sc-треки остаются без префикса (совместимость с базой),
        # чужие платформы префиксуются, чтобы не путались id
        return self.track_id if self.source == "sc" else f"{self.source}:{self.track_id}"

    @property
    def name(self) -> str:
        return f"{self.artist} — {self.title}".strip(" —")

    @classmethod
    def from_entry(cls, entry: dict, source: str = "sc") -> "Track":
        return cls(
            track_id=str(entry.get("id", "")),
            title=entry.get("title", "") or "Без названия",
            artist=entry.get("uploader", "") or entry.get("uploader_id", "") or "",
            duration=int(entry.get("duration") or 0),
            page_url=entry.get("webpage_url", "") or entry.get("url", ""),
            source=source,
        )


def is_gachi(track: Track) -> bool:
    return bool(GACHI_RE.search(f"{track.artist} {track.title}"))


def detect_lang(track: Track) -> str:
    """Язык трека для каталога: кириллическая гачи — ru, иначе ang."""
    return "ru" if "гачи" in f"{track.artist} {track.title}".lower() else "ang"


class SoundCloud:
    """Синхронный клиент. Каждый вызов создаёт свой YoutubeDL, поэтому
    параллельные вызовы из нескольких потоков безопасны (client_id
    кэшируется на уровне класса yt-dlp)."""

    def __init__(self):
        pass

    def search(
        self,
        query: str,
        count: int = 20,
        offset: int = 0,
        gachi_only: bool = True,
    ) -> List[Track]:
        """Ищет треки; при gachi_only оставляет только GACHI/ГАЧИ в названии.

        Плоский поиск — быстро (один запрос); потоки не извлекаются."""
        opts = dict(YDL_SEARCH_OPTS)
        opts["playlistend"] = offset + count
        if offset:
            opts["playliststart"] = offset + 1
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(
                    f"scsearch{offset + count}:{query}", download=False
                )
        except yt_dlp.utils.DownloadError as e:
            log.warning("SoundCloud search '%s' -> %s", query, e)
            raise ScUnavailable(f"поиск недоступен ({str(e)[:120]})") from e

        entries = (info or {}).get("entries") or []
        tracks = [Track.from_entry(e, source="sc") for e in entries if e]
        if gachi_only:
            tracks = [t for t in tracks if is_gachi(t)]
        return tracks

    def search_youtube(
        self,
        query: str,
        count: int = 10,
        gachi_only: bool = True,
    ) -> List[Track]:
        """Поиск по YouTube (yt-dlp, ytsearch). Offset не поддерживается —
        берём страницу побольше и отрезаем случайное окно для разнообразия."""
        try:
            with yt_dlp.YoutubeDL(YDL_SEARCH_OPTS) as ydl:
                info = ydl.extract_info(f"ytsearch{YT_SEARCH_PAGE}:{query}", download=False)
        except yt_dlp.utils.DownloadError as e:
            log.warning("YouTube search '%s' -> %s", query, e)
            raise ScUnavailable(f"поиск YouTube недоступен ({str(e)[:120]})") from e

        entries = [e for e in ((info or {}).get("entries") or []) if e]
        if len(entries) > count:
            start = random.randint(0, len(entries) - count)
            entries = entries[start:start + count]
        tracks = [Track.from_entry(e, source="yt") for e in entries]
        if gachi_only:
            tracks = [t for t in tracks if is_gachi(t)]
        return tracks

    def fresh_url(self, track: Track) -> str:
        """Свежая ссылка на аудиопоток (подписи протухают — SC и YT alike)."""
        if not track.page_url:
            raise TrackUnavailable(f"нет ссылки на трек ({track.name})")
        try:
            with yt_dlp.YoutubeDL(_ydl_opts_stream()) as ydl:
                info = ydl.extract_info(track.page_url, download=False)
        except yt_dlp.utils.DownloadError as e:
            msg = str(e)
            low = msg.lower()
            if "403" in msg or "404" in msg or "unavailable" in low:
                raise TrackUnavailable(f"трек недоступен ({track.name})") from e
            if "sign in" in low:  # age-gate / bot-check: без кук не обойти
                raise TrackUnavailable(
                    f"трек требует входа в Google ({track.name})"
                ) from e
            raise ScUnavailable(f"источник недоступен ({msg[:120]})") from e

        url = (info or {}).get("url")
        if not url:
            fmts = info.get("formats") or []
            http_audio = [
                f for f in fmts
                if f.get("protocol") in ("http", "https")
                and f.get("acodec") not in (None, "none")
            ]
            if http_audio:
                url = http_audio[0]["url"]
            elif fmts:
                url = fmts[-1]["url"]
        if not url:
            raise TrackUnavailable(f"нет аудиопотока у трека ({track.name})")
        return url

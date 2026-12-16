"""Локальный каталог треков (SQLite): быстрая случайная выборка для /gachi.

Каталог наполняется результатами поисков (и прогревается при старте бота);
выборка идёт из базы за миллисекунды — сеть нужна только для свежей ссылки
на поток играющего трека (fresh_url). История проигрываний хранится
на сервер и переживает перезапуск.
"""

import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import List, Optional

import config
from services.soundcloud import Track

log = logging.getLogger(__name__)

RECENT_EXCLUDE_N = 60  # сколько последних треков сервера не повторять
FAILS_TO_EXCLUDE = 2   # после стольких неудач воспроизведения трек не выбирается


def _pick_query(where: str, args: list, exclude: set, count: int):
    def run(con):
        if exclude:
            marks = ",".join("?" * len(exclude))
            return con.execute(
                f"SELECT track_id,title,artist,duration,page_url FROM tracks "
                f"WHERE {where} AND track_id NOT IN ({marks}) "
                f"ORDER BY RANDOM() LIMIT ?",
                (*args, *exclude, count),
            ).fetchall()
        return con.execute(
            f"SELECT track_id,title,artist,duration,page_url FROM tracks "
            f"WHERE {where} ORDER BY RANDOM() LIMIT ?",
            (*args, count),
        ).fetchall()
    return run


class Catalog:
    def __init__(self, db_path: Optional[Path] = None):
        self._db_path = str(db_path or config.DB_PATH)
        self._init_db()

    # ---- инфраструктура ----

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self._db_path)
        con.execute("PRAGMA journal_mode=WAL")
        return con

    def _run(self, fn):
        """Соединение закрывается всегда (with по con лишь коммитит)."""
        with closing(self._connect()) as con, con:
            return fn(con)

    def _init_db(self) -> None:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)

        def setup(con):
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS tracks (
                    track_id  TEXT PRIMARY KEY,
                    title     TEXT NOT NULL DEFAULT '',
                    artist    TEXT NOT NULL DEFAULT '',
                    duration  INTEGER NOT NULL DEFAULT 0,
                    page_url  TEXT NOT NULL DEFAULT '',
                    lang      TEXT NOT NULL DEFAULT 'ang',
                    added_at  REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS plays (
                    guild_id  INTEGER NOT NULL,
                    track_id  TEXT NOT NULL,
                    played_at REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (guild_id, track_id)
                );
                CREATE TABLE IF NOT EXISTS approvals (
                    guild_id  INTEGER NOT NULL,
                    track_id  TEXT NOT NULL,
                    user_id   INTEGER NOT NULL,
                    created_at REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (guild_id, track_id, user_id)
                );
                CREATE TABLE IF NOT EXISTS requests (
                    guild_id     INTEGER NOT NULL,
                    user_id      INTEGER NOT NULL,
                    track_id     TEXT NOT NULL,
                    requested_at REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_requests_guild
                    ON requests (guild_id, requested_at);
                """
            )
            # миграция: счётчик неудачных воспроизведений (age-gate, 403 и т.п.)
            cols = {r[1] for r in con.execute("PRAGMA table_info(tracks)")}
            if "fails" not in cols:
                con.execute(
                    "ALTER TABLE tracks ADD COLUMN fails INTEGER NOT NULL DEFAULT 0"
                )

        self._run(setup)

    # ---- API ----

    def upsert(self, tracks: List[Track], lang: str) -> int:
        """Добавляет треки в каталог (существующие не трогает)."""
        now = time.time()
        rows = [
            (t.full_id, t.title, t.artist, int(t.duration), t.page_url, lang, now)
            for t in tracks
            if t.track_id and t.page_url
        ]
        if not rows:
            return 0
        self._run(lambda con: con.executemany(
            "INSERT OR IGNORE INTO tracks "
            "(track_id, title, artist, duration, page_url, lang, added_at) "
            "VALUES (?,?,?,?,?,?,?)",
            rows,
        ))
        return len(rows)

    def count(self, lang: Optional[str] = None) -> int:
        q = "SELECT COUNT(*) FROM tracks"
        args: tuple = ()
        if lang:
            q += " WHERE lang=?"
            args = (lang,)
        return self._run(lambda con: con.execute(q, args).fetchone()[0])

    def recent_ids(self, guild_id: int) -> set:
        """ID последних проигранных треков сервера (для отсева повторов)."""
        rows = self._run(lambda con: con.execute(
            "SELECT track_id FROM plays WHERE guild_id=? "
            "ORDER BY played_at DESC LIMIT ?",
            (guild_id, RECENT_EXCLUDE_N),
        ).fetchall())
        return {r[0] for r in rows}

    @staticmethod
    def _row_to_track(r) -> Track:
        track_id = r[0]
        if track_id.startswith("yt:"):  # в базе храним с префиксом
            src, tid = "yt", track_id[3:]
        else:
            src, tid = "sc", track_id
        return Track(track_id=tid, title=r[1], artist=r[2],
                     duration=r[3], page_url=r[4], source=src)

    def mark_fail(self, track_id: str) -> None:
        """Отметить неудачное воспроизведение; 2+ неудачи — трек не выбирается."""
        self._run(lambda con: con.execute(
            "UPDATE tracks SET fails = fails + 1 WHERE track_id=?", (track_id,)
        ))

    def pick(self, lang: Optional[str], count: int, guild_id: Optional[int],
             source: Optional[str] = None) -> List[Track]:
        """Случайные треки кроме последних проигранных на сервере.

        lang: 'ru'/'ang' или None (оба языка).
        source: 'sc' — только SoundCloud, 'yt' — только YouTube, None — все.
        Треки с 2+ неудачами воспроизведения исключаются (если кроме них
        ничего нет — используются и они)."""
        exclude = self.recent_ids(guild_id) if guild_id is not None else set()
        conds = []
        args: list = []
        if lang:
            conds.append("lang=?")
            args.append(lang)
        if source == "yt":
            conds.append("track_id LIKE 'yt:%'")
        elif source == "sc":
            conds.append("track_id NOT LIKE 'yt:%'")
        conds.append("fails < 2")
        where = " AND ".join(conds)
        rows = self._run(_pick_query(where, args, exclude, count))
        if not rows and (conds or exclude):  # только «плохие» треки — берём из них
            fallback_where = " AND ".join(conds[:-1]) or "1=1"
            rows = self._run(_pick_query(fallback_where, args, exclude, count))
        return [self._row_to_track(r) for r in rows]

    def pick_liked(self, guild_id: int, count: int) -> List[Track]:
        """Случайные одобренные (♂) треки сервера; недавние исключаются,
        а если исключено всё — повторяем лучше, чем молчим."""
        base = (
            "SELECT t.track_id,t.title,t.artist,t.duration,t.page_url "
            "FROM approvals a JOIN tracks t ON t.track_id = a.track_id "
            "WHERE a.guild_id=? "
        )
        exclude = self.recent_ids(guild_id)
        rows = []
        if exclude:
            marks = ",".join("?" * len(exclude))
            rows = self._run(lambda con: con.execute(
                f"{base}AND a.track_id NOT IN ({marks}) "
                f"ORDER BY RANDOM() LIMIT ?",
                (guild_id, *exclude, count),
            ).fetchall())
        if not rows:  # ничего не исключено или всё недавно играло
            rows = self._run(lambda con: con.execute(
                f"{base}ORDER BY RANDOM() LIMIT ?",
                (guild_id, count),
            ).fetchall())
        return [self._row_to_track(r) for r in rows]

    def mark_played(self, guild_id: int, tracks: List[Track]) -> None:
        now = time.time()
        self._run(lambda con: con.executemany(
            "INSERT OR REPLACE INTO plays (guild_id, track_id, played_at) "
            "VALUES (?,?,?)",
            [(guild_id, t.full_id, now) for t in tracks if t.track_id],
        ))

    # ---- гачирусы и одобрения ----

    def add_request(self, guild_id: int, user_id: int, tracks: List[Track]) -> None:
        """Кто заказал треки (для топа гачирусов)."""
        now = time.time()
        self._run(lambda con: con.executemany(
            "INSERT INTO requests (guild_id, user_id, track_id, requested_at) "
            "VALUES (?,?,?,?)",
            [(guild_id, user_id, t.full_id, now) for t in tracks if t.track_id],
        ))

    def approvals_add(self, guild_id: int, track_id: str, user_id: int) -> bool:
        """Одобрение ♂ (один раз на трек от пользователя). False — уже было."""
        cur = self._run(lambda con: con.execute(
            "INSERT OR IGNORE INTO approvals "
            "(guild_id, track_id, user_id, created_at) VALUES (?,?,?,?)",
            (guild_id, track_id, user_id, time.time()),
        ))
        return cur.rowcount > 0

    def top_requesters(self, guild_id: int, days: Optional[int] = None,
                       limit: int = 10) -> list:
        """[(user_id, count)] — кто заказал больше всех (days=None — за всё время)."""
        q = "SELECT user_id, COUNT(*) c FROM requests WHERE guild_id=?"
        args: list = [guild_id]
        if days:
            q += " AND requested_at > ?"
            args.append(time.time() - days * 86400)
        q += " GROUP BY user_id ORDER BY c DESC LIMIT ?"
        args.append(limit)
        return self._run(lambda con: con.execute(q, args).fetchall())

    def top_tracks(self, guild_id: int, limit: int = 10) -> list:
        """[(title, artist, count)] — топ треков по одобрениям ♂."""
        q = (
            "SELECT t.title, t.artist, COUNT(*) c FROM approvals a "
            "JOIN tracks t ON t.track_id = a.track_id "
            "WHERE a.guild_id=? GROUP BY a.track_id "
            "ORDER BY c DESC, t.title LIMIT ?"
        )
        return self._run(lambda con: con.execute(q, (guild_id, limit)).fetchall())

"""Слэш-команды поиска и воспроизведения GACHI-музыки из SoundCloud."""

import asyncio
import logging
import random
from typing import Literal

import discord
from discord import app_commands
from discord.ext import commands, tasks

from services.catalog import Catalog
from services.gifs import attach_random_gif
from services.interactions import safe_defer, safe_edit, safe_followup, safe_respond
from services.player import PlayerControls, PlayerManager, fmt_duration
from services.soundcloud import (
    SEARCH_QUERIES,
    SoundCloud,
    SoundCloudError,
    detect_lang,
    is_gachi,
)

log = logging.getLogger(__name__)

# Случайная страница выдачи для разнообразия сетевого поиска
SEARCH_OFFSETS = (0, 10, 20, 30)
WARMUP_MIN_PER_LANG = 30  # до скольких треков прогревать каталог при старте
EMPTY_CHANNEL_CHECK_MINUTES = 5  # период проверки «бот не один ли в канале»


class Music(commands.Cog):
    def __init__(self, bot: discord.Client):
        self.bot = bot
        self.sc = SoundCloud()
        self.catalog = Catalog()
        self.players = PlayerManager(bot, self.sc, self.catalog)

    async def cog_load(self):
        asyncio.get_running_loop().create_task(self._warmup_catalog())
        self.empty_channel_loop.start()

    def cog_unload(self):
        self.empty_channel_loop.cancel()

    async def _warmup_catalog(self):
        """Фоновый прогрев: если языка мало в каталоге — ищем и добавляем."""
        try:
            await self.bot.wait_until_ready()
        except RuntimeError:
            return  # бот не запущен (тестовый прогон)
        for lang in ("ru", "ang"):
            if await asyncio.to_thread(self.catalog.count, lang) >= WARMUP_MIN_PER_LANG:
                continue
            query = random.choice(SEARCH_QUERIES[lang])
            try:
                tracks = await asyncio.to_thread(self.sc.search, query, count=30)
            except SoundCloudError as e:
                log.warning("Прогрев каталога %s: %s", lang, e)
                continue
            added = await asyncio.to_thread(self.catalog.upsert, tracks, lang)
            log.info("Каталог %s: +%d (всего %d)", lang, added,
                     await asyncio.to_thread(self.catalog.count, lang))

    # ---- проверка пустого канала ----

    @tasks.loop(minutes=EMPTY_CHANNEL_CHECK_MINUTES)
    async def empty_channel_loop(self):
        """Раз в 5 минут: если бот в голосовом канале совсем один —
        останавливаем плеер и выходим."""
        welcome = self.bot.get_cog("Welcome")
        if welcome is not None and getattr(welcome, "_greeting_active", False):
            return  # звучит приветствие — следующий тик разберётся
        for guild in list(self.bot.guilds):
            vc = guild.voice_client
            if not (vc and vc.is_connected() and vc.channel):
                continue
            if any(not m.bot for m in vc.channel.members):
                continue  # в канале есть живые слушатели
            channel_name = vc.channel.name
            player = self.players.get(guild)
            cleared = player.stop()  # стоп музыки + очистка очереди
            try:
                await vc.disconnect(force=True)
                log.info(
                    "В канале %s никого, кроме бота — вышел (очищено треков: %d)",
                    channel_name, cleared,
                )
            except Exception:
                log.exception("Выход из пустого канала %s", channel_name)

    @empty_channel_loop.before_loop
    async def _wait_ready(self):
        try:
            await self.bot.wait_until_ready()
        except RuntimeError:
            self.empty_channel_loop.cancel()  # бот не запущен (тестовый прогон)

    # ---- вспомогательное ----

    async def _connect_to_author(self, interaction: discord.Interaction) -> bool:
        """Подключает бота к каналу автора команды. False — если отказали."""
        channel = interaction.user.voice.channel
        vc = interaction.guild.voice_client
        try:
            if vc is None:
                await channel.connect()
            elif vc.channel != channel:
                await safe_followup(interaction,
                    f"Я сейчас в другом канале ({vc.channel.mention}) — "
                    "подойди туда или попроси /leave."
                )
                return False
        except (discord.ClientException, TimeoutError) as e:
            # TimeoutError — голосовой шлюз не ответил за отведённое время
            # (нестабильный канал до Discord, напр. через DPI-обход)
            log.exception("Подключение к %s: %s", channel, e)
            await safe_followup(interaction,
                "❌ Голосовой шлюз не ответил — не смог подключиться. "
                "Попробуй ещё раз через минуту."
            )
            return False
        return True

    # ---- /play ----

    @app_commands.command(
        name="play",
        description="Найти любой трек на SoundCloud и поставить в очередь",
    )
    @app_commands.describe(query="Что искать (название / исполнитель)")
    @app_commands.guild_only()
    async def play(self, interaction: discord.Interaction, query: str):
        if not interaction.user.voice or not interaction.user.voice.channel:
            await safe_respond(interaction, 
                "Зайди в голосовой канал — я подключусь к тебе 🎧", ephemeral=True
            )
            return

        await safe_defer(interaction)
        player = self.players.get(interaction.guild)
        player.text_channel = interaction.channel

        try:
            tracks = await asyncio.to_thread(
                self.sc.search, query, count=10, gachi_only=False
            )
            if not tracks:  # на SoundCloud пусто — пробуем YouTube
                tracks = await asyncio.to_thread(
                    self.sc.search_youtube, query, count=10, gachi_only=False
                )
        except SoundCloudError as e:
            await safe_followup(interaction, f"❌ Поиск недоступен: {e}")
            return

        if not tracks:
            await safe_followup(interaction,
                f"По запросу «{query}» ничего не нашлось 🤷"
            )
            return
        track = tracks[0]

        # GACHI-треки с такого поиска тоже копим в каталог
        gachi_found = [t for t in tracks if is_gachi(t)]
        if gachi_found:
            by_lang = {"ru": [], "ang": []}
            for t in gachi_found:
                by_lang[detect_lang(t)].append(t)
            for l, group in by_lang.items():
                if group:
                    await asyncio.to_thread(self.catalog.upsert, group, l)
        await asyncio.to_thread(
            self.catalog.add_request, interaction.guild_id,
            interaction.user.id, [track],
        )

        if not await self._connect_to_author(interaction):
            return

        position = await player.enqueue(track, announce_start=False)

        embed = discord.Embed(title=track.title or "Без названия")
        embed.set_author(name="Найдено на SoundCloud")
        embed.add_field(name="Исполнитель", value=track.artist or "—", inline=True)
        embed.add_field(
            name="Длительность", value=fmt_duration(track.duration), inline=True
        )
        embed.url = track.page_url
        gif = attach_random_gif(embed)
        extra = {"file": gif} if gif else {}  # file=None отправлять нельзя
        await safe_followup(interaction,
            "▶ Играю" if position == 1 else f"➕ В очереди (позиция {position})",
            embed=embed,
            view=PlayerControls(player),
            **extra,
        )

    # ---- /gachi ----

    @app_commands.command(
        name="gachi",
        description="Добавить случайные GACHI-треки в очередь",
    )
    @app_commands.describe(
        count="Сколько треков добавить (1–10)",
        language="Язык: ru — искать «гачи…» (по умолчанию), ang — «gachi…»",
        source="Источник: все (по умолчанию), soundcloud или youtube",
    )
    @app_commands.guild_only()
    async def gachi(
        self,
        interaction: discord.Interaction,
        count: app_commands.Range[int, 1, 10],
        language: Literal["ru", "ang"] = "ru",
        source: Literal["все", "soundcloud", "youtube"] = "все",
    ):
        if not interaction.user.voice or not interaction.user.voice.channel:
            await safe_respond(interaction, 
                "Зайди в голосовой канал — я подключусь к тебе 🎧", ephemeral=True
            )
            return

        await safe_defer(interaction)
        player = self.players.get(interaction.guild)
        player.text_channel = interaction.channel
        lang = "ru" if language == "ru" else "ang"

        # 1) Быстрая выборка из локального каталога (по источнику)
        catalog_source = {"все": None, "soundcloud": "sc", "youtube": "yt"}[source]
        picked = await asyncio.to_thread(
            self.catalog.pick, lang, count, interaction.guild_id, catalog_source
        )

        # 2) Если каталог дал мало — сеть. «все»: SC + YT параллельно,
        #    один источник: два запроса на него
        last_error = None
        if len(picked) < count:
            pool = SEARCH_QUERIES[lang]
            offset = random.choice(SEARCH_OFFSETS)
            jobs = []
            if source in ("все", "soundcloud"):
                for q in random.sample(pool, k=1 if source == "все" else 2):
                    jobs.append(
                        asyncio.to_thread(self.sc.search, q, count=20, offset=offset)
                    )
            if source in ("все", "youtube"):
                for q in random.sample(pool, k=1 if source == "все" else 2):
                    jobs.append(asyncio.to_thread(self.sc.search_youtube, q, count=10))

            results = await asyncio.gather(*jobs, return_exceptions=True)
            candidates, last_error = [], None
            for res in results:
                if isinstance(res, BaseException):
                    last_error = res
                    log.warning("Поиск (источник) не удался: %s", res)
                    continue
                log.info("Источник вернул %d кандидатов", len(res))
                candidates.extend(res)

            # Всё найденное — в каталог (он растёт сам)
            if candidates:
                await asyncio.to_thread(self.catalog.upsert, candidates, lang)

            recent = await asyncio.to_thread(
                self.catalog.recent_ids, interaction.guild_id
            )
            already = {t.full_id for t in picked}
            fresh = [
                t for t in candidates
                if t.full_id not in recent and t.full_id not in already
            ]
            if not fresh and candidates:  # всё играло — лучше повтор, чем пустота
                fresh = [t for t in candidates if t.full_id not in already]
            random.shuffle(fresh)
            picked.extend(fresh[: count - len(picked)])

        if not picked:
            msg = f"❌ Поиск недоступен: {last_error}" if last_error \
                else "Не нашлось GACHI-треков, попробуй ещё раз 🤷"
            await safe_followup(interaction, msg)
            return

        # Подключаемся к каналу автора
        if not await self._connect_to_author(interaction):
            return

        await asyncio.to_thread(self.catalog.mark_played, interaction.guild_id, picked)
        await asyncio.to_thread(
            self.catalog.add_request, interaction.guild_id, interaction.user.id, picked
        )
        for t in picked:
            await player.enqueue(t)

        lines = [
            f"{i}. **{t.title}** — {t.artist} ({fmt_duration(t.duration)})"
            for i, t in enumerate(picked, start=1)
        ]
        embed = discord.Embed(
            title=f"🎶 Добавлено: {len(picked)} "
                  f"({'гачи' if language == 'ru' else 'gachi'} · "
                  f"{'SC+YT' if source == 'все' else source})",
            description="\n".join(lines),
        )
        gif = attach_random_gif(embed)
        extra = {"file": gif} if gif else {}  # file=None отправлять нельзя
        await safe_followup(interaction,
            "▶ Первый уже играет" if len(picked) > 1 else "▶ Играю",
            embed=embed,
            view=PlayerControls(player),
            **extra,
        )

    # ---- /skip ----

    @app_commands.command(name="skip", description="Пропустить текущий трек")
    @app_commands.guild_only()
    async def skip(self, interaction: discord.Interaction):
        player = self.players.get(interaction.guild)
        vc = interaction.guild.voice_client
        if not (vc and (vc.is_playing() or vc.is_paused())):
            await safe_respond(interaction, 
                "Сейчас ничего не играет.", ephemeral=True
            )
            return
        title = player.current.title if player.current else "?"
        await player.skip()
        await safe_respond(interaction, f"⏭ Пропустил: **{title}**")

    # ---- /stop ----

    @app_commands.command(name="stop", description="Остановить музыку и очистить очередь")
    @app_commands.guild_only()
    async def stop(self, interaction: discord.Interaction):
        player = self.players.get(interaction.guild)
        cleared = player.stop()
        note = f" (из очереди убрал {cleared})" if cleared else ""
        await safe_respond(interaction, f"⏹ Остановлено{note}.")

    # ---- /queue ----

    @app_commands.command(name="queue", description="Что сейчас играет и что дальше")
    @app_commands.guild_only()
    async def queue_cmd(self, interaction: discord.Interaction):
        player = self.players.get(interaction.guild)
        if not player.current and not player.queue:
            await safe_respond(interaction, 
                "Очередь пуста. Добавь что-нибудь через /gachi 🎵"
            )
            return

        lines = []
        if player.radio:
            lang = {"ru": "гачи-ru", "ang": "gachi-ang", None: "все языки"}.get(
                player.radio_lang, "все языки"
            )
            lines.append(f"📻 **Радио включено** ({lang}) — очередь не пустеет")
        if player.current:
            lines.append(
                f"▶ **{player.current.title}** — {player.current.artist} "
                f"({fmt_duration(player.current.duration)})"
            )
        for i, t in enumerate(player.queue[:10], start=1):
            lines.append(f"{i}. {t.title} — {t.artist} ({fmt_duration(t.duration)})")
        if len(player.queue) > 10:
            lines.append(f"…и ещё {len(player.queue) - 10}")

        embed = discord.Embed(title="🎼 Очередь", description="\n".join(lines))
        await safe_respond(interaction, embed=embed)

    # ---- /liked ----

    @app_commands.command(
        name="liked",
        description="Случайные одобренные ♂ треки сервера",
    )
    @app_commands.describe(count="Сколько треков добавить (1–10)")
    @app_commands.guild_only()
    async def liked(self, interaction: discord.Interaction,
                    count: app_commands.Range[int, 1, 10] = 3):
        if not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message(
                "Зайди в голосовой канал — я подключусь к тебе 🎧", ephemeral=True
            )
            return

        await safe_defer(interaction)
        player = self.players.get(interaction.guild)
        player.text_channel = interaction.channel

        picked = await asyncio.to_thread(
            self.catalog.pick_liked, interaction.guild_id, count
        )
        if not picked:
            await safe_followup(interaction,
                "На сервере ещё нет ♂-одобрений — жми ♂ под «Сейчас играет», "
                "и они появятся здесь."
            )
            return

        if not await self._connect_to_author(interaction):
            return

        await asyncio.to_thread(self.catalog.mark_played, interaction.guild_id, picked)
        await asyncio.to_thread(
            self.catalog.add_request, interaction.guild_id, interaction.user.id, picked
        )
        for t in picked:
            await player.enqueue(t)

        lines = [
            f"{i}. **{t.title}** — {t.artist} ({fmt_duration(t.duration)})"
            for i, t in enumerate(picked, start=1)
        ]
        embed = discord.Embed(
            title=f"♂ Одобренное: {len(picked)}",
            description="\n".join(lines),
        )
        gif = attach_random_gif(embed)
        extra = {"file": gif} if gif else {}
        await safe_followup(interaction,
            "▶ Первый уже играет" if len(picked) > 1 else "▶ Играю",
            embed=embed,
            view=PlayerControls(player),
            **extra,
        )

    # ---- /radio ----

    @app_commands.command(
        name="radio",
        description="Радио: когда очередь пустеет, бот сам ставит случайный трек",
    )
    @app_commands.describe(mode="выкл — выключить; иначе язык потока (по умолчанию все)")
    @app_commands.guild_only()
    async def radio(self, interaction: discord.Interaction,
                    mode: Literal["все", "ru", "ang", "выкл"] = "все"):
        player = self.players.get(interaction.guild)
        vc = interaction.guild.voice_client

        if mode == "выкл":
            player.radio = False
            await interaction.response.send_message("📻 Радио выключено.")
            return

        if not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message(
                "Зайди в голосовой канал — я подключусь к тебе 🎧", ephemeral=True
            )
            return

        player.radio = True
        player.radio_lang = None if mode == "все" else mode

        await safe_defer(interaction)
        if not await self._connect_to_author(interaction):
            player.radio = False  # не зашли в канал — радио «висеть включённым» не должно
            return

        playing = vc and (vc.is_playing() or vc.is_paused())
        label = {"все": "все языки", "ru": "только гачи-ru", "ang": "только gachi-ang"}[mode]
        if not playing:
            # очередь пуста и радио включено — play_next сам подберёт трек
            await player.play_next(announce=False)
        await safe_followup(interaction, f"📻 Радио включено: {label}.")

    # ---- /top ----

    @app_commands.command(
        name="top",
        description="Топ гачирусов сервера и чарт треков по ♂-одобрениям",
    )
    @app_commands.guild_only()
    async def top(self, interaction: discord.Interaction):
        gid = interaction.guild_id
        week = await asyncio.to_thread(self.catalog.top_requesters, gid, 7, 10)
        total = await asyncio.to_thread(self.catalog.top_requesters, gid, None, 10)
        chart = await asyncio.to_thread(self.catalog.top_tracks, gid, 10)

        def user_name(uid: int) -> str:
            member = interaction.guild.get_member(uid)
            return member.display_name if member else f"<@{uid}>"

        def fmt(rows, mapper):
            return "\n".join(
                f"{i}. {mapper(row)}" for i, row in enumerate(rows, start=1)
            ) or "—"

        embed = discord.Embed(title="🏆 Гачирусы сервера")
        embed.add_field(
            name="Неделя (кто заказывал)",
            value=fmt(week, lambda r: f"{user_name(r[0])} — {r[1]}"),
            inline=False,
        )
        embed.add_field(
            name="За всё время",
            value=fmt(total, lambda r: f"{user_name(r[0])} — {r[1]}"),
            inline=False,
        )
        embed.add_field(
            name="♂ Чарт треков (одобрения)",
            value=fmt(chart, lambda r: f"**{r[0]}** — {r[1]} ♂×{r[2]}"),
            inline=False,
        )
        embed.set_footer(text="♂ — кнопка одобрения под «Сейчас играет»")
        await safe_respond(interaction, embed=embed)

    # ---- /leave ----

    @app_commands.command(name="leave", description="Выйти из голосового канала")
    @app_commands.guild_only()
    async def leave(self, interaction: discord.Interaction):
        if not interaction.guild.voice_client:
            await safe_respond(interaction, 
                "Меня нет в голосовом канале.", ephemeral=True
            )
            return
        await self.players.get(interaction.guild).disconnect()
        await safe_respond(interaction, "👋 Вышел из канала.")


async def setup(bot):
    await bot.add_cog(Music(bot))

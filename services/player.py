"""Очередь воспроизведения на гильдию и пайплайн FFmpeg.

Поток: очередь треков (только id) -> свежая mp3-ссылка через audio.getById
-> FFmpegPCMAudio (стрим по https) -> Discord.
"""

import asyncio
import logging
import random
import time
from collections import deque
from typing import List, Optional

import discord

import config
from services.catalog import Catalog
from services.gifs import attach_random_gif
from services.interactions import safe_defer, safe_edit, safe_respond
from services.soundcloud import (
    SoundCloud,
    SoundCloudError,
    Track,
    TrackUnavailable,
)

log = logging.getLogger(__name__)

# Переподключение к CDN при обрыве стрима (флаги идут до -i)
FFMPEG_BEFORE_OPTIONS = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
IDLE_DISCONNECT_SECONDS = 5 * 60

# Случайный заголовок у «Сейчас играет»
NOW_PLAYING_TITLES = (
    "▶ Сейчас играет",
    "♂ Dungeon Disco ♂",
    "Славянский Зал Славы",
    "Сейчас играет (Right Version)",
    "Гачимучи Чарт ♂",
    "🎵 Зал гачи-славы 🎵",
)


def fmt_duration(seconds: int) -> str:
    m, s = divmod(int(seconds), 60)
    return f"{m}:{s:02d}"


class GuildPlayer:
    """Состояние плеера одной гильдии: очередь, текущий трек, автовыход."""

    def __init__(self, bot: discord.Client, guild: discord.Guild, sc: SoundCloud,
                 catalog: Optional[Catalog] = None):
        self.bot = bot
        self.guild = guild
        self.sc = sc
        self.catalog = catalog  # для ♂-одобрений
        self.queue: List[Track] = []
        self.current: Optional[Track] = None
        self.played: deque = deque(maxlen=100)  # история для кнопки «назад»
        self.text_channel: Optional[discord.abc.Messageable] = None
        self._idle_task: Optional[asyncio.Task] = None
        self._suppress_next = False  # приветствие останавливает трек без смены очереди
        self._play_retries = 0       # повторы запуска при переподключении голоса
        self._error_retry = False    # одна повторная попытка при ошибке потока
        self._play_lock: Optional[asyncio.Lock] = None  # сериализация play_next
        self.radio = False           # автодиджей: очередь пустеет — сами ставим трек
        self.radio_lang: Optional[str] = None  # 'ru'/'ang'/None = все
        # учёт позиции текущего трека для возобновления после приветствия
        self._track_started: Optional[float] = None  # monotonic
        self._paused_total: float = 0.0
        self._pause_started: Optional[float] = None
        self._resume_offset: float = 0.0  # секунды для следующего запуска потока

    @property
    def voice(self) -> Optional[discord.VoiceClient]:
        return self.guild.voice_client

    # ---- публичное API (вызывается из cog'а) ----

    async def enqueue(self, track: Track, announce_start: bool = False) -> int:
        """Добавить трек. Возвращает позицию: 1 = играет сейчас."""
        self.queue.append(track)
        if not self.current and not (self.voice and self.voice.is_playing()):
            await self.play_next(announce=announce_start)
            return 1
        return len(self.queue)

    async def skip(self) -> bool:
        """Пропустить текущий трек. True — если что-то играло."""
        vc = self.voice
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()  # after-callback сам запустит следующий трек
            return True
        await self.play_next()
        return False

    async def prev(self) -> bool:
        """Вернуть предыдущий трек (текущий встанет после него)."""
        if not self.played:
            return False
        prev_track = self.played.pop()
        if self.current is not None:
            self.queue.insert(0, self.current)
        self.queue.insert(0, prev_track)
        vc = self.voice
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()  # after-callback сам запустит предыдущий трек
        else:
            await self.play_next(announce=True)
        return True

    def pause_for_greeting(self) -> bool:
        """Останавливает текущий трек для приветствия, НЕ двигая очередь и
        запоминая позицию. True — если музыка играла (после приветствия
        вызвать resume_after_greeting)."""
        vc = self.voice
        if not (vc and (vc.is_playing() or vc.is_paused())):
            return False
        now = time.monotonic()
        if self._pause_started is not None:  # стоял на паузе кнопкой
            self._paused_total += now - self._pause_started
            self._pause_started = None
        if self._track_started is not None:
            self._resume_offset = max(
                0.0, now - self._track_started - self._paused_total
            )
        self._suppress_next = True
        vc.stop()
        return True

    async def resume_after_greeting(self) -> None:
        """Возвращает трек, прерванный приветствием, — с прежней позиции."""
        if self.current is None:
            await self.play_next()  # прерывать было нечего — просто очередь
            return
        track, self.current = self.current, None
        self.queue.insert(0, track)
        await self.play_next(announce=False)

    def pause_music(self) -> None:
        """Пауза с учётом времени (для возобновления по позиции)."""
        vc = self.voice
        if vc and vc.is_playing() and self._pause_started is None:
            vc.pause()
            self._pause_started = time.monotonic()

    def resume_music(self) -> None:
        vc = self.voice
        if vc and vc.is_paused():
            vc.resume()
            if self._pause_started is not None:
                self._paused_total += time.monotonic() - self._pause_started
                self._pause_started = None

    def stop(self) -> int:
        """Остановить воспроизведение и очистить очередь. Возвращает размер очереди."""
        cleared = len(self.queue)
        self.queue.clear()
        self.current = None
        self.radio = False  # явный стоп гасит и радио
        self._cancel_idle()
        vc = self.voice
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()
        return cleared

    async def disconnect(self) -> None:
        self.queue.clear()
        self.current = None
        self.radio = False
        self._cancel_idle()
        vc = self.voice
        if vc:
            await vc.disconnect(force=True)

    # ---- внутреннее ----

    async def play_next(self, announce: bool = True) -> None:
        """Берёт следующий трек из очереди и запускает.

        Сериализуется локом: ретраи при переподключении голоса, возобновление
        после приветствия и enqueue могут прийти одновременно — без лока они
        гоняются за один VoiceClient («Already playing audio»)."""
        if self._play_lock is None:
            self._play_lock = asyncio.Lock()
        async with self._play_lock:
            await self._play_next_locked(announce)

    async def _play_next_locked(self, announce: bool) -> None:
        self._cancel_idle()

        if self.current is not None:  # сыгравшее — в историю для «назад»
            self.played.append(self.current)

        radio_picks = 0  # защита от бесконечного цикла на битом каталоге
        while True:
            if not self.queue and self.radio and self.catalog is not None \
                    and radio_picks < 5:
                # радио: очередь пустеет — сам подкидываем случайный трек
                radio_picks += 1
                try:
                    tracks = await asyncio.to_thread(
                        self.catalog.pick, self.radio_lang, 1, self.guild.id
                    )
                except Exception:
                    log.exception("Радио: выборка из каталога не удалась")
                    tracks = []
                if tracks:
                    self.queue.append(tracks[0])
                    await asyncio.to_thread(
                        self.catalog.mark_played, self.guild.id, tracks
                    )
                else:
                    await self._notify("📻 Каталог кончился, радио приостановлено.")
                    self.radio = False
                    break

            if not self.queue:
                if radio_picks >= 5 and self.radio:
                    # 5 подборов подряд не сыграли — каталог забит мёртвыми треками
                    self.radio = False
                    await self._notify(
                        "📻 Радио приостановлено: треки каталога недоступны."
                    )
                break

            vc = self.voice
            if vc is None:
                self.queue.clear()
                self.current = None
                return

            track = self.queue.pop(0)
            offset, self._resume_offset = self._resume_offset, 0.0
            before = FFMPEG_BEFORE_OPTIONS
            if offset > 0.5:  # возобновление после приветствия — с позиции
                before = f"-ss {offset:.1f} " + FFMPEG_BEFORE_OPTIONS
            try:
                url = await asyncio.to_thread(self.sc.fresh_url, track)
                source = discord.FFmpegPCMAudio(
                    url,
                    executable=config.FFMPEG_PATH,
                    before_options=before,
                )
            except TrackUnavailable as e:
                if self.catalog is not None:
                    # age-gate/удалён/нет потока: копим неудачу, после 2-й
                    # трек перестаёт выбираться из каталога
                    await asyncio.to_thread(self.catalog.mark_fail, track.full_id)
                await self._notify(f"⚠️ Пропускаю: {e}")
                continue
            except SoundCloudError as e:
                await self._notify(f"⚠️ Источник недоступен, пропускаю трек: {e}")
                continue
            except Exception:
                log.exception("Ошибка подготовки трека %s", track.full_id)
                if self.catalog is not None:
                    await asyncio.to_thread(self.catalog.mark_fail, track.full_id)
                await self._notify("⚠️ Неожиданная ошибка, пропускаю трек.")
                continue

            self.current = track

            def _after(error):
                if error:
                    log.error("Ошибка воспроизведения: %s", error)
                if self._suppress_next:
                    # трек остановлен приветствием — очередь не двигаем
                    self._suppress_next = False
                    return
                if error and self.current is not None:
                    if not self._error_retry:
                        # 503/403/обрыв потока: одна повторная попытка с новой ссылкой
                        self._error_retry = True
                        self.queue.insert(0, self.current)
                        self._resume_offset = 0.0  # позиция после ошибки неизвестна
                        self.current = None
                        log.warning("Повторная попытка трека %s (свежая ссылка)",
                                    self.queue[0].full_id)
                    else:
                        # повтор тоже не удался — копим неудачу в каталоге
                        if self.catalog is not None:
                            self.catalog.mark_fail(self.current.full_id)
                        self.current = None
                # after() вызывается из потока аудио — переносим в цикл бота
                asyncio.run_coroutine_threadsafe(self.play_next(), self.bot.loop)

            try:
                vc.play(source, after=_after)
            except discord.ClientException as e:
                msg = str(e)
                if "Already playing" in msg:
                    # кто-то уже запустил звук (гонка с приветствием/ретраем):
                    # трек не сжигаем и не конкурируем — вернём в голову
                    self.queue.insert(0, track)
                    self._resume_offset = offset
                    self.current = None
                    log.warning("Already playing — трек %s вернулся в очередь", track.full_id)
                    return
                # голос переподключается (4006 и т.п.) — трек НЕ сжигаем:
                # вернём его в голову очереди с той же позицией и подождём
                self._play_retries += 1
                if self._play_retries <= 6:
                    log.warning(
                        "Голос ещё не готов (попытка %d) — жду 3 с, трек %s возвращён",
                        self._play_retries, track.full_id,
                    )
                    self.queue.insert(0, track)
                    self._resume_offset = offset  # позиция не теряется
                    self.current = None
                    await asyncio.sleep(3)
                    continue
                log.exception("VoiceClient.play(%s) — попытки исчерпаны", track.full_id)
                self.current = None
                self._play_retries = 0
                continue
            self._play_retries = 0
            self._error_retry = False  # трек стартовал — право на повтор истекло

            # трек стартовал — начинаем учёт позиции
            self._track_started = time.monotonic()
            self._paused_total = 0.0
            self._pause_started = None

            if announce:
                await self._now_playing()
            return

        # Очередь кончилась
        self.current = None
        self._start_idle()

    # ---- сообщения ----

    async def _notify(self, text: str) -> None:
        if not self.text_channel:
            return
        try:
            await self.text_channel.send(text)
        except discord.HTTPException:
            log.exception("Не удалось отправить сообщение")

    async def _now_playing(self) -> None:
        t = self.current
        if not t:
            return
        embed = discord.Embed(
            title=random.choice(NOW_PLAYING_TITLES),
            description=f"**{t.title}**",
        )
        embed.add_field(name="Исполнитель", value=t.artist or "—")
        embed.set_footer(text=f"Длительность: {fmt_duration(t.duration)}")
        embed.url = t.page_url
        gif = attach_random_gif(embed)
        extra = {"file": gif} if gif else {}  # file=None отправлять нельзя
        try:
            await self.text_channel.send(
                embed=embed, view=PlayerControls(self), **extra
            )
        except (discord.HTTPException, AttributeError):
            log.exception("Не удалось отправить 'Сейчас играет'")

    # ---- автовыход ----

    def _start_idle(self):
        self._cancel_idle()
        if self.voice:
            self._idle_task = self.bot.loop.create_task(self._idle_disconnect())

    def _cancel_idle(self) -> None:
        if self._idle_task:
            self._idle_task.cancel()
            self._idle_task = None

    async def _idle_disconnect(self) -> None:
        try:
            await asyncio.sleep(IDLE_DISCONNECT_SECONDS)
        except asyncio.CancelledError:
            return
        vc = self.voice
        if vc and not self.queue and not (vc.is_playing() or vc.is_paused()):
            await vc.disconnect(force=True)
            log.info("Автовыход из канала %s (гильдия %s): 5 минут простоя",
                     vc.channel, self.guild)


class PlayerControls(discord.ui.View):
    """Кнопки управления под сообщением «Сейчас играет»: ⏮ ⏸ ⏹ ⏭.

    Доступны всем, кто находится в голосовом канале вместе с ботом."""

    def __init__(self, player: GuildPlayer):
        super().__init__(timeout=None)
        self.player = player

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        user_v = interaction.user.voice
        bot_v = self.player.voice
        if not user_v or not user_v.channel:
            await safe_respond(interaction, 
                "Зайди в голосовой канал, чтобы управлять плеером 🎧", ephemeral=True
            )
            return False
        if bot_v and user_v.channel != bot_v.channel:
            await safe_respond(interaction, 
                f"Ты в другом канале — плеер управляется из {bot_v.channel.mention}",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(emoji="⏮️", style=discord.ButtonStyle.secondary)
    async def prev_button(self, interaction: discord.Interaction,
                          button: discord.ui.Button):
        if await self.player.prev():
            await safe_defer(interaction)
        else:
            await safe_respond(interaction, 
                "Предыдущего трека нет.", ephemeral=True
            )

    @discord.ui.button(emoji="⏸️", style=discord.ButtonStyle.primary)
    async def pause_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button):
        vc = self.player.voice
        if not vc or not (vc.is_playing() or vc.is_paused()):
            await safe_respond(interaction, 
                "Сейчас ничего не играет.", ephemeral=True
            )
            return
        if vc.is_paused():
            self.player.resume_music()
            button.emoji = "⏸️"
        else:
            self.player.pause_music()
            button.emoji = "▶️"
        await safe_edit(interaction, view=self)

    @discord.ui.button(emoji="⏭️", style=discord.ButtonStyle.secondary)
    async def skip_button(self, interaction: discord.Interaction,
                          button: discord.ui.Button):
        if await self.player.skip():
            await safe_defer(interaction)
        else:
            await safe_respond(interaction, 
                "Нечего пропускать.", ephemeral=True
            )

    @discord.ui.button(emoji="♂", style=discord.ButtonStyle.success)
    async def approve_button(self, interaction: discord.Interaction,
                             button: discord.ui.Button):
        track = self.player.current
        if not track:
            await safe_respond(interaction, 
                "Сейчас ничего не играет.", ephemeral=True
            )
            return
        if not self.player.catalog:
            await safe_respond(interaction, 
                "Одобрения недоступны.", ephemeral=True
            )
            return
        ok = await asyncio.to_thread(
            self.player.catalog.approvals_add,
            interaction.guild_id, track.full_id, interaction.user.id,
        )
        if ok:
            await safe_respond(interaction, 
                "♂ Одобрено! Трек пошёл в чарт.", ephemeral=True
            )
        else:
            await safe_respond(interaction, 
                "Ты уже одобрял этот трек ♂", ephemeral=True
            )

    @discord.ui.button(emoji="⏹️", style=discord.ButtonStyle.danger)
    async def stop_button(self, interaction: discord.Interaction,
                          button: discord.ui.Button):
        self.player.stop()
        await safe_edit(interaction, view=None)


class PlayerManager:
    def __init__(self, bot: discord.Client, sc: SoundCloud,
                 catalog: Optional[Catalog] = None):
        self.bot = bot
        self.sc = sc
        self.catalog = catalog
        self._players = {}

    def get(self, guild: discord.Guild) -> GuildPlayer:
        player = self._players.get(guild.id)
        if player is None:
            player = GuildPlayer(self.bot, guild, self.sc, self.catalog)
            self._players[guild.id] = player
        return player

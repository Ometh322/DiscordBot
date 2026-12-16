"""Загрузка конфигурации из .env и общие пути проекта."""

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
SOUNDS_DIR = DATA_DIR / "sounds"
GIFS_DIR = DATA_DIR / "gifs"
DB_PATH = DATA_DIR / "db.sqlite"
BINDINGS_PATH = DATA_DIR / "bindings.json"

load_dotenv(BASE_DIR / ".env")

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()

# Путь к FFmpeg. Если не задан в .env — берём бинарь из пакета
# imageio-ffmpeg (ставится через pip), последняя попытка — PATH.
FFMPEG_PATH = os.getenv("FFMPEG_PATH", "").strip()
if not FFMPEG_PATH:
    try:
        import imageio_ffmpeg

        FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        FFMPEG_PATH = "ffmpeg"

# Громкость приветствий (множитель): 10 = сильно громче; усиление делается
# фильтром FFmpeg с лимитером — без жёсткого цифрового перегруза
WELCOME_VOLUME = min(30.0, max(0.1, float(os.getenv("WELCOME_VOLUME", "10.0"))))

# YouTube player client для yt-dlp (через запятую, напр. "tv,web_safari").
# Датацентровые IP часто ловят 403 на потоках дефолтных клиентов —
# поменяв клиент, можно вылечить. Пусто = дефолт yt-dlp.
YTDLP_PLAYER_CLIENT = os.getenv("YTDLP_PLAYER_CLIENT", "").strip()


SOUNDS_README = """\
Звуки (data/sounds)

Два типа по имени файла:
  welcome_<ник|id>.mp3      — личное приветствие: играет при входе
                              участника в голосовой канал; если файлов
                              несколько (welcome_ник_2, …) — случайный.
                              ник = логин или отображаемое имя в нижнем
                              регистре без пробелов, или ID пользователя.
  random<что угодно>.mp3    — пул для /hello (если личного нет) и
                              наказаний рулетки; по таймеру НЕ играет.

Файлы без префикса автоматически не играют — только через /hello.

/hello — своё приветствие или случайный random…, кулдаун 3 с.
Если играла музыка — она приостанавливается и после звука
возобновляется с прежней позиции.
Загрузка: /sound вложением (до 10 МБ) или просто копированием сюда.
Форматы: mp3, ogg, wav, m4a, flac, opus.
"""

GIFS_README = """\
Гифки (data/gifs)

Случайная картинка отсюда прикрепляется к каждому сообщению
«Сейчас играет» (и ответам /gachi, /play) и проигрывается
анимацией прямо в Discord.

Форматы: gif, apng, png, jpg, webp (принимаем до 32 МБ).
В сообщения «Сейчас играет» идут гифки до 24 МБ — больше Discord
не даёт боту переотправить; сожми, если хочешь её в ротации.
Загрузка: /gif вложением или просто копированием сюда.
"""


def ensure_dirs() -> None:
    """Создаёт служебные каталоги (data/, data/sounds/, data/gifs/) и инструкции."""
    SOUNDS_DIR.mkdir(parents=True, exist_ok=True)
    readme = SOUNDS_DIR / "README.txt"
    if not readme.is_file():
        readme.write_text(SOUNDS_README, encoding="utf-8")
    GIFS_DIR.mkdir(parents=True, exist_ok=True)
    greadme = GIFS_DIR / "README.txt"
    if not greadme.is_file():
        greadme.write_text(GIFS_README, encoding="utf-8")

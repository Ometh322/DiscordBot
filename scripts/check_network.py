"""Проверка доступности источников музыки с этой машины.

Особенно полезно на ВМ с zapret: показывает, какой из поисков (SoundCloud /
YouTube) реально работает и где именно ломается. Запуск внутри контейнера:

    sudo docker compose exec bot python scripts/check_network.py

или снаружи:
    venv\\Scripts\\python scripts\\check_network.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services.soundcloud import SoundCloud, SoundCloudError


def main() -> None:
    sc = SoundCloud()

    print("== SoundCloud ==")
    try:
        tracks = sc.search("gachi", count=10)
        print(f"OK: поиск вернул {len(tracks)} gachi-треков")
        if tracks:
            url = sc.fresh_url(tracks[0])
            print(f"OK: свежая ссылка на поток получена ({url.split('/')[2]})")
    except SoundCloudError as e:
        print(f"FAIL: {e}")

    print("== YouTube ==")
    try:
        tracks = sc.search_youtube("gachi remix", count=10)
        print(f"OK: поиск вернул {len(tracks)} gachi-треков")
        if tracks:
            url = sc.fresh_url(tracks[0])
            print(f"OK: свежая ссылка на поток получена ({url.split('/')[2]})")
    except SoundCloudError as e:
        print(f"FAIL: {e}")
        print("   Если с хоста YouTube работает, а отсюда нет — домены YT")
        print("   не в hostlist zapret (youtube.com, googlevideo.com, ytimg.com)")
        print("   или стратегия для них не подходит (blockcheck по www.youtube.com).")


if __name__ == "__main__":
    main()

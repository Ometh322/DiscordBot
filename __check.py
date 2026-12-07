import sys
import tempfile
from pathlib import Path

sys.path.insert(0, ".")

from services.catalog import Catalog
from services.soundcloud import Track

sc = Track(track_id="123456", title="SC гачи", source="sc",
           page_url="https://soundcloud.com/x/123")
yt = Track(track_id="dQw4w9WgXcQ", title="YT гачи (Right Version)", source="yt",
           page_url="https://youtube.com/watch?v=dQw4w9WgXcQ")

tmp = Path(tempfile.gettempdir()) / "gachi_cat_src.sqlite"
for s in ("", "-wal", "-shm"):
    Path(str(tmp) + s).unlink(missing_ok=True)
cat = Catalog(tmp)
cat.upsert([sc, yt], "ang")

# фильтрация pick по источникам
sc_pick = cat.pick("ang", 10, None, source="sc")
yt_pick = cat.pick("ang", 10, None, source="yt")
all_pick = cat.pick("ang", 10, None)
assert [t.full_id for t in sc_pick] == ["123456"], sc_pick
assert [t.full_id for t in yt_pick] == ["yt:dQw4w9WgXcQ"], yt_pick
assert len(all_pick) == 2

# восстановленный yt-трек: full_id совпадает с ключом в базе (без двойного префикса)
assert yt_pick[0].track_id == "dQw4w9WgXcQ" and yt_pick[0].source == "yt"
cat.mark_played(1, [yt_pick[0]])
assert "yt:dQw4w9WgXcQ" in cat.recent_ids(1)
print("pick по источникам и восстановление full_id — OK")
for s in ("", "-wal", "-shm"):
    Path(str(tmp) + s).unlink(missing_ok=True)


async def t():
    import discord
    from bot import GachiBot

    b = GachiBot()
    for cog in ("cogs.music", "cogs.welcome", "cogs.gifs", "cogs.fun"):
        await b.load_extension(cog)
    print("команды:", sorted(c.name for c in b.tree.get_commands()))
    cmd = next(c for c in b.tree.get_commands() if c.name == "gachi")
    params = [(p.name, p.required, getattr(p, "choices", None) and
               [ch.value for ch in p.choices]) for p in cmd.parameters]
    print("/gachi параметры:", params)


asyncio.run(t())

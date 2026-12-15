import asyncio
import sys

sys.path.insert(0, ".")

import services.player as p
from services.soundcloud import SoundCloudError


class FakeVC:
    def __init__(self, fail_msg):
        self.fail_msg = fail_msg
        self.started = []

    def play(self, source, after=None):
        raise p.discord.ClientException(None, self.fail_msg)

    def is_connected(self):
        return True


class DummyPlayer(p.GuildPlayer):
    def __init__(self, fail_msg):
        self.queue = [p.Track(track_id="1", title="t", page_url="https://x/1")]
        self.current = None
        self._resume_offset = 0.0
        self._suppress_next = False
        self._play_retries = 0
        self._track_started = None
        self._paused_total = 0.0
        self._pause_started = None
        self.played = __import__("collections").deque(maxlen=100)
        self._play_lock = None
        self.guild = type("G", (), {"id": 1})()
        self._fail_msg = fail_msg
        self.notified = []

    def fresh_url(self, track):  # поток «доступен» — доходим до vc.play
        return "https://x/stream.mp3"

    @property
    def voice(self):
        return FakeVC(self._fail_msg)

    async def _notify(self, msg):
        self.notified.append(msg)

    def _cancel_idle(self):
        pass

    def _start_idle(self):
        pass


async def t():
    # Already playing: трек возвращается в очередь, никакого сжигания
    gp = DummyPlayer("Already playing audio.")
    await gp.play_next(announce=False)
    assert len(gp.queue) == 1 and gp.queue[0].track_id == "1", gp.queue
    assert gp.current is None
    print("Already playing -> трек вернулся в голову очереди — OK")

    # ClientException (не already): 6 ретраев с возвратом трека
    gp2 = DummyPlayer("Not connected to voice.")
    async def fast_sleep(seconds):  # ускоряем 6 ретраев
        pass
    old_sleep = p.asyncio.sleep
    p.asyncio.sleep = fast_sleep
    try:
        await gp2.play_next(announce=False)
    finally:
        p.asyncio.sleep = old_sleep
    assert gp2.current is None and not gp2.queue
    print("ClientException -> после 6 ретраев трек снят, без исключения — OK")


asyncio.run(t())

import asyncio

import aiohttp
import pytest
from aiohttp import web

from virgil.cli import _update_lines
from virgil.consoles import Consoles, NetaudioClient
from virgil.daemon import Daemon, netaudio_updates

from tests.test_daemon import make_pair

AVAILABLE = {"enabled": True, "running": "3.0.0", "latest": "3.1.0",
             "url": "https://github.com/BRCook/netaudio/releases/tag/v3.1.0", "available": True,
             "checked": "2026-12-09T14:02:11Z", "error": None}


def test_the_client_reads_updates_and_an_older_netaudio_has_none(tmp_path):
    async def updates(request):
        assert request.headers.get("NetAudio-API-Version") == "2"
        return web.json_response(AVAILABLE)

    async def scenario(with_updates):
        app = web.Application()
        if with_updates:
            app.router.add_get("/updates", updates)
        runner = web.AppRunner(app)
        await runner.setup()
        socket = str(tmp_path / f"api-{with_updates}.sock")
        await web.UnixSite(runner, socket).start()
        try:
            return await NetaudioClient(socket=socket).updates()
        finally:
            await runner.cleanup()

    assert asyncio.run(scenario(True)) == AVAILABLE
    assert asyncio.run(scenario(False)) is None  # 404


def test_what_the_page_is_given():
    shown = netaudio_updates(AVAILABLE)
    assert shown["available"] and shown["latest"] == "3.1.0" and shown["url"] == AVAILABLE["url"]
    assert shown["upgrade"] == "sudo brcook-netaudio upgrade"
    assert netaudio_updates({**AVAILABLE, "url": "https://example.com/evil"})["url"] is None
    assert netaudio_updates({**AVAILABLE, "latest": None})["available"] is False
    assert netaudio_updates({**AVAILABLE, "available": "yes"})["available"] is False
    assert netaudio_updates(None) is None and netaudio_updates([1]) is None


class Client:
    def __init__(self, answer):
        self.answer = answer
        self.asked = 0

    async def updates(self):
        self.asked += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.mark.parametrize("answer, answered", [
    (AVAILABLE, True),
    ({**AVAILABLE, "checked": None, "available": False, "latest": None, "url": None}, False),  # first minute
    ({**AVAILABLE, "enabled": False, "checked": None, "available": False}, True),  # turned off: never will
    (None, True),  # an older netaudio
    (aiohttp.ClientConnectionError("restarting"), False),
])
def test_the_daemon_reads_netaudios_check(tmp_path, answer, answered):
    paths, identities, configs = make_pair(tmp_path)
    d = Daemon(paths["A"], identities["A"])
    d.consoles = Consoles(Client(answer), lambda: {}, lambda: {})
    assert asyncio.run(d.check_netaudio_updates()) is answered


def test_the_status_and_virgilctl_show_an_available_netaudio(tmp_path):
    paths, identities, configs = make_pair(tmp_path)
    d = Daemon(paths["A"], identities["A"])
    d.consoles = Consoles(Client(AVAILABLE), lambda: {}, lambda: {})
    asyncio.run(d.check_netaudio_updates())
    status = d.status_data()
    assert status["netaudio"]["updates"]["available"] is True
    lines = _update_lines(status)
    assert ("netaudio 3.1.0 is available (this is 3.0.0): https://github.com/BRCook/netaudio/releases/tag/v3.1.0"
            in lines)
    assert "  Upgrade it with: sudo brcook-netaudio upgrade" in lines
    d.consoles.client.answer = {**AVAILABLE, "running": "3.1.0", "available": False}
    asyncio.run(d.check_netaudio_updates())
    assert not any("netaudio" in line for line in _update_lines(d.status_data()))

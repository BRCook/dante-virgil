"""Where the web UI answers: every interface but the PTP one by default, or a chosen list. The management interface
and loopback always answer, and the PTP interface only when listed, after a warning."""

import asyncio
import ssl

import aiohttp
import pytest
from aiohttp import web

from tests.test_daemon import make_pair
from tests.test_webapi import HEADERS, PASSWORD, _login, _session, virgil  # noqa: F401
from virgil import config as config_file
from virgil import interfaces, tls
from virgil.daemon import Daemon
from virgil.webauth import hash_password

ADDRESSES = {"enp1s0": "192.168.20.15", "enp5s0": "192.168.30.15", "usbwlan0": "10.10.100.226"}


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.setattr(interfaces, "_addresses",
                        (0.0, {name: [{"family": "inet", "local": a}] for name, a in ADDRESSES.items()}))
    paths, identities, configs = make_pair(tmp_path)
    a = Daemon(paths["A"], identities["A"])
    a.config.ptp_interface, a.config.mgmt_interface = "enp1s0", "enp5s0"
    return a


def test_by_default_everything_but_the_dante_network(box):
    assert box.config.web_interfaces == "all"
    allowed = {name: box.web_allowed(address) for name, address in ADDRESSES.items()}
    assert allowed == {"enp1s0": False, "enp5s0": True, "usbwlan0": True}
    assert box.web_allowed("127.0.0.1")
    assert box.web_allowed("172.16.0.9")  # an address newer than the last read


def test_a_chosen_list(box):
    box.config.web_interfaces = []  # nothing picked: management alone
    assert [box.web_allowed(a) for a in ADDRESSES.values()] == [False, True, False]
    assert box.web_allowed("127.0.0.1") and not box.web_allowed("172.16.0.9")
    box.config.web_interfaces = ["usbwlan0"]
    assert [box.web_allowed(a) for a in ADDRESSES.values()] == [False, True, True]
    box.config.web_interfaces = ["enp1s0"]  # the PTP interface, by name: allowed, if someone insists
    assert box.web_allowed(ADDRESSES["enp1s0"])


def test_one_interface_for_both_answers(box):
    box.config.mgmt_interface = "enp1s0"  # daisy-chained through the console
    assert box.web_allowed(ADDRESSES["enp1s0"])


def test_a_refused_request_gets_a_reason(virgil):  # noqa: F811
    path, identity = virgil

    async def scenario():
        daemon = Daemon(path, identity)
        daemon.web_allowed = lambda address: False  # as though this were the Dante network
        runner = web.AppRunner(daemon.public_app(), access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=tls.public_server_context(identity))
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with _session() as session:
                async with session.get(f"https://127.0.0.1:{port}/api/v1/status") as reply:
                    return reply.status, await reply.text(), reply.headers.get("Content-Security-Policy")
        finally:
            await runner.cleanup()

    status, text, csp = asyncio.run(scenario())
    assert status == 403 and "isn't served on this interface" in text and csp


def test_the_page_asks_before_serving_the_dante_network(virgil):  # noqa: F811
    from tests.test_webapi import run

    async def scenario(daemon, session, base):
        daemon.config.ptp_interface, daemon.config.mgmt_interface = "enp1s0", "enp5s0"
        await _login(session, base)
        url = f"{base}/api/v1/web-interfaces"
        async with session.post(url, json={"web_interfaces": ["enp1s0"]}, headers=HEADERS) as reply:
            asked = reply.status, await reply.json()
        unchanged = daemon.config.web_interfaces
        async with session.post(url, json={"web_interfaces": ["enp1s0"], "accept_ptp": True}, headers=HEADERS) as r:
            accepted = r.status
        async with session.post(url, json={"web_interfaces": "everything"}, headers=HEADERS) as reply:
            bad = reply.status
        return asked, unchanged, accepted, daemon.config.web_interfaces, bad

    asked, unchanged, accepted, after, bad = run(virgil, scenario)
    assert asked[0] == 409 and asked[1]["needs"] == "ptp" and "idiotic" in asked[1]["message"]
    assert unchanged == "all" and accepted == 200 and after == ["enp1s0"] and bad == 400


def test_the_setting_is_saved_and_checked(tmp_path):
    path = tmp_path / "virgil.toml"
    config = config_file.new_config()
    config.web_interfaces = ["usbwlan0", "enp5s0"]
    config_file.save(config, path)
    assert config_file.load(path).web_interfaces == ["enp5s0", "usbwlan0"]
    for bad in ("some", ["../etc"], [3], None):
        with pytest.raises(config_file.ConfigError):
            config_file.web_interfaces(bad)


def test_virgilctl_asks_before_serving_the_dante_network(tmp_path, capsys):
    from virgil import cli

    path = tmp_path / "virgil.toml"
    config = config_file.new_config()
    config.ptp_interface, config.mgmt_interface = "enp1s0", "enp5s0"
    config_file.save(config, path)
    assert cli.main(["--config", str(path), "config", "set", "web_interfaces", "usbwlan0, enp1s0"]) != 0
    assert config_file.load(path).web_interfaces == "all"  # no terminal to say yes: not changed
    assert cli.main(["--config", str(path), "config", "set", "web_interfaces", "usbwlan0"]) == 0
    assert config_file.load(path).web_interfaces == ["usbwlan0"]
    assert cli.main(["--config", str(path), "config", "set", "web_interfaces", "all"]) == 0
    assert config_file.load(path).web_interfaces == "all"

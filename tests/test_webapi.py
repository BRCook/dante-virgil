"""The web API, through a real daemon's public port."""

import asyncio
import json
import shutil
import time

import aiohttp
import pytest
from aiohttp import web

from virgil import config as config_file
from virgil import tls
from virgil.daemon import Daemon
from virgil.election import State
from virgil.webauth import hash_password

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")

PASSWORD = "showtime-2026"
HEADERS = {"X-Virgil-Request": "1"}


@pytest.fixture
def virgil(tmp_path):
    identity = tls.default_identity(tmp_path / "tls")
    tls.generate(identity, hostname="a")
    config = config_file.new_config()
    config.name = "Box A"
    config.web_password = hash_password(PASSWORD)
    path = tmp_path / "virgil.toml"
    config_file.save(config, path)
    return path, identity


async def _serve(daemon):
    runner = web.AppRunner(daemon.public_app(), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=tls.public_server_context(daemon.identity))
    await site.start()
    return runner, f"https://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"


def _session():
    return aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True),
                                 connector=aiohttp.TCPConnector(ssl=False))


def run(virgil, scenario):
    path, identity = virgil

    async def main():
        daemon = Daemon(path, identity)
        runner, base = await _serve(daemon)
        try:
            async with _session() as session:
                return await scenario(daemon, session, base)
        finally:
            await runner.cleanup()

    return asyncio.run(main())


async def _login(session, base, password=PASSWORD):
    async with session.post(f"{base}/api/v1/login", json={"password": password}, headers=HEADERS) as reply:
        return reply.status


def test_status_needs_no_login(virgil):
    async def scenario(daemon, session, base):
        async with session.get(f"{base}/api/v1/status") as reply:
            return reply.status, (await reply.json())["name"]

    assert run(virgil, scenario) == (200, "Box A")


def test_changes_need_a_login(virgil):
    async def scenario(daemon, session, base):
        async with session.post(f"{base}/api/v1/trim", json={"ppm": -5}, headers=HEADERS) as reply:
            before = reply.status
        assert await _login(session, base) == 200
        async with session.post(f"{base}/api/v1/trim", json={"ppm": -5.146}, headers=HEADERS) as reply:
            after = reply.status
        return before, after, daemon.config.trim_ppb

    assert run(virgil, scenario) == (401, 200, -5146)


def test_wrong_passwords_and_guessing(virgil):
    async def scenario(daemon, session, base):
        statuses = [await _login(session, base, "nope") for _ in range(6)]
        return statuses, await _login(session, base)  # right password, but blocked for now

    statuses, last = run(virgil, scenario)
    assert statuses == [401] * 5 + [429] and last == 429


def test_other_sites_are_refused(virgil):
    async def scenario(daemon, session, base):
        await _login(session, base)
        async with session.post(f"{base}/api/v1/trim", json={"ppm": 1}) as reply:  # no header
            no_header = reply.status
        headers = {**HEADERS, "Origin": "https://evil.example"}
        async with session.post(f"{base}/api/v1/trim", json={"ppm": 1}, headers=headers) as reply:
            other_origin = reply.status
        return no_header, other_origin, daemon.config.trim_ppb

    assert run(virgil, scenario) == (403, 403, 0)


def test_cookie_is_locked_down(virgil):
    async def scenario(daemon, session, base):
        async with session.post(f"{base}/api/v1/login", json={"password": PASSWORD}, headers=HEADERS) as reply:
            return reply.headers.get("Set-Cookie", "")

    cookie = run(virgil, scenario)
    assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=Strict" in cookie


def test_logout(virgil):
    async def scenario(daemon, session, base):
        await _login(session, base)
        async with session.post(f"{base}/api/v1/logout") as reply:
            pass
        async with session.get(f"{base}/api/v1/session") as reply:
            return await reply.json()

    assert run(virgil, scenario) == {"logged_in": False, "password_set": True}


def test_no_password_means_read_only(virgil):
    path, identity = virgil
    config = config_file.load(path)
    config.web_password = None
    config_file.save(config, path)

    async def scenario(daemon, session, base):
        return await _login(session, base, "anything")

    assert run(virgil, scenario) == 409


def test_actions(virgil):
    async def scenario(daemon, session, base):
        await _login(session, base)

        async def post(path, body=None):
            async with session.post(f"{base}{path}", json=body or {}, headers=HEADERS) as reply:
                return reply.status, await reply.json()

        results = {
            "auto_trim": await post("/api/v1/auto-trim", {"enabled": False}),
            "device": await post("/api/v1/device", {"mac": "001DC1AABBCC", "setting": "ptpv2", "enabled": True}),
            "bad_device": await post("/api/v1/device", {"mac": "nope", "setting": "ptpv2", "enabled": True}),
            "bad_trim": await post("/api/v1/trim", {"ppm": "lots"}),
            "lead": await post("/api/v1/lead"),  # observing only in this test
            "invite_alone": await post("/api/v1/group/invite"),
            "create": await post("/api/v1/group/create"),
            "create_again": await post("/api/v1/group/create"),
        }
        daemon.addresses = ("127.0.0.1",)
        results["invite"] = await post("/api/v1/group/invite", {"minutes": 5})
        return results, daemon.config

    results, config = run(virgil, scenario)
    assert results["auto_trim"][0] == 200 and config.auto_trim is False
    assert results["device"][0] == 200 and config.devices["00:1d:c1:aa:bb:cc"].native_ptpv2
    assert results["bad_device"][0] == 400 and results["bad_trim"][0] == 400
    assert results["lead"][0] == 409
    assert results["invite_alone"][0] == 409
    assert results["create"][0] == 200 and results["create_again"][0] == 409
    assert results["invite"][0] == 200 and results["invite"][1]["token"].startswith("virgil1.")


def test_join_through_the_web(tmp_path, virgil):
    """Box B joins Box A's group by pasting A's invite into B's web UI."""
    path_a, identity_a = virgil
    identity_b = tls.default_identity(tmp_path / "b" / "tls")
    tls.generate(identity_b, hostname="b")
    config_b = config_file.new_config()
    config_b.name = "Box B"
    config_b.web_password = hash_password(PASSWORD)
    path_b = tmp_path / "b" / "virgil.toml"
    config_file.save(config_b, path_b)

    async def main():
        a, b = Daemon(path_a, identity_a), Daemon(path_b, identity_b)
        a.election.resume(State.LEADER, None, 0.0)  # A's clock is the group's: it can take in a newcomer
        runner_a, base_a = await _serve(a)
        runner_b, base_b = await _serve(b)
        a.public_port = int(base_a.rsplit(":", 1)[1])
        a.addresses = ("127.0.0.1",)
        try:
            async with _session() as session_a, _session() as session_b:
                await _login(session_a, base_a)
                await session_a.post(f"{base_a}/api/v1/group/create", headers=HEADERS)
                async with session_a.post(f"{base_a}/api/v1/group/invite", json={}, headers=HEADERS) as reply:
                    token = (await reply.json())["token"]
                await _login(session_b, base_b)
                async with session_b.post(f"{base_b}/api/v1/group/join", json={"token": token},
                                          headers=HEADERS) as reply:
                    return reply.status, await reply.json(), a.config, b.config
        finally:
            await runner_a.cleanup()
            await runner_b.cleanup()

    status, body, config_a, config_b = asyncio.run(main())
    assert status == 200 and body["members"] == ["Box A"]
    assert config_a.group.id == config_b.group.id
    assert set(config_a.group.members) == set(config_b.group.members)
    assert config_file.load(path_b).group.id == config_a.group.id


def test_stop_and_start(virgil):
    async def scenario(daemon, session, base):
        await _login(session, base)

        class Timing:
            wanted = []

            def want(self, target):
                Timing.wanted.append(target)

        daemon.timing = Timing()
        async with session.post(f"{base}/api/v1/stop", headers=HEADERS) as reply:
            stopped = reply.status, daemon.election.state
        async with session.post(f"{base}/api/v1/start", headers=HEADERS) as reply:
            started = reply.status, daemon.election.state
        return stopped, started, Timing.wanted

    stopped, started, wanted = run(virgil, scenario)
    assert stopped == (200, State.STOPPED) and wanted == [None]
    assert started == (200, State.LISTEN)


def test_the_page_and_its_files(virgil):
    async def scenario(daemon, session, base):
        results = {}
        for path in ("/", "/static/app.js", "/static/graphs.js", "/static/style.css", "/static/../daemon.py",
                     "/static/secret"):
            async with session.get(f"{base}{path}") as reply:
                results[path] = (reply.status, reply.headers.get("Content-Security-Policy", ""),
                                 reply.headers.get("X-Content-Type-Options"))
        return results

    results = run(virgil, scenario)
    for path in ("/", "/static/app.js", "/static/graphs.js", "/static/style.css"):
        status, policy, nosniff = results[path]
        assert status == 200 and "default-src 'none'" in policy and "frame-ancestors 'none'" in policy
        assert nosniff == "nosniff"
    assert results["/static/secret"][0] == 404
    assert results["/static/../daemon.py"][0] == 404


def test_status_includes_the_device_toggles(virgil):
    path, identity = virgil
    from virgil.config import DeviceSettings

    config = config_file.load(path)
    config.devices["00:1d:c1:aa:bb:cc"] = DeviceSettings(native_ptpv2=True)
    config_file.save(config, path)

    async def scenario(daemon, session, base):
        async with session.get(f"{base}/api/v1/status") as reply:
            return (await reply.json())["device_settings"]

    assert run(virgil, scenario) == {"00:1d:c1:aa:bb:cc": {"native_ptpv2": True, "aes67": False}}


def test_the_page_never_builds_html_from_strings():
    """Console names come from the network, so the script must never use innerHTML and friends."""
    from pathlib import Path

    import virgil

    for name in ("app.js", "graphs.js"):
        script = (Path(virgil.__file__).parent / "web" / name).read_text()
        for risky in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
            assert risky not in script, f"{risky} in {name}"


def test_choosing_interfaces(virgil, monkeypatch):
    import virgil.setup as setup_module
    from tests.test_setup import INTERFACES

    import virgil.webapi as webapi_module

    monkeypatch.setattr(setup_module, "get_interface", INTERFACES.get)
    monkeypatch.setattr(setup_module, "list_interfaces", lambda: list(INTERFACES.values()))
    monkeypatch.setattr(webapi_module, "configured", lambda: None)  # not an ifupdown machine

    async def scenario(daemon, session, base):
        restarts = []
        daemon.request_restart = lambda: restarts.append(True)
        await _login(session, base)

        async def choose(**body):
            async with session.post(f"{base}/api/v1/interfaces", json=body, headers=HEADERS) as reply:
                return reply.status, await reply.json()

        async with session.get(f"{base}/api/v1/interfaces") as reply:
            listed = await reply.json()
        results = {
            "listed": listed,
            "profile_asked": await choose(ptp_interface="enp191s0", mgmt_interface="enp5s0"),
            "software_asked": await choose(ptp_interface="enp5s0", mgmt_interface="enp5s0"),
            "bad": await choose(ptp_interface="br0", mgmt_interface="enp5s0"),
            "accepted": await choose(ptp_interface="enp191s0", mgmt_interface="enp5s0", accept_profile=True),
        }
        results["unchanged"] = await choose(ptp_interface="enp191s0", mgmt_interface="enp5s0", accept_profile=True)
        return results, daemon.config, restarts

    results, config, restarts = run(virgil, scenario)
    assert {i["name"] for i in results["listed"]["interfaces"]} == set(INTERFACES)
    assert results["profile_asked"][0] == 409 and results["profile_asked"][1]["needs"] == "profile"
    assert results["software_asked"][1]["needs"] == "software"
    assert results["bad"][0] == 400
    assert results["accepted"][0] == 200 and results["accepted"][1]["restarting"] is True
    assert (config.ptp_interface, config.nic_profile, config.mgmt_interface) == ("enp191s0", "r8126", "enp5s0")
    assert results["unchanged"][1]["message"] == "Nothing changed"
    assert restarts == [True]


def test_choosing_interfaces_needs_a_login(virgil):
    async def scenario(daemon, session, base):
        async with session.post(f"{base}/api/v1/interfaces", json={"ptp_interface": "x", "mgmt_interface": "y"},
                                headers=HEADERS) as reply:
            return reply.status

    assert run(virgil, scenario) == 401


def test_choosing_an_interface_ifupdown_wont_bring_up(virgil, monkeypatch):
    import virgil.setup as setup_module
    import virgil.webapi as webapi_module
    from tests.test_setup import INTERFACES

    monkeypatch.setattr(setup_module, "get_interface", INTERFACES.get)
    monkeypatch.setattr(webapi_module, "configured", lambda: {"lo", "enp5s0"})  # Box B: no enp1s0 stanza

    async def scenario(daemon, session, base):
        added, restarts = [], []
        daemon.update_dhcp_names = lambda add=None, force=False: added.append(add)
        daemon.request_restart = lambda: restarts.append(True)
        await _login(session, base)

        async def choose(**body):
            async with session.post(f"{base}/api/v1/interfaces", json=body, headers=HEADERS) as reply:
                return reply.status, await reply.json()

        asked = await choose(ptp_interface="enp1s0", mgmt_interface="enp5s0")
        done = await choose(ptp_interface="enp1s0", mgmt_interface="enp5s0", add_stanzas=True)
        return asked, done, added, restarts

    asked, done, added, restarts = run(virgil, scenario)
    assert asked[0] == 409 and asked[1]["needs"] == "stanza" and asked[1]["interfaces"] == ["enp1s0"]
    assert "is not set up in /etc/network/interfaces" in asked[1]["message"]
    assert done[0] == 200 and added == [["enp1s0"]] and restarts == [True]


def test_recording_from_the_page(virgil, tmp_path):
    async def scenario(daemon, session, base):
        daemon.recordings_root = tmp_path / "recordings"
        daemon.recording.root = daemon.recordings_root
        daemon.recording.units = None
        async with session.get(f"{base}/api/v1/recordings") as reply:
            anonymous_list = reply.status
        await _login(session, base)

        async def post(path, body=None):
            async with session.post(f"{base}{path}", json=body or {}, headers=HEADERS) as reply:
                return reply.status, await reply.json()

        started = await post("/api/v1/recording/start", {"group": False})
        again = await post("/api/v1/recording/start")
        noted = await post("/api/v1/recording/note", {"text": "baseline start"})
        async with session.get(f"{base}/api/v1/status") as reply:
            recording_state = (await reply.json())["recording"]
        await asyncio.sleep(0.1)
        stopped = await post("/api/v1/recording/stop")
        async with session.get(f"{base}{stopped[1]['download']}") as reply:
            download = reply.status, reply.headers.get("Content-Disposition", ""), len(await reply.read())
        async with session.get(f"{base}/api/v1/recordings") as reply:
            listed = (await reply.json())["recordings"]
        deleted = await post("/api/v1/recordings/delete", {"all": True})
        return anonymous_list, started, again, noted, recording_state, stopped, download, listed, deleted

    anonymous, started, again, noted, state, stopped, download, listed, deleted = run(virgil, scenario)
    assert anonymous == 401
    assert started[0] == 200 and again[0] == 409 and noted[0] == 200
    assert state["active"] is True
    assert download[0] == 200 and "attachment" in download[1] and download[2] > 0
    assert [r["name"] for r in listed] == [stopped[1]["archive"]]
    assert deleted == (200, {"deleted": 1})


def test_the_time_and_syncing_it(virgil):
    async def scenario(daemon, session, base):
        async with session.get(f"{base}/api/v1/time") as reply:
            now = (await reply.json())["now"]
        async with session.post(f"{base}/api/v1/time/sync", json={"delta": 5}, headers=HEADERS) as reply:
            anonymous = reply.status
        await _login(session, base)
        moved = []

        async def set_group_time(delta):
            moved.append(delta)
            return {"moved_by": delta, "leader": "Box A", "resynchronised": []}

        daemon.set_group_time = set_group_time

        async def sync(delta):
            async with session.post(f"{base}/api/v1/time/sync", json={"delta": delta}, headers=HEADERS) as reply:
                return reply.status

        return now, anonymous, await sync(0.2), await sync("soon"), await sync(-192.5), moved

    now, anonymous, tiny, nonsense, real, moved = run(virgil, scenario)
    assert abs(now - time.time()) < 5
    assert anonymous == 401 and tiny == 409 and nonsense == 400 and real == 200 and moved == [-192.5]


def test_the_ptpv1_setting_from_the_page(virgil):
    async def scenario(daemon, session, base):
        await _login(session, base)
        results = []
        for mode in ("off", "sometimes"):
            async with session.post(f"{base}/api/v1/ptpv1", json={"mode": mode}, headers=HEADERS) as reply:
                results.append(reply.status)
        return results, daemon.config.ptpv1

    statuses, mode = run(virgil, scenario)
    assert statuses == [200, 400] and mode == "off"


def test_the_probe_setting_from_the_page(virgil):
    async def scenario(daemon, session, base):
        await _login(session, base)
        async with session.post(f"{base}/api/v1/probe-timestamps", json={"enabled": False}, headers=HEADERS) as reply:
            status = reply.status
        async with session.post(f"{base}/api/v1/probe-timestamps", json={"enabled": "no"}, headers=HEADERS) as reply:
            bad = reply.status
        return status, bad, daemon.config.probe_timestamps

    assert run(virgil, scenario) == (200, 400, False)


def test_choosing_ptpv1_only_from_the_page_starts_the_switch(virgil):
    async def scenario(daemon, session, base):
        await _login(session, base)
        switches = []
        daemon.change_ptpv1_mode = lambda old, new: switches.append((old, new))
        async with session.post(f"{base}/api/v1/ptpv1", json={"mode": "only"}, headers=HEADERS) as reply:
            status = reply.status
        return status, switches, daemon.config.ptpv1

    assert run(virgil, scenario) == (200, [("fallback", "only")], "only")


def test_a_used_invite_drops_off_the_outstanding_list(virgil):
    """The page closes the invite it's showing once status no longer lists it."""
    from virgil.group import InviteToken, redeem_invite

    async def scenario(daemon, session, base):
        if daemon.config.group is None:
            from virgil import group as groups
            daemon.config.group = groups.create(daemon.config.id, daemon.config.name, daemon.identity.cert_pem, time.time())
        daemon.addresses = ("127.0.0.1",)
        await _login(session, base)
        async with session.post(f"{base}/api/v1/group/invite", json={"minutes": 60}, headers=HEADERS) as reply:
            invite = await reply.json()
        async with session.get(f"{base}/api/v1/status") as reply:
            before = (await reply.json())["group"]["invites"]
        secret = InviteToken.decode(invite["token"]).secret
        assert redeem_invite(daemon.config.group, secret, time.time())  # as a join does
        async with session.get(f"{base}/api/v1/status") as reply:
            after = (await reply.json())["group"]["invites"]
        return invite, before, after

    invite, before, after = run(virgil, scenario)
    assert [i["id"] for i in before] == [invite["invite_id"]] and len(invite["invite_id"]) == 12
    assert after == []
    assert invite["token"].count(invite["invite_id"]) == 0  # the name gives nothing of the token away


def test_a_saved_logs_summary_needs_a_login(virgil):
    async def scenario(daemon, session, base):
        root = daemon.recording.root
        root.mkdir(parents=True, exist_ok=True)
        (root / "virgil-20261121-100000-group.tar").write_bytes(b"\0" * 1024)
        (root / "virgil-20261121-100000-group.tar.summary.json").write_text(json.dumps({"virgils": [{"virgil": "Box A"}]}))
        async with session.get(f"{base}/api/v1/recordings/virgil-20261121-100000-group.tar/summary") as reply:
            before = reply.status
        await _login(session, base)
        async with session.get(f"{base}/api/v1/recordings/virgil-20261121-100000-group.tar/summary") as reply:
            after, body = reply.status, await reply.json()
        async with session.get(f"{base}/api/v1/recordings/nonesuch.tar/summary") as reply:
            missing = reply.status
        return before, after, body, missing

    assert run(virgil, scenario) == (401, 200, {"virgils": [{"virgil": "Box A"}]}, 404)


def test_status_says_what_time_it_is_by_this_virgils_clock(virgil):
    """The page judges Virgil's timestamps (when logging started) by Virgil's clock, not the device it's open on."""
    async def scenario(daemon, session, base):
        async with session.get(f"{base}/api/v1/status") as reply:
            return (await reply.json())["now"]

    assert abs(run(virgil, scenario) - time.time()) < 5


def test_the_page_loads_its_replay_script(virgil):
    async def scenario(daemon, session, base):
        async with session.get(f"{base}/") as reply:
            page = await reply.text()
        async with session.get(f"{base}/static/replay.js") as reply:
            return page, reply.status, await reply.text()

    page, served, script = run(virgil, scenario)
    assert '<script src="/static/replay.js" defer></script>' in page and served == 200 and "function startReplay" in script


def test_auto_trim_waits_for_a_settled_clock_in_a_group(virgil):
    """Auto-trim is shared by the group, so changing it needs a clock that has settled with it (see virgil.shared)."""
    from virgil import group as groups

    async def scenario(daemon, session, base):
        daemon.config.group = groups.create(daemon.config.id, daemon.config.name, daemon.identity.cert_pem, time.time())
        await _login(session, base)
        wanted = not daemon.config.auto_trim
        async with session.post(f"{base}/api/v1/auto-trim", json={"enabled": wanted}, headers=HEADERS) as reply:
            listening = (reply.status, (await reply.json()).get("error", ""))
        daemon.election.resume(State.FOLLOWER, "a" * 32, 0.0)
        daemon.clock = {"synchronised": True}
        async with session.post(f"{base}/api/v1/auto-trim", json={"enabled": wanted}, headers=HEADERS) as reply:
            following = reply.status
        return listening, following, daemon.config.auto_trim == wanted

    (status, error), following, changed = run(virgil, scenario)
    assert status == 409 and "hasn't settled" in error
    assert following == 200 and changed


def test_wrong_passwords_sent_together_are_counted_too(virgil, monkeypatch):
    """Sent at once, wrong guesses can't all slip past the limit before any is counted."""
    from virgil import webapi, webauth

    checked = []

    def counting_check(password, stored):
        checked.append(password)
        return webauth.check_password(password, stored)

    monkeypatch.setattr(webapi, "check_password", counting_check)

    async def scenario(daemon, session, base):
        statuses = await asyncio.gather(*(_login(session, base, f"guess-{i}") for i in range(60)))
        return sorted(set(statuses)), len(checked)

    statuses, reached = run(virgil, scenario)
    assert reached <= webauth.ATTEMPTS
    assert 401 in statuses and set(statuses) <= {401, 429, 503}


def test_a_right_password_clears_the_count(virgil):
    async def scenario(daemon, session, base):
        wrong = [await _login(session, base, "nope") for _ in range(3)]
        right = await _login(session, base)
        again = [await _login(session, base, "nope") for _ in range(5)]
        return wrong, right, again

    wrong, right, again = run(virgil, scenario)
    assert wrong == [401] * 3 and right == 200 and again == [401] * 5


def _flood_and_measure_stall(daemon, session, base):
    """300 graph requests with rotating windows, as the audit sent, while a probe measures the event loop's worst
    stall: heartbeats and PTPv1's Syncs share that loop."""
    now = time.time()
    for key in ("rtt/a", "rtt/b", "jitter/a", "jitter/b", "offset/b", "phc/b"):  # ten minutes of busy charts
        for i in range(12000):
            daemon.graphs.add(key, key.split("/")[0], key, "ns", now - 600 + i / 20, float(i % 97))

    async def probe(stop, worst):
        while not stop.is_set():
            before = time.monotonic()
            await asyncio.sleep(0.005)
            worst[0] = max(worst[0], time.monotonic() - before - 0.005)

    async def run_it():
        stop, worst = asyncio.Event(), [0.0]
        watcher = asyncio.ensure_future(probe(stop, worst))

        async def ask(window):
            async with session.get(f"{base}/api/v1/graphs?window={window}") as reply:
                return reply.status

        statuses = await asyncio.gather(*(ask(10 + i * 2) for i in range(300)))
        stop.set()
        await watcher
        return statuses, worst[0]

    return run_it()


def test_a_flood_of_graph_requests_doesnt_stall_virgild(virgil):
    async def scenario(daemon, session, base):
        return await _flood_and_measure_stall(daemon, session, base)

    statuses, stall = run(virgil, scenario)
    assert set(statuses) == {200}
    assert stall < 0.25, f"the event loop stalled for {stall:.3f} s"


def test_status_is_shared_between_visitors_but_fresh_when_logged_in(virgil, monkeypatch):
    async def scenario(daemon, session, base):
        calls = []
        real = daemon.status_data
        monkeypatch.setattr(daemon, "status_data", lambda: calls.append(1) or real())
        for _ in range(5):
            async with session.get(f"{base}/api/v1/status") as reply:
                assert reply.status == 200 and "name" in await reply.json()
        visitors = len(calls)
        await _login(session, base)
        for _ in range(3):
            async with session.get(f"{base}/api/v1/status") as reply:
                await reply.json()
        return visitors, len(calls) - visitors

    visitors, logged_in = run(virgil, scenario)
    assert visitors == 1 and logged_in == 3


def test_turning_a_network_switch_off_asks_first(virgil):
    async def scenario(daemon, session, base):
        await _login(session, base)
        url = f"{base}/api/v1/network"
        async with session.post(url, json={"manage_gateway": False}, headers=HEADERS) as reply:
            asked = reply.status, (await reply.json())["needs"]
        unchanged = daemon.config.manage_gateway
        async with session.post(url, json={"manage_gateway": False, "accept": True}, headers=HEADERS) as reply:
            off = reply.status, (await reply.json())["manage_gateway"]
        async with session.post(url, json={"manage_gateway": True}, headers=HEADERS) as reply:
            on = reply.status  # turning one back on needs no question
        async with session.post(url, json={"manage_gateway": "no"}, headers=HEADERS) as reply:
            bad = reply.status
        async with session.post(url, json={}, headers=HEADERS) as reply:
            empty = reply.status
        return asked, unchanged, off, on, daemon.config.manage_gateway, bad, empty

    assert run(virgil, scenario) == ((409, "accept"), True, (200, False), 200, True, 400, 400)


def test_ntp_hardware_timestamp_settings(virgil):
    async def scenario(daemon, session, base):
        await _login(session, base)
        url = f"{base}/api/v1/ntp"
        async with session.post(url, json={"share": True}, headers=HEADERS) as reply:
            shared = reply.status, (await reply.json())["share"]
        async with session.post(url, json={"enabled": False}, headers=HEADERS) as reply:
            off = (await reply.json())
        async with session.post(url, json={"share": "yes"}, headers=HEADERS) as reply:
            bad = reply.status
        return shared, off["enabled"], off["reason"], daemon.config.ntp_hwtimestamp_share, bad

    assert run(virgil, scenario) == ((200, True), False, "turned off", True, 400)

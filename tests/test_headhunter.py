import json

import pytest

from virgil import headhunter
from virgil.heartbeat import HeartbeatError, decode

from tests.test_daemon import make_pair


def test_nothing_while_headhunter_is_stopped(tmp_path):
    path = tmp_path / "web.json"
    path.write_text(json.dumps({"version": 1, "port": 9000, "https": False}))
    assert headhunter.page(lambda: False, path) is None


def test_the_published_page(tmp_path):
    path = tmp_path / "web.json"
    path.write_text(json.dumps({"version": 1, "port": 9000, "https": False, "later": "ignored"}))
    assert headhunter.page(lambda: True, path) == {"port": 9000, "https": False}


@pytest.mark.parametrize("contents", [
    None,  # no file
    "not json",
    json.dumps({"version": 2, "port": 9000, "https": False}),
    json.dumps({"version": 1, "port": 0, "https": True}),
    json.dumps({"version": 1, "port": True, "https": True}),
    json.dumps({"version": 1, "port": 9000, "https": "yes"}),
    json.dumps([1]),
])
def test_headhunters_defaults_otherwise(tmp_path, contents):
    path = tmp_path / "web.json"
    if contents is not None:
        path.write_text(contents)
    assert headhunter.page(lambda: True, path) == {"port": 8048, "https": True}


def test_a_link_is_not_followed(tmp_path):
    real = tmp_path / "real.json"
    real.write_text(json.dumps({"version": 1, "port": 9000, "https": False}))
    (tmp_path / "web.json").symlink_to(real)
    assert headhunter.page(lambda: True, tmp_path / "web.json") == headhunter.DEFAULT_PAGE


def test_the_daemon_shares_headhunter_in_heartbeats_and_status(tmp_path):
    import asyncio
    import time

    from virgil.daemon import Daemon, Peer

    paths, identities, configs = make_pair(tmp_path)
    a, b = Daemon(paths["A"], identities["A"]), Daemon(paths["B"], identities["B"])
    asyncio.run(b.check_headhunter(active=lambda: False))
    assert b.headhunter_page is None and b.heartbeat().headhunter is None
    asyncio.run(b.check_headhunter(active=lambda: True))
    assert b.headhunter_page == {"port": 8048, "https": True}
    assert b.status_data()["headhunter"] == {"port": 8048, "https": True}
    beat = decode(b.heartbeat().encode())
    assert beat.headhunter == {"port": 8048, "https": True}
    a.peers[configs["B"].id] = Peer(beat, time.monotonic())
    members = {m["name"]: m for m in a.status_data()["group"]["members"]}
    assert members["Virgil B"]["headhunter"] == {"port": 8048, "https": True}


@pytest.mark.parametrize("value", [{"port": 8048}, {"port": 70000, "https": True}, "8048",
                                   {"port": 8048, "https": True, "extra": 1}])
def test_a_bad_headhunter_in_a_heartbeat_is_refused(tmp_path, value):
    from virgil.daemon import Daemon

    paths, identities, configs = make_pair(tmp_path)
    data = dict(Daemon(paths["A"], identities["A"]).heartbeat().encode())
    data["headhunter"] = value
    with pytest.raises(HeartbeatError):
        decode(data)

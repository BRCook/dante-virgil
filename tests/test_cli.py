import json
import shutil
import time

import pytest

from virgil import cli, tls
from virgil import config as config_file
from virgil import interfaces as ifc
from virgil.group import InviteToken
from virgil.interfaces import Interface, TimestampingInfo

HARDWARE = ifc.TX_HARDWARE | ifc.RX_HARDWARE | ifc.RAW_HARDWARE | ifc.TX_SOFTWARE | ifc.RX_SOFTWARE | ifc.SOFTWARE
SOFTWARE = ifc.TX_SOFTWARE | ifc.RX_SOFTWARE | ifc.SOFTWARE

@pytest.fixture(autouse=True)
def not_an_ifupdown_machine(monkeypatch):
    """Tests never depend on the machine's own /etc/network/interfaces."""
    import virgil.setup as setup_module

    monkeypatch.setattr(setup_module, "configured", lambda *a: None)


INTERFACES = {
    "enp1s0": Interface("enp1s0", "aa", "igc", True, True, TimestampingInfo(HARDWARE, 0, 3, 3)),
    "enp191s0": Interface("enp191s0", "bb", "r8126", True, True, TimestampingInfo(HARDWARE, 0, 3, 1 << 12)),
    "enp2s0": Interface("enp2s0", "cc", "e1000e", True, True, TimestampingInfo(HARDWARE, 1, 3, 3)),
    "enp5s0": Interface("enp5s0", "dd", "r8169", True, True, TimestampingInfo(SOFTWARE, -1, 0, 0)),
    "wlan0": Interface("wlan0", "ee", "mt7921e", True, True, TimestampingInfo(0, -1, 0, 0)),
}


@pytest.fixture
def config_path(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "get_interface", INTERFACES.get)
    path = tmp_path / "virgil.toml"
    assert cli.main(["--config", str(path), "config", "init"]) == 0
    return path


def _set(config_path, key, value, *extra):
    return cli.main(["--config", str(config_path), "config", "set", key, value, *extra])


def test_init_refuses_to_overwrite(config_path):
    assert cli.main(["--config", str(config_path), "config", "init"]) == 1


def test_tested_nic_needs_no_questions(config_path):
    assert _set(config_path, "ptp_interface", "enp1s0") == 0
    config = config_file.load(config_path)
    assert config.ptp_interface == "enp1s0" and config.nic_profile == "igc"


def test_nic_profile_accepted(config_path, monkeypatch):
    monkeypatch.setattr(cli, "confirm", lambda question, default, assume_yes: True)
    assert _set(config_path, "ptp_interface", "enp191s0") == 0
    assert config_file.load(config_path).nic_profile == "r8126"


def test_nic_profile_declined(config_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "confirm", lambda question, default, assume_yes: False)
    assert _set(config_path, "ptp_interface", "enp191s0") == 0
    assert config_file.load(config_path).nic_profile is None
    assert "probably not work" in capsys.readouterr().out


def test_untested_driver_gets_defaults(config_path, capsys):
    assert _set(config_path, "ptp_interface", "enp2s0") == 0
    assert config_file.load(config_path).nic_profile is None
    assert "hasn't been tested" in capsys.readouterr().out


def test_software_timestamping_needs_confirmation(config_path, monkeypatch):
    # The person says no unless --yes was given.
    monkeypatch.setattr(cli, "confirm", lambda question, default, assume_yes: assume_yes)
    assert _set(config_path, "ptp_interface", "enp5s0") == 1
    assert config_file.load(config_path).ptp_interface is None
    assert _set(config_path, "ptp_interface", "enp5s0", "--yes") == 0
    assert config_file.load(config_path).ptp_interface == "enp5s0"


@pytest.mark.parametrize("name", ["wlan0", "eth9"])
def test_unusable_ptp_interfaces(config_path, name):
    assert _set(config_path, "ptp_interface", name) == 1


def test_trim(config_path):
    assert _set(config_path, "trim_ppb", "21500") == 0
    assert config_file.load(config_path).trim_ppb == 21500
    assert _set(config_path, "trim_ppb", "lots") == 1


def test_role_needs_a_ptp_interface(config_path, tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "current_request", lambda systemd, path: None)
    assert cli.main(["--config", str(config_path), "--request", str(tmp_path / "r.json"),
                     "role", "leader", "--allow", "10.0.0.0/24"]) == 1


def test_role_follower(config_path, tmp_path, monkeypatch):
    _set(config_path, "ptp_interface", "enp1s0")
    _set(config_path, "observe_only", "true")
    applied = []
    monkeypatch.setattr(cli, "current_request", lambda systemd, path: None)
    monkeypatch.setattr(cli, "apply", lambda old, new, systemd, write, log: applied.append(new))
    assert cli.main(["--config", str(config_path), "--request", str(tmp_path / "r.json"),
                     "role", "follower", "--leader", "192.168.20.21"]) == 0
    (request,) = applied
    assert request.leader == "192.168.20.21" and request.allow == ("192.168.20.21",)
    assert request.use_nic_profile is True


def test_role_rejects_a_bad_leader(config_path, tmp_path, monkeypatch):
    _set(config_path, "ptp_interface", "enp1s0")
    _set(config_path, "observe_only", "true")
    monkeypatch.setattr(cli, "current_request", lambda systemd, path: None)
    assert cli.main(["--config", str(config_path), "--request", str(tmp_path / "r.json"),
                     "role", "follower", "--leader", "config_path-a"]) == 1


def test_missing_config(tmp_path, capsys):
    assert cli.main(["--config", str(tmp_path / "nope.toml"), "config", "show"]) == 1
    assert "config init" in capsys.readouterr().err


def test_role_show_without_permission(config_path, tmp_path, monkeypatch, capsys):
    def denied(systemd, path):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(cli, "current_request", denied)
    assert cli.main(["--config", str(config_path), "--request", "/run/dante-virgil/request.json", "role", "show"]) == 1
    assert "Try again with sudo" in capsys.readouterr().err

needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")


@pytest.fixture
def tls_virgil(config_path, tmp_path, monkeypatch):
    tls_dir = tmp_path / "tls"
    monkeypatch.setattr(cli, "ipv4_addresses", lambda name: ["192.168.20.21"])
    assert cli.main(["--config", str(config_path), "--tls-dir", str(tls_dir), "tls", "init"]) == 0
    return config_path, tls_dir


def _group(config_path, tls_dir, *args):
    return cli.main(["--config", str(config_path), "--tls-dir", str(tls_dir), "group", *args])


@needs_openssl
def test_tls_init_keeps_an_existing_certificate(tls_virgil, capsys):
    config_path, tls_dir = tls_virgil
    before = (tls_dir / "cert.pem").read_text()
    assert cli.main(["--config", str(config_path), "--tls-dir", str(tls_dir), "tls", "init"]) == 0
    assert (tls_dir / "cert.pem").read_text() == before
    assert "Keeping" in capsys.readouterr().out


@needs_openssl
def test_group_create_and_show(tls_virgil, capsys):
    config_path, tls_dir = tls_virgil
    assert _group(config_path, tls_dir, "create") == 0
    assert _group(config_path, tls_dir, "create") == 1
    config = config_file.load(config_path)
    assert list(config.group.members) == [config.id]
    capsys.readouterr()
    assert _group(config_path, tls_dir, "show") == 0
    assert "(this Virgil)" in capsys.readouterr().out


@needs_openssl
def test_invite_needs_a_group_and_a_management_interface(tls_virgil):
    config_path, tls_dir = tls_virgil
    assert _group(config_path, tls_dir, "invite") == 1
    _group(config_path, tls_dir, "create")
    assert _group(config_path, tls_dir, "invite") == 1
    _set(config_path, "mgmt_interface", "enp1s0")
    assert _group(config_path, tls_dir, "invite") == 0
    for minutes in ("0", "1441", "-5", "100000000"):  # as the web UI allows: a minute to a day
        assert _group(config_path, tls_dir, "invite", "--minutes", minutes) == 1


@needs_openssl
def test_invite_token(tls_virgil, capsys):
    config_path, tls_dir = tls_virgil
    _group(config_path, tls_dir, "create")
    _set(config_path, "mgmt_interface", "enp1s0")
    capsys.readouterr()
    assert _group(config_path, tls_dir, "invite", "--minutes", "5") == 0
    token = InviteToken.decode(capsys.readouterr().out.strip())
    config = config_file.load(config_path)
    assert token.group_id == config.group.id
    assert token.addresses == ("192.168.20.21",)
    assert token.fingerprint == tls.fingerprint((tls_dir / "cert.pem").read_text())
    assert len(config.group.invites) == 1


STATUS = {
    "name": "Virgil A",
    "state": "leader",
    "leader": None,
    "observing": True,
    "group": {
        "id": "f" * 32,
        "members": [
            {"id": "b" * 32, "name": "Virgil B", "state": "follower", "leader": "Virgil A",
             "version": "0.1.0", "heard_ago": 0.4, "addresses": ["10.10.100.252"]},
            {"id": "c" * 32, "name": "Virgil C", "state": None, "leader": None,
             "version": None, "heard_ago": None, "addresses": []},
        ],
    },
    "other_virgils": [{"id": "d" * 32, "name": "Spare", "group_id": None, "addresses": ["10.10.100.9"]}],
    "ptp": {
        "watching": True,
        "identity": "aa:bb:cc:ff:fe:00:00:01",
        "local_devices": [
            {"address": "10.10.100.50", "ptpv1": True, "follows_this_virgil": True, "seen_ago": 0.2},
            {"address": "10.10.100.60", "ptpv1": True, "follows_this_virgil": False, "seen_ago": 0.9},
        ],
        "warnings": ["Another PTP grandmaster is on this network (00:1d:c1:ff:fe:12:34:56, from 10.10.100.77)"],
    },
    "netaudio": {"reachable": True},
    "dante_devices": [
        {"name": "Wing Compact", "address": "10.10.100.50", "mac": "00:1d:c1:aa:bb:cc", "model": "WING",
         "ptpv2": True, "aes67": False, "clock_offset_ppb": 27115, "follows_this_virgil": True, "warnings": []},
        {"name": "Stage box", "address": "10.10.100.70", "mac": "00:1d:c1:aa:bb:dd", "model": None,
         "ptpv2": False, "aes67": False, "clock_offset_ppb": None, "follows_this_virgil": False,
         "warnings": ["Stage box has PTPv2 off, so it can't follow this Virgil"]},
    ],
}


def test_status(monkeypatch, capsys):
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: STATUS)
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "Virgil A (this Virgil): leader  (observing only" in out
    assert "Virgil B: follower of Virgil A, at 10.10.100.252\n" in out
    assert "Virgil C: not heard from, address unknown" in out
    assert "Spare (no group), at 10.10.100.9" in out
    assert "PTP grandmaster: aa:bb:cc:ff:fe:00:00:01" in out
    assert "Wing Compact (WING) at 10.10.100.50, following this Virgil, PTPv2 on, AES67 off, frequency offset +27.115 ppm" in out
    assert "Dante device at 10.10.100.60: NOT following this Virgil" in out
    assert "WARNING: Stage box has PTPv2 off" in out
    assert "WARNING: Another PTP grandmaster" in out


@needs_openssl
def test_status_without_virgild(tmp_path):
    tls.generate(tls.default_identity(tmp_path), hostname="x")
    with pytest.raises(cli.CliError, match="Is it running"):
        cli.fetch_status(tmp_path, port=9)


def test_manual_roles_are_refused_while_virgild_manages_them(config_path, tmp_path, monkeypatch, capsys):
    _set(config_path, "ptp_interface", "enp1s0")
    monkeypatch.setattr(cli, "current_request", lambda systemd, path: None)
    applied = []
    monkeypatch.setattr(cli, "apply", lambda old, new, systemd, write, log: applied.append(new))
    assert cli.main(["--config", str(config_path), "--request", str(tmp_path / "r.json"),
                     "role", "leader", "--allow", "10.0.0.0/24"]) == 1
    assert "observe_only true" in capsys.readouterr().err
    assert applied == []


def test_role_stop_also_stops_virgild_when_it_manages_roles(config_path, tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "current_request", lambda systemd, path: None)
    applied, ran = [], []
    monkeypatch.setattr(cli, "apply", lambda old, new, systemd, write, log: applied.append(new))
    monkeypatch.setattr(cli.subprocess, "run", lambda args, check: ran.append(args))
    assert cli.main(["--config", str(config_path), "--request", str(tmp_path / "r.json"), "role", "stop"]) == 0
    assert ran == [["systemctl", "stop", "dante-virgil.service"]]
    assert applied == [None]


def test_observe_only_setting(config_path, capsys):
    assert _set(config_path, "observe_only", "true") == 0
    assert config_file.load(config_path).observe_only is True
    assert "Restart virgild" in capsys.readouterr().out
    assert _set(config_path, "observe_only", "maybe") == 1


def test_device_toggles(config_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: STATUS)
    assert cli.main(["--config", str(config_path), "device", "Wing Compact", "ptpv2", "on"]) == 0
    assert config_file.load(config_path).devices["00:1d:c1:aa:bb:cc"].native_ptpv2 is True
    assert cli.main(["--config", str(config_path), "device", "10.10.100.50", "aes67", "on"]) == 0
    assert config_file.load(config_path).devices["00:1d:c1:aa:bb:cc"].aes67 is True
    assert cli.main(["--config", str(config_path), "device", "00-1D-C1-AA-BB-CC", "ptpv2", "off"]) == 0
    settings = config_file.load(config_path).devices["00:1d:c1:aa:bb:cc"]
    assert settings.native_ptpv2 is False and settings.aes67 is True
    assert "won't turn it off, either" in capsys.readouterr().out
    capsys.readouterr()
    assert cli.main(["--config", str(config_path), "device", "Wing Compact"]) == 0
    assert "enforce native PTPv2 off, enforce AES67 on" in capsys.readouterr().out


def test_device_unknown(config_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: STATUS)
    assert cli.main(["--config", str(config_path), "device", "Nope", "ptpv2", "on"]) == 1
    assert "Wing Compact" in capsys.readouterr().err


def test_status_clocks(monkeypatch, capsys):
    status = {
        **STATUS,
        "state": "follower",
        "leader": "Virgil B",
        "observing": False,
        "clock": {"source": "10.10.100.252", "system_offset_ns": 307, "last_offset_ns": -1854,
                  "rms_offset_ns": 79, "frequency_ppm": 3.305, "synchronised": True,
                  "phc_offset_ns": -2253, "phc_locked": True, "phc_adjustment_ppm": -1.509},
    }
    status["group"] = {**STATUS["group"], "members": [
        {**STATUS["group"]["members"][0], "name": "Virgil B", "state": "leader", "leader": None,
         "clock": {"source": "PHC0", "system_offset_ns": -12, "frequency_ppm": -13.59, "phc_trim_ppm": 21.5}},
    ]}
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: status)
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "System clock: following Virgil B: +307 ns, last sample -1,854 ns, RMS 79 ns, 3.305 ppm fast" in out
    assert "PHC: -2,253 ns from system clock (locked), adjusted -1.509 ppm" in out
    assert "System clock: following PHC: -12 ns, 13.590 ppm slow" in out
    assert "PHC: running free: trim 21.500 ppm" in out


def test_status_unplugged_ptp_interface(monkeypatch, capsys):
    status = {**STATUS, "ptp": {"interface": "enp1s0", "link_up": False, "has_address": False, "watching": True,
                                "identity": None, "local_devices": [], "warnings": []},
              "netaudio": {"running": False, "reachable": None}, "dante_devices": []}
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: status)
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "  PTP interface enp1s0 has no link\n" in out
    assert "not announced yet" not in out and "can't reach netaudio" not in out


def test_a_member_following_this_virgil(monkeypatch, capsys):
    status = {**STATUS, "addresses": ["10.10.100.211"]}
    status["group"] = {**STATUS["group"], "members": [
        {**STATUS["group"]["members"][0], "clock": {"source": "10.10.100.211", "system_offset_ns": -6096}},
    ]}
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: status)
    assert cli.main(["status"]) == 0
    assert "System clock: following this Virgil: -6,096 ns" in capsys.readouterr().out


def test_role_lead(config_path, monkeypatch, capsys):
    calls = []

    async def control(method, path, socket_path):
        calls.append((method, path))
        return 202, {"message": "Virgil B is handing leadership over to Virgil A"}

    monkeypatch.setattr(cli, "_control", control)
    assert cli.main(["--config", str(config_path), "role", "lead"]) == 0
    assert calls == [("POST", "/control/v1/lead")]
    assert "handing leadership over" in capsys.readouterr().out


def test_role_lead_refused(config_path, monkeypatch, capsys):
    async def control(method, path, socket_path):
        return 409, {"error": "Virgil A is listen; it can only take the lead as a follower"}

    monkeypatch.setattr(cli, "_control", control)
    assert cli.main(["--config", str(config_path), "role", "lead"]) == 1
    assert "only take the lead as a follower" in capsys.readouterr().err


def test_role_lead_needs_virgild_to_manage_roles(config_path, capsys):
    _set(config_path, "observe_only", "true")
    assert cli.main(["--config", str(config_path), "role", "lead"]) == 1
    assert "observe_only" in capsys.readouterr().err


def test_control_without_virgild(tmp_path):
    with pytest.raises(cli.CliError, match="Is it running"):
        import asyncio

        asyncio.run(cli._control("POST", "/control/v1/lead", tmp_path / "missing.sock"))


def test_a_follower_is_shown_following_its_leader_by_name(monkeypatch, capsys):
    status = {**STATUS, "name": "Box A", "addresses": ["10.10.100.253"]}
    status["group"] = {**STATUS["group"], "members": [
        {**STATUS["group"]["members"][0], "name": "Box B", "state": "follower", "leader": "Box A",
         "clock": {"source": "10.10.100.212", "system_offset_ns": 1466}},
    ]}
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: status)
    assert cli.main(["status"]) == 0
    assert "System clock: following this Virgil: +1,466 ns" in capsys.readouterr().out


def test_trim_show(config_path, monkeypatch, capsys):
    status = {**STATUS, "state": "leader", "trim_ppb": 21500,
              "auto_trim": {"enabled": True, "last": {"at": 0, "from_ppb": 600, "to_ppb": 100, "consoles_ppb": 4750}}}
    status["group"] = {**STATUS["group"], "members": [
        {**STATUS["group"]["members"][0], "name": "Box B",
         "dante_devices": [{"name": "Wing Rack", "clock_offset_ppb": -1250}]},
    ]}
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: status)
    capsys.readouterr()
    assert cli.main(["--config", str(config_path), "trim"]) == 0
    out = capsys.readouterr().out
    assert "trim +21.500 ppm, leading" in out
    assert "Auto-trim: on, last +0.600 to +0.100 ppm (Dante devices +4.750 ppm)" in out
    assert "Wing Compact (on" in out and "frequency offset +27.115 ppm" in out
    assert "Wing Rack (on Box B): frequency offset -1.250 ppm" in out


def test_trim_set(config_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: {**STATUS, "state": "leader"})
    assert cli.main(["--config", str(config_path), "trim", "+2.5"]) == 0
    assert config_file.load(config_path).trim_ppb == 2500
    assert "is leading" in capsys.readouterr().out
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: {**STATUS, "state": "follower"})
    assert cli.main(["--config", str(config_path), "trim", "-1"]) == 0
    assert config_file.load(config_path).trim_ppb == -1000
    assert "only takes effect while it leads" in capsys.readouterr().out
    assert cli.main(["--config", str(config_path), "trim", "lots"]) == 1
    assert cli.main(["--config", str(config_path), "trim", "5000"]) == 1


def test_trim_show_needs_no_config(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: {**STATUS, "trim_ppb": -4150})
    assert cli.main(["--config", str(tmp_path / "unreadable.toml"), "trim"]) == 0
    out = capsys.readouterr().out
    assert "trim -4.150 ppm, leading" in out and "Auto-trim" not in out


def test_auto_trim_setting(config_path):
    assert config_file.load(config_path).auto_trim is True
    assert _set(config_path, "auto_trim", "false") == 0
    assert config_file.load(config_path).auto_trim is False


def test_password(config_path, monkeypatch, capsys):
    import getpass

    from virgil.webauth import check_password

    answers = iter(["showtime-2026", "showtime-2026"])
    monkeypatch.setattr(getpass, "getpass", lambda prompt: next(answers))
    assert cli.main(["--config", str(config_path), "password"]) == 0
    assert check_password("showtime-2026", config_file.load(config_path).web_password)
    answers = iter(["short"])
    assert cli.main(["--config", str(config_path), "password"]) == 1
    answers = iter(["long enough one", "different one!"])
    assert cli.main(["--config", str(config_path), "password"]) == 1
    assert cli.main(["--config", str(config_path), "password", "--clear"]) == 0
    assert config_file.load(config_path).web_password is None


def test_status_flags_a_member_gone_quiet(monkeypatch, capsys):
    status = {**STATUS}
    status["group"] = {**STATUS["group"], "members": [{**STATUS["group"]["members"][0], "heard_ago": 12.4}]}
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: status)
    assert cli.main(["status"]) == 0
    assert "Virgil B: follower of Virgil A, NOT HEARD FOR 12 s, at 10.10.100.252" in capsys.readouterr().out


ALERT = {"id": "a", "kind": "clock_synchronization", "severity": "error", "label": "LOCK LOST",
         "device": "WingCompact", "title": "Clock synchronization lost", "summary": "",
         "since": "2026-11-07T21:05:03+00:00"}


def test_alerts_come_first_in_status(monkeypatch, capsys):
    status = {**STATUS, "alerts": {"supported": True, "open": [ALERT], "recent": []}}
    status["group"] = {**STATUS["group"], "members": [{**STATUS["group"]["members"][0], "alerts": [
        {**ALERT, "label": "AUDIO MUTED", "device": "WingRack", "title": "Audio muted by clock state",
         "summary": "Unlocked"}]}]}
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: status)
    assert cli.main(["status"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[1].startswith("  ALERT: LOCK LOST on WingCompact since ") and lines[1].endswith(
        ": Clock synchronization lost")
    assert "ALERT from Virgil B: AUDIO MUTED on WingRack" in lines[2] and "(Unlocked)" in lines[2]


def test_events(monkeypatch, capsys):
    events = [{"t": 1794000037, "event": "resolved", **ALERT, "lasted_s": 37.2},
              {"t": 1794000000, "event": "opened", **ALERT}]
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: {**STATUS, "alerts": {"supported": True, "open": [],
                                                                                  "recent": events}})
    assert cli.main(["events"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert "resolved    LOCK LOST on WingCompact: Clock synchronization lost (lasted 37 s)" in out[0]
    assert "opened      LOCK LOST on WingCompact" in out[1]
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: {**STATUS, "alerts": {"supported": False}})
    assert cli.main(["events"]) == 0
    assert "2.0.0" in capsys.readouterr().out


def test_a_members_console_says_whose_it_is(monkeypatch, capsys):
    status = {**STATUS}
    status["group"] = {**STATUS["group"], "members": [{**STATUS["group"]["members"][0], "name": "Box B",
        "dante_devices": [{"name": "WingRack", "address": "192.168.20.246", "follows_this_virgil": True}]}]}
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: status)
    assert cli.main(["status"]) == 0
    assert "WingRack at 192.168.20.246, following Box B" in capsys.readouterr().out


def test_config_set_offers_a_missing_stanza(config_path, monkeypatch, capsys, tmp_path):
    import virgil.setup as setup_module

    monkeypatch.setattr(cli, "get_interface", INTERFACES.get)
    monkeypatch.setattr(setup_module, "configured", lambda *a: {"lo", "enp5s0"})
    started = []
    monkeypatch.setattr(cli, "Systemd", lambda: type("S", (), {"start": lambda self, unit, block=True: started.append(unit)})())
    written = []
    import virgil.files as files_module

    monkeypatch.setattr(files_module, "atomic_write", lambda path, data, mode=0o640: written.append(json.loads(data)))
    assert _set(config_path, "mgmt_interface", "enp1s0", "--yes") == 0
    assert "is not set up in /etc/network/interfaces" in capsys.readouterr().out
    assert written[-1]["add"] == ["enp1s0"] and started == ["dante-virgil-dhcpnames.service"]


def test_config_set_turns_a_network_switch_off_after_asking(config_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "confirm", lambda question, default, assume_yes: assume_yes)
    assert _set(config_path, "manage_gateway", "false") == 1  # not confirmed
    assert config_file.load(config_path).manage_gateway is True
    assert _set(config_path, "manage_gateway", "false", "--yes") == 0
    assert config_file.load(config_path).manage_gateway is False
    assert _set(config_path, "manage_gateway", "true") == 0  # turning it back on asks nothing
    assert config_file.load(config_path).manage_gateway is True


def test_status_shows_network_management_thats_off(monkeypatch, capsys):
    status = {**STATUS, "network": {"manage_lease_names": False, "manage_gateway": True, "offer_interface_setup": False,
                                    "ptp_default_route": True}}
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: status)
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "Network management off: DHCP lease names, interface setup" in out
    assert "WARNING: the PTP interface" in out and "has a default route" in out


def test_status_notes_a_recovery_quietly(monkeypatch, capsys):
    recovering = {**ALERT, "device": "WingRack", "summary": "Recovering; waiting for five seconds"}
    status = {**STATUS, "alerts": {"supported": True, "open": [], "recovering": [recovering], "recent": []}}
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: status)
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "Recovering: WingRack: Clock synchronization lost (the device reports that it's synchronised)" in out
    assert "ALERT" not in out


def test_status_says_what_is_served(monkeypatch, capsys):
    status = {**STATUS, "serving": {"v2": True, "v1": False, "v1_reason": "WingCompact is bridging this Virgil's PTPv2 into PTPv1",
                                    "v1_mode": "fallback"}}
    status["dante_devices"] = [{**STATUS["dante_devices"][0], "v1": "bridging", "v2": "following"}]
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: status)
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "Serving PTPv2; PTPv1 standing by (WingCompact is bridging this Virgil's PTPv2 into PTPv1)" in out
    assert "v1 bridging, v2 following" in out


def test_ptpv1_setting(config_path):
    assert config_file.load(config_path).ptpv1 == "fallback"
    assert _set(config_path, "ptpv1", "always") == 0 and config_file.load(config_path).ptpv1 == "always"
    assert _set(config_path, "ptpv1", "sometimes") == 1


def test_ptpv1_timestamps_in_words():
    from virgil.cli import _timestamps_words

    assert _timestamps_words({"send": "hardware", "receive": "hardware"}) is None
    assert _timestamps_words({"send": "software", "receive": "hardware"}) == "software send, hardware receive timestamps"
    assert _timestamps_words({"send": "software", "receive": "software"}) == "software timestamps"
    assert _timestamps_words({"send": "none yet", "receive": "hardware"}) is None


def test_probe_timestamps_setting(config_path):
    assert config_file.load(config_path).probe_timestamps is True
    assert _set(config_path, "probe_timestamps", "false") == 0 and config_file.load(config_path).probe_timestamps is False


def test_group_remove_and_leave_ask_virgild(monkeypatch, capsys):
    calls = []

    async def control(method, path, socket_path, body=None):
        calls.append((path, body))
        return (200, {"removed": "Virgil C"}) if path.endswith("remove") else (200, {"left": True})

    monkeypatch.setattr(cli, "_control", control)
    assert cli.main(["group", "remove", "Virgil C", "--yes"]) == 0
    assert cli.main(["group", "leave", "--yes"]) == 0
    assert calls == [("/control/v1/remove", {"member": "Virgil C"}), ("/control/v1/leave", None)]
    out = capsys.readouterr().out
    assert "Removed Virgil C from the group" in out and "Left the group" in out


def test_events_include_the_groups(monkeypatch, capsys):
    events = [{"t": 1794254355.0, "event": "group", "kind": "joined", "label": "JOINED",
               "title": "Virgil C joined the group"}]
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: {**STATUS, "alerts": None, "events": events})
    assert cli.main(["events"]) == 0
    out = capsys.readouterr().out
    assert "JOINED      Virgil C joined the group" in out and "which isn't running on this Virgil" in out


def test_changing_a_shared_setting_stamps_it(config_path):
    import time

    before = time.time()
    assert _set(config_path, "auto_trim", "false") == 0
    assert config_file.load(config_path).auto_trim_changed >= before


def test_phc2sys_servo_settings(config_path):
    assert _set(config_path, "phc2sys_ki", "0.0002") == 0 and config_file.load(config_path).phc2sys_ki == 0.0002
    assert _set(config_path, "phc2sys_kp", "5") != 0  # out of range: refused
    assert config_file.load(config_path).phc2sys_kp == 0.03


def test_chrony_filter_setting(config_path):
    assert _set(config_path, "chrony_filter", "4") == 0 and config_file.load(config_path).chrony_filter == 4
    assert _set(config_path, "chrony_filter", "0") != 0
    assert _set(config_path, "chrony_filter", "17") != 0
    assert config_file.load(config_path).chrony_filter == 4


def test_shared_settings_wait_for_a_settled_clock_in_a_group(config_path, monkeypatch):
    """virgilctl asks virgild whether this Virgil's clock has settled with its group (see virgil.shared)."""
    from virgil import group as groups

    config = config_file.load(config_path)
    config.group = groups.create(config.id, config.name, "cert", time.time())
    years_ahead = time.time() + 5 * 365 * 86400
    config.auto_trim_changed = years_ahead  # the group's time was once ahead
    config_file.save(config, config_path)
    state = {"state": "listen", "clock": {"synchronised": False}}
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: state)
    assert _set(config_path, "auto_trim", "false") != 0
    assert cli.main(["--config", str(config_path), "password", "--clear"]) != 0
    assert config_file.load(config_path).auto_trim_changed == years_ahead  # nothing changed

    state.update(state="follower", clock={"synchronised": True})
    assert _set(config_path, "auto_trim", "false") == 0
    after = config_file.load(config_path)
    assert after.auto_trim is False and after.auto_trim_changed > years_ahead  # later than the one it replaces

    def not_running(tls_dir):
        raise cli.CliError("couldn't reach virgild")

    monkeypatch.setattr(cli, "fetch_status", not_running)
    assert cli.main(["--config", str(config_path), "password", "--clear"]) != 0


def test_check_updates_setting(config_path):
    assert config_file.load(config_path).check_updates is True  # on by default
    assert _set(config_path, "check_updates", "false") == 0 and config_file.load(config_path).check_updates is False


@pytest.mark.parametrize("key, value", [
    ("trim_ppb", "2000000"),     # beyond ±1000 ppm, which virgil-root refuses
    ("trim_ppb", "-1000001"),
    ("name", ""),                # members refuse heartbeats from a name outside 1 to 64 characters
    ("name", "   "),
    ("name", "x" * 65),
    ("name", "Box\x1b[2JA"),
])
def test_config_set_refuses_what_the_rest_of_virgil_would(config_path, capsys, key, value):
    before = config_path.read_text()
    assert cli.main(["--config", str(config_path), "config", "set", key, value]) == 1
    assert key.split("_")[0] in capsys.readouterr().err and config_path.read_text() == before


def test_config_set_accepts_the_limits(config_path):
    assert cli.main(["--config", str(config_path), "config", "set", "trim_ppb", "-1000000"]) == 0
    assert cli.main(["--config", str(config_path), "config", "set", "name", "  " + "x" * 64 + " "]) == 0
    config = config_file.load(config_path)
    assert config.trim_ppb == -1_000_000 and config.name == "x" * 64


def test_names_from_the_network_cant_send_escape_sequences_to_the_terminal(monkeypatch, capsys):
    """A Dante device, or another Virgil, can be named anything: virgilctl prints names, often as root."""
    hostile = "Wing\x1b[2J\x1b]0;owned\x07 Rack"
    status = {"name": "Box A", "state": "leader", "leader": None, "trim_ppb": 0,
              "dante_devices": [{"name": hostile, "address": "169.254.1.2", "follows_this_virgil": True,
                                 "clock_offset_ppb": 1200}],
              "alerts": {"open": [{"label": "LOCK LOST", "device": hostile, "title": "lost its lock", "summary": "",
                                   "since": ""}]},
              "events": [{"t": 0, "event": "group", "label": "JOINED", "title": f"{hostile} joined the group"}]}
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: status)
    for command in (["status"], ["events"], ["trim"]):
        assert cli.main(command) == 0
        out = capsys.readouterr().out
        assert "Wing" in out and "\x1b" not in out and "\x07" not in out
    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["dante_devices"][0]["name"] == hostile  # exact, and escaped by JSON


def test_interfaces_warns_beside_each_software_only_interface(monkeypatch, capsys):
    from virgil import timestamping

    monkeypatch.setattr(cli, "list_interfaces", lambda: list(INTERFACES.values()))
    monkeypatch.setattr(timestamping, "slots_for", lambda *a, **k: timestamping.Slots(None, "unknown"), raising=False)
    assert cli.main(["interfaces"]) == 0
    out = capsys.readouterr().out
    assert "enp5s0: Software timestamping is not stable enough for production use.\n" \
           "        You may still use this interface, but it is not recommended." in out
    assert "enp1s0: Software" not in out and "does not work" not in out


def test_device_names_from_the_network_are_cleaned_in_errors(config_path, monkeypatch, capsys):
    hostile = {**STATUS, "dante_devices": [{"name": "Wing\x1b[2J\x1b]0;owned\x07", "mac": "aa:bb:cc:dd:ee:ff"}]}
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: hostile)
    assert cli.main(["--config", str(config_path), "device", "Nope", "ptpv2", "on"]) == 1
    assert "\x1b" not in capsys.readouterr().err


def test_infinite_and_missing_numbers_are_refused(config_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: {**STATUS, "state": "leader"})
    for bad in ("inf", "-inf", "nan", "1e400"):
        assert cli.main(["--config", str(config_path), "trim", "--", bad]) == 1
    assert config_file.load(config_path).trim_ppb == 0

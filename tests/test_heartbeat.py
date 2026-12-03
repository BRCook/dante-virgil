import pytest

from virgil.election import State
from virgil.heartbeat import Heartbeat, HeartbeatError, decode

BEAT = Heartbeat("a" * 32, "Virgil A", "0.1.0", State.FOLLOWER, 12345, "b" * 32, False, None)


def test_round_trip():
    assert decode(BEAT.encode()) == BEAT


def test_view():
    view = BEAT.view(heard_at=5.0)
    assert view.id == BEAT.id and view.state is State.FOLLOWER and view.heard_at == 5.0


@pytest.mark.parametrize(
    "change",
    [
        {"id": "nope"},
        {"name": ""},
        {"name": "x" * 65},
        {"version": 3},
        {"state": "emperor"},
        {"coin": -1},
        {"coin": 2**64},
        {"coin": True},
        {"leader": "someone"},
        {"handover_to": 5},
        {"lost_leader": "no"},
        {"observing": 1},
    ],
)
def test_bad_heartbeats(change):
    with pytest.raises(HeartbeatError):
        decode({**BEAT.encode(), **change})


def test_not_an_object():
    with pytest.raises(HeartbeatError):
        decode([1, 2])


def test_established_round_trip():
    from dataclasses import replace

    beat = replace(BEAT, state=State.LEADER, leader=None, established=True)
    decoded = decode(beat.encode())
    assert decoded.established and decoded.view(1.0).established


def test_older_heartbeats_without_established():
    data = BEAT.encode()
    del data["established"]
    assert decode(data).established is False


def test_ptp_fields_round_trip():
    from dataclasses import replace

    beat = replace(BEAT, ptp_identity="aa:bb:cc:ff:fe:00:00:01", ptp_warnings=("PTP from Box B is crossing the link",))
    assert decode(beat.encode()) == beat


@pytest.mark.parametrize(
    "change",
    [{"ptp_identity": "nope"}, {"ptp_warnings": "x"}, {"ptp_warnings": ["x"] * 9}, {"ptp_warnings": ["x" * 201]}],
)
def test_bad_ptp_fields(change):
    with pytest.raises(HeartbeatError):
        decode({**BEAT.encode(), **change})


def test_clock_round_trip():
    from dataclasses import replace

    beat = replace(BEAT, clock={"source": "10.10.100.253", "system_offset_ns": 307, "phc_locked": True})
    assert decode(beat.encode()).clock == beat.clock


@pytest.mark.parametrize("clock", ["fast", {"a": [1]}, {str(i): i for i in range(17)}, {"x": "y" * 3000}])
def test_bad_clock(clock):
    with pytest.raises(HeartbeatError):
        decode({**BEAT.encode(), "clock": clock})


def test_alerts_round_trip():
    from dataclasses import replace

    beat = replace(BEAT, alerts=({"label": "LOCK LOST", "device": "WingCompact", "title": "x"},))
    assert decode(beat.encode()).alerts == beat.alerts
    with pytest.raises(HeartbeatError):
        decode({**BEAT.encode(), "alerts": ["x"] * 3})


def test_recording_round_trip():
    from dataclasses import replace

    beat = replace(BEAT, recording={"active": True, "size": 12_400_000})
    assert decode(beat.encode()).recording == beat.recording
    with pytest.raises(HeartbeatError):
        decode({**BEAT.encode(), "recording": {"active": "yes please"}})


def test_serving_round_trip():
    from dataclasses import replace

    beat = replace(BEAT, serving={"v2": True, "v1": False, "v1_reason": "WingCompact is bridging"})
    assert decode(beat.encode()).serving == beat.serving
    with pytest.raises(HeartbeatError):
        decode({**BEAT.encode(), "serving": {"v1": "x" * 200}})


def test_device_settings_round_trip():
    from dataclasses import replace

    beat = replace(BEAT, device_settings={"00:1d:c1:9f:77:fa": {"native_ptpv2": True, "aes67": False}})
    assert decode(beat.encode()).device_settings == beat.device_settings
    with pytest.raises(HeartbeatError):
        decode({**BEAT.encode(), "device_settings": {"00:1d:c1:9f:77:fa": {"reboot": True}}})


def test_a_heartbeat_always_fits_its_receivers_limits(tmp_path):
    """Names and alert text come from the Dante network. However long, the heartbeat must still be accepted, or
    every member counts this Virgil as lost."""
    from types import SimpleNamespace

    from tests.test_daemon import make_pair
    from virgil.daemon import Daemon
    from virgil.heartbeat import decode

    paths, identities, configs = make_pair(tmp_path)
    a = Daemon(paths["A"], identities["A"])
    long = "W" * 5000
    a.consoles = SimpleNamespace(
        summaries=lambda: [{"name": f"{long}{i}", "model": long, "warnings": [long, long]} for i in range(40)],
        diagnostics={}, devices={})
    a.alerts = SimpleNamespace(open_summaries=lambda: [{"device": long, "title": long, "summary": long}] * 40)
    a.ptp_warnings = lambda now=None: [f"{long} has PTPv2 off and can't follow this Virgil"] * 20
    beat = decode(a.heartbeat().encode())
    assert 0 < len(beat.dante_devices) <= 16 and 0 < len(beat.alerts) <= 16 and len(beat.ptp_warnings) == 8
    assert len(beat.dante_devices[0]["name"]) == 200

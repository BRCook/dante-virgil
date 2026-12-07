import os
from pathlib import Path

from virgil import interfaces as ifc
from virgil.interfaces import Timestamping, TimestampingInfo, list_interfaces

HARDWARE = (
    ifc.TX_HARDWARE | ifc.RX_HARDWARE | ifc.RAW_HARDWARE
    | ifc.TX_SOFTWARE | ifc.RX_SOFTWARE | ifc.SOFTWARE
)
SOFTWARE_ONLY = ifc.TX_SOFTWARE | ifc.RX_SOFTWARE | ifc.SOFTWARE

I226 = TimestampingInfo(HARDWARE, phc_index=0, tx_types=0b11, rx_filters=ifc.FILTER_NONE | ifc.FILTER_ALL)
RTL8111 = TimestampingInfo(SOFTWARE_ONLY, phc_index=-1, tx_types=0, rx_filters=0)


def test_hardware_timestamping():
    assert I226.mode is Timestamping.HARDWARE
    assert I226.phc_device == "/dev/ptp0"
    assert I226.rx_filter_all_only


def test_software_timestamping_only():
    assert RTL8111.mode is Timestamping.SOFTWARE
    assert RTL8111.phc_device is None


def test_hardware_flags_without_a_phc_are_not_hardware():
    info = TimestampingInfo(HARDWARE, phc_index=-1, tx_types=0, rx_filters=0)
    assert info.mode is Timestamping.SOFTWARE


def test_no_timestamping():
    assert TimestampingInfo(0, -1, 0, 0).mode is Timestamping.NONE


def test_rx_filters_beyond_all():
    info = TimestampingInfo(HARDWARE, 1, 0b11, ifc.FILTER_NONE | ifc.FILTER_ALL | (1 << 12))
    assert not info.rx_filter_all_only


def _fake_interface(root: Path, name: str, driver: str | None, operstate: str = "up") -> None:
    entry = root / name
    entry.mkdir()
    (entry / "address").write_text("aa:bb:cc:dd:ee:ff\n")
    (entry / "operstate").write_text(f"{operstate}\n")
    if driver is not None:
        drivers = root.parent / "drivers"
        (drivers / driver).mkdir(parents=True, exist_ok=True)
        (entry / "device").mkdir()
        os.symlink(drivers / driver, entry / "device" / "driver")


def test_list_interfaces(tmp_path):
    root = tmp_path / "net"
    root.mkdir()
    _fake_interface(root, "lo", None)
    _fake_interface(root, "enp1s0", "igc")
    _fake_interface(root, "enp5s0", "r8169", operstate="down")
    _fake_interface(root, "br0", None)

    infos = {"enp1s0": I226, "enp5s0": RTL8111}
    found = {i.name: i for i in list_interfaces(root, lambda name: infos.get(name))}

    assert sorted(found) == ["br0", "enp1s0", "enp5s0"]

    i226 = found["enp1s0"]
    assert i226.driver == "igc" and i226.physical and i226.link_up
    assert i226.mode is Timestamping.HARDWARE and i226.ptp_capable
    assert i226.profile is not None and i226.profile.description == "Intel i225/i226"

    rtl = found["enp5s0"]
    assert rtl.mode is Timestamping.SOFTWARE and not rtl.link_up and rtl.ptp_capable

    bridge = found["br0"]
    assert not bridge.physical and bridge.driver is None and not bridge.ptp_capable


def _fake_vlan(root: Path, name: str, parent: str) -> None:
    entry = root / name
    entry.mkdir()
    (entry / "address").write_text("aa:bb:cc:dd:ee:ff\n")
    (entry / "operstate").write_text("up\n")
    (entry / "uevent").write_text(f"DEVTYPE=vlan\nINTERFACE={name}\nIFINDEX=7\n")
    os.symlink(root / parent, entry / f"lower_{parent}")


def test_a_vlan_counts_as_its_nic(tmp_path):
    root = tmp_path / "net"
    root.mkdir()
    _fake_interface(root, "enp1s0", "igc")
    _fake_vlan(root, "enp1s0.20", "enp1s0")
    _fake_vlan(root, "dante", "enp1s0")  # not named <parent>.<id>
    _fake_vlan(root, "enp1s0.20.5", "enp1s0.20")  # a VLAN on a VLAN: still the NIC's hardware
    _fake_vlan(root, "orphan.30", "br9")  # on an interface that isn't physical
    _fake_interface(root, "br9", None)
    ids = {"enp1s0.20": 20, "dante": 20, "enp1s0.20.5": 5, "orphan.30": 30}
    found = {i.name: i for i in list_interfaces(root, lambda name: I226, ids.get)}
    vlan = found["enp1s0.20"]
    assert (vlan.vlan_parent, vlan.vlan_id, vlan.driver, vlan.physical) == ("enp1s0", 20, "igc", True)
    assert vlan.ptp_capable and vlan.profile is not None
    assert found["dante"].vlan_parent == "enp1s0" and found["dante"].ptp_capable
    assert found["enp1s0.20.5"].driver == "igc" and found["enp1s0.20.5"].vlan_parent == "enp1s0.20"
    assert not found["orphan.30"].physical and not found["orphan.30"].ptp_capable
    assert found["enp1s0"].vlan_parent is None and found["enp1s0"].vlan_id is None


def test_a_vlans_id_comes_from_ip():
    import subprocess as sp

    from virgil.interfaces import read_vlan_id

    def run(reply, code=0):
        return lambda args, **kwargs: sp.CompletedProcess(args, code, reply, "")

    good = '[{"ifname": "enp1s0.20", "linkinfo": {"info_kind": "vlan", "info_data": {"protocol": "802.1Q", "id": 20}}}]'
    assert read_vlan_id("enp1s0.20", run(good)) == 20
    assert read_vlan_id("enp1s0.20", run(good, 1)) is None
    assert read_vlan_id("enp1s0.20", run("[]")) is None
    assert read_vlan_id("enp1s0.20", run("not json")) is None
    assert read_vlan_id("enp1s0.20", run(good.replace("20}", "9999}"))) is None


def test_get_interface(tmp_path):
    from virgil.interfaces import get_interface

    root = tmp_path / "net"
    root.mkdir()
    _fake_interface(root, "enp1s0", "igc")
    found = get_interface("enp1s0", root, lambda name: I226)
    assert found is not None and found.driver == "igc" and found.timestamping is I226
    assert get_interface("enp9s0", root, lambda name: None) is None
    assert get_interface("../net", root, lambda name: None) is None


def test_ipv4_networks_and_addresses():
    import json
    import subprocess

    from virgil.interfaces import ipv4_addresses, ipv4_networks

    output = json.dumps([{"addr_info": [
        {"family": "inet", "local": "10.10.100.253", "prefixlen": 24},
        {"family": "inet", "local": "10.10.100.254", "prefixlen": 24},
        {"family": "inet", "local": "169.254.13.123", "prefixlen": 16},
        {"family": "inet6", "local": "fe80::1", "prefixlen": 64},
    ]}])

    def run(args, **kwargs):
        return subprocess.CompletedProcess(args, 0, output, "")

    assert ipv4_addresses("enp1s0", run) == ["10.10.100.253", "10.10.100.254"]
    assert ipv4_networks("enp1s0", run) == ["10.10.100.0/24"]


def test_one_ip_call_answers_every_question_for_a_moment(monkeypatch):
    """virgild asks for two interfaces' addresses and networks every two seconds: one `ip` call, not one each."""
    from virgil import interfaces

    calls = []
    clock = {"now": 1000.0}

    def ip_json(run, *where):
        calls.append(where)
        return [
            {"ifname": "enp1s0", "addr_info": [{"family": "inet", "local": "169.254.40.2", "prefixlen": 16}]},
            {"ifname": "enp5s0", "addr_info": [{"family": "inet", "local": "10.10.100.253", "prefixlen": 24}]},
        ]

    monkeypatch.setattr(interfaces, "_ip_json", ip_json)
    monkeypatch.setattr(interfaces.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(interfaces, "_addresses", None)
    assert interfaces.ipv4_addresses("enp5s0") == ["10.10.100.253"]
    assert interfaces.ipv4_networks("enp5s0") == ["10.10.100.0/24"]
    assert interfaces.ipv4_addresses("enp1s0") == [] and interfaces.ipv4_addresses("enp1s0", link_local=True) == [
        "169.254.40.2"]
    assert interfaces.ipv4_addresses("gone") == []
    assert calls == [()]  # one call, for every interface at once
    clock["now"] += interfaces.ADDRESSES_KEPT_FOR + 0.1
    interfaces.ipv4_addresses("enp5s0")
    assert len(calls) == 2  # and read afresh once that's out of date

"""Network interfaces, and what each one can do for PTP.

Timestamping capabilities come straight from the kernel with the
ETHTOOL_GET_TS_INFO ioctl, the same call `ethtool -T` makes: there's no
ethtool output to parse and no root needed.
"""

from __future__ import annotations

import ctypes
import fcntl
import ipaddress
import json
import os
import socket
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from virgil.nicnames import nic_name
from virgil.nic_profiles import NicProfile, profile_for

SYSFS_NET = Path("/sys/class/net")

SIOCETHTOOL = 0x8946
ETHTOOL_GET_TS_INFO = 0x41
IFNAMSIZ = 16

# SOF_TIMESTAMPING_* flags, from linux/net_tstamp.h.
TX_HARDWARE = 1 << 0
TX_SOFTWARE = 1 << 1
RX_HARDWARE = 1 << 2
RX_SOFTWARE = 1 << 3
SOFTWARE = 1 << 4
RAW_HARDWARE = 1 << 6

# HWTSTAMP_FILTER_* values, as bits in ethtool_ts_info.rx_filters.
FILTER_NONE = 1 << 0
FILTER_ALL = 1 << 1


class _TsInfo(ctypes.Structure):
    """struct ethtool_ts_info, from linux/ethtool.h."""

    _fields_ = [
        ("cmd", ctypes.c_uint32),
        ("so_timestamping", ctypes.c_uint32),
        ("phc_index", ctypes.c_int32),
        ("tx_types", ctypes.c_uint32),
        ("tx_reserved", ctypes.c_uint32 * 3),
        ("rx_filters", ctypes.c_uint32),
        ("rx_reserved", ctypes.c_uint32 * 3),
    ]


class _IfReq(ctypes.Structure):
    """struct ifreq, with the ifr_data member of its union."""

    _fields_ = [
        ("ifr_name", ctypes.c_char * IFNAMSIZ),
        ("ifr_data", ctypes.c_void_p),
        ("_pad", ctypes.c_char * 16),
    ]


class Timestamping(Enum):
    HARDWARE = "hardware"
    SOFTWARE = "software"
    NONE = "none"


@dataclass(frozen=True)
class TimestampingInfo:
    so_timestamping: int
    phc_index: int
    tx_types: int
    rx_filters: int

    @property
    def mode(self) -> Timestamping:
        hardware = TX_HARDWARE | RX_HARDWARE | RAW_HARDWARE
        software = TX_SOFTWARE | RX_SOFTWARE | SOFTWARE
        if self.so_timestamping & hardware == hardware and self.phc_index >= 0:
            return Timestamping.HARDWARE
        if self.so_timestamping & software == software:
            return Timestamping.SOFTWARE
        return Timestamping.NONE

    @property
    def phc_device(self) -> str | None:
        if self.phc_index < 0:
            return None
        return f"/dev/ptp{self.phc_index}"

    @property
    def rx_filter_all_only(self) -> bool:
        """True if the only receive filters are 'none' and 'all', as on the i226."""
        return self.rx_filters == FILTER_NONE | FILTER_ALL


def read_timestamping(name: str) -> TimestampingInfo | None:
    """Ask the kernel about an interface's timestamping, or None if it can't say."""
    info = _TsInfo(cmd=ETHTOOL_GET_TS_INFO)
    request = _IfReq(ifr_name=name.encode()[: IFNAMSIZ - 1])
    request.ifr_data = ctypes.addressof(info)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            fcntl.ioctl(sock.fileno(), SIOCETHTOOL, request)
    except OSError:
        return None
    return TimestampingInfo(
        so_timestamping=info.so_timestamping,
        phc_index=info.phc_index,
        tx_types=info.tx_types,
        rx_filters=info.rx_filters,
    )


@dataclass(frozen=True)
class Interface:
    name: str
    mac: str | None
    driver: str | None
    physical: bool
    link_up: bool
    timestamping: TimestampingInfo | None
    # The NIC's real name, such as "Intel I226-V", from the PCI ID database.
    hardware_name: str | None = None

    @property
    def mode(self) -> Timestamping:
        if self.timestamping is None:
            return Timestamping.NONE
        return self.timestamping.mode

    @property
    def profile(self) -> NicProfile | None:
        return profile_for(self.driver)

    @property
    def ptp_capable(self) -> bool:
        """Whether this interface can be offered as a PTP interface at all."""
        return self.physical and self.mode is not Timestamping.NONE


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def _interface(
    entry: Path,
    timestamping: Callable[[str], TimestampingInfo | None],
) -> Interface:
    device = entry / "device"
    driver_link = device / "driver"
    driver = os.path.basename(os.readlink(driver_link)) if driver_link.is_symlink() else None
    return Interface(
        name=entry.name,
        mac=_read(entry / "address"),
        driver=driver,
        physical=device.exists(),
        link_up=_read(entry / "operstate") == "up",
        timestamping=timestamping(entry.name),
        hardware_name=nic_name(entry.name, entry.parent) if device.exists() else None,
    )


def list_interfaces(
    sysfs: Path = SYSFS_NET,
    timestamping: Callable[[str], TimestampingInfo | None] = read_timestamping,
) -> list[Interface]:
    """List every network interface except loopback, sorted by name."""
    return [_interface(entry, timestamping) for entry in sorted(sysfs.iterdir()) if entry.name != "lo"]


def get_interface(
    name: str,
    sysfs: Path = SYSFS_NET,
    timestamping: Callable[[str], TimestampingInfo | None] = read_timestamping,
) -> Interface | None:
    """Look up one interface by name, or None if it doesn't exist."""
    if "/" in name or name in ("", ".", ".."):
        return None
    entry = sysfs / name
    if not entry.exists():
        return None
    return _interface(entry, timestamping)


# Every interface's IPv4 addresses, from one run of `ip`, and when it was read.
#
# virgild asks for the management and PTP interfaces' addresses and networks every two seconds. One `ip` call
# answers every question in a check (it lists every interface), and its answer is kept for a moment. virgild
# refreshes it in a thread just before each check (see refresh_addresses): its event loop doesn't wait for `ip`.
ADDRESSES_KEPT_FOR = 1.0  # seconds: less than the two between virgild's checks, and each check reads afresh
_addresses: tuple[float, dict[str, list[dict]]] | None = None


def _ip_json(run: Callable[..., subprocess.CompletedProcess], *where: str) -> list:
    try:
        result = run(["ip", "-j", "-4", "addr", "show", *where], capture_output=True, text=True)
    except FileNotFoundError:
        return []
    if result.returncode != 0:
        return []
    try:
        entries = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return []
    return entries if isinstance(entries, list) else []


def refresh_addresses() -> dict[str, list[dict]]:
    """Read every interface's IPv4 addresses now, with one `ip` call, and keep them for the questions that follow."""
    global _addresses
    found: dict[str, list[dict]] = {}
    for entry in _ip_json(subprocess.run):
        if isinstance(entry, dict) and isinstance(entry.get("ifname"), str):
            found.setdefault(entry["ifname"], []).extend(entry.get("addr_info") or [])
    _addresses = (time.monotonic(), found)
    return found


def _addr_info(name: str, run: Callable[..., subprocess.CompletedProcess]) -> list[dict]:
    """An interface's addresses, as `ip -j` describes them."""
    if run is not subprocess.run:
        # Given a runner (as the tests do): ask it about this interface alone, and keep nothing.
        return [info for entry in _ip_json(run, "dev", name) for info in entry.get("addr_info", [])]
    kept = _addresses
    found = kept[1] if kept is not None and time.monotonic() - kept[0] <= ADDRESSES_KEPT_FOR else refresh_addresses()
    return found.get(name, [])


def ipv4_addresses(name: str, run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
                   link_local: bool = False) -> list[str]:
    """The IPv4 addresses on an interface, leaving out self-assigned 169.254.x.x ones unless asked."""
    return [
        info["local"]
        for info in _addr_info(name, run)
        if info.get("family") == "inet" and "local" in info and (link_local or not is_link_local(info["local"]))
    ]


def interface_of(address: str) -> str | None:
    """The interface an IPv4 address is on, from the addresses last read (see refresh_addresses, which virgild
    runs every two seconds), or None if none has it. Never runs `ip`: it's asked on every web request."""
    kept = _addresses
    for name, infos in (kept[1] if kept is not None else {}).items():
        if any(info.get("local") == address for info in infos):
            return name
    return None


def is_link_local(address: str) -> bool:
    """A self-assigned 169.254.x.x address, which can't reach the rest of the network."""
    try:
        return ipaddress.ip_address(address).is_link_local
    except ValueError:
        return True


def ipv4_networks(name: str, run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
                  link_local: bool = False) -> list[str]:
    """The IPv4 networks an interface is on, such as '10.10.100.0/24'."""
    networks = []
    for info in _addr_info(name, run):
        if info.get("family") == "inet" and "local" in info and "prefixlen" in info \
                and (link_local or not is_link_local(info["local"])):
            network = str(ipaddress.ip_network(f"{info['local']}/{info['prefixlen']}", strict=False))
            if network not in networks:
                networks.append(network)
    return networks

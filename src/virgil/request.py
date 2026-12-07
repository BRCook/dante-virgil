"""The timing request: everything the daemon asks root to set up, and nothing more.

The daemon runs as an unprivileged user and writes this file. virgil-root runs
as root and reads it. Every field is validated strictly here, and anything
that can be worked out from the hardware (the PHC, the driver) is never taken
from the request at all.
"""

from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

from virgil.generate import Role, Tuning

REQUEST_PATH = Path("/run/dante-virgil/request.json")
MAX_REQUEST_BYTES = 64 * 1024
MAX_ALLOW = 64
MAX_TRIM_PPB = 1_000_000
# The most the group's time can be moved by at once, in seconds (see rootctl.settime).
MAX_CORRECTION = 20 * 365 * 86400

# An interface name, checked with fullmatch() or match(). Two things matter here, since virgil-root puts these
# names into config files and command lines as root:
# - it ends with \Z, not $: in Python, $ also matches just before a final newline, and would let "eth0\n" pass;
# - it can't start with "-", which a command such as ifup would read as an option ("-a": every interface).
INTERFACE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,14}\Z")

# (minimum, maximum) for each tuning field.
TUNING_LIMITS: dict[str, tuple[float, float]] = {
    "maxdelayquant": (0.01, 1.0),
    "minsamples": (1, 1024),
    "maxsamples": (1, 1024),
    "filter": (1, 16),
    "corrtimeratio": (1, 100),
    "maxslewrate": (1, 100_000),
    "phc2sys_kp": (0.0001, 1.0),
    "phc2sys_ki": (0.0, 1.0),
    "log_sync_interval": (-7, 4),
    "log_announce_interval": (-3, 4),
    "log_min_delay_req_interval": (-7, 4),
}


class RequestError(Exception):
    pass


@dataclass(frozen=True)
class TimingRequest:
    role: Role
    ptp_interface: str
    # The leader's address. Required for followers; leaders have none.
    leader: str | None
    # Addresses and networks chrony allows NTP from.
    allow: tuple[str, ...]
    trim_ppb: int = 0
    # Whether to apply the known NIC profile for the PTP interface's driver.
    use_nic_profile: bool = True
    tuning: Tuning = Tuning()
    # The management interface, if chrony should use its hardware timestamps.
    ntp_hwtimestamp: str | None = None
    # Whether that interface may share the PTP interface's NIC (see timestamping.can_share_with_ntp).
    ntp_hwtimestamp_shared: bool = False
    # Whether virgil-root may measure the PTP interface's transmit timestamp slots during a setup from scratch.
    probe_timestamps: bool = True
    # Whether ptp4l serves PTPv2. Without it (the "only" PTPv1 mode), virgil-root sets the NIC up for
    # hardware timestamping itself, since ptp4l normally does.
    serve_ptpv2: bool = True
    # The group's NTP key, once the group authenticates NTP (see virgil.ntpauth), and the one it replaced, which a
    # leader goes on accepting while followers move over. A follower signs its requests with the current one.
    ntp_key_id: int | None = None
    ntp_key: str | None = None
    ntp_previous_key_id: int | None = None
    ntp_previous_key: str | None = None


def to_json(request: TimingRequest) -> str:
    data = asdict(request)
    data["role"] = request.role.value
    data["allow"] = list(request.allow)
    return json.dumps(data, indent=2) + "\n"


def _require(data: dict[str, Any], key: str, kind: type) -> Any:
    if key not in data:
        raise RequestError(f"missing {key}")
    value = data[key]
    if isinstance(value, bool) and kind is not bool:
        raise RequestError(f"{key} must not be a boolean")
    if not isinstance(value, kind):
        raise RequestError(f"{key} has the wrong type")
    return value


def _tuning(data: Any) -> Tuning:
    if not isinstance(data, dict):
        raise RequestError("tuning must be an object")
    known = {f.name: f.type for f in fields(Tuning)}
    unknown = set(data) - set(known)
    if unknown:
        raise RequestError(f"unknown tuning settings: {', '.join(sorted(unknown))}")
    values = {}
    defaults = Tuning()
    for name in known:
        value = data.get(name, getattr(defaults, name))
        default = getattr(defaults, name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RequestError(f"tuning.{name} must be a number")
        if isinstance(default, int) and not isinstance(value, int):
            raise RequestError(f"tuning.{name} must be a whole number")
        low, high = TUNING_LIMITS[name]
        if not low <= value <= high:
            raise RequestError(f"tuning.{name} must be between {low} and {high}")
        values[name] = value
    tuning = Tuning(**values)
    if tuning.minsamples > tuning.maxsamples:
        raise RequestError("tuning.minsamples must not be more than tuning.maxsamples")
    return tuning


def from_json(text: str | bytes) -> TimingRequest:
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise RequestError(f"not valid JSON: {error}") from error
    if not isinstance(data, dict):
        raise RequestError("the request must be an object")
    unknown = set(data) - {f.name for f in fields(TimingRequest)}
    if unknown:
        raise RequestError(f"unknown settings: {', '.join(sorted(unknown))}")

    try:
        role = Role(_require(data, "role", str))
    except ValueError as error:
        raise RequestError("role must be 'leader' or 'follower'") from error

    interface = _require(data, "ptp_interface", str)
    if not INTERFACE_NAME.fullmatch(interface):
        raise RequestError("ptp_interface is not a valid interface name")

    leader = data.get("leader")
    if leader is not None:
        if not isinstance(leader, str):
            raise RequestError("leader must be an address")
        # IPv4 only, and deliberately so. Virgil only ever uses IPv4 (discovery, heartbeats and PTP are all
        # IPv4), and Python accepts an IPv6 address with a scope ID ("fe80::1%eth0") in which the scope can be
        # any text at all, newlines included. That text went straight into chrony.conf, which root's chronyd
        # reads, and a request could add chrony directives. An IPv4 address is only digits and dots.
        try:
            leader = str(ipaddress.IPv4Address(leader))
        except ValueError as error:
            raise RequestError("leader must be an IPv4 address") from error
    if role is Role.FOLLOWER and leader is None:
        raise RequestError("a follower needs a leader")
    if role is Role.LEADER and leader is not None:
        raise RequestError("a leader doesn't have a leader")

    allow_list = _require(data, "allow", list)
    if len(allow_list) > MAX_ALLOW:
        raise RequestError(f"allow has more than {MAX_ALLOW} entries")
    allow = []
    for entry in allow_list:
        if not isinstance(entry, str):
            raise RequestError("allow entries must be addresses or networks")
        try:
            network = ipaddress.IPv4Network(entry, strict=False)  # IPv4 only: see the leader, above
        except ValueError as error:
            raise RequestError(f"allow entry {entry!r} is not an IPv4 address or network") from error
        allow.append(str(network.network_address) if network.num_addresses == 1 else str(network))

    trim = data.get("trim_ppb", 0)
    if isinstance(trim, bool) or not isinstance(trim, int) or abs(trim) > MAX_TRIM_PPB:
        raise RequestError(f"trim_ppb must be a whole number within ±{MAX_TRIM_PPB}")

    use_profile = data.get("use_nic_profile", True)
    if not isinstance(use_profile, bool):
        raise RequestError("use_nic_profile must be true or false")

    hwtimestamp = data.get("ntp_hwtimestamp")
    if hwtimestamp is not None and (not isinstance(hwtimestamp, str) or not INTERFACE_NAME.fullmatch(hwtimestamp)):
        raise RequestError("ntp_hwtimestamp is not a valid interface name")

    shared = data.get("ntp_hwtimestamp_shared", False)
    if not isinstance(shared, bool):
        raise RequestError("ntp_hwtimestamp_shared must be true or false")

    probe = data.get("probe_timestamps", True)
    if not isinstance(probe, bool):
        raise RequestError("probe_timestamps must be true or false")

    serve_ptpv2 = data.get("serve_ptpv2", True)
    if not isinstance(serve_ptpv2, bool):
        raise RequestError("serve_ptpv2 must be true or false")

    keys = _ntp_keys(data)

    return TimingRequest(
        role=role,
        ptp_interface=interface,
        leader=leader,
        allow=tuple(allow),
        trim_ppb=trim,
        use_nic_profile=use_profile,
        tuning=_tuning(data.get("tuning", {})),
        ntp_hwtimestamp=hwtimestamp,
        ntp_hwtimestamp_shared=shared,
        probe_timestamps=probe,
        serve_ptpv2=serve_ptpv2,
        **keys,
    )


NTP_KEY = re.compile(r"[0-9a-f]{64}")


def _ntp_keys(data: dict[str, Any]) -> dict[str, Any]:
    """The NTP keys: each a chrony key ID (1 to 65535) and exactly 64 lowercase hex digits, since they go into a file
    root's chronyd reads. A previous key only with a current one, under a different ID."""
    found = {}
    for id_name, key_name in (("ntp_key_id", "ntp_key"), ("ntp_previous_key_id", "ntp_previous_key")):
        key_id, key = data.get(id_name), data.get(key_name)
        if key_id is None and key is None:
            continue
        if isinstance(key_id, bool) or not isinstance(key_id, int) or not 1 <= key_id <= 65535:
            raise RequestError(f"{id_name} must be a whole number from 1 to 65535")
        if not isinstance(key, str) or not NTP_KEY.fullmatch(key):
            raise RequestError(f"{key_name} must be 64 lowercase hex digits")
        found[id_name], found[key_name] = key_id, key
    if "ntp_previous_key" in found and "ntp_key" not in found:
        raise RequestError("a previous NTP key needs a current one")
    if "ntp_previous_key" in found and found["ntp_previous_key_id"] == found["ntp_key_id"]:
        raise RequestError("the previous NTP key needs an ID of its own")
    return found

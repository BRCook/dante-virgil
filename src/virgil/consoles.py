"""Monitoring and looking after the local Dante devices, through netaudio.

Virgil runs your fork of netaudio's daemon (dante-virgil-netaudio.service),
listening on loopback only, and reads from its HTTP API:

  GET  /devices                    every device netaudio knows about
  GET  /diagnostics/<server name>  clock and receive statistics for one device
  POST /set-clock-configuration    {"device", "changes": {"ptpv2_enabled": true}}
  POST /set-aes67                  {"device", "enabled": true}

Which devices are local comes from PTP watching: a device is local if its
address has sent PTP on this Virgil's PTP interface.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import aiohttp

from virgil.config import DeviceSettings

log = logging.getLogger("virgild.consoles")

# brcook-netaudio, the shared service: its HTTP API on a Unix socket, for members of group brcook-netaudio.
NETAUDIO_SOCKET = "/run/brcook-netaudio/api.sock"
# Any host name works on the socket.
NETAUDIO_URL = "http://localhost"
# The major version of netaudio's API that Virgil speaks, sent with every request. netaudio answers 406 to a
# version it doesn't offer.
API_VERSION = "2"
API_VERSION_HEADER = "NetAudio-API-Version"


class NetaudioAPIRefused(aiohttp.ClientError):
    """netaudio doesn't offer the API version Virgil speaks."""
POLL_INTERVAL = 5.0
# Often enough for the latency graphs; the compact form keeps each reply small.
DIAGNOSTICS_INTERVAL = 5.0
# The least time between attempts to change one setting on one device.
CHANGE_INTERVAL = 30.0
# How long a device with PTPv2 on gets to start following this Virgil, or to
# synchronise, before a warning.
FOLLOW_GRACE = 20.0


def normalise_mac(mac: Any) -> str | None:
    """'001DC1AABBCC', '00-1d-c1-aa-bb-cc' and so on, as '00:1d:c1:aa:bb:cc'."""
    if not isinstance(mac, str):
        return None
    digits = re.sub(r"[^0-9a-fA-F]", "", mac).lower()
    if len(digits) != 12:
        return None
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2))


@dataclass
class DanteDevice:
    """What Virgil reports about one local Dante device."""

    server_name: str
    name: str
    address: str
    mac: str | None
    model: str | None
    ptpv2: bool | None
    aes67: bool | None
    clock_offset_ppb: int | None
    # AES67 mode as configured; it may only take effect after the device restarts.
    aes67_configured: bool | None = None
    # The device's view of its clock: the PTPv2 grandmaster it follows, and its servo.
    grandmaster: str | None = None
    servo: str | None = None
    # The device's PTPv2 identity. A device whose grandmaster is itself has made itself one.
    identity: str | None = None
    # Receive figures, from netaudio's diagnostics: the worst flow's latency, the late
    # packets counted across all flows, and the latency the device is set to.
    latency_ns: float | None = None
    latency_average_ns: float | None = None
    late_packets: int | None = None
    latency_setting_ns: int | None = None
    # What it's doing on each version, from its port records: "following", "leading", "bridging"
    # (leading PTPv1 with this Virgil as grandmaster, from PTPv2), "passive", "listening" or "off".
    v1: str | None = None
    v2: str | None = None
    v1_grandmaster: str | None = None
    follows_this_virgil: bool = False
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "address": self.address,
            "mac": self.mac,
            "model": self.model,
            "ptpv2": self.ptpv2,
            "aes67": self.aes67,
            "clock_offset_ppb": self.clock_offset_ppb,
            "follows_this_virgil": self.follows_this_virgil,
            "grandmaster": self.grandmaster,
            "servo": self.servo,
            "latency_ns": self.latency_ns,
            "latency_average_ns": self.latency_average_ns,
            "late_packets": self.late_packets,
            "latency_setting_ns": self.latency_setting_ns,
            "v1": self.v1,
            "v2": self.v2,
            "warnings": list(self.warnings),
        }


def find_mac(record: Any, depth: int = 0) -> str | None:
    """A device's MAC address from netaudio's record, wherever in it netaudio puts it."""
    if depth > 4:
        return None
    if isinstance(record, dict):
        for key in ("mac_address", "mac"):
            value = record.get(key)
            # netaudio sometimes gives the 16-digit PTP clock identity made from the MAC.
            mac = normalise_mac(value) or (mac_from_clock_identity(value) if isinstance(value, str) else None)
            if mac:
                return mac
        children = record.values()
    elif isinstance(record, list):
        children = record
    else:
        return None
    for child in children:
        if isinstance(child, (dict, list)):
            mac = find_mac(child, depth + 1)
            if mac:
                return mac
    return None


def mac_from_clock_identity(identity: str | None) -> str | None:
    """A PTP clock identity made from a MAC address (ff:fe inserted in the middle) back to the MAC."""
    if not identity:
        return None
    digits = identity.replace(":", "").lower()
    if len(digits) != 16 or digits[6:10] != "fffe":
        return None
    return normalise_mac(digits[:6] + digits[10:])


def clock_identity(value: Any) -> str | None:
    """A PTP clock identity, such as '8ca682fffe713bb6', as '8c:a6:82:ff:fe:71:3b:b6'."""
    if not isinstance(value, str):
        return None
    digits = re.sub(r"[^0-9a-fA-F]", "", value).lower()
    if len(digits) != 16:
        return None
    return ":".join(digits[i : i + 2] for i in range(0, 16, 2))


def _bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def receive_figures(diagnostics: Any) -> tuple[float | None, float | None, int | None]:
    """A device's receive flows: the worst and the average current latency (ns), and late packets in total."""
    receiver = diagnostics.get("receiver") if isinstance(diagnostics, dict) else None
    paths = receiver.get("paths") if isinstance(receiver, dict) else None
    worst, late, seen, latencies = None, 0, False, []
    for path in paths if isinstance(paths, list) else []:
        if not isinstance(path, dict):
            continue
        latency = path.get("latency") if isinstance(path.get("latency"), dict) else {}
        current = latency.get("current") if isinstance(latency.get("current"), dict) else {}
        value = current.get("value")
        if latency.get("fresh") and isinstance(value, (int, float)) and value > 0:
            worst = value if worst is None else max(worst, value)
            latencies.append(value)
        packets = path.get("late_packets") if isinstance(path.get("late_packets"), dict) else {}
        count = (packets.get("current") or {}).get("value") if isinstance(packets.get("current"), dict) else None
        if isinstance(count, (int, float)):
            late += int(count)
            seen = True
    average = sum(latencies) / len(latencies) if latencies else None
    return worst, average, late if seen else None


def _wall_clock(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def latency_history(diagnostics: Any) -> list[tuple[float, float, float]]:
    """Each moment in a device's latency history: (Unix time, worst, average) across its flows.

    netaudio times its history in seconds since it started, not by
    any clock Virgil can read. Each flow's current sample carries both that
    time and the wall-clock time of the same moment, which places every point
    in its history exactly. netaudio observes a device's flows together, so
    their points share times. Flows reading zero aren't receiving, and are
    left out of the average.
    """
    receiver = diagnostics.get("receiver") if isinstance(diagnostics, dict) else None
    paths = receiver.get("paths") if isinstance(receiver, dict) else None
    moments: dict[float, list[float]] = {}
    for path in paths if isinstance(paths, list) else []:
        latency = path.get("latency") if isinstance(path, dict) and isinstance(path.get("latency"), dict) else {}
        current = latency.get("current") if isinstance(latency.get("current"), dict) else {}
        wall, monotonic = _wall_clock(current.get("observed_at")), current.get("observed_monotonic")
        if wall is None or not isinstance(monotonic, (int, float)):
            continue  # nothing to place this flow's history by
        for point in latency.get("points") or []:
            if (isinstance(point, list) and len(point) == 2 and all(isinstance(v, (int, float)) for v in point)
                    and point[1] > 0):
                moments.setdefault(round(wall + (point[0] - monotonic), 1), []).append(float(point[1]))
    return [(t, max(values), sum(values) / len(values)) for t, values in sorted(moments.items())]


def uuid_to_mac(value: Any) -> str | None:
    """A PTPv1 UUID as netaudio gives it, a list of six bytes, or as text, as a MAC address."""
    if isinstance(value, list) and len(value) == 6 and all(isinstance(b, int) and 0 <= b <= 255 for b in value):
        return ":".join(f"{b:02x}" for b in value)
    return normalise_mac(value)


PORT_STATES = {"follower": "following", "slave": "following", "uncalibrated": "following", "master": "leading",
               "leader": "leading", "passive": "passive", "listening": "listening", "disabled": "off",
               "faulty": "off", "initializing": "listening"}


def port_states(clock_status: dict) -> dict[int, str]:
    """Each PTP version's state on the primary interface: what the device itself reports."""
    states: dict[int, str] = {}
    for record in clock_status.get("clock_port_records") or []:
        if not isinstance(record, dict) or record.get("user_disabled") or record.get("network_interface_index", 0) != 0:
            continue
        version, state = record.get("ptp_version"), record.get("state")
        if version in (1, 2) and isinstance(state, str) and version not in states:
            states[version] = PORT_STATES.get(state.lower(), state.lower())
    return states


def parse_devices(data: Any) -> list[DanteDevice]:
    """Read netaudio's /devices response, skipping anything without a usable address."""
    if not isinstance(data, dict):
        return []
    devices = []
    for server_name, record in data.items():
        if not isinstance(record, dict):
            continue
        address = record.get("ipv4")
        if not isinstance(address, str) or not address or address == "None":
            continue
        clock_status = record.get("clock_status") if isinstance(record.get("clock_status"), dict) else {}
        offset = record.get("clock_frequency_offset_parts_per_billion")
        model = record.get("product_name") or record.get("model")
        devices.append(
            DanteDevice(
                server_name=str(server_name),
                name=str(record.get("name") or server_name),
                address=address,
                mac=find_mac(record),
                model=str(model) if model else None,
                ptpv2=_bool(clock_status.get("ptpv2_enabled")),
                aes67=_bool(record.get("aes67_current")),
                clock_offset_ppb=offset if isinstance(offset, int) and not isinstance(offset, bool) else None,
                aes67_configured=_bool(record.get("aes67_configured")),
                grandmaster=clock_identity(clock_status.get("ptpv2_grandmaster_identity")),
                servo=str(clock_status["servo_state"]) if isinstance(clock_status.get("servo_state"), str) else None,
                identity=clock_identity(clock_status.get("ptpv2_device_identity")),
                latency_setting_ns=(record.get("active_latency_ns")
                                    if isinstance(record.get("active_latency_ns"), int) else None),
                v1=port_states(clock_status).get(1),
                v2=port_states(clock_status).get(2),
                v1_grandmaster=uuid_to_mac(clock_status.get("ptpv1_grandmaster_uuid")),
            )
        )
    return devices


class NetaudioClient:
    """netaudio's HTTP API, on its Unix socket (or at a URL, with socket None)."""

    def __init__(self, base_url: str = NETAUDIO_URL, timeout: float = 5.0, socket: str | None = NETAUDIO_SOCKET):
        self.base_url = base_url
        self.socket = socket
        self._timeout = aiohttp.ClientTimeout(total=timeout)

    async def _request(self, method: str, path: str, body: dict | None = None) -> Any:
        connector = aiohttp.UnixConnector(path=self.socket) if self.socket else None
        async with aiohttp.ClientSession(timeout=self._timeout, connector=connector) as session:
            headers = {API_VERSION_HEADER: API_VERSION}
            async with session.request(method, self.base_url + path, json=body, headers=headers) as reply:
                if reply.status == 406:
                    raise NetaudioAPIRefused(f"netaudio doesn't offer API version {API_VERSION}")
                if reply.status not in (200, 202):
                    try:
                        data = await reply.json(content_type=None)
                    except ValueError:
                        data = None  # an error page in plain text, such as aiohttp's 404
                    message = data.get("error") if isinstance(data, dict) else None
                    raise aiohttp.ClientResponseError(reply.request_info, (), status=reply.status,
                                                      message=str(message or reply.status))
                return await reply.json(content_type=None)

    async def devices(self) -> Any:
        return await self._request("GET", "/devices")

    async def diagnostics(self, server_name: str) -> Any:
        # Without the clock, and each flow's latency history as compact [time, value] points.
        return await self._request("GET", f"/diagnostics/{quote(server_name, safe='')}?clock=0&history=points")

    async def issues(self) -> Any:
        return await self._request("GET", "/issues?state=open&limit=200")

    async def set_ptpv2(self, server_name: str, enabled: bool) -> Any:
        return await self._request("POST", "/set-clock-configuration",
                                   {"device": server_name, "changes": {"ptpv2_enabled": enabled}})

    async def set_aes67(self, server_name: str, enabled: bool) -> Any:
        return await self._request("POST", "/set-aes67", {"device": server_name, "enabled": enabled})

    async def dante_interface(self) -> Any:
        """The interface netaudio watches, its address and its state, and the machine's interfaces."""
        return await self._request("GET", "/dante-interface")

    async def set_dante_interface(self, name: str) -> Any:
        """Have netaudio watch an interface. It restarts its services, and answers 202."""
        return await self._request("PUT", "/dante-interface", {"name": name})

    async def updates(self) -> Any:
        """Whether a newer netaudio release is available, from netaudio's daily check of GitHub. None from a
        netaudio without /updates."""
        try:
            return await self._request("GET", "/updates")
        except aiohttp.ClientResponseError as error:
            if error.status == 404:
                return None
            raise


@dataclass
class Consoles:
    """Keeps track of the local Dante devices, and keeps their toggled settings on."""

    client: NetaudioClient
    # Addresses PTP watching has heard from, and whether each is following this Virgil.
    local: Callable[[], dict[str, bool]]
    settings: Callable[[], dict[str, DeviceSettings]]
    clock: Callable[[], float] = time.monotonic
    # The PTP clock identity PTP watching has seen from an address, if any.
    clock_identity: Callable[[str], str | None] = lambda address: None
    # This Virgil's grandmaster identity, and the other members' (identity to name).
    own_identity: Callable[[], str | None] = lambda: None
    member_identities: Callable[[], dict[str, str]] = dict
    # Whether this Virgil serves PTPv2: in the "only" PTPv1 mode it doesn't, which changes the warnings.
    serving_ptpv2: Callable[[], bool] = lambda: True
    # Given each device's new latency history, (Unix time, worst, average), for the graphs.
    on_latency_history: Callable[[DanteDevice, list[tuple[float, float, float]]], None] = lambda device, points: None
    _history_seen: dict[str, float] = field(default_factory=dict)
    # Counts successful polls. The graphs record each reading once.
    polls: int = 0
    devices: dict[str, DanteDevice] = field(default_factory=dict)
    diagnostics: dict[str, Any] = field(default_factory=dict)
    reachable: bool | None = None
    api_refused: bool = False  # netaudio answers, but not in the API version Virgil speaks
    _attempts: dict[tuple[str, str], float] = field(default_factory=dict)
    _ptpv2_since: dict[str, float] = field(default_factory=dict)
    _last_diagnostics: float = float("-inf")

    async def poll(self) -> None:
        try:
            data = await self.client.devices()
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as error:
            refused = isinstance(error, NetaudioAPIRefused)
            if self.reachable is not False or refused != self.api_refused:
                log.warning("Can't reach netaudio: %s", error or type(error).__name__)
            self.reachable = False
            self.api_refused = refused
            # Old readings would look like consoles that have stopped changing; drop them.
            self.devices = {}
            self.diagnostics = {}
            return
        if self.reachable is not True:
            log.info("Connected to netaudio")
        self.reachable = True
        self.api_refused = False
        self.polls += 1

        now = self.clock()
        local = self.local()
        current = {}
        for device in parse_devices(data):
            if device.address not in local:
                continue
            own = self.own_identity()
            # Leading PTPv1 with this Virgil as grandmaster means bridging this Virgil's PTPv2 into it.
            from virgil.ptpwatch import mac_of_identity

            if device.v1 == "leading" and device.v1_grandmaster and device.v1_grandmaster == mac_of_identity(own):
                device.v1 = "bridging"
            # What the device reports is best; the Delay Requests PTP watching hears are the fallback.
            if device.grandmaster is not None and own is not None and device.v2 != "passive":
                device.follows_this_virgil = device.grandmaster == own
            elif device.v1 == "following" and device.v1_grandmaster and own is not None:
                # Following PTPv1 from this Virgil, as when it serves PTPv1 and the device's PTPv2 goes passive.
                device.follows_this_virgil = device.v1_grandmaster == mac_of_identity(own)
            else:
                device.follows_this_virgil = local[device.address]
            if device.mac is None:
                device.mac = mac_from_clock_identity(self.clock_identity(device.address))
            if device.address not in self.devices:
                log.info("Local Dante device: %s (%s) at %s", device.name, device.model or "unknown model",
                         device.address)
            current[device.address] = device
        self.devices = current
        settings = self.settings()
        for device in current.values():
            await self._look_after(device, settings.get(device.mac or ""), now)
            device.warnings = self._warnings(device, now)

        if now - self._last_diagnostics >= DIAGNOSTICS_INTERVAL:
            self._last_diagnostics = now
            for device in current.values():
                try:
                    self.diagnostics[device.address] = await self.client.diagnostics(device.server_name)
                except (aiohttp.ClientError, TimeoutError, OSError, ValueError):
                    self.diagnostics.pop(device.address, None)
        for device in current.values():
            diagnostics = self.diagnostics.get(device.address)
            device.latency_ns, device.latency_average_ns, device.late_packets = receive_figures(diagnostics)
            history = latency_history(diagnostics)
            if history:
                # The latest point is the current figure; and only points not handed over before go to the graphs.
                device.latency_ns, device.latency_average_ns = history[-1][1], history[-1][2]
                seen = self._history_seen.get(device.address, float("-inf"))
                fresh = [point for point in history if point[0] > seen]
                if fresh:
                    self._history_seen[device.address] = fresh[-1][0]
                    self.on_latency_history(device, fresh)
        for address in list(self.diagnostics):
            if address not in current:
                del self.diagnostics[address]

    async def _look_after(self, device: DanteDevice, wanted: DeviceSettings | None, now: float) -> None:
        """Turn on whichever of PTPv2 and AES67 the device's toggles ask for, if they're off."""
        if wanted is None:
            return
        if wanted.native_ptpv2 and device.ptpv2 is False:
            await self._change(device, "ptpv2", now, self.client.set_ptpv2)
        configured = device.aes67_configured if device.aes67_configured is not None else device.aes67
        if wanted.aes67 and configured is False:
            await self._change(device, "aes67", now, self.client.set_aes67)

    async def _change(self, device: DanteDevice, setting: str, now: float, action) -> None:
        key = (device.address, setting)
        if now - self._attempts.get(key, float("-inf")) < CHANGE_INTERVAL:
            return
        self._attempts[key] = now
        label = "native PTPv2" if setting == "ptpv2" else "AES67 mode"
        try:
            await action(device.server_name, True)
            log.info("Turned on %s for %s", label, device.name)
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as error:
            log.warning("Couldn't turn on %s for %s: %s", label, device.name, error or type(error).__name__)

    def _warnings(self, device: DanteDevice, now: float) -> list[str]:
        warnings = []
        if device.aes67_configured and device.aes67 is False:
            warnings.append(f"{device.name} has AES67 mode set, but needs restarting for it to take effect")
        return warnings + self._ptp_warnings(device, now)

    def _ptp_warnings(self, device: DanteDevice, now: float) -> list[str]:
        if not self.serving_ptpv2():
            # PTPv1 only: PTPv2 being off is the point, and a device with it on has nothing to follow.
            if device.ptpv2 or device.aes67:
                return [f"{device.name} has PTPv2 on, but this Virgil only serves PTPv1. {device.name} may become the "
                        f"PTPv2 grandmaster. Turn PTPv2 off on {device.name}, or serve PTPv2 from this Virgil."]
            since = self._ptpv2_since.setdefault(device.address, now)
            if now - since >= FOLLOW_GRACE and not device.follows_this_virgil:
                return [f"{device.name} isn't following this Virgil's PTPv1"]
            return []
        if device.ptpv2 is False and device.aes67 is not True:
            self._ptpv2_since.pop(device.address, None)
            return [f"{device.name} has PTPv2 off and can't follow this Virgil"]
        if not (device.ptpv2 or device.aes67):
            return []
        since = self._ptpv2_since.setdefault(device.address, now)
        if now - since < FOLLOW_GRACE:
            return []
        if not device.follows_this_virgil:
            own = self.own_identity()
            if device.grandmaster is not None and device.grandmaster == device.identity:
                return [f"{device.name} has made itself a grandmaster. It must not be able to hear this Virgil."]
            if device.grandmaster is not None and own is not None and device.grandmaster != own:
                other = self.member_identities().get(device.grandmaster)
                source = f"{other}'s grandmaster" if other else f"another grandmaster ({device.grandmaster})"
                return [f"{device.name} is following {source}, not this Virgil's"]
            return [f"{device.name} has PTPv2 on, but isn't following this Virgil"]
        if device.servo is not None and device.servo != "synchronized":
            return [f"{device.name}'s clock isn't synchronised yet (its servo is {device.servo})"]
        return []

    def announcing_themselves(self) -> set[str]:
        """Addresses of local devices that have made themselves the grandmaster."""
        return {d.address for d in self.devices.values() if d.grandmaster and d.grandmaster == d.identity}

    def summaries(self) -> list[dict[str, Any]]:
        return [d.summary() for d in sorted(self.devices.values(), key=lambda d: d.address)]

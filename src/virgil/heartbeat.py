"""Heartbeats: what each Virgil tells the others about itself, once a second."""

from __future__ import annotations

import json
import ipaddress
import re
from dataclasses import dataclass, field
from typing import Any

from virgil.election import PeerView, State
from virgil.headhunter import valid_page

HEARTBEAT_PATH = "/group/v1/heartbeat"
VIRGIL_ID = re.compile(r"^[0-9a-f]{32}$")
MAX_COIN = 2**64 - 1
PTP_IDENTITY = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){7}$")
MAX_WARNINGS = 8
MAX_WARNING_LENGTH = 200
MAX_DEVICES = 16
MAX_ALERTS = 16
MAX_DEVICES_BYTES = 16 * 1024
# The longest text the sender puts in any one field of a device or an alert (see fit).
MAX_FIELD = 200


def _shorten(value: Any) -> Any:
    if isinstance(value, str):
        return value[:MAX_FIELD]
    if isinstance(value, list | tuple):
        return [_shorten(v) for v in value]
    if isinstance(value, dict):
        return {k: _shorten(v) for k, v in value.items()}
    return value


def fit(items: list, max_items: int, max_bytes: int = MAX_DEVICES_BYTES) -> tuple:
    """Devices or alerts as a sender may put them in a heartbeat: every text shortened to MAX_FIELD, and trailing
    entries dropped until the list fits within decode's limits. Names and alert text come from the Dante network,
    and one that's too long would otherwise get every heartbeat refused, and this Virgil counted as lost."""
    fitted = [_shorten(item) for item in items[:max_items]]
    while fitted and len(json.dumps(fitted)) > max_bytes:
        fitted.pop()
    return tuple(fitted)


def fit_warnings(warnings: list[str]) -> tuple[str, ...]:
    """PTP warnings as decode accepts them: at most MAX_WARNINGS, each at most MAX_WARNING_LENGTH long."""
    return tuple(w[:MAX_WARNING_LENGTH] for w in warnings[:MAX_WARNINGS])


class HeartbeatError(Exception):
    pass


@dataclass(frozen=True)
class Heartbeat:
    id: str
    name: str
    version: str
    state: State
    coin: int
    leader: str | None
    lost_leader: bool
    handover_to: str | None
    # True while virgild only watches the election, without changing roles.
    observing: bool = False
    # A leader that had heard from the group before it started leading.
    established: bool = False
    # This Virgil's PTP grandmaster identity, once known, and any PTP warnings.
    ptp_identity: str | None = None
    ptp_warnings: tuple[str, ...] = ()
    # Summaries of this Virgil's local Dante devices, from netaudio.
    dante_devices: tuple[dict[str, Any], ...] = ()
    # What chrony and phc2sys are doing (see virgil.clocks).
    clock: dict[str, Any] | None = None
    # Open alerts on this Virgil's local Dante devices (see virgil.alerts).
    alerts: tuple[dict[str, Any], ...] = ()
    # Whether this Virgil is recording, and how much it has written so far.
    recording: dict[str, Any] | None = None
    # Which PTP versions this Virgil is serving, and why it is or isn't serving PTPv1.
    serving: dict[str, Any] | None = None
    # Its Dante devices' enforce settings, by MAC address, for every page to show and change.
    device_settings: dict[str, dict[str, bool]] = field(default_factory=dict)
    # A digest of its member list: a member whose list differs fetches this one, and merges it.
    members_digest: str | None = None
    # The settings every member shares, each with when it was changed (see virgil.shared).
    shared_settings: dict | None = None
    # Its PTP interface's address, for members to ping across the Dante network.
    ptp_address: str | None = None
    # Where Headhunter's page is, while Headhunter runs on this Virgil's box (see virgil.headhunter).
    headhunter: dict[str, Any] | None = None

    def encode(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "state": self.state.value,
            "coin": self.coin,
            "leader": self.leader,
            "lost_leader": self.lost_leader,
            "handover_to": self.handover_to,
            "observing": self.observing,
            "established": self.established,
            "ptp_identity": self.ptp_identity,
            "ptp_warnings": list(self.ptp_warnings),
            "dante_devices": list(self.dante_devices),
            "clock": self.clock,
            "alerts": list(self.alerts),
            "recording": self.recording,
            "serving": self.serving,
            "device_settings": self.device_settings,
            "members_digest": self.members_digest,
            "shared_settings": self.shared_settings,
            "ptp_address": self.ptp_address,
            "headhunter": self.headhunter,
        }

    def view(self, heard_at: float) -> PeerView:
        return PeerView(self.id, self.state, self.coin, self.leader, self.lost_leader, self.handover_to, heard_at,
                        self.established)


def _optional_id(data: dict[str, Any], key: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not VIRGIL_ID.match(value):
        raise HeartbeatError(f"bad {key}")
    return value


def decode(data: Any) -> Heartbeat:
    if not isinstance(data, dict):
        raise HeartbeatError("a heartbeat must be an object")
    virgil_id, name, version = data.get("id"), data.get("name"), data.get("version")
    if not isinstance(virgil_id, str) or not VIRGIL_ID.match(virgil_id):
        raise HeartbeatError("bad id")
    if not isinstance(name, str) or not 1 <= len(name) <= 64:
        raise HeartbeatError("bad name")
    if not isinstance(version, str) or len(version) > 32:
        raise HeartbeatError("bad version")
    try:
        state = State(data.get("state"))
    except ValueError as error:
        raise HeartbeatError("bad state") from error
    coin = data.get("coin")
    if isinstance(coin, bool) or not isinstance(coin, int) or not 0 <= coin <= MAX_COIN:
        raise HeartbeatError("bad coin")
    lost, observing = data.get("lost_leader"), data.get("observing", False)
    established = data.get("established", False)
    if not all(isinstance(flag, bool) for flag in (lost, observing, established)):
        raise HeartbeatError("bad flags")
    ptp_identity = data.get("ptp_identity")
    if ptp_identity is not None and (not isinstance(ptp_identity, str) or not PTP_IDENTITY.match(ptp_identity)):
        raise HeartbeatError("bad ptp_identity")
    warnings = data.get("ptp_warnings", [])
    if (not isinstance(warnings, list) or len(warnings) > MAX_WARNINGS
            or not all(isinstance(w, str) and len(w) <= MAX_WARNING_LENGTH for w in warnings)):
        raise HeartbeatError("bad ptp_warnings")
    devices = data.get("dante_devices", [])
    if (not isinstance(devices, list) or len(devices) > MAX_DEVICES
            or not all(isinstance(d, dict) for d in devices)
            or len(json.dumps(devices)) > MAX_DEVICES_BYTES):
        raise HeartbeatError("bad dante_devices")
    clock = data.get("clock")
    if clock is not None and (
        not isinstance(clock, dict) or len(clock) > 16
        or not all(isinstance(k, str) and (v is None or isinstance(v, (str, int, float, bool)))
                   for k, v in clock.items())
        or len(json.dumps(clock)) > 2048
    ):
        raise HeartbeatError("bad clock")
    alerts = data.get("alerts", [])
    if (not isinstance(alerts, list) or len(alerts) > MAX_ALERTS
            or not all(isinstance(a, dict) for a in alerts) or len(json.dumps(alerts)) > MAX_DEVICES_BYTES):
        raise HeartbeatError("bad alerts")
    recording = data.get("recording")
    if recording is not None and (
        not isinstance(recording, dict) or len(recording) > 4
        or not all(isinstance(v, (bool, int, float)) for v in recording.values())
    ):
        raise HeartbeatError("bad recording")
    serving = data.get("serving")
    if serving is not None and (
        not isinstance(serving, dict) or len(serving) > 4
        or not all(isinstance(v, (bool, str)) and (not isinstance(v, str) or len(v) <= 120) for v in serving.values())
    ):
        raise HeartbeatError("bad serving")
    device_settings = data.get("device_settings") or {}
    if not isinstance(device_settings, dict) or len(device_settings) > 16 or not all(
        isinstance(mac, str) and len(mac) <= 17 and isinstance(chosen, dict) and len(chosen) <= 2
        and all(k in ("native_ptpv2", "aes67") and isinstance(v, bool) for k, v in chosen.items())
        for mac, chosen in device_settings.items()
    ):
        raise HeartbeatError("bad device_settings")
    members_digest = data.get("members_digest")
    if members_digest is not None and not (isinstance(members_digest, str) and re.fullmatch(r"[0-9a-f]{16}", members_digest)):
        raise HeartbeatError("bad members_digest")
    shared_settings = data.get("shared_settings")
    if shared_settings is not None:
        from virgil.shared import SharedError, parse

        try:
            parse(shared_settings)
        except SharedError as error:
            raise HeartbeatError(str(error)) from error
    ptp_address = data.get("ptp_address")
    if ptp_address is not None:
        try:
            if not isinstance(ptp_address, str) or ipaddress.ip_address(ptp_address).version != 4:
                raise ValueError
        except ValueError:
            raise HeartbeatError("bad ptp_address") from None
    headhunter = data.get("headhunter")
    if headhunter is not None and valid_page(headhunter) != headhunter:
        raise HeartbeatError("bad headhunter")
    return Heartbeat(
        id=virgil_id,
        name=name,
        version=version,
        state=state,
        coin=coin,
        leader=_optional_id(data, "leader"),
        lost_leader=lost,
        handover_to=_optional_id(data, "handover_to"),
        observing=observing,
        established=established,
        ptp_identity=ptp_identity,
        ptp_warnings=tuple(warnings),
        dante_devices=tuple(devices),
        clock=clock,
        alerts=tuple(alerts),
        recording=recording,
        serving=serving,
        device_settings=device_settings,
        members_digest=members_digest,
        shared_settings=shared_settings,
        ptp_address=ptp_address,
        headhunter=headhunter,
    )

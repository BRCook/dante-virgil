"""virgilctl: Virgil's command-line interface."""

from __future__ import annotations

import argparse
import asyncio
import json
import ssl
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from virgil import __version__, features, shared
from virgil import config as config_file
from virgil.config import NETWORK_SWITCHES, ConfigError
from virgil.files import UnsafeFileError
from virgil import group as groups
from virgil import joining, tls
from virgil.generate import Role
from virgil.group import GroupError, InviteToken
from virgil.control import CONTROL_SOCKET, LEAD_PATH
from virgil.interfaces import Interface, Timestamping, get_interface, ipv4_addresses, list_interfaces
from virgil.request import REQUEST_PATH, RequestError, TimingRequest, from_json, to_json
from virgil.roles import CHRONY, PHC2SYS, PTP4L, ServiceError, Systemd, apply, current_request, write_request
from virgil.setup import SOFTWARE_WARNING, SetupError, check_ptp_interface



class CliError(Exception):
    pass


def confirm(question: str, default: bool, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        return default
    hint = "[Y/n]" if default else "[y/N]"
    answer = input(f"{question} {hint} ").strip().lower()
    if not answer:
        return default
    return answer in ("y", "yes")


# interfaces


def _vlan_json(interface: Interface) -> dict | None:
    return None if interface.vlan_parent is None else {"id": interface.vlan_id, "parent": interface.vlan_parent}


def _vlan_text(interface: Interface) -> str:
    if interface.vlan_parent is None:
        return "-"
    return f"{interface.vlan_id} on {interface.vlan_parent}" if interface.vlan_id else f"on {interface.vlan_parent}"


def _interface_json(interface: Interface) -> dict:
    ts = interface.timestamping
    profile = interface.profile
    return {
        "name": interface.name,
        "mac": interface.mac,
        "driver": interface.driver,
        "physical": interface.physical,
        "vlan": _vlan_json(interface),
        "nic": interface.hardware_name or (profile.description if profile else None),
        "link_up": interface.link_up,
        "timestamping": interface.mode.value,
        "phc": ts.phc_device if ts else None,
        "rx_filter_all_only": ts.rx_filter_all_only if ts else None,
        "profile": None
        if profile is None
        else {
            "description": profile.description,
            "status": profile.status.value,
            "notes": profile.notes,
            "needs_hwstamp_ctl": profile.needs_hwstamp_ctl,
        },
    }


def cmd_interfaces(args: argparse.Namespace) -> int:
    interfaces = list_interfaces()
    if args.json:
        print(json.dumps([_interface_json(i) for i in interfaces], indent=2))
        return 0

    from virgil import timestamping

    rows = [("NAME", "VLAN", "NIC", "DRIVER", "LINK", "TIMESTAMPING", "PHC", "TX SLOTS", "PROFILE")]
    slots = {}
    for i in interfaces:
        ts = i.timestamping
        profile = i.profile
        hardware = i.physical and i.mode is Timestamping.HARDWARE
        if hardware:
            slots[i.name] = timestamping.slots_for(i.name, i.driver)
        rows.append(
            (
                i.name,
                _vlan_text(i),
                i.hardware_name or (profile.description if profile else "-"),
                i.driver or "-",
                "up" if i.link_up else "down",
                i.mode.value if i.physical else "virtual",
                (ts.phc_device if ts else None) or "-",
                slots[i.name].count_text if hardware else "-",
                profile.status.value if profile else ("untested" if i.ptp_capable else "-"),
            )
        )
    widths = [max(len(row[col]) for row in rows) for col in range(len(rows[0]))]
    for row in rows:
        print("  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip())

    notes = [(i, i.profile) for i in interfaces if i.profile is not None]
    if notes:
        print()
        for i, profile in notes:
            print(f"{i.name} ({profile.description}): {profile.notes}")

    software = [i.name for i in interfaces if i.physical and i.mode is Timestamping.SOFTWARE]
    if software:
        print()
        for name in software:
            first, *rest = SOFTWARE_WARNING.split("\n")
            print(f"{name}: {first}")
            for line in rest:
                print(" " * (len(name) + 2) + line)

    single = [name for name, found in slots.items() if not found.can_share]
    if single:
        print()
        print(f"{', '.join(single)}: {slots[single[0]].describe()}. When PTPv1 and PTPv2 both run, PTPv1 will use "
              "software transmit timestamps.")

    unknown = [i for i in interfaces if i.ptp_capable and i.profile is None]
    if unknown:
        print()
        print(
            "Untested drivers: "
            + ", ".join(f"{i.name} ({i.driver})" for i in unknown)
            + ". These will use Virgil's defaults."
        )
    return 0


# config


def cmd_config_init(args: argparse.Namespace) -> int:
    if args.config.exists():
        raise CliError(f"{args.config} already exists")
    config = config_file.new_config()
    config_file.save(config, args.config)
    print(f"Created {args.config} for {config.name} ({config.id})")
    return 0


def cmd_config_show(args: argparse.Namespace) -> int:
    print(args.config.read_text(), end="")
    return 0


def _choose_ptp_interface(name: str, assume_yes: bool) -> tuple[str, str | None]:
    """Check a PTP interface with the person, and return it with the NIC profile to use."""
    try:
        choice = check_ptp_interface(name, lookup=get_interface)
        if choice.needs == "software":
            print(choice.message)
            if not confirm("Use it anyway?", default=False, assume_yes=assume_yes):
                raise CliError("not changed")
            choice = check_ptp_interface(name, accept_software=True, lookup=get_interface)
        elif choice.needs == "profile":
            print(choice.message)
            accepted = confirm("Apply them?", default=True, assume_yes=assume_yes)
            choice = check_ptp_interface(name, accept_profile=accepted, lookup=get_interface)
    except SetupError as error:
        raise CliError(str(error)) from error
    if choice.note:
        print(choice.note)
    return choice.name, choice.nic_profile


def _check_name(name: str) -> str:
    """A Virgil's name, as the group will accept it. Members check every heartbeat's name (1 to 64 characters), so
    a Virgil named outside that was refused by all of them, without a word here, and dropped out of its group."""
    from virgil.joining import MAX_NAME

    name = name.strip()
    if not 1 <= len(name) <= MAX_NAME:
        raise CliError(f"the name must be 1 to {MAX_NAME} characters")
    if not name.isprintable():
        raise CliError("the name can't contain control characters")
    return name


def cmd_config_set(args: argparse.Namespace) -> int:
    key, value = args.key, args.value
    # Anything that asks a question comes before the config is read. virgild saves its changes to the same
    # file (the trim, the member list), and a config read before a question and saved after the answer would
    # undo whatever virgild changed while the question sat on the screen.
    chosen = _choose_ptp_interface(value, args.yes) if key == "ptp_interface" else None
    config = config_file.load(args.config)
    if key == "name":
        config.name = _check_name(value)
    elif key == "ptp_interface":
        config.ptp_interface, config.nic_profile = chosen
    elif key == "mgmt_interface":
        if get_interface(value) is None:
            raise CliError(f"there's no interface called {value}")
        config.mgmt_interface = value
    elif key == "trim_ppb":
        from virgil.request import MAX_TRIM_PPB

        try:
            trim = int(value)
        except ValueError as error:
            raise CliError("trim_ppb must be a whole number") from error
        # The same limit virgil-root holds the timing request to: beyond it, the request is refused.
        if abs(trim) > MAX_TRIM_PPB:
            raise CliError(f"trim_ppb must be within ±{MAX_TRIM_PPB} (±1000 ppm)")
        config.trim_ppb = trim
    elif key == "ptpv1":
        from virgil.config import PTPV1_MODES

        if value not in PTPV1_MODES:
            raise CliError(f"ptpv1 must be one of {', '.join(PTPV1_MODES)}")
        config.ptpv1 = value
    elif key == "chrony_filter":
        from virgil.request import TUNING_LIMITS

        low, high = TUNING_LIMITS["filter"]
        if not value.isdigit() or not low <= int(value) <= high:
            raise CliError(f"{key} must be a whole number from {low} to {high}")
        config.chrony_filter = int(value)
    elif key in ("phc2sys_kp", "phc2sys_ki"):
        from virgil.request import TUNING_LIMITS

        low, high = TUNING_LIMITS[key]
        try:
            number = float(value)
        except ValueError:
            raise CliError(f"{key} must be a number") from None
        if not low <= number <= high:
            raise CliError(f"{key} must be from {low} to {high}")
        setattr(config, key, number)
    elif key == "web_interfaces":
        from virgil.webapi import PTP_WEB_WARNING

        try:
            setting = config_file.web_interfaces("all" if value == "all" else [v.strip() for v in value.split(",")])
        except config_file.ConfigError:
            raise CliError('web_interfaces must be "all", or interface names separated by commas') from None
        ptp = config.ptp_interface
        if isinstance(setting, list) and ptp in setting and ptp != config.mgmt_interface \
                and not confirm(PTP_WEB_WARNING, False, args.yes):
            raise CliError("not changed")
        config.web_interfaces = setting
    elif key in NETWORK_SWITCHES:
        if value.lower() not in ("true", "false"):
            raise CliError(f"{key} must be true or false")
        if value.lower() == "false" and getattr(config, key) \
                and not confirm(f"{NETWORK_SWITCHES[key]} Turn it off?", False, args.yes):
            raise CliError("not changed")
        setattr(config, key, value.lower() == "true")
    elif key in ("observe_only", "auto_trim", "ntp_hwtimestamp", "ntp_hwtimestamp_share", "keep_processor_awake",
                 "probe_timestamps", "check_updates"):
        if value.lower() not in ("true", "false"):
            raise CliError(f"{key} must be true or false")
        if key == "auto_trim":
            _check_settled(config, args)  # shared across the group (see virgil.shared)
            config.auto_trim_changed = shared.next_stamp(config.auto_trim_changed, time.time())
        setattr(config, key, value.lower() == "true")
    config_file.save(config, args.config)
    print(f"Set {key}")
    if key in ("ptp_interface", "mgmt_interface"):
        _offer_stanza(value, config, args.yes)
    if key in RESTART_KEYS:
        print("Restart virgild for this to take effect: sudo systemctl restart dante-virgil")
    return 0


def _offer_stanza(interface: str, config, assume_yes: bool) -> None:
    """If ifupdown won't bring the interface up, offer to set it up to, through virgil-root."""
    from virgil.setup import configured

    if not config.offer_interface_setup:
        return
    known = configured()
    if known is None or interface in known:
        return
    print(f"{interface} is not set up in /etc/network/interfaces: this interface will not come up after a reboot.")
    if not confirm("Add a standard DHCP setup for it, and bring it up now?", default=True, assume_yes=assume_yes):
        return
    from virgil.files import atomic_write

    request = {"ptp_interface": config.ptp_interface, "mgmt_interface": config.mgmt_interface, "add": [interface],
               "lease_names": config.manage_lease_names, "gateway": config.manage_gateway}
    try:
        atomic_write(Path("/run/dante-virgil/dhcp-names.json"), json.dumps(request).encode(), mode=0o640)
        Systemd().start("dante-virgil-dhcpnames.service")
    except (OSError, ServiceError) as error:
        raise CliError(f"couldn't set {interface} up: {error}") from error
    print(f"Set {interface} up to come up with DHCP.")


# Settings virgild only reads when it starts.
RESTART_KEYS = ("observe_only", "ptp_interface", "mgmt_interface", "name")


# role


def _request_for(role: Role, args: argparse.Namespace) -> TimingRequest:
    config = config_file.load(args.config)
    if config.ptp_interface is None:
        raise CliError("choose a PTP interface first: virgilctl config set ptp_interface <name>")
    leader = args.leader if role is Role.FOLLOWER else None
    allow = args.allow or ([leader] if leader else [])
    request = TimingRequest(
        role=role,
        ptp_interface=config.ptp_interface,
        leader=leader,
        allow=tuple(allow),
        trim_ppb=config.trim_ppb,
        use_nic_profile=config.nic_profile is not None,
    )
    # Check it exactly as virgil-root will.
    return from_json(to_json(request))


async def _control(method: str, path: str, socket_path: Path, body: dict | None = None) -> tuple[int, dict]:
    """Talk to the local virgild over its control socket."""
    import aiohttp

    try:
        connector = aiohttp.UnixConnector(path=str(socket_path))
        async with aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=30)) as session:
            async with session.request(method, f"http://virgil{path}", json=body) as reply:
                return reply.status, await reply.json(content_type=None) or {}
    except PermissionError as error:
        raise PermissionError(error.errno, error.strerror, str(socket_path)) from error
    except (aiohttp.ClientError, OSError) as error:
        raise CliError("couldn't reach virgild. Is it running? (systemctl status dante-virgil)") from error


def cmd_role(args: argparse.Namespace) -> int:
    if args.role == "lead":
        # Asking virgild to take the lead goes through its control socket, and needs nothing from systemd. It
        # used to ask systemd what was running first, like the other role commands, so on a machine without
        # systemctl (the test container, for one) it failed before it had even checked the config.
        if config_file.load(args.config).observe_only:
            raise CliError("observe_only is set: virgild doesn't manage roles. Use 'virgilctl role lead'.")
        status, body = asyncio.run(_control("POST", LEAD_PATH, args.control))
        if status >= 300:
            raise CliError(body.get("error", f"virgild refused ({status})"))
        print(body.get("message", "Done"))
        return 0

    systemd = Systemd()
    old = current_request(systemd, args.request)
    if args.role == "show":
        if old is None:
            print("Stopped")
        else:
            print(f"Role: {old.role.value}")
            if old.leader:
                print(f"Leader: {old.leader}")
        for unit in (CHRONY, PTP4L, PHC2SYS):
            print(f"  {unit}: {'active' if systemd.is_active(unit) else 'inactive'}")
        return 0

    managed = not config_file.load(args.config).observe_only
    if args.role == "stop":
        if managed:
            # Otherwise virgild would start them again.
            print("Stopping virgild, which manages this Virgil's role")
            subprocess.run(["systemctl", "stop", "dante-virgil.service"], check=False)
        apply(old, None, systemd, write=lambda r: write_request(r, args.request), log=print)
        print("Done." + (" Start Virgil again with: sudo systemctl start dante-virgil" if managed else ""))
        return 0
    if managed:
        raise CliError(
            "virgild manages this Virgil's role. To set roles by hand, first run: "
            "sudo virgilctl config set observe_only true"
        )
    new = _request_for(Role(args.role), args)
    apply(old, new, systemd, write=lambda r: write_request(r, args.request), log=print)
    print("Done")
    return 0


# tls


def _certificate_lines(info: dict) -> list[str]:
    from datetime import datetime

    days = (info["not_after"] - time.time()) / 86400
    names = ", ".join(n.replace("IP Address:", "").replace("DNS:", "") for n in info["names"]) or "none"
    return [
        f"  For: {info['subject']}",
        f"  Issued by: {info['issuer']}" + (" (self-signed)" if info["self_signed"] else ""),
        f"  Valid until: {datetime.fromtimestamp(info['not_after']):%Y-%m-%d %H:%M} ({days:.0f} days)",
        f"  Names and addresses: {names}",
    ]


def cmd_tls_show(args: argparse.Namespace) -> int:
    from virgil import tls as tls_module

    identity = tls_module.default_identity(args.tls_dir)
    if not identity.cert_path.exists():
        raise CliError("there's no certificate yet. Create one with: sudo virgilctl tls init")
    fp = tls_module.fingerprint(identity.cert_pem)
    print("Identity certificate (the group, invites and virgilctl use this; port 8740):")
    print(f"  Short code: {tls_module.short_code(fp)}")
    print(f"  Fingerprint: {fp}")
    web = tls_module.web_identity(args.tls_dir)
    if web is None:
        print("Web certificate: none installed.")
        print("  To import one: sudo virgilctl tls import-web --cert fullchain.pem --key privkey.pem")
        return 0
    print("Web certificate (browsers on ports 443 and 8742):")
    for line in _certificate_lines(tls_module.inspect(web.cert_path)):
        print(line)
    return 0


def _own_names(config_path: Path | None = None) -> list[str]:
    """Names and addresses people might browse to this Virgil by.

    First its mDNS name, and the name of its management interface's DHCP lease (see
    virgil-root dhcpnames). The machine's hostname.local is left out: netaudio publishes
    it on the PTP interface, where it can resolve to the PTP interface's address.
    """
    import socket

    from virgil.discovery import mdns_host
    from virgil.interfaces import ipv4_addresses, list_interfaces

    hostname = socket.gethostname()
    names = []
    try:
        names.append(f"{mdns_host(config_file.load(config_path or config_file.DEFAULT_PATH).id)}.local")
    except (OSError, config_file.ConfigError):
        pass
    names += [f"{hostname}-mgmt", hostname]
    try:
        names += [socket.getfqdn()]
        for interface in list_interfaces():
            names += ipv4_addresses(interface.name)
    except OSError:
        pass
    return [n for i, n in enumerate(names) if n and n not in names[:i]]


def _covered(info: dict, own: list[str]) -> list[str]:
    """Which of this Virgil's names a certificate covers.

    A name without a domain also counts with one: box-a-mgmt.lan, from a router that
    puts its DHCP leases in DNS, covers box-a-mgmt.
    """
    from virgil import tls as tls_module

    found = [n for n in own if tls_module.covers(info, n)]
    bare = {n.lower() for n in own if "." not in n}
    for entry in info["names"]:
        kind, _, value = entry.partition(":")
        value = value.strip().lower()
        if kind == "DNS" and "." in value and value.split(".", 1)[0] in bare and value not in found:
            found.append(value)
    return found


def cmd_tls_import_web(args: argparse.Namespace) -> int:
    from virgil import tls as tls_module

    cert, key = Path(args.cert), Path(args.key)
    try:
        tls_module.check_pair(cert, key)
        info = tls_module.inspect(cert)
    except tls_module.TlsError as error:
        raise CliError(str(error)) from error
    now = time.time()
    if info["not_before"] > now:
        raise CliError("that certificate isn't valid yet")
    if info["not_after"] <= now:
        raise CliError("that certificate has expired")
    print("Web certificate:")
    for line in _certificate_lines(info):
        print(line)
    if (info["not_after"] - now) / 86400 < tls_module.EXPIRY_WARNING_DAYS:
        print(f"Warning: it expires in under {tls_module.EXPIRY_WARNING_DAYS} days.")
    if not info["names"]:
        print("Warning: the provided certificate has no subject alternative names. Browsers will not accept it.")
    else:
        own = _own_names(args.config)
        covered = _covered(info, own)
        if covered:
            print(f"It covers this Virgil as: {', '.join(covered)}")
        else:
            print(f"Warning: the provided certificate does not cover any of this Virgil's names or addresses ({', '.join(own)}).")
    if info["self_signed"]:
        print("Note: it's self-signed. Browsers will not trust it by default.")
    if not confirm("Use it for ports 443 and 8742?", default=True, assume_yes=args.yes):
        print("Not changed.")
        return 0
    tls_module.install_web(cert, key, args.tls_dir, owner=args.owner or None)
    _restart_virgild()
    print("Installed.")
    return 0


def cmd_tls_remove_web(args: argparse.Namespace) -> int:
    from virgil import tls as tls_module

    if tls_module.web_identity(args.tls_dir) is None:
        print("There's no web certificate to remove.")
        return 0
    if not confirm("Go back to the identity certificate for ports 443 and 8742?", default=True, assume_yes=args.yes):
        return 0
    tls_module.remove_web(args.tls_dir)
    _restart_virgild()
    print("Removed. Browsers will warn about the identity certificate again.")
    return 0


def _restart_virgild() -> None:
    """virgild reads its certificates when it starts. Restarting it doesn't touch the timing services."""
    try:
        subprocess.run(["systemctl", "restart", "dante-virgil.service"], check=True, capture_output=True, timeout=30)
        print("Restarted virgild to use it.")
    except (OSError, subprocess.SubprocessError):
        print("Restart virgild to use it: sudo systemctl restart dante-virgil")


def cmd_tls_init(args: argparse.Namespace) -> int:
    identity = tls.default_identity(args.tls_dir)
    if identity.cert_path.exists():
        print(f"Keeping the existing certificate in {args.tls_dir}")
        return 0
    tls.generate(identity)
    code = tls.short_code(tls.fingerprint(identity.cert_pem))
    print(f"Created a certificate in {args.tls_dir} ({code})")
    return 0


# group


def cmd_group_create(args: argparse.Namespace) -> int:
    config = config_file.load(args.config)
    if config.group is not None:
        raise CliError("this Virgil is already in a group")
    cert = tls.default_identity(args.tls_dir).cert_pem
    config.group = groups.create(config.id, config.name, cert, time.time())
    config_file.save(config, args.config)
    print(f"Created group {config.group.id}, with {config.name} as its first member")
    return 0


def cmd_group_invite(args: argparse.Namespace) -> int:
    config = config_file.load(args.config)
    if config.group is None:
        raise CliError("this Virgil isn't in a group. Create one with 'virgilctl group create'")
    if config.mgmt_interface is None:
        raise CliError("choose a management interface first: virgilctl config set mgmt_interface <name>")
    if not 1 <= args.minutes <= 24 * 60:
        raise CliError("--minutes must be between 1 and 1440")
    addresses = ipv4_addresses(config.mgmt_interface)
    if not addresses:
        raise CliError(f"{config.mgmt_interface} has no IP address")
    cert = tls.default_identity(args.tls_dir).cert_pem
    secret, expires = groups.create_invite(config.group, time.time(), lifetime=args.minutes * 60)
    config_file.save(config, args.config)
    token = InviteToken(config.group.id, tuple(addresses), groups.PUBLIC_PORT, tls.fingerprint(cert), secret, expires)
    print(token.encode())
    until = datetime.fromtimestamp(expires).strftime("%H:%M")
    print(f"\nThis token can be used once, until {until}. On the new Virgil, run:\n", file=sys.stderr)
    print("  sudo virgilctl group join <token>", file=sys.stderr)
    return 0


def cmd_group_join(args: argparse.Namespace) -> int:
    token = InviteToken.decode(args.token)
    config = config_file.load(args.config)
    cert = tls.default_identity(args.tls_dir).cert_pem
    asyncio.run(joining.join(token, config, cert))
    config_file.save(config, args.config)
    names = sorted(m.name for virgil_id, m in config.group.members.items() if virgil_id != config.id)
    print(f"Joined group {config.group.id}, with {_clean(', '.join(names))}")
    return 0


def cmd_group_remove(args: argparse.Namespace) -> int:
    from virgil.control import REMOVE_PATH

    if not confirm(f"Remove {args.member} from the group? Every member will stop trusting it.", default=False,
                   assume_yes=args.yes):
        return 0
    status, body = asyncio.run(_control("POST", REMOVE_PATH, args.control, {"member": args.member}))
    if status != 200:
        raise CliError(body.get("error", f"virgild refused ({status})"))
    print(f"Removed {_clean(body['removed'])} from the group")
    print("It still holds the web password's hash. Change the password: sudo virgilctl password")
    return 0


def cmd_group_leave(args: argparse.Namespace) -> int:
    from virgil.control import LEAVE_PATH

    if not confirm("Leave the group? Every member will stop trusting this Virgil.", default=False, assume_yes=args.yes):
        return 0
    status, body = asyncio.run(_control("POST", LEAVE_PATH, args.control))
    if status != 200:
        raise CliError(body.get("error", f"virgild refused ({status})"))
    print("Left the group. This Virgil carries on alone.")
    return 0


def cmd_group_show(args: argparse.Namespace) -> int:
    config = config_file.load(args.config)
    if config.group is None:
        print("Not in a group")
        return 0
    print(f"Group {config.group.id}")
    for virgil_id, member in sorted(config.group.members.items(), key=lambda item: item[1].name):
        marker = " (this Virgil)" if virgil_id == config.id else ""
        try:
            code = tls.short_code(tls.fingerprint(member.cert))
        except tls.TlsError:
            code = "bad certificate"
        print(f"  {_clean(member.name)}{marker}  {virgil_id}  {code}")
    pending = [e for e in config.group.invites.values() if e > time.time()]
    if pending:
        print(f"{len(pending)} unused invite(s) outstanding")
    return 0


# status


def _clean(value):
    """Text from the network, made safe to print: every control character replaced.

    Names of Dante devices and of other Virgils, alert titles and the like come from whatever is on the network,
    and virgilctl prints them to a terminal, often as root. A name containing escape sequences could otherwise
    move the cursor, recolour or rewrite what's on the screen, or worse on some terminals. Works through lists
    and dicts: a whole status reply can be cleaned at once.
    """
    if isinstance(value, str):
        return "".join(c if c.isprintable() else "\N{REPLACEMENT CHARACTER}" for c in value)
    if isinstance(value, list):
        return [_clean(item) for item in value]
    if isinstance(value, dict):
        return {_clean(key): _clean(item) for key, item in value.items()}
    return value


def fetch_status(tls_dir: Path, port: int = groups.PUBLIC_PORT) -> dict:
    """Ask the local virgild for its status, trusting only this Virgil's certificate.

    The reply is as virgild gave it. Anything printed from it goes through _clean first; only --json prints it
    untouched (JSON escapes control characters itself, and whatever reads it should get the names exactly).
    """
    cert_path = tls.default_identity(tls_dir).cert_path
    try:
        context = tls.pinned_client_context(cafile=cert_path)
    except PermissionError as error:
        raise PermissionError(error.errno, error.strerror, str(cert_path)) from error
    try:
        with urllib.request.urlopen(f"https://127.0.0.1:{port}/api/v1/status", context=context, timeout=5) as reply:
            return json.load(reply)
    except (urllib.error.URLError, OSError) as error:
        raise CliError("couldn't reach virgild. Is it running? (systemctl status dante-virgil)") from error


def _timestamps_words(timestamps) -> str | None:
    """PTPv1's timestamps, when they aren't simply hardware for both: "software send, hardware receive timestamps"."""
    if not isinstance(timestamps, dict):
        return None
    send, receive = timestamps.get("send"), timestamps.get("receive")
    if send == receive == "hardware" or "none yet" in (send, receive):
        return None
    if send == receive:
        return f"{send} timestamps"
    return f"{send} send, {receive} receive timestamps"


def _serving_line(serving: dict) -> str:
    """What a Virgil serves: PTPv2, PTPv1, both or neither, and why PTPv1 is or isn't."""
    v2, v1 = serving.get("v2"), serving.get("v1")
    reason = serving.get("v1_reason")
    if v1:
        line = "Serving PTPv2 and PTPv1" if v2 else "Serving PTPv1"
        extra = [reason] if reason else []
        timing = _timestamps_words(serving.get("v1_timestamps"))
        if timing:
            extra.append(timing)
        return line + (f" ({'; '.join(extra)})" if extra else "")
    line = "Serving PTPv2" if v2 else "Not serving PTP"
    return line + (f"; PTPv1 standing by ({reason})" if reason else "")


def _versions(dante: dict) -> str | None:
    """A Dante device's state on each PTP version, such as "v1 bridging, v2 following"."""
    parts = [f"v{n} {dante[f'v{n}']}" for n in (1, 2) if dante.get(f"v{n}")]
    return ", ".join(parts) if parts else None


def _describe_device(dante: dict | None, heard: dict | None, virgil: str = "this Virgil") -> str:
    """One line about a Dante device, from netaudio's view if there is one.

    virgil is the Virgil the device belongs to: a member's Dante device reads
    "following Box B" rather than "following this Virgil".
    """
    following = (dante or heard or {}).get("follows_this_virgil")
    where = (dante or heard or {}).get("address", "?")
    if dante is None:
        return f"Dante device at {where}: {'following' if following else 'NOT following'} {virgil}"
    parts = [f"{dante['name']}" + (f" ({dante['model']})" if dante.get("model") else "") + f" at {where}"]
    parts.append(f"following {virgil}" if following else f"NOT following {virgil}")
    if _versions(dante):
        parts.append(_versions(dante))
    if dante.get("ptpv2") is not None:
        parts.append("PTPv2 " + ("on" if dante["ptpv2"] else "off"))
    if dante.get("aes67") is not None:
        parts.append("AES67 " + ("on" if dante["aes67"] else "off"))
    if dante.get("clock_offset_ppb") is not None:
        parts.append(f"frequency offset {dante['clock_offset_ppb'] / 1000:+.3f} ppm")
    return ", ".join(parts)


def _duration(ns: int | float) -> str:
    """A signed time offset, always in nanoseconds, for comparing figures at a glance."""
    return f"{ns:+,.0f} ns"


def _describe_clock(clock: dict | None, names: dict[str, str], leader: str | None = None) -> list[str]:
    """Lines describing what chrony and phc2sys are doing on one Virgil.

    A follower's clock source is shown as its leader's name, which every
    Virgil reports, falling back to matching the address.
    """
    if not clock:
        return []
    lines = []
    source = clock.get("source")
    if source is not None and "system_offset_ns" in clock:
        if source.startswith("PHC"):
            follows = "PHC"
        else:
            follows = leader or names.get(source, source)
        parts = [_duration(clock["system_offset_ns"])]
        if "last_offset_ns" in clock:
            parts.append(f"last sample {_duration(clock['last_offset_ns'])}")
        if "rms_offset_ns" in clock:
            parts.append(f"RMS {_duration(abs(clock['rms_offset_ns'])).lstrip('+')}")
        if "frequency_ppm" in clock:
            frequency = clock["frequency_ppm"]
            parts.append(f"{abs(frequency):.3f} ppm {'fast' if frequency >= 0 else 'slow'}")
        lines.append(f"System clock: following {follows}: " + ", ".join(parts))
        if clock.get("synchronised") is False:
            lines.append("System clock: not synchronised yet")
    if "phc_offset_ns" in clock:
        state = "locked" if clock.get("phc_locked") else "settling"
        lines.append(f"PHC: {_duration(clock['phc_offset_ns'])} from system clock ({state}), "
                     f"adjusted {clock.get('phc_adjustment_ppm', 0):+.3f} ppm")
    elif "phc_trim_ppm" in clock:
        lines.append(f"PHC: running free: trim {clock['phc_trim_ppm']:.3f} ppm")
    return lines


QUIET_AFTER = 5


def _alert_line(alert: dict) -> str:
    since = _clock_time(alert.get("since"))
    detail = f" ({alert['summary']})" if alert.get("summary") else ""
    return f"{alert['label']} on {alert['device']}{f' since {since}' if since else ''}: {alert['title']}{detail}"


def _clock_time(value) -> str:
    """A time of day, from netaudio's ISO timestamps or from Unix time."""
    try:
        if isinstance(value, (int, float)):
            moment = datetime.fromtimestamp(value)
        else:
            moment = datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone()
    except (TypeError, ValueError, OSError):
        return ""
    return moment.strftime("%H:%M:%S")


def cmd_events(args: argparse.Namespace) -> int:
    status = _clean(fetch_status(args.tls_dir))
    alerts = status.get("alerts")
    events = status.get("events")
    if events is None:  # an older virgild
        events = (alerts or {}).get("recent") or []
    if not events:
        print("Nothing has happened yet. The full record is in /var/lib/dante-virgil/events.jsonl.")
    for event in events:
        when = _clock_time(event["t"])
        if event.get("event") == "group":
            print(f"{when}  {event['label']:10s}  {event['title']}")
            continue
        lasted = f" (lasted {event['lasted_s']:.0f} s)" if event.get("lasted_s") is not None else ""
        detail = f" ({event['summary']})" if event.get("summary") else ""
        print(f"{when}  {event['event']:10s}  {event['label']} on {event['device']}: {event['title']}{detail}{lasted}")
    if alerts is None:
        print("(Alerts require netaudio, which isn't running on this Virgil.)")
    elif alerts.get("supported") is False:
        print("(This Virgil's netaudio doesn't report issues; alerts need netaudio 2.0.0 or later.)")
    return 0


def _describe(state: str | None, leader: str | None) -> str:
    if state is None:
        return "not heard from"
    return f"{state} of {leader}" if leader else state


def _update_lines(status: dict) -> list[str]:
    """A newer Virgil, if GitHub has one (see virgil.updates), and members running other versions than this one."""
    lines = []
    found = status.get("updates") or {}
    if found.get("available"):
        lines.append(f"Virgil {found['latest']} is available (this is {found.get('running')}): {found.get('url')}")
    netaudio = (status.get("netaudio") or {}).get("updates") or {}
    if netaudio.get("available"):
        notes = f": {netaudio['url']}" if netaudio.get("url") else ""
        lines.append(f"netaudio {netaudio['latest']} is available (this is {netaudio.get('running')}){notes}")
        lines.append(f"  Upgrade it with: {netaudio.get('upgrade') or 'sudo brcook-netaudio upgrade'}")
    for member in (status.get("group") or {}).get("members", []):
        if member.get("version") and status.get("version") and member["version"] != status["version"]:
            lines.append(f"{member['name']} runs Virgil {member['version']}, and this Virgil {status['version']}")
    # The group's features, only when one is waiting or has a problem: "on" is the usual case, and needn't be said.
    for state in status.get("features") or []:
        text = features.describe(state)
        if not text.endswith(": on"):
            lines.append(text)
    return lines


NETWORK_SWITCH_NAMES = {"manage_lease_names": "DHCP lease names",
                        "manage_gateway": "default route on the PTP interface",
                        "offer_interface_setup": "interface setup"}


def _network_lines(network: dict | None, ptp: str | None) -> list[str]:
    """Network management that's off, and a default route on the PTP interface."""
    if not network:
        return []
    lines = []
    off = [label for key, label in NETWORK_SWITCH_NAMES.items() if network.get(key) is False]
    if off:
        lines.append(f"Network management off: {', '.join(off)}")
    if network.get("ptp_default_route"):
        lines.append(f"WARNING: the PTP interface{f' ({ptp})' if ptp else ''} has a default route")
    return lines


def cmd_status(args: argparse.Namespace) -> int:
    status = fetch_status(args.tls_dir)
    if not args.json:
        status = _clean(status)
    if args.json:
        print(json.dumps(status, indent=2))
        return 0
    observing = "  (observing only: roles are still set by hand)" if status.get("observing") else ""
    if status.get("waiting_for_network"):
        observing += "  (waiting for the management network before electing)"
    print(f"{status['name']} (this Virgil): {_describe(status['state'], status['leader'])}{observing}")
    # Alerts come first: a lost lock or a mute matters more than anything else here.
    for alert in (status.get("alerts") or {}).get("open") or []:
        print(f"  ALERT: {_alert_line(alert)}")
    for alert in (status.get("alerts") or {}).get("recovering") or []:
        print(f"  Recovering: {alert['device']}: {alert['title']} (the device reports that it's synchronised)")
    for member in (status.get("group") or {}).get("members", []):
        for alert in member.get("alerts") or []:
            print(f"  ALERT from {member['name']}: {_alert_line(alert)}")
    for line in _update_lines(status):
        print(f"  {line}")
    # Member addresses, for showing a follower's clock source by name.
    names = {address: "this Virgil" for address in status.get("addresses") or []}
    for member in (status.get("group") or {}).get("members", []):
        for address in member.get("addresses") or []:
            names[address] = member["name"]
    for line in _describe_clock(status.get("clock"), names, status.get("leader")):
        print(f"  {line}")
    if status.get("ntp_hwtimestamp"):
        print(f"  NTP: hardware timestamps on {status['ntp_hwtimestamp']}")
    if status.get("serving"):
        print(f"  {_serving_line(status['serving'])}")
    if status.get("state") == "leader":
        line = _auto_trim_line(status)
        if line:
            print(f"  {line}")
    ptp = status.get("ptp") or {}
    netaudio = status.get("netaudio")
    if ptp.get("interface") and ptp.get("link_up") is False:
        print(f"  PTP interface {ptp['interface']} has no link")
    elif ptp.get("interface") and ptp.get("has_address") is False:
        print(f"  PTP interface {ptp['interface']} has no IP address")
    elif ptp.get("watching"):
        identity = ptp.get("identity") or "not announced yet"
        print(f"  PTP grandmaster: {identity}")
        dante = {d["address"]: d for d in status.get("dante_devices") or []}
        devices = ptp.get("local_devices") or []
        if not devices:
            print("  Local Dante devices: none heard yet")
        for device in devices:
            print("  " + _describe_device(dante.get(device["address"]), device))
    if netaudio is not None and netaudio.get("reachable") is False:
        print("  WARNING: can't reach netaudio (systemctl status brcook-netaudio)")
    dante = (netaudio or {}).get("dante_interface")
    if dante and ptp.get("interface") and dante.get("name") != ptp["interface"]:
        how = "set by its --interface option" if dante.get("fixed") else "Virgil has asked it to switch"
        print(f"  WARNING: netaudio watches {dante.get('name') or 'every interface'}, not {ptp['interface']} ({how})")
    elif dante and dante.get("state") == "waiting_for_address":
        print(f"  netaudio is waiting for {dante.get('name')} to get an IP address")
    for warning in ptp.get("warnings") or []:
        print(f"  WARNING: {warning}")
    for device in status.get("dante_devices") or []:
        for warning in device.get("warnings") or []:
            print(f"  WARNING: {warning}")
    for line in _network_lines(status.get("network"), ptp.get("interface")):
        print(f"  {line}")
    group = status.get("group")
    if group is None:
        print("Not in a group")
    else:
        print(f"Group {group['id']}")
        for member in group["members"]:
            line = f"  {member['name']}: {_describe(member['state'], member['leader'])}"
            # Only worth mentioning once a member has gone quiet.
            if member["heard_ago"] is not None and member["heard_ago"] > QUIET_AFTER:
                line += f", NOT HEARD FOR {member['heard_ago']:.0f} s"
            if member["addresses"]:
                line += f", at {', '.join(member['addresses'])}"
            else:
                line += ", address unknown"
            print(line)
            if member.get("serving"):
                print(f"    {_serving_line(member['serving'])}")
            leader = member.get("leader")
            if leader is not None and leader == status.get("name"):
                leader = "this Virgil"
            for line in _describe_clock(member.get("clock"), names, leader):
                print(f"    {line}")
            for device in member.get("dante_devices") or []:
                print("    " + _describe_device(device, None, member["name"]))
            for warning in member.get("ptp_warnings") or []:
                print(f"    WARNING from {member['name']}: {warning}")
            for device in member.get("dante_devices") or []:
                for warning in device.get("warnings") or []:
                    print(f"    WARNING from {member['name']}: {warning}")
    others = status.get("other_virgils") or []
    if others:
        print("Other Virgils on the network:")
        for other in others:
            where = "no group" if other["group_id"] is None else f"group {other['group_id'][:8]}"
            print(f"  {other['name']} ({where}), at {', '.join(other['addresses'])}")
    return 0


def _check_settled(config, args: argparse.Namespace) -> None:
    """Refuse to change what the group shares unless this Virgil's clock has settled with its group: virgild knows,
    so ask it (see virgil.shared's clock_settled)."""
    if config.group is None:
        return
    try:
        status = fetch_status(args.tls_dir)
    except CliError:
        raise CliError("virgild isn't running: Virgil cannot tell if its clock has settled. Start Virgil "
                       "(systemctl start dante-virgil), or make the change on another member.") from None
    if not shared.clock_settled(True, status.get("state"), bool((status.get("clock") or {}).get("synchronised"))):
        raise CliError(shared.UNSETTLED)


# password


def cmd_upgrade(args: argparse.Namespace) -> int:
    """Install the newest release here, after checking it and asking (see virgil.upgrade)."""
    import shutil
    import tempfile

    from virgil import upgrade
    from virgil.updates import parse_version

    if os.geteuid() != 0:
        raise CliError("upgrading installs a package: run it with sudo")
    if parse_version(__version__) is None:
        raise CliError(f"this Virgil's version is {__version__!r}, not a release: upgrade it from its source instead")
    try:
        status = fetch_status(args.tls_dir)
    except (CliError, OSError):
        status = None  # virgild isn't running, or has no certificate yet: nothing to interrupt
    if status and (status.get("recording") or {}).get("active"):
        raise CliError("a logging session is running here, and upgrading restarts virgild: stop it first")
    try:
        release = upgrade.latest_release(__version__)
    except upgrade.UpgradeError as error:
        raise CliError(str(error)) from None
    if not release["available"]:
        print(f"This Clock Box already runs Virgil {__version__}, the newest release.")
        return 0
    try:
        arch = upgrade.architecture()
    except upgrade.UpgradeError as error:
        raise CliError(str(error)) from None
    print(f"This Clock Box runs Virgil {__version__}. Virgil {release['latest']} is available:")
    print(f"  {release['url']}")
    print("Upgrading restarts virgild. The timing services keep running: audio isn't interrupted.")
    if not confirm(f"Install Virgil {release['latest']} now?", False, False):
        raise CliError("not upgraded")

    folder = Path(tempfile.mkdtemp(prefix="virgil-upgrade-"))  # 0700, root's: nothing else can swap the file
    try:
        try:
            package = upgrade.download_and_check(folder, release, arch, __version__)
        except upgrade.UpgradeError as error:
            raise CliError(str(error)) from None
        if subprocess.run(["/usr/bin/apt-get", "install", "-y", str(package)]).returncode != 0:
            raise CliError(f"apt couldn't install Virgil {release['latest']}: this Clock Box still runs {__version__}")
    finally:
        shutil.rmtree(folder, ignore_errors=True)

    print("Waiting for virgild to restart...")
    for _ in range(30):
        time.sleep(2)
        try:
            after = fetch_status(args.tls_dir)
        except CliError:
            continue
        if after.get("version") == release["latest"]:
            print(f"Upgraded to Virgil {release['latest']}.")
            for name, version in upgrade.older_members(after, release["latest"]):
                print(f"{_clean(name)} still runs Virgil {_clean(version)}: upgrade it with sudo virgilctl upgrade there.")
            return 0
    previous = upgrade.download_url(f"v{__version__}", upgrade.package_name(__version__, arch))
    raise CliError(f"Virgil {release['latest']} is installed, but virgild hasn't come back reporting it. Check it with "
                   f"systemctl status dante-virgil. To go back to {__version__}, download {previous} and install it "
                   "with sudo apt install ./<file>")


def cmd_password(args: argparse.Namespace) -> int:
    import getpass

    from virgil.webauth import MIN_PASSWORD, hash_password

    config = config_file.load(args.config)
    _check_settled(config, args)  # shared across the group (see virgil.shared)
    if args.clear:
        config.web_password = None
        config.web_password_changed = shared.next_stamp(config.web_password_changed, time.time())
        config_file.save(config, args.config)
        print("Cleared the web password. The web UI is read-only until a new one is set.")
        return 0
    first = getpass.getpass("New web password: ")
    if len(first) < MIN_PASSWORD:
        raise CliError(f"the password must be at least {MIN_PASSWORD} characters")
    if getpass.getpass("Again: ") != first:
        raise CliError("the passwords didn't match")
    # Read again, now the typing is done: saving the config read before the prompts would undo anything virgild
    # saved in the meantime (see cmd_config_set).
    config = config_file.load(args.config)
    # Strong once every member can check strong hashes (see virgil.features and virgil.webauth).
    config.web_password = hash_password(first, strong="strong_hashes" in config.features)
    config.web_password_changed = shared.next_stamp(config.web_password_changed, time.time())
    config_file.save(config, args.config)
    print("Set the web password. Anyone already logged in to the web UI will need to log in again.")
    return 0


# trim


def _ago(when: float) -> str:
    seconds = max(0, time.time() - when)
    if seconds < 90:
        return f"{seconds:.0f} s ago"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min ago"
    return f"{seconds / 3600:.1f} h ago"


def _auto_trim_line(status: dict) -> str | None:
    auto = status.get("auto_trim")
    if auto is None:
        return None  # an older virgild
    if not auto.get("enabled"):
        return "Auto-trim: off"
    if auto.get("paused"):
        since = f" ({_ago(auto['paused_at'])}; resumes within 10 minutes)" if auto.get("paused_at") else ""
        return f"Auto-trim: paused ({auto['paused']}){since}"
    last = auto.get("last")
    if not last:
        return "Auto-trim: on, no changes yet" if status.get("state") == "leader" else None
    return (f"Auto-trim: on, last {last['from_ppb'] / 1000:+.3f} to {last['to_ppb'] / 1000:+.3f} ppm "
            f"(Dante devices {last['consoles_ppb'] / 1000:+.3f} ppm), {_ago(last['at'])}")


def cmd_trim(args: argparse.Namespace) -> int:
    if args.ppm is None:
        status = _clean(fetch_status(args.tls_dir))
        leading = status.get("state") == "leader"
        print(f"{status['name']}: trim {status.get('trim_ppb', 0) / 1000:+.3f} ppm, "
              + ("leading" if leading else "not in use (not leading)"))
        line = _auto_trim_line(status)
        if line:
            print(f"  {line}")
        consoles = [(status["name"], d) for d in status.get("dante_devices") or []]
        for member in (status.get("group") or {}).get("members", []):
            consoles += [(member["name"], d) for d in member.get("dante_devices") or []]
        for virgil, device in consoles:
            if device.get("clock_offset_ppb") is not None:
                print(f"  {device['name']} (on {virgil}): frequency offset {device['clock_offset_ppb'] / 1000:+.3f} ppm")
        return 0

    config = config_file.load(args.config)
    try:
        status = fetch_status(args.tls_dir)
    except CliError:
        status = None
    leading = status is not None and status.get("state") == "leader"

    try:
        trim = round(float(args.ppm) * 1000)
    except (ValueError, OverflowError) as error:  # "nan", or "inf" and its kin
        raise CliError("the trim must be a number of ppm, such as +2.5") from error
    if abs(trim) > 1_000_000:
        raise CliError("the trim must be within ±1000 ppm")
    config.trim_ppb = trim
    config_file.save(config, args.config)
    if leading:
        print(f"{config.name} is leading")
    else:
        print(f"Set {config.name}'s trim to {trim / 1000:+.3f} ppm. It only takes effect while it leads.")
    if config.auto_trim:
        print("Auto-trim is on and will keep adjusting from here. To turn it off: sudo virgilctl config set auto_trim false")
    return 0


# device


def _find_device_mac(who: str, args: argparse.Namespace) -> tuple[str, str]:
    """A local Dante device's MAC address and name, from its MAC, address or name."""
    from virgil.consoles import normalise_mac

    mac = normalise_mac(who) if len(who.replace(":", "").replace("-", "")) == 12 else None
    try:
        devices = fetch_status(args.tls_dir).get("dante_devices") or []
    except CliError:
        if mac is not None:
            return mac, mac
        raise
    for device in devices:
        if who in (device.get("name"), device.get("address")) or (mac and device.get("mac") == mac):
            if not device.get("mac"):
                raise CliError(f"netaudio doesn't know {_clean(device.get('name'))}'s MAC address yet")
            # Matched by its real name (above); cleaned for whoever prints it.
            return device["mac"], _clean(device.get("name") or device["mac"])
    if mac is not None:
        return mac, mac
    names = ", ".join(_clean(d.get("name") or "?") for d in devices) or "none"  # names from the network
    raise CliError(f"no local Dante device called {who} (local devices: {names})")


def cmd_device(args: argparse.Namespace) -> int:
    from virgil.config import DeviceSettings

    config = config_file.load(args.config)
    mac, name = _find_device_mac(args.device, args)
    current = config.devices.get(mac, DeviceSettings())
    if args.value is None:
        print(f"{name}: enforce native PTPv2 {'on' if current.native_ptpv2 else 'off'}, "
              f"enforce AES67 {'on' if current.aes67 else 'off'}")
        return 0
    enabled = args.value == "on"
    if args.setting == "ptpv2":
        current.native_ptpv2 = enabled
    else:
        current.aes67 = enabled
    config.devices[mac] = current
    config_file.save(config, args.config)
    label = "native PTPv2" if args.setting == "ptpv2" else "AES67 mode"
    if enabled:
        print(f"Virgil will enforce {name}'s {label}, turning it back on whenever it's turned off.")
    else:
        print(f"Virgil will no longer enforce {name}'s {label}. It won't turn it off, either.")
    if not current.native_ptpv2 and not current.aes67:
        print(f"Note: {name} needs PTPv2, from native PTPv2 or AES67 mode, to follow a Virgil.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="virgilctl", description="Control Virgil.")
    parser.add_argument("--version", action="version", version=f"Virgil {__version__}")
    parser.add_argument("--config", type=Path, default=config_file.DEFAULT_PATH, help=argparse.SUPPRESS)
    parser.add_argument("--request", type=Path, default=REQUEST_PATH, help=argparse.SUPPRESS)
    parser.add_argument("--tls-dir", type=Path, default=tls.TLS_DIR, help=argparse.SUPPRESS)
    parser.add_argument("--control", type=Path, default=CONTROL_SOCKET, help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", required=True)

    events = commands.add_parser("events", help="list recent alerts: lost locks, mutes and audio problems")
    events.set_defaults(func=cmd_events)

    status = commands.add_parser("status", help="show this Virgil, its group, and other Virgils it can see")
    status.add_argument("--json", action="store_true", help="print JSON instead of text")
    status.set_defaults(func=cmd_status)

    interfaces = commands.add_parser("interfaces", help="list network interfaces and their PTP support")
    interfaces.add_argument("--json", action="store_true", help="print JSON instead of a table")
    interfaces.set_defaults(func=cmd_interfaces)

    config = commands.add_parser("config", help="show or change this Virgil's settings")
    config_commands = config.add_subparsers(dest="config_command", required=True)
    config_commands.add_parser("init", help="create the config file").set_defaults(func=cmd_config_init)
    config_commands.add_parser("show", help="print the config file").set_defaults(func=cmd_config_show)
    config_set = config_commands.add_parser("set", help="change a setting")
    config_set.add_argument("key", choices=["name", "ptp_interface", "mgmt_interface", "trim_ppb", "observe_only",
                                            "auto_trim", "ntp_hwtimestamp", "ntp_hwtimestamp_share",
                                            "keep_processor_awake", "ptpv1",
                                            "probe_timestamps", "check_updates",
                                            "phc2sys_kp", "phc2sys_ki", "chrony_filter", "web_interfaces",
                                            *NETWORK_SWITCHES])
    config_set.add_argument("value")
    config_set.add_argument("--yes", action="store_true", help="accept warnings and NIC profiles without asking")
    config_set.set_defaults(func=cmd_config_set)

    role = commands.add_parser("role", help="show or stop this Virgil's role, or set it by hand with observe_only")
    role_commands = role.add_subparsers(dest="role", required=True)
    leader = role_commands.add_parser("leader", help="lead: run free and serve the time")
    leader.add_argument("--allow", action="append", required=True, metavar="ADDRESS",
                        help="an address or network to serve NTP to (repeatable)")
    follower = role_commands.add_parser("follower", help="follow a leader")
    follower.add_argument("--leader", required=True, metavar="ADDRESS", help="the leader's address")
    follower.add_argument("--allow", action="append", metavar="ADDRESS",
                          help="an address or network to serve NTP to (default: the leader)")
    role_commands.add_parser("lead", help="ask the current leader to hand leadership over to this Virgil")
    role_commands.add_parser("stop", help="stop the timing services")
    role_commands.add_parser("show", help="show the current role")
    role.set_defaults(func=cmd_role)

    upgrade = commands.add_parser("upgrade", help="install Virgil's newest release on this Clock Box, after asking")
    upgrade.set_defaults(func=cmd_upgrade)

    password = commands.add_parser("password", help="set the web UI's password, which is needed to change things")
    password.add_argument("--clear", action="store_true", help="remove it, making the web UI read-only")
    password.set_defaults(func=cmd_password)

    trim = commands.add_parser("trim", help="show or set this Virgil's PHC trim, in ppm")
    trim.add_argument("ppm", nargs="?", help="the new trim, such as +2.5 or -1")
    trim.set_defaults(func=cmd_trim)

    device = commands.add_parser("device", help="enforce native PTPv2 or AES67 on a local Dante device")
    device.add_argument("device", help="the device's name, address or MAC address")
    device.add_argument("setting", nargs="?", choices=["ptpv2", "aes67"], help="which toggle")
    device.add_argument("value", nargs="?", choices=["on", "off"], help="enforce it, or stop enforcing it")
    device.set_defaults(func=cmd_device)

    tls_parser = commands.add_parser("tls", help="this Virgil's TLS certificate")
    tls_commands = tls_parser.add_subparsers(dest="tls_command", required=True)
    tls_commands.add_parser("init", help="create the certificate, if there isn't one").set_defaults(func=cmd_tls_init)
    tls_commands.add_parser("show", help="show the identity certificate, and any web certificate").set_defaults(
        func=cmd_tls_show)
    import_web = tls_commands.add_parser(
        "import-web", help="use a certificate from your CA, or a public one, for the ports people browse to")
    import_web.add_argument("--cert", required=True, help="the certificate, with any intermediates (a full chain)")
    import_web.add_argument("--key", required=True, help="its private key, unencrypted")
    import_web.add_argument("--yes", action="store_true", help="don't ask; for renewal hooks such as certbot's")
    import_web.add_argument("--owner", default="dante-virgil", help=argparse.SUPPRESS)
    import_web.set_defaults(func=cmd_tls_import_web)
    remove_web = tls_commands.add_parser("remove-web", help="go back to the identity certificate for browsers")
    remove_web.add_argument("--yes", action="store_true", help="don't ask")
    remove_web.set_defaults(func=cmd_tls_remove_web)

    group = commands.add_parser("group", help="create, join or show the group")
    group_commands = group.add_subparsers(dest="group_command", required=True)
    group_commands.add_parser("create", help="start a new group with this Virgil").set_defaults(func=cmd_group_create)
    invite = group_commands.add_parser("invite", help="make a one-time invite token for another Virgil")
    invite.add_argument("--minutes", type=int, default=60, help="how long the token works for (default 60)")
    invite.set_defaults(func=cmd_group_invite)
    join = group_commands.add_parser("join", help="join a group with an invite token from one of its members")
    join.add_argument("token")
    join.set_defaults(func=cmd_group_join)
    group_commands.add_parser("show", help="show the group's members").set_defaults(func=cmd_group_show)
    remove = group_commands.add_parser("remove", help="remove another member from the group, for every member")
    remove.add_argument("member", help="its name or Virgil ID")
    remove.add_argument("--yes", action="store_true", help="don't ask")
    remove.set_defaults(func=cmd_group_remove)
    leave = group_commands.add_parser("leave", help="leave the group, and carry on alone")
    leave.add_argument("--yes", action="store_true", help="don't ask")
    leave.set_defaults(func=cmd_group_leave)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except FileNotFoundError as error:
        if Path(error.filename or "") == args.config:
            print(f"virgilctl: no config file at {args.config}. Run 'virgilctl config init' first.", file=sys.stderr)
        else:
            print(f"virgilctl: {error}", file=sys.stderr)
        return 1
    except PermissionError as error:
        what = error.filename or "a file it needs"
        print(f"virgilctl: permission denied reading {what}. Try again with sudo.", file=sys.stderr)
        return 1
    except (CliError, ConfigError, GroupError, RequestError, ServiceError, UnsafeFileError, tls.TlsError) as error:
        print(f"virgilctl: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

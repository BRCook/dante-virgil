"""Upgrading this Clock Box to Virgil's newest release: `sudo virgilctl upgrade`.

Virgil never updates itself. A person runs this, at the Clock Box, and confirms it. It only installs:

- this project's latest release on GitHub (never a draft or pre-release), downloaded from this project's release
  links, and only if it's newer than the version running;
- the package for this Clock Box's architecture, once its SHA-256 matches the release's SHA256SUMS, and its name,
  version and architecture inside match too.

The download goes into a new folder only root can use, and is installed from there with apt, as by hand: virgild
restarts, and the timing services keep running. The checksum catches a damaged download, not a forged release.
"""

from __future__ import annotations

import hashlib
import json
import re
import ssl
import subprocess
import urllib.request
from pathlib import Path
from typing import Any, Callable

from virgil.updates import LATEST_URL, RELEASES, from_release, newer

TIMEOUT = 30.0  # seconds without data before a download is given up
MAX_PACKAGE = 256 * 1024 * 1024  # a package is about 55 MB
MAX_SMALL = 1024 * 1024  # GitHub's answer about the release, and SHA256SUMS
ARCHITECTURES = ("amd64", "arm64")
TAG = re.compile(r"^v?\d+(?:\.\d+){0,3}\Z")


class UpgradeError(Exception):
    pass


def fetch(url: str, limit: int, write: Callable[[bytes], Any] | None = None, running: str = "unknown") -> bytes:
    """Fetch a URL over HTTPS, checking GitHub's certificate. Refuses more than limit bytes. With write, the body
    goes there in pieces and nothing is returned."""
    if not url.startswith("https://"):
        raise UpgradeError(f"refusing a download that isn't over HTTPS: {url}")
    request = urllib.request.Request(url, headers={"User-Agent": f"Virgil/{running}",
                                                   "Accept": "application/vnd.github+json, */*"})
    received, pieces = 0, []
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT, context=ssl.create_default_context()) as reply:
            length = reply.headers.get("Content-Length")
            if length is not None and length.isdigit() and int(length) > limit:
                raise UpgradeError(f"{url} is larger than expected ({int(length):,} bytes)")
            while piece := reply.read(64 * 1024):
                received += len(piece)
                if received > limit:
                    raise UpgradeError(f"{url} is larger than expected (over {limit:,} bytes)")
                if write is None:
                    pieces.append(piece)
                else:
                    write(piece)
    except UpgradeError:
        raise
    except (OSError, ValueError) as error:  # urllib's errors, timeouts and TLS failures are all OSErrors
        raise UpgradeError(f"couldn't download {url}: {error}") from error
    return b"".join(pieces)


def latest_release(running: str) -> dict[str, Any]:
    """The latest release: its version, tag, notes and whether it's newer than the version running."""
    try:
        data = json.loads(fetch(LATEST_URL, MAX_SMALL, running=running))
        found = from_release(data, running)
    except ValueError as error:
        raise UpgradeError(f"GitHub's answer about the latest release makes no sense: {error}") from error
    tag = data.get("tag_name", "").strip() if isinstance(data.get("tag_name"), str) else ""
    if not TAG.match(tag):
        raise UpgradeError("the latest release has an unexpected tag")
    return {**found, "tag": tag}


def architecture(run: Callable | None = None) -> str:
    """This Clock Box's Debian architecture, if Virgil is built for it."""
    result = (run or subprocess.run)(["/usr/bin/dpkg", "--print-architecture"], capture_output=True, text=True)
    arch = result.stdout.strip() if result.returncode == 0 else ""
    if arch not in ARCHITECTURES:
        raise UpgradeError(f"Virgil isn't built for this architecture ({arch or 'unknown'})")
    return arch


def package_name(version: str, arch: str) -> str:
    return f"dante-virgil_{version}_{arch}.deb"


def download_url(tag: str, name: str) -> str:
    """A release file's link: only ever this project's release downloads, built here, not taken from GitHub's answer."""
    return f"{RELEASES}download/{tag}/{name}"


def expected_sha256(sums: str, name: str) -> str:
    """The SHA-256 SHA256SUMS lists for a file (as sha256sum writes it: the hash, then the name)."""
    for line in sums.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == name and re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            return parts[0]
    raise UpgradeError(f"SHA256SUMS doesn't list {name}")


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while piece := f.read(1024 * 1024):
            digest.update(piece)
    return digest.hexdigest()


def check_package(path: Path, version: str, arch: str, run: Callable | None = None) -> None:
    """The package's own name, version and architecture must be the ones expected."""
    result = (run or subprocess.run)(["/usr/bin/dpkg-deb", "--field", str(path), "Package", "Version", "Architecture"],
                 capture_output=True, text=True)
    if result.returncode != 0:
        raise UpgradeError("the download isn't a Debian package")
    fields = dict(line.split(": ", 1) for line in result.stdout.splitlines() if ": " in line)
    wanted = {"Package": "dante-virgil", "Version": version, "Architecture": arch}
    for key, value in wanted.items():
        if fields.get(key, "").strip() != value:
            raise UpgradeError(f"the package's {key} is {fields.get(key, 'missing')!r}, not {value!r}")


def download_and_check(folder: Path, release: dict[str, Any], arch: str, running: str,
                       run: Callable | None = None, report: Callable[[str], Any] = print) -> Path:
    """Download the release's package for arch into folder, and check it. Returns the package's path."""
    version, tag = release["latest"], release["tag"]
    name = package_name(version, arch)
    report("Downloading SHA256SUMS")
    sums = fetch(download_url(tag, "SHA256SUMS"), MAX_SMALL, running=running).decode("utf-8", "replace")
    expected = expected_sha256(sums, name)
    path = folder / name
    report(f"Downloading {name}")
    with path.open("xb") as f:
        fetch(download_url(tag, name), MAX_PACKAGE, write=f.write, running=running)
    if sha256_of(path) != expected:
        raise UpgradeError(f"{name} doesn't match its SHA-256 in SHA256SUMS: not installing it")
    check_package(path, version, arch, run)
    report(f"{name} matches its SHA-256")
    return path


def older_members(status: dict | None, version: str) -> list[tuple[str, str]]:
    """Other members still on an older version than the one installed: (name, version)."""
    older = []
    for member in (status or {}).get("other_virgils") or []:
        theirs = member.get("version")
        if isinstance(theirs, str) and newer(version, theirs):
            older.append((str(member.get("name") or "?"), theirs))
    return older

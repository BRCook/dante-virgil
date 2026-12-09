"""Headhunter on the same box: whether it's running, and where its web page is.

Headhunter (https://github.com/BRCook/wing-headhunter) runs as headhunter.service. It can publish where its page
is in /run/headhunter-public/web.json, readable by anyone:

    {"version": 1, "port": 8048, "https": true}

Without that file, Virgil uses Headhunter's defaults: HTTPS on port 8048.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from virgil.files import UnsafeFileError, read_small_file

SERVICE = "headhunter.service"
PAGE_FILE = Path("/run/headhunter-public/web.json")
VERSION = 1
DEFAULT_PAGE = {"port": 8048, "https": True}
MAX_FILE = 4096


def valid_page(data: Any) -> dict[str, Any] | None:
    """A page's port and scheme as {"port", "https"}, or None if data isn't one."""
    if not isinstance(data, dict):
        return None
    port, https = data.get("port"), data.get("https")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535 or not isinstance(https, bool):
        return None
    return {"port": port, "https": https}


def page(active: Callable[[], bool], path: Path = PAGE_FILE) -> dict[str, Any] | None:
    """Where Headhunter's page is, or None while headhunter.service isn't active."""
    if not active():
        return None
    try:
        data = json.loads(read_small_file(path, MAX_FILE))
    except (OSError, UnsafeFileError, ValueError):
        return dict(DEFAULT_PAGE)
    if not isinstance(data, dict) or data.get("version") != VERSION:
        return dict(DEFAULT_PAGE)
    return valid_page(data) or dict(DEFAULT_PAGE)

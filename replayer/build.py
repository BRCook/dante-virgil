"""Builds the web replayer: Virgil's web page, replaying a log opened in the browser, as a static site.

The page is src/virgil/web as it is, with offline.js answering the requests it sends to virgild (see offline.js),
and offline.css styling the opening screen. The Pages workflow publishes the result on GitHub Pages.

Run as `python3 replayer/build.py <folder>`. The folder is emptied first.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "src" / "virgil" / "web"
REPLAYER = ROOT / "replayer"

# Every connection the page might make is refused (connect-src 'none'): the log stays on the device that opened it.
CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'none'; img-src 'self' data:; "
    "base-uri 'none'; form-action 'none'"
)

# The changes to index.html, each found exactly once: a change to index.html that moves one stops the build.
CHANGES = [
    ('<meta name="color-scheme" content="light dark">',
     '<meta name="color-scheme" content="light dark">\n'
     f'  <meta http-equiv="Content-Security-Policy" content="{CONTENT_SECURITY_POLICY}">\n'
     '  <meta name="referrer" content="no-referrer">'),
    ("<title>Virgil</title>", "<title>Virgil replay</title>"),
    ('<link rel="stylesheet" href="/static/style.css">',
     '<link rel="stylesheet" href="static/style.css">\n  <link rel="stylesheet" href="static/offline.css">'),
    ('<script src="/static/app.js" defer></script>',
     '<script src="static/offline.js" defer></script>\n  <script src="static/app.js" defer></script>'),
    ('<script src="/static/graphs.js" defer></script>', '<script src="static/graphs.js" defer></script>'),
    ('<script src="/static/replay.js" defer></script>', '<script src="static/replay.js" defer></script>'),
    ('<h1 id="name">Connecting…</h1>', '<h1 id="name">Replay</h1>'),
]


def page() -> str:
    html = (WEB / "index.html").read_text()
    for old, new in CHANGES:
        if html.count(old) != 1:
            raise SystemExit(f"index.html has changed: {old!r} isn't there exactly once")
        html = html.replace(old, new)
    if "/static/" in html:
        raise SystemExit("index.html refers to /static/ somewhere the build doesn't change")
    return html


def build(into: Path) -> None:
    shutil.rmtree(into, ignore_errors=True)
    static = into / "static"
    static.mkdir(parents=True)
    (into / "index.html").write_text(page())
    for name in ("app.js", "graphs.js", "replay.js", "style.css"):
        shutil.copy(WEB / name, static / name)
    for name in ("offline.js", "offline.css"):
        shutil.copy(REPLAYER / name, static / name)
    (into / ".nojekyll").touch()  # the files as they are, without Jekyll


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python3 replayer/build.py <folder>")
    build(Path(sys.argv[1]))
    print(f"built the web replayer in {sys.argv[1]}")

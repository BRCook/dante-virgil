"""The web replayer (replayer/): its build, and its answers matching virgild's for the same log."""

import importlib.util
import json
import math
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from tests.test_replay import START, group_log, session
from virgil import replay

REPLAYER = Path(__file__).resolve().parent.parent / "replayer"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="needs Node.js, to run offline.js")

# Reads a log with offline.js, and answers as replay.py does: the overview, then each moment asked for.
ANSWER = """
const fs = require("fs");
const VirgilReplay = require(process.argv[2]);
const [archive, moments] = [process.argv[3], JSON.parse(process.argv[4])];
(async () => {
  try {
    const log = await VirgilReplay.prepare(new Blob([fs.readFileSync(archive)]), "log");
    const answers = moments.map(([t, window]) => VirgilReplay.at(log, t, window));
    console.log(JSON.stringify({ overview: VirgilReplay.overviewOf(log), moments: answers }));
  } catch (error) {
    console.log(JSON.stringify({ error: error.message }));
  }
})();
"""


def offline(tmp_path: Path, archive: Path, moments: list[tuple[float, float]]) -> dict:
    script = tmp_path / "answer.js"
    script.write_text(ANSWER)
    done = subprocess.run([NODE, str(script), str(REPLAYER / "offline.js"), str(archive), json.dumps(moments)],
                          capture_output=True, text=True, timeout=60, check=True)
    return json.loads(done.stdout)


def close(a, b) -> bool:
    """The same, allowing for JavaScript rounding a value that's exactly halfway the other way."""
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(close(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(close(x, y) for x, y in zip(a, b))
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
        return math.isclose(a, b, rel_tol=1e-9, abs_tol=0.011)
    return a == b


def answers(tmp_path: Path, archive: Path, moments: list[tuple[float, float]]) -> tuple[dict, dict]:
    """virgild's answers (overview and moments) and the web replayer's, for the same log."""
    cache = tmp_path / "replay"
    replay.prepare(archive, cache / archive.name)
    replays = replay.Replays(tmp_path, cache)
    expected = {"overview": replays.overview(archive.name) | {"name": "log"},
                "moments": [replays.at(archive.name, t, window) for t, window in moments]}
    return expected, offline(tmp_path, archive, moments)


def test_the_site_is_the_page_with_offline_js(tmp_path):
    spec = importlib.util.spec_from_file_location("build_site", REPLAYER / "build.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.build(tmp_path / "site")
    html = (tmp_path / "site" / "index.html").read_text()
    assert html.index("static/offline.js") < html.index("static/app.js") < html.index("static/replay.js")
    assert "connect-src 'none'" in html and "/static/" not in html
    for name in ("app.js", "graphs.js", "replay.js", "style.css", "offline.js", "offline.css"):
        assert (tmp_path / "site" / "static" / name).exists()


@needs_node
def test_a_group_log_answered_as_virgild_answers(tmp_path):
    bundle = group_log(tmp_path)
    moments = [(START + 300.5, 120), (START + 300.5, 600), (START + 1, 30), (START + 45, 60), (START + 598, 60),
               (START + 700, 300), (START - 10, 60), (START + 420.25, 1)]
    expected, got = answers(tmp_path, bundle, moments)
    assert close(got["overview"], expected["overview"])
    assert sum(got["overview"]["overview"]["W (Box A)"]["late"]) == 50
    for want, have in zip(expected["moments"], got["moments"]):
        assert close(have, want)


@needs_node
def test_one_virgils_log_answered_as_virgild_answers(tmp_path):
    folder = session(tmp_path / "work" / "virgil-20261201-002336-Box-A", "Box A", "leader", 300, 9.5e5, 120)
    with (folder / "status.jsonl").open("a") as f:
        f.write("not a reading\n")  # a damaged line is passed over
    archive = tmp_path / f"{folder.name}.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(folder, arcname=folder.name)
    moments = [(START + 150.3, 60), (START + 299, 300), (START + 121, 10)]
    expected, got = answers(tmp_path, archive, moments)
    assert close(got["overview"], expected["overview"])
    for want, have in zip(expected["moments"], got["moments"]):
        assert close(have, want)


@needs_node
def test_a_file_that_isnt_a_log(tmp_path):
    for name, content in (("notes.txt", b"hello\n" * 200), ("empty.tar", b"\0" * 1024)):
        (tmp_path / name).write_bytes(content)
        assert offline(tmp_path, tmp_path / name, [])["error"].startswith("this isn't a log saved by Virgil")


def test_the_credits_and_source_link_are_on_the_page():
    """On every Virgil and in the web replayer: the AGPL asks a modified Virgil to offer its source to its users."""
    html = (Path(__file__).resolve().parent.parent / "src" / "virgil" / "web" / "index.html").read_text()
    footer = html[html.index('<footer class="credits">'):html.index("</footer>")]
    for text in ("https://github.com/BRCook\"", "Benjamin R. Cook", "Claude", "Chris Ritsen", "please go and thank him",
                 "https://github.com/chris-ritsen/network-audio-controller", "AGPL-3.0-or-later",
                 "https://github.com/BRCook/dante-virgil"):
        assert text in footer

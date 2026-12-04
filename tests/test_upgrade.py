"""virgilctl upgrade: only this project's newest release, for this architecture, checked, and only when asked."""

import hashlib
import io
import json
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from virgil import cli, upgrade
from virgil.updates import RELEASES

CURRENT, NEXT = "2.1.0", "2.2.0"
NAME = f"dante-virgil_{NEXT}_amd64.deb"


def _release(tag=f"v{NEXT}"):
    return json.dumps({"tag_name": tag, "html_url": f"{RELEASES}tag/{tag}"}).encode()


def _serve(monkeypatch, files):
    """Stand in for the network: files maps each URL to its body. Records what was asked for."""
    asked = []

    def fetch(url, limit, write=None, running="unknown"):
        asked.append(url)
        if url not in files:
            raise upgrade.UpgradeError(f"couldn't download {url}: 404")
        body = files[url]
        if len(body) > limit:
            raise upgrade.UpgradeError("larger than expected")
        if write is None:
            return body
        write(body)
        return b""

    monkeypatch.setattr(upgrade, "fetch", fetch)
    return asked


def _good_files(package=b"a package"):
    sums = f"{hashlib.sha256(package).hexdigest()}  {NAME}\n{'0' * 64}  dante-virgil_{NEXT}_arm64.deb\n"
    return {upgrade.LATEST_URL: _release(), f"{RELEASES}download/v{NEXT}/SHA256SUMS": sums.encode(),
            f"{RELEASES}download/v{NEXT}/{NAME}": package}


def _dpkg(fields=None, arch="amd64"):
    fields = fields or {"Package": "dante-virgil", "Version": NEXT, "Architecture": "amd64"}

    def run(args, **kwargs):
        if args[0].endswith("dpkg"):
            return SimpleNamespace(returncode=0, stdout=f"{arch}\n")
        if args[0].endswith("dpkg-deb"):
            return SimpleNamespace(returncode=0, stdout="".join(f"{k}: {v}\n" for k, v in fields.items()))
        raise AssertionError(args)
    return run


def test_only_https_and_never_more_than_the_limit(monkeypatch):
    with pytest.raises(upgrade.UpgradeError, match="HTTPS"):
        upgrade.fetch("http://github.com/x", 10)

    class Reply(io.BytesIO):
        headers = {"Content-Length": None}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(upgrade.urllib.request, "urlopen", lambda *a, **k: Reply(b"x" * 100))
    with pytest.raises(upgrade.UpgradeError, match="larger than expected"):
        upgrade.fetch("https://github.com/x", 50)
    assert upgrade.fetch("https://github.com/x", 100) == b"x" * 100
    Reply.headers = {"Content-Length": "999999"}
    with pytest.raises(upgrade.UpgradeError, match="larger than expected"):
        upgrade.fetch("https://github.com/x", 50)


def test_the_latest_release(monkeypatch):
    _serve(monkeypatch, {upgrade.LATEST_URL: _release()})
    assert upgrade.latest_release(CURRENT) == {"latest": NEXT, "url": f"{RELEASES}tag/v{NEXT}",
                                               "available": True, "tag": f"v{NEXT}"}
    assert not upgrade.latest_release(NEXT)["available"] and not upgrade.latest_release("3.0.0")["available"]
    _serve(monkeypatch, {upgrade.LATEST_URL: _release("v2.2.0/../../evil")})
    with pytest.raises(upgrade.UpgradeError):
        upgrade.latest_release(CURRENT)


def test_downloads_only_from_this_projects_releases_and_checks_them(tmp_path, monkeypatch):
    asked = _serve(monkeypatch, _good_files())
    release = {"latest": NEXT, "tag": f"v{NEXT}"}
    path = upgrade.download_and_check(tmp_path, release, "amd64", CURRENT, run=_dpkg(), report=lambda line: None)
    assert path == tmp_path / NAME and path.read_bytes() == b"a package"
    assert all(url.startswith(f"{RELEASES}download/v{NEXT}/") for url in asked)


def test_a_damaged_download_is_refused(tmp_path, monkeypatch):
    files = _good_files()
    files[f"{RELEASES}download/v{NEXT}/{NAME}"] = b"something else"
    _serve(monkeypatch, files)
    with pytest.raises(upgrade.UpgradeError, match="doesn't match its SHA-256"):
        upgrade.download_and_check(tmp_path, {"latest": NEXT, "tag": f"v{NEXT}"}, "amd64", CURRENT,
                                   run=_dpkg(), report=lambda line: None)


@pytest.mark.parametrize("fields", [
    {"Package": "something-else", "Version": NEXT, "Architecture": "amd64"},
    {"Package": "dante-virgil", "Version": "1.0.0", "Architecture": "amd64"},
    {"Package": "dante-virgil", "Version": NEXT, "Architecture": "arm64"},
])
def test_the_package_must_be_the_one_expected(tmp_path, monkeypatch, fields):
    _serve(monkeypatch, _good_files())
    with pytest.raises(upgrade.UpgradeError, match="the package's"):
        upgrade.download_and_check(tmp_path, {"latest": NEXT, "tag": f"v{NEXT}"}, "amd64", CURRENT,
                                   run=_dpkg(fields), report=lambda line: None)


def test_a_package_missing_from_sha256sums_is_refused():
    with pytest.raises(upgrade.UpgradeError, match="doesn't list"):
        upgrade.expected_sha256(f"{'a' * 64}  dante-virgil_{NEXT}_arm64.deb\n", NAME)
    assert upgrade.expected_sha256(f"{'b' * 64} *{NAME}\n", NAME) == "b" * 64


@pytest.mark.skipif(shutil.which("dpkg-deb") is None, reason="needs dpkg-deb")
def test_a_real_packages_fields_are_read(tmp_path):
    root = tmp_path / "pkg"
    (root / "DEBIAN").mkdir(parents=True)
    (root / "DEBIAN" / "control").write_text(
        f"Package: dante-virgil\nVersion: {NEXT}\nArchitecture: amd64\nMaintainer: x\nDescription: x\n")
    deb = tmp_path / NAME
    subprocess.run(["dpkg-deb", "--build", "--root-owner-group", str(root), str(deb)], check=True,
                   capture_output=True)
    upgrade.check_package(deb, NEXT, "amd64", run=lambda args, **k: subprocess.run([args[0].rsplit("/", 1)[-1],
                                                                                 *args[1:]], **k))
    with pytest.raises(upgrade.UpgradeError):
        upgrade.check_package(deb, NEXT, "arm64", run=lambda args, **k: subprocess.run([args[0].rsplit("/", 1)[-1],
                                                                                     *args[1:]], **k))


def test_only_architectures_virgil_is_built_for():
    assert upgrade.architecture(run=_dpkg(arch="arm64")) == "arm64"
    with pytest.raises(upgrade.UpgradeError, match="isn't built"):
        upgrade.architecture(run=_dpkg(arch="riscv64"))


# virgilctl upgrade itself

@pytest.fixture
def box(tmp_path, monkeypatch):
    """virgilctl as root, on a Clock Box running CURRENT, with the network, dpkg and apt stood in for."""
    monkeypatch.setattr(cli, "__version__", CURRENT)
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(upgrade, "architecture", lambda run=None: "amd64")
    dpkg = _dpkg()
    installed = []
    state = {"status": {"version": CURRENT, "recording": None, "other_virgils": []}}

    def run(args, **kwargs):
        if args[0] == "/usr/bin/apt-get":
            installed.append(args[-1])
            state["status"] = {**state["status"], "version": NEXT,
                               "other_virgils": [{"name": "Box B", "version": CURRENT}]}
            return SimpleNamespace(returncode=state.get("apt", 0))
        return dpkg(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(cli, "fetch_status", lambda tls_dir: state["status"])
    monkeypatch.setattr(cli, "confirm", lambda question, default, assume_yes: state.get("yes", True))
    asked = _serve(monkeypatch, _good_files())
    return SimpleNamespace(state=state, installed=installed, asked=asked)


def _upgrade(tmp_path):
    return cli.main(["--config", str(tmp_path / "virgil.toml"), "upgrade"])


def test_it_upgrades_after_checking_and_asking(box, tmp_path, capsys):
    assert _upgrade(tmp_path) == 0
    out = capsys.readouterr().out
    assert len(box.installed) == 1 and box.installed[0].endswith(NAME)
    assert f"Upgraded to Virgil {NEXT}" in out and "Box B still runs Virgil 2.1.0" in out
    assert not os.path.exists(box.installed[0])  # the download is cleaned up


def test_it_needs_root(box, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    assert _upgrade(tmp_path) == 1 and "sudo" in capsys.readouterr().err and box.asked == []


def test_nothing_happens_without_a_yes(box, tmp_path, capsys):
    box.state["yes"] = False
    assert _upgrade(tmp_path) == 1 and box.installed == []
    assert box.asked == [upgrade.LATEST_URL]  # nothing downloaded either


def test_it_waits_for_a_logging_session(box, tmp_path, capsys):
    box.state["status"]["recording"] = {"active": True}
    assert _upgrade(tmp_path) == 1 and "logging session" in capsys.readouterr().err and box.installed == []


def test_already_the_newest(box, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "__version__", NEXT)
    assert _upgrade(tmp_path) == 0 and "already runs" in capsys.readouterr().out and box.installed == []


def test_a_development_copy_isnt_upgraded(box, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "__version__", "unknown")
    assert _upgrade(tmp_path) == 1 and "not a release" in capsys.readouterr().err and box.asked == []


def test_a_failed_install_says_what_still_runs(box, tmp_path, capsys):
    box.state["apt"] = 100
    assert _upgrade(tmp_path) == 1 and f"still runs {CURRENT}" in capsys.readouterr().err


def test_virgild_not_coming_back_says_how_to_go_back(box, tmp_path, monkeypatch, capsys):
    box.state["status"]["version"] = CURRENT
    stand_in = subprocess.run

    def apt_without_restart(args, **kwargs):
        result = stand_in(args, **kwargs)
        box.state["status"] = {**box.state["status"], "version": CURRENT}
        return result

    monkeypatch.setattr(subprocess, "run", apt_without_restart)
    assert _upgrade(tmp_path) == 1
    err = capsys.readouterr().err
    assert "hasn't come back" in err and f"{RELEASES}download/v{CURRENT}/dante-virgil_{CURRENT}_amd64.deb" in err

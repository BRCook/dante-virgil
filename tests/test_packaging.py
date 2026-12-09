"""Packaging: pyproject.toml, uv.lock and requirements.txt must agree, or a Clock Box quietly installs something
stale; and the Debian package must match install.sh, and pin what it installs."""

import importlib.util
import re
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("check_requirements", ROOT / "tools" / "check_requirements.py")
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


def copy(tmp_path):
    for name in ("pyproject.toml", "uv.lock", "requirements.txt", "build-requirements.in", "build-requirements.txt"):
        shutil.copy(ROOT / name, tmp_path / name)
    return tmp_path


def test_the_three_files_agree():
    assert check.problems() == []


def test_a_missed_export_is_caught(tmp_path):
    root = copy(tmp_path)
    text = (root / "requirements.txt").read_text()
    version = check.re.search(r"^aiohttp==([0-9.]+)", text, check.re.MULTILINE).group(1)
    (root / "requirements.txt").write_text(text.replace(f"aiohttp=={version}", "aiohttp==0.0.1"))
    found = check.problems(root)
    assert len(found) == 1 and "uv export" in found[0] and "('aiohttp', '0.0.1')" in found[0]


def test_virgil_itself_in_requirements_is_caught(tmp_path):
    """uv export without --no-emit-project adds `-e .`, which pip refuses when checking hashes."""
    root = copy(tmp_path)
    text = (root / "requirements.txt").read_text()
    first = text.index("\n", text.index("#    uv export")) + 1
    (root / "requirements.txt").write_text(text[:first] + "-e .\n" + text[first:])
    found = check.problems(root)
    assert len(found) == 1 and "without hashes" in found[0] and "--no-emit-project" in found[0]


def test_a_missed_lock_is_caught(tmp_path):
    root = copy(tmp_path)
    text = (root / "pyproject.toml").read_text()
    (root / "pyproject.toml").write_text(text.replace('"aiohttp>=3.9"', '"aiohttp>=3.10"'))
    found = check.problems(root)
    assert found and all("uv lock" in problem for problem in found)


def test_virgils_version_comes_from_pyproject():
    """Set in one place, so a release can't report one version and package another."""
    import re
    from pathlib import Path

    import virgil

    pyproject = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
    assert virgil.__version__ == re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE).group(1)


PACKAGING = Path(__file__).resolve().parents[1] / "packaging"


def test_wheels_are_pinned_by_their_hashes(tmp_path):
    import hashlib
    import importlib.util

    spec = importlib.util.spec_from_file_location("pin_wheels", PACKAGING / "pin_wheels.py")
    pin_wheels = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pin_wheels)
    (tmp_path / "aiohttp-3.14.5-cp313-cp313-manylinux_2_28_x86_64.whl").write_bytes(b"one")
    (tmp_path / "netaudio-2.1.1-py3-none-manylinux_2_28_x86_64.whl").write_bytes(b"two")
    (tmp_path / "dante_virgil-1.0.0-py3-none-any.whl").write_bytes(b"three")
    pins = pin_wheels.pins(tmp_path, excluding="dante-virgil")
    assert pins == [f"aiohttp==3.14.5 --hash=sha256:{hashlib.sha256(b'one').hexdigest()}",
                    f"netaudio==2.1.1 --hash=sha256:{hashlib.sha256(b'two').hexdigest()}"]
    assert pin_wheels.pins(tmp_path, only="dante-virgil")[0].startswith("dante-virgil==1.0.0 --hash=sha256:")
    (tmp_path / "netaudio-2.0.6-py3-none-manylinux_2_28_x86_64.whl").write_bytes(b"old")
    with pytest.raises(SystemExit, match="more than one wheel"):
        pin_wheels.pins(tmp_path)


def test_the_packages_scripts_parse():
    import subprocess

    for script in ("debian/postinst", "debian/prerm", "debian/postrm"):
        assert subprocess.run(["sh", "-n", str(PACKAGING / script)]).returncode == 0, script
    for script in ("build.sh", "install-offline.sh"):
        assert subprocess.run(["bash", "-n", str(PACKAGING / script)]).returncode == 0, script


def test_the_package_needs_what_install_sh_installs():
    """Two ways to install Virgil: they mustn't drift apart."""
    import re

    repo = PACKAGING.parent
    listed = re.search(r"^PACKAGES=\(([^)]*)\)", (repo / "install.sh").read_text(), re.MULTILINE).group(1).split()
    depends = re.search(r"^Depends: (.*)$", (PACKAGING / "debian" / "control").read_text(), re.MULTILINE).group(1)
    needed = {re.sub(r"\s*\(.*\)", "", item).strip() for item in depends.split(",")}
    # netaudio-api-2 (brcook-netaudio) is a package of its own: install.sh connects to it when it's installed.
    assert set(listed) <= needed | {"python3-venv"} and needed - {"python3", "netaudio-api-2"} <= set(listed)


def test_every_unit_goes_into_the_package():
    """build.sh installs system/systemd/*.service, and postinst and postrm name units only by that pattern."""
    repo = PACKAGING.parent
    units = {p.name for p in (repo / "system" / "systemd").glob("*.service")}
    assert "dante-virgil.service" in units and all(u.startswith("dante-virgil") for u in units)
    assert 'install -m 644 "$REPO"/system/systemd/*.service' in (PACKAGING / "build.sh").read_text()


def test_virgil_uses_the_shared_netaudio_everywhere():
    """netaudio is brcook-netaudio, from its own package: Virgil joins its group, and stops the netaudio it ran before
    2.2. The purge still clears what that one left behind."""
    repo = PACKAGING.parent
    assert not (repo / "system" / "systemd" / "dante-virgil-netaudio.service").exists()
    unit = (repo / "system" / "systemd" / "dante-virgil.service").read_text()
    assert "After=network-online.target polkit.service brcook-netaudio.service" in unit
    assert "Wants=network-online.target brcook-netaudio.service" in unit
    assert "netaudio-api-2" in (PACKAGING / "debian" / "control").read_text()
    assert "/usr/bin/netaudio" not in (PACKAGING / "build.sh").read_text()
    for installer in (repo / "install.sh", PACKAGING / "debian" / "postinst"):
        text = installer.read_text()
        assert 'usermod -a -G brcook-netaudio "$SERVICE_USER"' in text, installer.name
        assert "systemctl disable --now dante-virgil-netaudio.service" in text, installer.name
        assert "NETAUDIO_USER" not in text and "useradd --system --user-group --no-create-home --home-dir " \
            "/nonexistent --shell /usr/sbin/nologin \"$NETAUDIO_USER\"" not in text, installer.name
    for purge in (repo / "uninstall.sh", PACKAGING / "debian" / "postrm"):
        text = purge.read_text()
        assert "userdel dante-virgil-netaudio" in text and "/var/lib/dante-virgil-netaudio" in text


def test_the_build_tools_are_pinned_and_checked(tmp_path):
    """Building Virgil never fetches a build tool unchecked (item 5 of the 2.0 plan)."""
    copy(tmp_path)
    assert check.problems(tmp_path) == []
    project = (tmp_path / "pyproject.toml").read_text()
    # An unpinned build backend.
    (tmp_path / "pyproject.toml").write_text(project.replace('requires = ["hatchling==1.33.0"]', 'requires = ["hatchling"]'))
    assert any("must pin hatchling exactly" in p for p in check.problems(tmp_path))
    # A newer one in pyproject.toml, without recompiling.
    (tmp_path / "pyproject.toml").write_text(project.replace("hatchling==1.33.0", "hatchling==1.34.0"))
    (tmp_path / "build-requirements.in").write_text("hatchling==1.34.0\n")
    assert any("build-requirements.txt has hatchling 1.33.0" in p for p in check.problems(tmp_path))
    # A package without its hash.
    (tmp_path / "pyproject.toml").write_text(project)
    (tmp_path / "build-requirements.in").write_text("hatchling==1.33.0\n")
    pinned = (tmp_path / "build-requirements.txt").read_text()
    stripped = re.sub(r"(pluggy==[^\n]*\\\n)(\s+--hash=sha256:[0-9a-f]+(\s*\\)?\n)+", r"\1", pinned)
    stripped = stripped.replace("pluggy==1.7.0 ; ", "pluggy==1.7.0 ; ").replace("\\\npathspec", "\npathspec")
    (tmp_path / "build-requirements.txt").write_text(stripped)
    assert any("without hashes (pluggy)" in p for p in check.problems(tmp_path))


def test_purging_removes_virgils_backups_but_never_an_interface_setup():
    """Virgil backs files up before editing them, and purging removes those. An interface setup it added stays: the
    interface may be the one someone is connected through."""
    for script in (PACKAGING.parent / "uninstall.sh", PACKAGING / "debian" / "postrm"):
        text = script.read_text()
        assert "rm -f /etc/network/interfaces.virgil-backup /etc/dhcpcd.conf.virgil-backup" in text, script.name
        assert "{N;N;d}" not in text and "/etc/network/interfaces$" not in text, script.name  # no interface setup removed


def _move_function(script: Path) -> str:
    text = script.read_text()
    start = text.index("# netaudio's history from Virgil's own netaudio")
    return text[start:text.index("\n}\n", start) + 3]


def test_both_installers_move_netaudios_history_the_same_way():
    """The same function in both, run after the old netaudio is stopped and before virgild restarts."""
    scripts = (PACKAGING.parent / "install.sh", PACKAGING / "debian" / "postinst")
    assert _move_function(scripts[0]) == _move_function(scripts[1])
    for script in scripts:
        text = script.read_text()
        call = text.index('move_netaudio_history "$OLD_NETAUDIO_STATE" /var/lib/brcook-netaudio')
        assert text.index("systemctl disable --now dante-virgil-netaudio.service") < call, script.name
        assert call < text.index("restart dante-virgil.service"), script.name


def _run_move(tmp_path, shell, *, old_stat=False):
    """Run the move function with stand-ins for systemctl and chown, and for stat's birth time when old_stat."""
    import subprocess

    tools = tmp_path / "tools"
    tools.mkdir(exist_ok=True)
    for name in ("systemctl", "chown"):
        (tools / name).write_text("#!/bin/sh\nexit 0\n")
        (tools / name).chmod(0o755)
    if old_stat:  # a filesystem without birth times
        (tools / "stat").write_text('#!/bin/sh\n[ "$2" = "%W" ] && { echo 0; exit 0; }\nexec /usr/bin/stat "$@"\n')
        (tools / "stat").chmod(0o755)
    script = _move_function(PACKAGING.parent / "install.sh") + 'move_netaudio_history "$1" "$2"\n'
    env = {"PATH": f"{tools}:/usr/bin:/bin"}
    return subprocess.run([shell, "-c", script, "move", str(tmp_path / "old"), str(tmp_path / "new")],
                          env=env, capture_output=True, text=True, check=True).stdout


def _histories(tmp_path):
    old = tmp_path / "old" / ".local" / "share" / "netaudio"
    old.mkdir(parents=True)
    (old / "event_journal.sqlite").write_text("virgil's")
    (old / "preferences.json").write_text("{}")
    new = tmp_path / "new"
    new.mkdir()
    return old, new


@pytest.mark.parametrize("shell", ["sh", "bash"])
def test_virgils_history_replaces_a_new_one(tmp_path, shell):
    old, new = _histories(tmp_path)
    for name in ("event_journal.sqlite", "event_journal.sqlite-wal", "event_journal.sqlite.lock"):
        (new / name).write_text("brcook's")
    (new / "web-assets").mkdir()
    out = _run_move(tmp_path, shell)
    assert "Moving netaudio's history" in out
    assert (new / "event_journal.sqlite").read_text() == "virgil's" and (new / "preferences.json").exists()
    aside = next(new.glob("before-virgil.*"))
    assert sorted(path.name for path in aside.iterdir()) == ["event_journal.sqlite", "event_journal.sqlite-wal"]
    assert (new / "event_journal.sqlite.lock").exists() and (new / "web-assets").is_dir()
    assert not old.exists() and old.with_name("netaudio.moved").is_dir()


@pytest.mark.parametrize("shell", ["sh", "bash"])
def test_virgils_history_moves_into_an_empty_one(tmp_path, shell):
    old, new = _histories(tmp_path)
    _run_move(tmp_path, shell)
    assert (new / "event_journal.sqlite").read_text() == "virgil's" and not list(new.glob("before-virgil.*"))


def test_an_hour_old_history_stays(tmp_path):
    import os
    import time

    old, new = _histories(tmp_path)
    (new / "event_journal.sqlite").write_text("brcook's")
    (new / "event_journal.sqlite.lock").write_text("")
    hours_ago = time.time() - 7200
    os.utime(new / "event_journal.sqlite.lock", (hours_ago, hours_ago))
    assert _run_move(tmp_path, "sh", old_stat=True) == ""
    assert (new / "event_journal.sqlite").read_text() == "brcook's" and old.is_dir()


def test_a_history_of_unknown_age_stays(tmp_path):
    old, new = _histories(tmp_path)
    (new / "event_journal.sqlite").write_text("brcook's")  # no birth time and no lock file
    assert _run_move(tmp_path, "sh", old_stat=True) == ""
    assert (new / "event_journal.sqlite").read_text() == "brcook's" and old.is_dir()


@pytest.mark.parametrize("linked", [".local", ".local/share/netaudio"])
def test_nothing_moves_through_a_symlink(tmp_path, linked):
    old, new = _histories(tmp_path)
    real = tmp_path / "real"
    (tmp_path / "old" / linked).rename(real)
    (tmp_path / "old" / linked).symlink_to(real)
    assert _run_move(tmp_path, "sh") == ""
    assert not (new / "event_journal.sqlite").exists()


def test_virgil_root_needs_nothing_but_the_standard_library(tmp_path):
    """virgil-root runs as root from a copy of Virgil's package alone, with Python's -IS (no site-packages, no .pth
    files): every module it uses, including those it imports inside functions, must import that way (audit 6)."""
    import shutil
    import subprocess
    import sys

    shutil.copytree(PACKAGING.parent / "src" / "virgil", tmp_path / "virgil")
    check = (f"import sys; sys.path.insert(0, {str(tmp_path)!r}); "
             "import virgil.rootctl, virgil.tsprobe, virgil.timestamping, virgil.dhcpnames; "
             "assert not any('site-packages' in p for p in sys.path), sys.path")
    result = subprocess.run([sys.executable, "-IS", "-c", check], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_root_runs_apart_from_netaudios_dependencies():
    units = sorted((PACKAGING.parent / "system" / "systemd").glob("*.service"))
    using = [u.name for u in units if "/opt/dante-virgil/root/virgil-root" in u.read_text()]
    assert len(using) == 9
    for unit in units:
        assert "venv/bin/virgil-root" not in unit.read_text(), unit.name
    for script in (PACKAGING.parent / "install.sh", PACKAGING / "debian" / "postinst"):
        text = script.read_text()
        assert "#!/usr/bin/python3 -IS" in text and 'sys.path.insert(0, "/opt/dante-virgil/root")' in text, script.name
    assert '"$PREFIX/root"' in (PACKAGING / "debian" / "postrm").read_text()

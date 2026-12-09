#!/bin/bash
# Install or update Virgil on this machine. Run it from a copy of the repo:
#
#   sudo ./install.sh
#
# Running it again from a newer copy updates Virgil, and keeps this Virgil's config.

# Restart under bash if started with sh, which can't run this script.
if [ -z "${BASH_VERSION:-}" ]; then exec bash "$0" "$@"; fi

set -euo pipefail

PREFIX=/opt/dante-virgil
VENV="$PREFIX/venv"
SERVICE_USER=dante-virgil
# netaudio is brcook-netaudio, the shared service, from its own package. Before 2.2, Virgil ran its own netaudio as
# this user, keeping its history here.
OLD_NETAUDIO_STATE=/var/lib/dante-virgil-netaudio
CONFIG_DIR=/etc/dante-virgil
UNIT_DIR=/usr/local/lib/systemd/system
TMPFILES_DIR=/usr/local/lib/tmpfiles.d
POLKIT_DIR=/etc/polkit-1/rules.d
APPARMOR_PROFILE=/etc/apparmor.d/usr.sbin.chronyd
APPARMOR_LOCAL=/etc/apparmor.d/local/usr.sbin.chronyd
APPARMOR_RULE='/run/dante-virgil-generated/chrony.conf r,'
# The group's NTP keys (see virgil.ntpauth): chronyd reads them too, for authenticated NTP.
APPARMOR_KEYS_RULE='/run/dante-virgil-generated/chrony.keys r,'
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Each step reports how long the one before it took.
STEP_STARTED=$SECONDS
say() {
    if [[ -n "${STEP_NAME:-}" ]]; then
        printf '    (%ds)\n' $((SECONDS - STEP_STARTED))
    fi
    STEP_NAME="$*"
    STEP_STARTED=$SECONDS
    printf '\n==> %s\n' "$*"
}
die() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "run this with sudo"

. /etc/os-release
if [[ "${ID:-}" != debian || "${VERSION_ID:-}" != 13 ]]; then
    printf 'Warning: Virgil is built for Debian 13, and this is %s.\n' "${PRETTY_NAME:-something else}"
fi

# util-linux-extra provides hwclock, which saves the time to the hardware clock after each setup.
PACKAGES=(chrony linuxptp ethtool iproute2 openssl python3-venv polkitd util-linux-extra)
missing=()
for package in "${PACKAGES[@]}"; do
    if ! dpkg-query -W -f='${Status}' "$package" 2>/dev/null | grep -q "install ok installed"; then
        missing+=("$package")
    fi
done
if (( ${#missing[@]} )); then
    say "Installing Debian packages: ${missing[*]}"
    apt-get update
    apt-get install -y --no-install-recommends "${missing[@]}"
else
    say "The Debian packages Virgil needs are already installed"
fi
# The PCI ID database names NICs properly. It's a nicety: an offline Virgil carries on without it.
if ! dpkg-query -W -f='${Status}' pci.ids 2>/dev/null | grep -q "install ok installed"; then
    say "Installing the PCI ID database, for NIC names"
    if ! apt-get install -y --no-install-recommends pci.ids; then
        echo "Couldn't install pci.ids (offline?). NICs will be listed without names until it's installed."
    fi
fi

say "Creating the $SERVICE_USER user"
if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin "$SERVICE_USER"
fi
# phc2sys has no query interface; virgild reads its reports from the journal.
usermod -a -G systemd-journal "$SERVICE_USER"

# requirements.txt is what gets installed, and it has to match pyproject.toml and uv.lock. If a step was
# missed (uv lock, or uv export), refuse, rather than quietly install something stale.
if ! python3 "$REPO/tools/check_requirements.py"; then
    echo "Refusing to install: requirements.txt doesn't match pyproject.toml and uv.lock (see above)." >&2
    exit 1
fi

# The virtual environment is only rebuilt when requirements.txt changes (or
# Python does); otherwise only Virgil itself is reinstalled, which is quick.
REQUIREMENTS_STAMP="$VENV/.requirements.sha256"
wanted_stamp="$(cat "$REPO/requirements.txt" "$REPO/build-requirements.txt" | sha256sum | cut -d' ' -f1) $(python3 --version)"
if [[ -x "$VENV/bin/python" && -f "$REQUIREMENTS_STAMP" && "$(cat "$REQUIREMENTS_STAMP")" == "$wanted_stamp" ]]; then
    say "Updating Virgil in $VENV"
else
    say "Installing Virgil and its dependencies into $VENV (this takes a few minutes)"
    python3 -m venv --clear "$VENV"
    "$VENV/bin/pip" install --quiet --no-deps --require-hashes -r "$REPO/requirements.txt"
    # The build tools too, pinned and checked like everything else.
    # They stay in the environment, unused at run time.
    "$VENV/bin/pip" install --quiet --no-deps --require-hashes -r "$REPO/build-requirements.txt"
    printf '%s\n' "$wanted_stamp" > "$REQUIREMENTS_STAMP"
fi
# --no-build-isolation: build with the pinned tools just installed, rather than letting pip fetch others.
"$VENV/bin/pip" install --quiet --no-deps --no-build-isolation --force-reinstall "$REPO"

# virgil-root runs as root, and needs nothing but Virgil's own modules and the standard library. They're copied to
# $ROOT_HELPER, apart from netaudio's dependencies, and run by Debian's Python with -IS: no environment variables, no
# site-packages and no .pth files. Built beside the old copy, then swapped in.
ROOT_HELPER=$PREFIX/root
virgil_dir=$("$VENV/bin/python" -c 'import os, virgil; print(os.path.dirname(virgil.__file__))')
rm -rf "$ROOT_HELPER.new" "$ROOT_HELPER.old"
install -d -m 755 -o root -g root "$ROOT_HELPER.new"
cp -r "$virgil_dir" "$ROOT_HELPER.new/virgil"
rm -rf "$ROOT_HELPER.new/virgil/web"
find "$ROOT_HELPER.new" -name __pycache__ -prune -exec rm -rf {} +
cat > "$ROOT_HELPER.new/virgil-root" << 'HELPER'
#!/usr/bin/python3 -IS
"""virgil-root, run apart from netaudio's dependencies: only the standard library and Virgil's own modules."""
import sys

sys.path.insert(0, "/opt/dante-virgil/root")
from virgil.rootctl import main  # noqa: E402

sys.exit(main())
HELPER
chown -R root:root "$ROOT_HELPER.new"
chmod -R u=rwX,go=rX "$ROOT_HELPER.new"
chmod 755 "$ROOT_HELPER.new/virgil-root"
/usr/bin/python3 -IS -m compileall -q "$ROOT_HELPER.new/virgil" >/dev/null || true
[ -e "$ROOT_HELPER" ] && mv "$ROOT_HELPER" "$ROOT_HELPER.old"
mv "$ROOT_HELPER.new" "$ROOT_HELPER"
rm -rf "$ROOT_HELPER.old"
ln -sf "$VENV/bin/virgilctl" /usr/local/bin/virgilctl
# Virgil no longer bundles netaudio: take away its old command.
if [[ "$(readlink /usr/local/bin/netaudio 2>/dev/null)" == "$VENV/bin/netaudio" ]]; then
    rm -f /usr/local/bin/netaudio
fi

say "Installing the systemd units, tmpfiles entry and polkit rule"
install -d "$UNIT_DIR" "$TMPFILES_DIR" "$POLKIT_DIR"
# Virgil's own netaudio, before 2.2: stopped, and its unit removed.
systemctl disable --now dante-virgil-netaudio.service >/dev/null 2>&1 || true
rm -f "$UNIT_DIR/dante-virgil-netaudio.service"
install -m 644 "$REPO"/system/systemd/*.service "$UNIT_DIR/"
install -m 644 "$REPO/system/tmpfiles.d/dante-virgil.conf" "$TMPFILES_DIR/"
install -m 644 "$REPO/system/polkit/50-dante-virgil.rules" "$POLKIT_DIR/"
systemd-tmpfiles --create "$TMPFILES_DIR/dante-virgil.conf"
systemctl daemon-reload

if [[ -e "$APPARMOR_PROFILE" ]]; then
    say "Letting chronyd read Virgil's config and NTP keys through AppArmor"
    # Debian's profile includes this local file, which is meant for additions like this one.
    for rule in "$APPARMOR_RULE" "$APPARMOR_KEYS_RULE"; do
        if ! grep -qxF "$rule" "$APPARMOR_LOCAL" 2>/dev/null; then
            install -d "$(dirname "$APPARMOR_LOCAL")"
            printf '# Added by Virgil\n%s\n' "$rule" >> "$APPARMOR_LOCAL"
        fi
    done
    if [[ -d /sys/kernel/security/apparmor ]] && command -v apparmor_parser >/dev/null; then
        apparmor_parser -r "$APPARMOR_PROFILE"
    fi
fi

say "Handing timekeeping over from Debian's chrony to Virgil"
systemctl disable --now chrony.service >/dev/null 2>&1 || true
systemctl mask chrony.service >/dev/null 2>&1

say "Setting up $CONFIG_DIR"
# 751: anyone can reach the public certificate inside (for virgilctl status),
# but only dante-virgil can list the directory. The config and key stay private.
install -d -m 751 -o "$SERVICE_USER" -g "$SERVICE_USER" "$CONFIG_DIR"
if [[ -e "$CONFIG_DIR/virgil.toml" ]]; then
    echo "Keeping the existing config."
else
    # As the service user, like the certificate below.
    runuser -u "$SERVICE_USER" -- "$VENV/bin/virgilctl" config init
fi
# From here on, everything in $CONFIG_DIR is done as $SERVICE_USER, never as root. The directory belongs to that
# user, and root working in a directory someone else owns can be misdirected with a symlink. Made by the service
# user, the certificate and key already belong to it, with the right permissions (see virgil.tls.generate).
runuser -u "$SERVICE_USER" -- "$VENV/bin/virgilctl" tls init

say "Connecting to brcook-netaudio"
# netaudio's history from Virgil's own netaudio (2.0 to 2.1), under $1, moves to brcook-netaudio's folder, $2.
# brcook-netaudio starts as soon as it's installed, with a history of its own. Virgil's replaces one under an hour
# old, which this upgrade made; the files it replaces go to a before-virgil folder beside them. An older history
# stays, and so does Virgil's, where it is. Root works here in folders other users own: the old netaudio is already
# stopped, nothing is followed through a symlink, and copying with -a keeps any symlink a symlink.
move_netaudio_history() {
    old_history="$1/.local/share/netaudio"
    for path in "$1" "$1/.local" "$1/.local/share" "$old_history" "$2"; do
        if [ -L "$path" ]; then return 0; fi
    done
    if [ ! -d "$old_history" ] || [ ! -d "$2" ]; then return 0; fi
    journal="$2/event_journal.sqlite"
    if [ -e "$journal" ] || [ -L "$journal" ]; then
        # When brcook-netaudio's history began: the journal's birth time, or its lock file's last change.
        born=$(stat -c %W "$journal" 2>/dev/null || echo 0)
        case "$born" in ''|*[!0-9]*|0) born=$(stat -c %Y "$journal.lock" 2>/dev/null || echo 0) ;; esac
        case "$born" in ''|*[!0-9]*) born=0 ;; esac
        if [ "$born" -eq 0 ] || [ $(( $(date +%s) - born )) -ge 3600 ]; then return 0; fi
    fi
    echo "Moving netaudio's history to brcook-netaudio"
    if [ -d /run/systemd/system ]; then systemctl stop brcook-netaudio.service; fi
    aside=""
    for entry in "$2"/* "$2"/.[!.]*; do
        if [ ! -e "$entry" ] && [ ! -L "$entry" ]; then continue; fi
        name=${entry##*/}
        base=${name%-wal}; base=${base%-shm}; base=${base%-journal}
        if [ -e "$old_history/$base" ] || [ -L "$old_history/$base" ]; then
            if [ -z "$aside" ]; then aside=$(mktemp -d "$2/before-virgil.XXXXXX"); fi
            mv "$entry" "$aside/"
        fi
    done
    cp -a "$old_history/." "$2/"
    chown -R -h brcook-netaudio:brcook-netaudio "$2"
    mv "$old_history" "$old_history.moved"
    if [ -n "$aside" ]; then echo "brcook-netaudio's history from before the move is in $aside"; fi
    if [ -d /run/systemd/system ]; then systemctl start brcook-netaudio.service; fi
}
# Virgil reaches netaudio's socket as a member of its group.
if getent group brcook-netaudio >/dev/null; then
    usermod -a -G brcook-netaudio "$SERVICE_USER"
    move_netaudio_history "$OLD_NETAUDIO_STATE" /var/lib/brcook-netaudio
else
    echo "brcook-netaudio isn't installed. Virgil serves PTP without it, but monitors no Dante devices until it's"
    echo "installed: https://github.com/BRCook/netaudio/releases"
fi

say "Starting virgild"
systemctl enable dante-virgil.service >/dev/null 2>&1
systemctl restart dante-virgil.service


say "Done"
STEP_NAME=""
echo "Virgil is installed, and this Virgil's config is at $CONFIG_DIR/virgil.toml."
if ! grep -q '^ptp_interface' "$CONFIG_DIR/virgil.toml"; then
    cat << MESSAGE

Next, choose the interface that faces the Dante devices:

  virgilctl interfaces
  sudo virgilctl config set ptp_interface <name>
MESSAGE
fi

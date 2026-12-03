"""Each Virgil's TLS certificate, and the TLS contexts built from it.

Every Virgil has a self-signed certificate, made when it's installed.
Members of a group pin each other's certificates: the group port only accepts
connections presenting a member's certificate, and only connects to one.
"""

from __future__ import annotations

import base64
import hashlib
import shutil
import socket
import logging
import ssl
import subprocess
from dataclasses import dataclass
from pathlib import Path

TLS_DIR = Path("/etc/dante-virgil/tls")
log = logging.getLogger("virgil.tls")
VALID_DAYS = 3650


class TlsError(Exception):
    pass


@dataclass(frozen=True)
class Identity:
    cert_path: Path
    key_path: Path

    @property
    def cert_pem(self) -> str:
        return self.cert_path.read_text()


def default_identity(directory: Path = TLS_DIR) -> Identity:
    return Identity(directory / "cert.pem", directory / "key.pem")


def generate(identity: Identity, hostname: str | None = None) -> None:
    """Make a new self-signed certificate and key. Refuses to replace an existing one."""
    if identity.cert_path.exists() or identity.key_path.exists():
        raise TlsError(f"{identity.cert_path.parent} already has a certificate")
    openssl = shutil.which("openssl")
    if openssl is None:
        raise TlsError("openssl isn't installed")
    hostname = hostname or socket.gethostname()
    identity.cert_path.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [
            openssl, "req", "-x509",
            "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-nodes", "-days", str(VALID_DAYS),
            "-subj", f"/CN=Virgil on {hostname}",
            "-addext", f"subjectAltName=DNS:{hostname},DNS:{hostname}.local",
            # Not a CA: a member's certificate can't be used to sign others.
            "-addext", "basicConstraints=critical,CA:FALSE",
            "-addext", "keyUsage=critical,digitalSignature",
            "-addext", "extendedKeyUsage=serverAuth,clientAuth",
            "-keyout", str(identity.key_path),
            "-out", str(identity.cert_path),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise TlsError(f"openssl failed: {result.stderr.strip()}")
    identity.key_path.chmod(0o600)
    identity.cert_path.chmod(0o644)


def fingerprint(cert_pem: str) -> str:
    """The SHA-256 fingerprint of a certificate, as lowercase hex."""
    try:
        der = ssl.PEM_cert_to_DER_cert(cert_pem)
    except ValueError as error:
        raise TlsError("not a PEM certificate") from error
    return hashlib.sha256(der).hexdigest()


def member_cert(cert_pem: str) -> str:
    """A member's certificate, checked and re-encoded: exactly one certificate, which OpenSSL can load. Re-encoded
    from its DER, nothing else in the text (a second certificate, say) rides along into a trust store."""
    if not isinstance(cert_pem, str) or cert_pem.count("-----BEGIN CERTIFICATE-----") != 1:
        raise TlsError("not exactly one certificate")
    start = cert_pem.index("-----BEGIN CERTIFICATE-----")
    end = cert_pem.find("-----END CERTIFICATE-----", start)
    if end < 0:
        raise TlsError("not a certificate")
    try:
        block = cert_pem[start:end + len("-----END CERTIFICATE-----")]
        canonical = ssl.DER_cert_to_PEM_cert(ssl.PEM_cert_to_DER_cert(block))
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=canonical)
    except (ValueError, ssl.SSLError) as error:
        raise TlsError("not a certificate") from error
    return canonical


def _trust(context: ssl.SSLContext, member_certs: list[str]) -> None:
    """Add members' certificates to a context. One that won't load is logged and left out: it mustn't stop the rest."""
    for cert in member_certs:
        try:
            context.load_verify_locations(cadata=cert)
        except (ssl.SSLError, ValueError) as error:
            log.warning("Left out a member's certificate that won't load: %s", error)


def fingerprint_of_der(der: bytes) -> str:
    return hashlib.sha256(der).hexdigest()


def short_code(fingerprint_hex: str) -> str:
    """A short, readable form of a fingerprint, for showing people (e.g. 'K7QF-2MZA-9XWD')."""
    raw = bytes.fromhex(fingerprint_hex)[:8]
    text = base64.b32encode(raw).decode().rstrip("=")[:12]
    return "-".join(text[i : i + 4] for i in range(0, 12, 4))


# OpenSSL's X509_V_FLAG_NO_CHECK_TIME, which Python doesn't name. Members trust each other by pinned certificates,
# and a certificate's validity dates add nothing to a pin. Checked against the local clock, they would stop a Clock
# Box that boots with its clock behind (a flat RTC battery, or no RTC at all) from reaching its group, which is
# where it would get the time from; and every identity certificate would stop working once it expired.
NO_CHECK_TIME = 0x200000


def _base_context(protocol: int) -> ssl.SSLContext:
    context = ssl.SSLContext(protocol)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.verify_flags |= NO_CHECK_TIME
    return context


def pinned_client_context(cadata: str | None = None, cafile: Path | None = None) -> ssl.SSLContext:
    """A client that accepts only the given certificate, without checking its dates (see NO_CHECK_TIME)."""
    context = _base_context(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(cafile=cafile, cadata=cadata)
    return context


def public_server_context(identity: Identity) -> ssl.SSLContext:
    """The public port: an ordinary server certificate, and no client certificate."""
    context = _base_context(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(identity.cert_path, identity.key_path)
    return context


def group_server_context(identity: Identity, member_certs: list[str]) -> ssl.SSLContext:
    """The group port: only clients presenting a member's certificate get in."""
    context = public_server_context(identity)
    context.verify_mode = ssl.CERT_REQUIRED
    _trust(context, member_certs)
    return context


def group_client_context(identity: Identity, member_certs: list[str]) -> ssl.SSLContext:
    """Connecting to a member: present this Virgil's certificate, and only accept a member's.

    Hostnames aren't checked, since Virgils are found by address and addresses
    change. The pinned certificate is what identifies the member.
    """
    context = _base_context(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_cert_chain(identity.cert_path, identity.key_path)
    _trust(context, member_certs)
    return context


# The web certificate: an optional certificate from the person's CA or a
# public one, for the ports people browse to (443, and 8742 for netaudio). The
# identity certificate above stays on the group port and on 8740, where
# members, invites and virgilctl pin it. Importing one doesn't change who a
# Virgil is to its group.

WEB_DIR = "web"
EXPIRY_WARNING_DAYS = 30


def web_identity(directory: Path = TLS_DIR) -> Identity | None:
    folder = directory / WEB_DIR
    identity = Identity(folder / "cert.pem", folder / "key.pem")
    return identity if identity.cert_path.is_file() and identity.key_path.is_file() else None


def check_pair(cert_path: Path, key_path: Path) -> None:
    """That the key belongs to the certificate, and both can be loaded."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        context.load_cert_chain(cert_path, key_path, password=lambda: b"")
    except ssl.SSLError as error:
        reason = str(error)
        if "KEY_VALUES_MISMATCH" in reason or "key values mismatch" in reason.lower():
            raise TlsError("the key doesn't belong to that certificate") from error
        if "bad decrypt" in reason.lower() or "BAD_DECRYPT" in reason:
            raise TlsError("the key is protected by a passphrase; give Virgil an unencrypted key") from error
        raise TlsError(f"couldn't load the certificate and key: {reason}") from error
    except OSError as error:
        raise TlsError(f"couldn't read the certificate or key: {error}") from error


def _name(fields) -> str | None:
    """A certificate subject or issuer's most telling name: its common name, else its organisation."""
    values = {key: value for rdn in fields or () for key, value in rdn}
    return values.get("commonName") or values.get("organizationName")


def inspect(cert_path: Path) -> dict:
    """Who a certificate is for, who issued it, when it's valid, and which names it covers."""
    # Python's standard library has no public way to read a certificate file's details. This is the helper its
    # tests use, unchanged for many versions; the tests here cover it on the Python Virgil is packaged for. If it's
    # ever missing, say so plainly rather than fall over.
    try:
        decoded = ssl._ssl._test_decode_cert(str(cert_path))  # the first certificate in the file
    except AttributeError as error:
        raise TlsError("this version of Python can't read a certificate's details") from error
    except (ssl.SSLError, OSError) as error:
        raise TlsError(f"couldn't read the certificate: {error}") from error
    names = [f"{kind}:{value}" for kind, value in decoded.get("subjectAltName", ())]
    subject, issuer = _name(decoded.get("subject")), _name(decoded.get("issuer"))
    return {
        "subject": subject,
        "issuer": issuer,
        "self_signed": decoded.get("subject") == decoded.get("issuer"),
        "not_before": ssl.cert_time_to_seconds(decoded["notBefore"]),
        "not_after": ssl.cert_time_to_seconds(decoded["notAfter"]),
        "names": names,
    }


def covers(info: dict, name: str) -> bool:
    """Whether a certificate is valid for a host name or address, as a browser judges it."""
    for entry in info["names"]:
        kind, _, value = entry.partition(":")
        if kind == "IP Address" and value.rstrip() == name:
            return True
        if kind == "DNS":
            value = value.lower()
            if value == name.lower():
                return True
            if value.startswith("*.") and "." in name and name.lower().split(".", 1)[1] == value[2:]:
                return True
    return False


def _open_web_folder(directory: Path, create: bool = False) -> int:
    """Open the web certificate's folder, for working inside it without following any symlink.

    `virgilctl tls import-web` and `remove-web` run as root, but the TLS directory belongs to the dante-virgil
    user, who could swap "web", or a file inside it, for a symlink to somewhere else. So neither the TLS
    directory nor "web" is opened if it's a symlink (O_NOFOLLOW), and everything after that is done relative to
    the opened folder (dir_fd), never by a path that could be changed between one step and the next.
    """
    import os

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        parent = os.open(directory, flags)
    except FileNotFoundError:
        raise
    except OSError as error:
        raise TlsError(f"{directory} isn't a plain directory: {error.strerror}") from error
    try:
        if create:
            try:
                os.mkdir(WEB_DIR, 0o755, dir_fd=parent)
            except FileExistsError:
                pass
        try:
            return os.open(WEB_DIR, flags, dir_fd=parent)
        except FileNotFoundError:
            raise
        except OSError as error:
            raise TlsError(f"{directory / WEB_DIR} isn't a plain directory: {error.strerror}") from error
    finally:
        os.close(parent)


def install_web(cert_path: Path, key_path: Path, directory: Path = TLS_DIR, owner: str | None = None) -> Identity:
    """Copy a web certificate and key into place, the key readable only by virgild.

    Each file is written under a new, random name that must not exist yet (O_EXCL), given its permissions and
    owner through the open file itself, and only then renamed into place. The old way wrote to a fixed name
    ("key.new") and then changed that path's owner: with a symlink waiting at that name, root wrote the key over
    whatever it pointed to, and handed that file to the dante-virgil user.
    """
    import os
    import pwd
    import secrets

    user = pwd.getpwnam(owner) if owner is not None else None
    folder = _open_web_folder(directory, create=True)
    try:
        for source, name, mode in ((cert_path, "cert.pem", 0o644), (key_path, "key.pem", 0o600)):
            data = Path(source).read_bytes()
            temporary = f".{name}.{secrets.token_hex(8)}.new"
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                         dir_fd=folder)
            try:
                with os.fdopen(fd, "wb") as f:
                    if user is not None and name == "key.pem":
                        os.fchown(f.fileno(), user.pw_uid, user.pw_gid)
                    os.fchmod(f.fileno(), mode)
                    f.write(data)
                os.replace(temporary, name, src_dir_fd=folder, dst_dir_fd=folder)
            except BaseException:
                try:
                    os.unlink(temporary, dir_fd=folder)
                except FileNotFoundError:
                    pass
                raise
    finally:
        os.close(folder)
    return Identity(directory / WEB_DIR / "cert.pem", directory / WEB_DIR / "key.pem")


def remove_web(directory: Path = TLS_DIR) -> bool:
    import os

    try:
        folder = _open_web_folder(directory)
    except FileNotFoundError:
        return False
    removed = False
    try:
        for name in ("cert.pem", "key.pem"):
            try:
                os.unlink(name, dir_fd=folder)  # removes a symlink itself, never what it points to
                removed = True
            except FileNotFoundError:
                pass
    finally:
        os.close(folder)
    return removed


def web_server_context(identity: Identity, directory: Path = TLS_DIR) -> ssl.SSLContext:
    """For the ports people browse to: the web certificate if there is one, else the identity certificate."""
    return public_server_context(web_identity(directory) or identity)

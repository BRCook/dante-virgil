"""Members trust each other by pinned certificates. A certificate's dates mustn't matter: a Clock Box that boots with
its clock behind has to reach its group to get the time, and identities outlive their ten years."""

import datetime
import socket
import ssl
import threading

import pytest

from virgil import tls

x509 = pytest.importorskip("cryptography.x509")
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402


def _identity(folder, name, starts, ends):
    folder.mkdir(parents=True)
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now + starts).not_valid_after(now + ends)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    pem = cert.public_bytes(serialization.Encoding.PEM)
    (folder / "cert.pem").write_bytes(pem)
    (folder / "key.pem").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                       serialization.NoEncryption()))
    return tls.Identity(folder / "cert.pem", folder / "key.pem"), pem.decode()


def _handshake(server_context, client_context):
    a, b = socket.socketpair()
    outcome = {}

    def serve():
        try:
            server_context.wrap_socket(a, server_side=True).close()
            outcome["server"] = "ok"
        except ssl.SSLError as error:
            outcome["server"] = str(error)

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        client_context.wrap_socket(b).close()
        outcome["client"] = "ok"
    except ssl.SSLError as error:
        outcome["client"] = str(error)
    thread.join()
    return outcome


@pytest.mark.parametrize("starts, ends", [
    (datetime.timedelta(days=1), datetime.timedelta(days=3650)),      # this clock is behind the peer's install
    (datetime.timedelta(days=-4000), datetime.timedelta(days=-350)),  # expired long ago
])
def test_members_connect_whatever_their_certificates_dates(tmp_path, starts, ends):
    a, a_pem = _identity(tmp_path / "a", "Box A", starts, ends)
    b, b_pem = _identity(tmp_path / "b", "Box B", datetime.timedelta(days=-1), datetime.timedelta(days=3650))
    assert _handshake(tls.group_server_context(a, [b_pem]), tls.group_client_context(b, [a_pem])) == \
        {"server": "ok", "client": "ok"}
    assert _handshake(tls.group_server_context(b, [a_pem]), tls.group_client_context(a, [b_pem])) == \
        {"server": "ok", "client": "ok"}
    # check_still_member and virgilctl, which pin a single certificate
    assert _handshake(tls.public_server_context(a), tls.pinned_client_context(cadata=a_pem))["client"] == "ok"


def test_the_pin_still_decides(tmp_path):
    """Ignoring dates mustn't loosen anything else: a certificate that isn't pinned is still refused."""
    a, a_pem = _identity(tmp_path / "a", "Box A", datetime.timedelta(days=-1), datetime.timedelta(days=3650))
    stranger, _ = _identity(tmp_path / "s", "Stranger", datetime.timedelta(days=-1), datetime.timedelta(days=3650))
    outcome = _handshake(tls.public_server_context(stranger), tls.pinned_client_context(cadata=a_pem))
    assert "CERTIFICATE_VERIFY_FAILED" in outcome["client"]

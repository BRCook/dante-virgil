"""A member's certificate must be exactly one real certificate, and one bad entry must never stop virgild."""

import time

import pytest

from tests.test_joining import _request, create_group, make_virgil
from virgil import config as config_file
from virgil import group as groups
from virgil import tls
from virgil.daemon import Daemon
from virgil.group import GroupError, Member
from virgil.joining import JoinError, handle_join
from virgil.membership import parse

# Valid PEM and base64, but not a certificate: what fingerprint() alone used to accept.
GARBAGE = "-----BEGIN CERTIFICATE-----\nQUJDREVGR0hJSktMTU5PUA==\n-----END CERTIFICATE-----\n"


@pytest.fixture
def virgils(tmp_path):
    return {name: make_virgil(tmp_path, name) for name in ("a", "b", "c")}


def test_only_one_real_certificate_is_a_members(virgils):
    b, c = virgils["b"][1].cert_pem, virgils["c"][1].cert_pem
    assert tls.member_cert("some text before it\n" + b) == tls.member_cert(b)  # re-encoded: nothing rides along
    for bad in (GARBAGE, b + c, "", "not a certificate"):
        with pytest.raises(tls.TlsError):
            tls.member_cert(bad)


def test_joining_refuses_garbage_and_bundles(virgils):
    path_a, id_a = virgils["a"]
    create_group(path_a, id_a)
    config_a = config_file.load(path_a)
    config_b, id_b = config_file.load(virgils["b"][0]), virgils["b"][1]
    secret, _ = groups.create_invite(config_a.group, time.time())
    for cert in (GARBAGE, id_b.cert_pem + virgils["c"][1].cert_pem):
        with pytest.raises(JoinError) as error:
            handle_join(config_a, {**_request(config_b, id_b, secret), "cert": cert}, time.time())
        assert error.value.status == 400


def test_member_lists_refuse_garbage_and_bundles(virgils):
    b, c = virgils["b"][1].cert_pem, virgils["c"][1].cert_pem
    for cert in (GARBAGE, b + c):
        with pytest.raises(GroupError):
            parse({"group_id": "f" * 32, "members": {"b" * 32: {"name": "Box B", "cert": cert, "changed": 1.0}},
                   "removed": {}}, "f" * 32)


def test_a_bad_member_in_the_config_doesnt_stop_virgild(virgils):
    path_a, id_a = virgils["a"]
    create_group(path_a, id_a)
    config = config_file.load(path_a)
    config.group.members["b" * 32] = Member("Box B", GARBAGE, 1.0)  # as a 2.0 config could hold
    config_file.save(config, path_a)
    daemon = Daemon(path_a, id_a)  # used to raise ssl.SSLError, on every member, until the config was hand-edited
    assert "b" * 32 not in daemon.config.group.members


def test_a_bad_certificate_reaching_a_context_is_left_out(virgils):
    identity, good = virgils["a"][1], virgils["b"][1].cert_pem
    for context in (tls.group_server_context(identity, [GARBAGE, good]),
                    tls.group_client_context(identity, [GARBAGE, good])):
        assert context.cert_store_stats()["x509"] == 1

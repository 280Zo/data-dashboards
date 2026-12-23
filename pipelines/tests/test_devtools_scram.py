"""The SCRAM-SHA-256 verifier scripts/create-ci-role.sh sends instead of a plaintext password
(Postgres stores a verifier as given; the integration test logs in with the password)."""

import base64
import re

from data_dashboards.devtools import scram


def test_verifier_shape():
    v = scram.scram_verifier("pencil")
    m = re.fullmatch(r"SCRAM-SHA-256\$4096:([A-Za-z0-9+/=]+)\$([A-Za-z0-9+/=]+):([A-Za-z0-9+/=]+)", v)
    assert m
    assert len(base64.b64decode(m.group(1))) == 16
    assert len(base64.b64decode(m.group(2))) == len(base64.b64decode(m.group(3))) == 32


def test_verifier_is_salted():
    assert scram.scram_verifier("pencil") != scram.scram_verifier("pencil")


def test_verifier_is_deterministic_for_a_salt():
    salt = b"0123456789abcdef"
    assert scram.scram_verifier("pencil", salt) == scram.scram_verifier("pencil", salt)
    assert scram.scram_verifier("pencil", salt) != scram.scram_verifier("pencil2", salt)


def test_verifier_has_no_psql_specials():
    # create-ci-role.sh passes it to psql inside single quotes
    assert "'" not in scram.scram_verifier("pencil")

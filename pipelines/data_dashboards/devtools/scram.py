"""A Postgres SCRAM-SHA-256 password verifier (RFC 5802/7677, as Postgres stores it), so
scripts/create-ci-role.sh can send ALTER ROLE ... PASSWORD '<verifier>' and the plaintext never
reaches the server or its logs. Standard library only; reads the password from stdin:

  python3 -m data_dashboards.devtools.scram < secrets/ci_db_password
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import sys

ITERATIONS = 4096


def scram_verifier(password: str, salt: bytes | None = None, iterations: int = ITERATIONS) -> str:
    salt = salt if salt is not None else os.urandom(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


if __name__ == "__main__":
    print(scram_verifier(sys.stdin.read().strip()))

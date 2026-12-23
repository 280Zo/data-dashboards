"""Read credentials from Docker secret files. Never from code, images or logs.

Two separate namespaces: core secrets (database passwords, Superset's) are files directly under
SECRETS_DIR (default /run/secrets, Docker's per-file secrets); source credentials are files
under SOURCE_SECRETS_DIR (default /run/secrets/sources, flat secrets/sources/<name>, one
read-only folder mounted into the code location only). Neither reader ever looks in the other's
folder, so a file planted in one can't stand in for a secret of the other."""

import os
import re
from pathlib import Path

_NAME = re.compile(r"^[a-z0-9_]{1,64}$")


class SecretError(RuntimeError):
    pass


def secrets_dir(env=os.environ) -> Path:
    return Path(env.get("SECRETS_DIR", "/run/secrets"))


def source_secrets_dir(env=os.environ) -> Path:
    return Path(env.get("SOURCE_SECRETS_DIR", "/run/secrets/sources"))


def _read(folder: Path, name: str) -> str:
    if not _NAME.fullmatch(name):
        raise SecretError("invalid secret name")
    try:
        value = (folder / name).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raise SecretError(f"secret '{name}' is not mounted") from None
    except OSError:
        # A folder this process may not enter, or a file it may not read: fail closed.
        raise SecretError(f"secret '{name}' can't be read (check its file mode)") from None
    if not value:
        raise SecretError(f"secret '{name}' is empty")
    return value


def read_secret(name: str) -> str:
    """A core secret, from SECRETS_DIR only."""
    return _read(secrets_dir(), name)


def read_source_secret(name: str) -> str:
    """A source credential (listed under `secrets` in its source.toml), from
    SOURCE_SECRETS_DIR only."""
    return _read(source_secrets_dir(), name)

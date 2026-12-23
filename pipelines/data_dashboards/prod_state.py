"""The production dbt manifest: what scripts/test-changed.sh (dbt state:modified+ --defer) and
scripts/go-live.sh compare a change against. The dbt step saves it after each successful build,
but only when the code that ran is the deployed revision: go-live writes deployed_revision into the
state folder after it brings the services up, so a run from older code (or before the first
go-live) can't overwrite the state with a manifest that doesn't match what's live."""

import json
import os
import shutil
from pathlib import Path

from .framework.settings import env

STATE_DIR = Path(env("DD_STATE_DIR", None, "/opt/app/state"))
_UNKNOWN = {"", "unknown"}


class ProdStateError(Exception):
    pass


def _write_atomically(path: Path, write) -> None:
    tmp = path.with_name(path.name + ".tmp")
    write(tmp)
    os.replace(tmp, path)


def save_prod_state(target_dir: Path, state_dir: Path, version: str) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    manifest = state_dir / "manifest.json"
    _write_atomically(manifest, lambda tmp: shutil.copyfile(Path(target_dir) / "manifest.json", tmp))
    _write_atomically(state_dir / "version", lambda tmp: tmp.write_text(version + "\n"))
    return manifest


def record_prod_state(successful: bool, target_dir: Path, state_dir: Path, revision: str) -> str:
    """Saves the build's manifest when it should be the production state; says why either way."""
    if not successful:
        return "production dbt state not saved: the build failed"
    if revision.strip() in _UNKNOWN:
        return "production dbt state not saved: this image's revision is unknown (built without go-live)"
    deployed_file = state_dir / "deployed_revision"
    if not deployed_file.exists():
        return "production dbt state not saved: no deployed revision yet (run scripts/go-live.sh once)"
    deployed = deployed_file.read_text().strip()
    if deployed != revision.strip():
        return (f"production dbt state not saved: this run's code ({revision.strip()[:12]}) is "
                f"not the deployed revision ({deployed[:12]})")
    save_prod_state(target_dir, state_dir, revision.strip())
    return f"production dbt state saved for revision {revision.strip()[:12]}"


def read_prod_state(state_dir: Path) -> tuple[Path, str]:
    manifest = state_dir / "manifest.json"
    if not manifest.exists():
        raise ProdStateError(f"no production manifest in {state_dir} (a refresh after "
                             "scripts/go-live.sh saves it)")
    try:
        json.loads(manifest.read_text())
    except (OSError, ValueError) as exc:
        raise ProdStateError(f"the production manifest is unreadable ({type(exc).__name__})") from exc
    version_file = state_dir / "version"
    version = version_file.read_text().strip() if version_file.exists() else ""
    if not version:
        raise ProdStateError("the production manifest has no version (saved by older code)")
    return manifest, version

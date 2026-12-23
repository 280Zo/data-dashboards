"""Helpers for scripts/test-changed.sh (runs on the host with python3; standard library only):
the CI schema name, the changed files, which unit and shell tests they need, stale CI schemas,
and the verdict.

  python3 -m data_dashboards.devtools.changed schema-name <revision>
  python3 -m data_dashboards.devtools.changed files [instance dir]
  python3 -m data_dashboards.devtools.changed tests <file>...
  python3 -m data_dashboards.devtools.changed instance-tests <instance dir> <file>...
  python3 -m data_dashboards.devtools.changed shell-tests <file>...
  python3 -m data_dashboards.devtools.changed needs-image <file>...
  python3 -m data_dashboards.devtools.changed verdict <dbt rc> <pytest rc> <publish rc> <overlap 0|1>
"""

from __future__ import annotations

import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
TESTS = REPO / "pipelines" / "tests"
_SCHEMA_TIME = re.compile(r"^ci_(\d{8}t\d{4})_[a-z0-9]+(?:_[a-z_]+)?$")
GUARD_TESTS = ["tests/test_dbt_guards.py", "tests/test_repo_files.py"]
STALE_AFTER = timedelta(hours=24)


def ci_schema_name(now: datetime, revision: str) -> str:
    rev = revision.strip().lower()[:7]
    if not re.fullmatch(r"[0-9a-f]{7}", rev):
        rev = "local"
    return f"ci_{now.strftime('%Y%m%dt%H%M')}_{rev}"


def _status(repo: Path, *pathspec: str) -> list[str]:
    out = subprocess.run(["git", "-C", str(repo), "status", "--porcelain=v1", "-z",
                          "--untracked-files=all", "--", *pathspec],
                         capture_output=True, check=True).stdout
    entries = out.decode().split("\0")
    files, i = [], 0
    while i < len(entries):
        entry = entries[i]
        if len(entry) > 3:
            files.append(entry[3:])
            if entry[0] in "RC":  # a rename's old path follows; skip it
                i += 1
        i += 1
    return files


INSTANCE_PREFIX = "instance:"


def changed_files(repo: Path = REPO, instance: Path | None = None) -> list[str]:
    """Tracked changes against HEAD, staged files, and untracked files that aren't ignored; with
    an instance folder in a Git repo of its own, its changes too, as instance:<path in it>."""
    files = _status(repo)
    if instance is not None and instance.is_dir():
        top = subprocess.run(["git", "-C", str(instance), "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True)
        if top.returncode == 0:
            root = Path(top.stdout.strip()).resolve()
            base = instance.resolve()
            # instance-example (the default) sits in this repo: its changes are listed above.
            if root != repo.resolve() and base.is_relative_to(root):
                for path in _status(root, str(base)):
                    full = (root / path).resolve()
                    if full.is_relative_to(base):
                        files.append(INSTANCE_PREFIX + full.relative_to(base).as_posix())
    return sorted(set(files))


def select_instance_tests(changed: list[str], instance: Path) -> list[str]:
    """The instance's test folders (relative to it) a change needs: an instance source's or
    pack's own tests/ when anything in it changed, and every one when platform code or the root
    dbt project changed (they load the platform). Integration tests stay with the full suite."""
    folders = sorted(p.relative_to(instance).as_posix()
                     for p in instance.glob("*/*/tests") if p.is_dir()
                     and p.parts[-3] in ("sources", "packs"))
    picked: set[str] = set()
    for path in changed:
        if path.startswith(INSTANCE_PREFIX):
            m = re.match(r"(sources|packs)/([^/]+)/", path[len(INSTANCE_PREFIX):])
            if m and f"{m.group(1)}/{m.group(2)}/tests" in folders:
                picked.add(f"{m.group(1)}/{m.group(2)}/tests")
        elif (path.startswith("pipelines/data_dashboards/") and path.endswith(".py")
              and not path.startswith("pipelines/data_dashboards/devtools/")) or is_dbt(path):
            picked.update(folders)
    return sorted(picked)


def _module(path: str) -> str | None:
    m = re.fullmatch(r"pipelines/(data_dashboards/.+)\.py", path)
    return m.group(1).replace("/", ".").removesuffix(".__init__") if m else None


def _imports(text: str, module: str) -> bool:
    if re.search(rf"\b{re.escape(module)}\b", text):
        return True
    parent, _, name = module.rpartition(".")
    return bool(re.search(rf"from {re.escape(parent)} import [^\n]*\b{re.escape(name)}\b", text))


_PACKAGE_DBT = re.compile(r"pipelines/data_dashboards/(sources|packs)/[^/]+/dbt/.+")


def is_dbt(path: str) -> bool:
    """The root dbt project, or a source's or pack's dbt package."""
    return path.startswith("pipelines/dbt/") or bool(_PACKAGE_DBT.fullmatch(path))


def select_tests(changed: list[str], tests_root: Path = TESTS) -> list[str]:
    """Unit test files (paths relative to pipelines/) a change needs; never integration tests,
    which need a database (the full suite runs those)."""
    tests = sorted(p for p in tests_root.glob("test_*.py"))
    picked: set[str] = set()
    for path in changed:
        if re.fullmatch(r"pipelines/tests/test_[^/]+\.py", path):
            picked.add("tests/" + Path(path).name)
        if is_dbt(path) or path in ("compose.yaml", "README.md"):
            picked.update(GUARD_TESTS)
        if path.startswith("superset/toolkit/") or path == "superset/Dockerfile":
            picked.add("tests/test_toolkit.py")
        module = _module(path)
        stem = Path(path).stem
        for test in tests:
            name = "tests/" + test.name
            if module and _imports(test.read_text(), module):
                picked.add(name)
            elif path.startswith("superset/") and path.endswith(".py") and stem in test.stem:
                picked.add(name)
    return sorted(p for p in picked if (tests_root / Path(p).name).exists())


# scripts/test-changed.sh is the runner itself, never a shell test: picking it would run the
# whole check again inside itself.
RUNNER = "scripts/test-changed.sh"


def select_shell_tests(changed: list[str], repo: Path = REPO) -> list[str]:
    picked = set()
    for path in changed:
        m = re.fullmatch(r"scripts/(test-)?([\w.-]+)\.sh", path)
        if m:
            test = f"scripts/test-{m.group(2)}.sh"
            if test != RUNNER and (repo / test).exists():
                picked.add(test)
    return sorted(picked)


def needs_test_image(changed: list[str]) -> bool:
    """The test image bakes the dbt manifest and the dependencies: rebuild it when those change;
    Python code and tests are mounted from the working tree."""
    return any(is_dbt(p) or p in (
        "pipelines/pyproject.toml", "pipelines/uv.lock", "pipelines/Dockerfile") for p in changed)


def stale_ci_schemas(names: list[str], now: datetime) -> list[str]:
    stale = []
    for name in names:
        m = _SCHEMA_TIME.match(name)
        if not m:
            continue
        made = datetime.strptime(m.group(1), "%Y%m%dt%H%M").replace(tzinfo=timezone.utc)
        if now - made > STALE_AFTER:
            stale.append(name)
    return sorted(stale)


def verdict(dbt_rc: int, pytest_rc: int, publish_rc: int, overlapped: bool) -> str:
    if publish_rc != 0:
        return "fail: the publish check found install-specific content"
    if overlapped:
        return "rerun: a refresh ran during the check, so production tables may have been swapped"
    if dbt_rc != 0 or pytest_rc != 0:
        return "fail: " + ", ".join(n for n, rc in (("dbt", dbt_rc), ("unit tests", pytest_rc))
                                    if rc != 0)
    return "pass"


def main(argv: list[str]) -> int:
    command, args = argv[0], argv[1:]
    if command == "schema-name":
        print(ci_schema_name(datetime.now(timezone.utc), args[0] if args else ""))
    elif command == "files":
        print("\n".join(changed_files(REPO, Path(args[0]) if args else None)))
    elif command == "tests":
        print(" ".join(select_tests([a for a in args if not a.startswith(INSTANCE_PREFIX)])))
    elif command == "instance-tests":
        instance = Path(args[0])
        if instance.is_dir():
            print(" ".join(select_instance_tests(args[1:], instance)))
    elif command == "shell-tests":
        print(" ".join(select_shell_tests([a for a in args if not a.startswith(INSTANCE_PREFIX)])))
    elif command == "needs-image":
        # An instance's dbt packages are parsed at run time, not baked into the image.
        return 0 if needs_test_image([a for a in args if not a.startswith(INSTANCE_PREFIX)]) else 1
    elif command == "verdict":
        print(verdict(int(args[0]), int(args[1]), int(args[2]), args[3] == "1"))
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

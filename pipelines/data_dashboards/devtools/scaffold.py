"""A new source in the install's own folder (template P7.3, scripts/new-source): copies
templates/source/ to <instance>/sources/<name>/, with the name and title filled in. The result
runs as it is (it stores two example items) and passes its own tests; fill in fetch() to make it
real. Never overwrites: an existing folder or a name a platform source has is refused.

  python -m data_dashboards.devtools.scaffold <sources folder> <name> [<title>]
"""

import re
import sys
from pathlib import Path

from .. import discovery

TEMPLATE = Path(__file__).resolve().parent / "templates" / "source"
NAME = re.compile(r"[a-z][a-z0-9_]{1,30}")
# A title goes inside TOML strings and Python docstrings: plain printable text only.
TITLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ,.()&:/+-]{0,79}")


class ScaffoldError(Exception):
    pass


def scaffold(name: str, root: Path, title: str | None = None) -> list[Path]:
    """Creates <root>/<name>/ from the template; returns the files written, sorted."""
    if not NAME.fullmatch(name or "") or "__" in name or name.endswith("_"):
        raise ScaffoldError(f"{name!r}: a source name is 2 to 31 lowercase letters, digits and "
                            "single _, starting with a letter")
    taken = {m.name for m in discovery.load_sources([discovery.PLATFORM_ROOT], None)}
    if name in taken:
        raise ScaffoldError(f"{name}: a platform source already has that name")
    title = title if title is not None else name.replace("_", " ").capitalize()
    if not TITLE.fullmatch(title):
        raise ScaffoldError("the title is up to 80 letters, digits, spaces and , . ( ) & : / + -")
    if not root.is_dir() or root.is_symlink():
        raise ScaffoldError(f"{root} isn't a folder (the instance's sources/)")
    target = root / name
    if target.exists() or target.is_symlink():
        raise ScaffoldError(f"{target} already exists; nothing written")
    values = {"@@name@@": name, "@@NAME@@": name.upper(), "@@title@@": title}
    written = []
    for src in sorted(p for p in TEMPLATE.rglob("*") if p.is_file()):
        relative = src.relative_to(TEMPLATE).as_posix().replace("@@name@@", name)
        dest = target / relative.removesuffix(".tmpl")
        text = src.read_text()
        for token, value in values.items():
            text = text.replace(token, value)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text)
        written.append(dest)
    return sorted(written)


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3):
        print(__doc__, file=sys.stderr)
        return 2
    try:
        files = scaffold(argv[1], Path(argv[0]), argv[2] if len(argv) == 3 else None)
    except ScaffoldError as exc:
        print(f"new-source: {exc}", file=sys.stderr)
        return 2
    for path in files:
        print(f"created  {path}")
    print(f"Next: add {argv[1]} to ENABLED_SOURCES in .env, run scripts/sync, and read "
          f"{Path(argv[0]) / argv[1] / 'README.md'}.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

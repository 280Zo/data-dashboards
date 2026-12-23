"""scripts/setup.sh --demo (template P7.3): set .env's ENABLED_SOURCES and ENABLED_PACKS to
demo, and only when they're empty or demo already, so an install's own lists are never
replaced. Other lines are kept as they are; no value is printed.

  python -m data_dashboards.devtools.demo_env <path to .env>
"""

import os
import re
import sys
from pathlib import Path

from .sync import SyncError, parse_env_file

LISTS = ("ENABLED_SOURCES", "ENABLED_PACKS")


class DemoEnvError(Exception):
    pass


def set_demo_lists(text: str) -> str:
    env = parse_env_file(text)
    own = [k for k in LISTS
           if [n.strip() for n in (env.get(k) or "").split(",") if n.strip()] not in ([],
                                                                                    ["demo"])]
    if own:
        raise DemoEnvError(f"{' and '.join(own)} in .env already list this install's own; "
                           "--demo is for a new install (remove those lines to try the demo)")
    for key in LISTS:
        line = re.compile(rf"^(?:export\s+)?{key}=.*$", re.M)
        if line.search(text):
            text = line.sub(f"{key}=demo", text)
        else:
            text = text + ("" if text.endswith("\n") or not text else "\n") + f"{key}=demo\n"
    return text


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    path = Path(argv[0])
    try:
        new = set_demo_lists(path.read_text())
    except (DemoEnvError, SyncError) as exc:
        print(f"setup: {exc}", file=sys.stderr)
        return 2
    # in place, keeping the file's mode; never through a symlink planted in its place
    fd = os.open(path, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW)
    with os.fdopen(fd, "w") as out:
        out.write(new)
    print("set      ENABLED_SOURCES=demo and ENABLED_PACKS=demo in .env")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

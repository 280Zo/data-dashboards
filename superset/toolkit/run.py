"""Build one pack page: python -m toolkit.run <pack>/<page> (inside the Superset container, with
SUPERSET_BUILDER_PASSWORD set). The page module's build() does the work; preview mode comes from
the environment (toolkit.preview build sets it)."""

import sys

from toolkit import packs


def main(argv) -> int:
    if len(argv) != 1:
        print("usage: python -m toolkit.run <pack>/<page>")
        return 2
    try:
        module = packs.page_module(argv[0])
    except packs.PackError as exc:
        print(exc, file=sys.stderr)
        return 2
    rc = module.build()
    return rc if isinstance(rc, int) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

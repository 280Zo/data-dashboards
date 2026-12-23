"""Run a pack's page tests inside the Superset container (template P5), which has no pytest:
every test_* function in the pack's dashboards/tests/test_*.py, called without arguments.

  python -m toolkit.run_tests <pack>                # every page's tests
  python -m toolkit.run_tests <pack>/<page>         # the suites whose file names the page module
  python -m toolkit.run_tests <pack> -k <text>      # tests whose name holds <text>

Prints ok / FAIL per test and exits 1 on any failure. The toolkit's own tests run with pytest
(pipelines/tests/test_toolkit.py).
"""

import argparse
import importlib
import sys
import traceback

from toolkit import packs


def suites(spec: str, pack_list=None) -> list[str]:
    """Module names (dd_pages.<pack>.tests.<file>) of the pack's test files, sorted."""
    pack_name, _, page = spec.partition("/")
    pages = packs.pack_pages(packs.find_pack(pack_name, pack_list))
    if pages is None:
        return []
    folder = packs.dashboards_dir(packs.find_pack(pack_name, pack_list)) / "tests"
    stem = None
    if page:
        stem = getattr(pages, "PAGES", {}).get(page)
        if stem is None:
            raise packs.PackError(f"pack {pack_name} has no page {page}")
    names = []
    for path in sorted(folder.glob("test_*.py")):
        if stem is None or stem in path.stem or stem in path.read_text():
            names.append(f"{packs.PREFIX}.{pack_name}.tests.{path.stem}")
    return names


def run(module_names, pattern=None, out=sys.stdout) -> tuple[int, int]:
    ran = failed = 0
    for name in module_names:
        module = importlib.import_module(name)
        for test in sorted(n for n, f in vars(module).items()
                           if n.startswith("test_") and callable(f)):
            if pattern and pattern not in test:
                continue
            ran += 1
            try:
                getattr(module, test)()
                print(f"ok   {name.rsplit('.', 1)[1]}.{test}", file=out)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"FAIL {name.rsplit('.', 1)[1]}.{test}: {exc}", file=out)
                traceback.print_exc(limit=1, file=out)
    return ran, failed


def main(argv) -> int:
    parser = argparse.ArgumentParser(prog="python -m toolkit.run_tests")
    parser.add_argument("spec", help="<pack> or <pack>/<page>")
    parser.add_argument("-k", dest="pattern")
    args = parser.parse_args(argv)
    try:
        names = suites(args.spec)
    except packs.PackError as exc:
        print(exc, file=sys.stderr)
        return 2
    ran, failed = run(names, args.pattern)
    print(f"{ran - failed} of {ran} tests ok for {args.spec}")
    return 1 if failed or not ran else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

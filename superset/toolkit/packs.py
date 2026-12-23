"""The enabled packs as the toolkit sees them (template P5): read from the packs file scripts/sync
writes (superset-packs.json, mounted at /run/config/packs.json by the generated
compose.override.yaml). No file: no packs, no pack pages; Superset runs as before.

A pack's pages live in its dashboards/ folder: the platform's in the image (/app/packs/<pack>/
dashboards), an instance pack's mounted read-only (/app/instance_packs/<pack>/dashboards). The
folder's __init__.py names its pages, PAGES = {"page": "module"}. A page module has TITLE and build(); PREVIEW = True lets it be built as a preview first.
"""

import importlib
import importlib.util
import json
import os
import re
import sys
import types
from pathlib import Path

PACKS_FILE = os.environ.get("DD_PACKS_FILE", "/run/config/packs.json")
ROOTS = {"platform": Path(os.environ.get("DD_PLATFORM_PACKS", "/app/packs")),
         "instance": Path(os.environ.get("DD_INSTANCE_PACKS", "/app/instance_packs"))}
PREFIX = "dd_pages"
NAME = re.compile(r"[a-z][a-z0-9_]*")


class PackError(ValueError):
    pass


def enabled_packs(path=None) -> list[dict]:
    """The enabled packs from the packs file, or [] when there is none."""
    path = Path(path or PACKS_FILE)
    if not path.is_file():
        return []
    try:
        rows = json.loads(path.read_text())["packs"]
    except (ValueError, KeyError, TypeError) as exc:
        raise PackError(f"{path}: not a packs file ({type(exc).__name__})") from None
    for row in rows:
        if not NAME.fullmatch(str(row.get("name"))) or row.get("root") not in ROOTS:
            raise PackError(f"{path}: bad pack entry {row!r}")
    return rows


def dashboards_dir(pack: dict) -> Path | None:
    folder = ROOTS[pack["root"]] / pack["name"] / "dashboards"
    return folder if pack.get("dashboards") and (folder / "__init__.py").is_file() else None


def _package(name: str, folder: Path | None):
    module = sys.modules.get(name)
    want = [] if folder is None else [str(folder)]
    if module is None or list(getattr(module, "__path__", [None])) != want:
        if folder is None:
            module = types.ModuleType(name)
            module.__path__ = []
        else:
            spec = importlib.util.spec_from_file_location(
                name, folder / "__init__.py", submodule_search_locations=want)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
        sys.modules[name] = module
    return module


def pack_pages(pack: dict):
    """A pack's dashboards package (dd_pages.<pack>), or None without pages."""
    folder = dashboards_dir(pack)
    if folder is None:
        return None
    _package(PREFIX, None)
    return _package(f"{PREFIX}.{pack['name']}", folder)


def find_pack(name: str, packs=None) -> dict:
    packs = enabled_packs() if packs is None else packs
    found = [p for p in packs if p["name"] == name]
    if not found:
        raise PackError(f"pack {name} isn't enabled (ENABLED_PACKS) or has no packs file entry")
    return found[0]


def parse_page(spec: str) -> tuple[str, str]:
    pack, _, page = spec.partition("/")
    if not (NAME.fullmatch(pack) and NAME.fullmatch(page)):
        raise PackError(f"{spec!r}: name a page as <pack>/<page>")
    return pack, page


def page_module(spec: str, packs=None):
    """The module of page <pack>/<page>, from the pack's PAGES."""
    pack_name, page = parse_page(spec)
    pages = pack_pages(find_pack(pack_name, packs))
    stem = getattr(pages, "PAGES", {}).get(page) if pages else None
    if stem is None or not NAME.fullmatch(stem):
        raise PackError(f"pack {pack_name} has no page {page}")
    return importlib.import_module(f"{PREFIX}.{pack_name}.{stem}")


def page_files(spec: str, packs=None) -> list[Path]:
    """The pack's page files (dashboards/*.py, tests excluded), for the preview fingerprint."""
    pack_name, _ = parse_page(spec)
    folder = dashboards_dir(find_pack(pack_name, packs))
    return sorted(folder.glob("*.py")) if folder else []

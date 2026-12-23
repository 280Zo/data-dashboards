"""Color pre-flight (template P5): every series label the enabled packs' pages can draw has a
color in their pack's palette. Run before a build writes anything.

Each page module may list SERIES_LABELS (fixed series names) and COLOR_LABEL_QUERIES (SQL that
returns the data-driven ones); its PALETTE, else its pack's dashboards PALETTE, colors them.
The queries run through the warehouse's stored Superset connection (toolkit.api.DB_NAME, as the
page's builder configured it), in a read-only transaction. Exits 1, naming the labels, when any
has no color.

Runs inside the Superset container, in-process, so it needs no login or password:
  docker compose exec -T superset python -m toolkit.color_preflight
"""

import sys

from toolkit import api, packs
from toolkit.colors import unmapped


def pages(pack_list=None):
    """[(pack/page, module, palette)] for every enabled pack's pages that list labels."""
    out = []
    for pack in packs.enabled_packs() if pack_list is None else pack_list:
        pkg = packs.pack_pages(pack)
        if pkg is None:
            continue
        for page in sorted(getattr(pkg, "PAGES", {})):
            module = packs.page_module(f"{pack['name']}/{page}", pack_list)
            palette = getattr(module, "PALETTE", None) or getattr(pkg, "PALETTE", None)
            if hasattr(module, "SERIES_LABELS") or hasattr(module, "COLOR_LABEL_QUERIES"):
                out.append((f"{pack['name']}/{page}", module, palette))
    return out


def check(found_by_page: dict, palettes: dict) -> tuple[bool, list[str]]:
    """({page: labels}, {page: palette}) -> (all colored, report lines)."""
    lines, ok = [], True
    for page, found in found_by_page.items():
        palette = palettes[page]
        missing = sorted(found) if palette is None else unmapped(found, palette)
        lines.append(f"{page}: {len(found)} labels, {len(missing)} without a color"
                     + (f": {missing}" if missing else "")
                     + ("" if palette is not None else " (no palette)"))
        ok = ok and not missing
    return ok, lines


def main() -> int:
    found_pages = pages()
    if not found_pages:
        print("no pack page lists series labels; nothing to check")
        return 0
    from superset.app import create_app

    app = create_app()
    labels = {}
    with app.app_context():
        from superset import db
        from superset.models.core import Database

        database = db.session.query(Database).filter_by(database_name=api.DB_NAME).one()
        with database.get_sqla_engine() as engine:
            raw = engine.raw_connection()
            try:
                cur = raw.cursor()
                # the first statement of the transaction; nothing here can write
                cur.execute("SET TRANSACTION READ ONLY")
                for page, module, _ in found_pages:
                    found = set(getattr(module, "SERIES_LABELS", ()))
                    for sql in getattr(module, "COLOR_LABEL_QUERIES", ()):
                        cur.execute(sql)  # no parameters, so the % in ILIKE patterns stay
                        found |= {str(r[0]) for r in cur.fetchall() if r[0] is not None}
                    labels[page] = found
            finally:
                raw.rollback()
                raw.close()
    ok, lines = check(labels, {page: palette for page, _, palette in found_pages})
    print("\n".join(lines))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

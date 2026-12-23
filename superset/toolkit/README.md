# Dashboard toolkit

Python an instance pack's page builders import to build Superset pages from code. It runs inside the Superset container, where the image puts it on the import path (`import toolkit`), and it talks to Superset only through its REST API, as the dashboard builder account (`SUPERSET_BUILDER_PASSWORD`).

Pages open only to signed-in accounts. A build grants no role and never makes a page anonymous; the read-only `viewer` login reaches a page through the roles the platform lists on it (README, "Read-only viewer login").

## Public API

Builders may import these; anything whose name starts with `_` is internal.

`toolkit.api`:

- `configure(**values)`: the install's values, set once before building. Keys: `BASE`, `USER`, `DB_NAME` (the warehouse connection's name in Superset), `SCHEMA`, `SCHEME` (the default color scheme), `LEGACY_TITLES` ({current title: old title}, so a renamed page is found), `INK`, `SLATE`, `PALE_BLUE`, `RED` (page chrome colors), `sc` (semantic colors: `INK`, `BAD`, `CAUTION_TEXT`, `GOOD`) and `preview` (preview mode). The defaults are neutral.
- `Api(dry_run=False)`: the REST client (`call`, `find`, `web_session`, and the `requests` session as `s`). `Api(dry_run=True)` signs in to nothing and sends nothing: each request is appended to `.recorded` as `(method, path, json)` and answered with a canned reply, so a builder's payloads can be compared without touching Superset.
- Datasets and charts: `upsert_dataset`, `upsert_chart` (never takes over a chart that sits on another dashboard), `table_columns`, `query`, `to_query_filter`, `simple_filter`, `sql_metric`, `axis_col`, `rison`.
- Dashboards: `find_dashboard`, `current_title`, `published_dashboards` (every published page but previews, for in-text links), `resolve_dash_links`, `warm_cache`, `color_drift`, `add_legend_row`.
- Text and CSS: `render` (the Handlebars subset the pages use), `template_columns`, `text_height`, `band_em_css`, `definitions_css`, `sidebar_chart_ids`, `sidebar_border_css`.
- Constants: `LEGACY_VIZ` (chart types the viewer login can't load, since it has no Explore; never created), `DATASET_CACHE_SECONDS` and `DATA_CACHE_SECONDS` (a week: the cache key carries the refresh generation), `GRID_CHAR_PX`, `CONFIG_KEYS`.

`toolkit.page`:

- `Page(title, allowed_numbers)`: creates or finds a dashboard by title, upserts its datasets and charts, lays them out in rows, writes the page CSS, deletes charts the layout no longer uses, verifies every chart returns data, keeps the published state (a new page starts as a draft; a preview is never published), and warms the data cache. Methods: `dataset`, `rows_of`, `chart`, `story`, `box`, `finish`.
- `PAGE_CACHE_SECONDS`.

`toolkit.packs`: the enabled packs from `/run/config/packs.json` (written by `scripts/sync`, mounted by the generated `compose.override.yaml`; none without it): `enabled_packs`, `page_module("<pack>/<page>")`, `page_files`. A pack's `dashboards/__init__.py` holds `PAGES = {"page": "module"}`; a page module has `TITLE` and `build()`, and `PREVIEW = True` when it may be built as a preview first.

`toolkit.colors`: meaning-based colors. `ROLES` (`good`, `bad`, `caution`, `guard`, `context`, `unknown`, `thin`, `critical`, `high`, `medium`, `low`, `none`, with neutral default colors), `Palette(labels, roles=None, prefixes=())` (a pack's labels by role, its roles' colors, prefixes for live labels; `label_colors`, `color_for`, `colors_for`), `unmapped(labels, palette)`, `assert_colored(labels, palette, page)`, `base_label`. Neutral light and dark themes ship in `toolkit/themes/`.

Commands (inside the Superset container):

- `python -m toolkit.run <pack>/<page>`: build a page.
- `python -m toolkit.preview build|promote|discard <pack>/<page>`, `python -m toolkit.preview check-none` (`DD_PREVIEW=1` is preview mode).
- `python -m toolkit.run_tests <pack>[/<page>] [-k text]`: a pack's page tests.
- `python -m toolkit.color_preflight`: every label the enabled packs' pages can draw has a color (page modules list `SERIES_LABELS` and `COLOR_LABEL_QUERIES`; their `PALETTE`, else the pack's).
- `python -m toolkit.add_theme --light|--dark --name <name> [--set-default-light] <file>`: add a theme to Settings > Themes (`/app/pythonpath/toolkit/themes/light.json` and `dark.json` are neutral).

Who can reach a page is checked by the platform's access gate, `python /app/platform/check_access.py` (README, "The access gate"), not by the toolkit.

## Tests

`superset/toolkit/tests`, plain pytest functions with no Superset needed; `pipelines/tests/test_toolkit.py` runs them in the pipelines test image (`scripts/test-changed.sh` picks it for any change here).

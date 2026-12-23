# Instance folder

Everything specific to one install lives in an instance folder, outside the platform repo. Set `INSTANCE_DIR` in `.env` to its path. Without it, the stack uses this empty example, so a fresh install works.

Copy this folder somewhere of your own (ideally its own private Git repo) and fill it in:

| Path | What it holds | Used by |
|---|---|---|
| `sources/<name>/` | Your own sources, laid out like the platform's (`source.toml`, `assets.py`, an optional `dbt/` package and `migrations/`); see `sources/README.md` | the pipelines container, beside the platform's sources |
| `packs/<name>/` | Your own packs (`pack.toml`, an optional `dbt/` package with its own `seeds/`, `migrations/`, forecast series and dashboards); see `packs/README.md` | the pipelines container and Superset |
| `seeds/asset_map.csv` | Your map from HackerOne asset patterns to services, repos and cloud projects | dbt (the HackerOne package) |
| `seeds/dashboard_markers.csv` | Dated events drawn on trend charts (`marker_date`, `label`, `kind`, `scope`) | dbt (the platform's markers mart) |
| `seeds/news_watch.csv` | Your log of current infosec events (`kind`: `exploited_cve`, `campaign`, `vendor_change`, `program_change`, `regulation`, `other`); drawn as `news` markers, never turned into numbers | dbt (the platform's markers mart) |
| `superset/assets/` | Your exported Superset dashboards (`.zip`), imported on startup | Superset |

Keep the header row of each CSV as it is. The folder is mounted read-only into the containers.

Code in `sources/` and `packs/` runs inside the pipelines container, with its secrets: put only code you trust there. A symlink anywhere inside a source or pack folder is refused.

`.env` and `secrets/` don't belong here or in any repo; they stay in your platform checkout, where Git ignores them.

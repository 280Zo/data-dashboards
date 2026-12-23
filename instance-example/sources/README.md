# Your sources

Each folder here is one source, laid out like the platform's (`pipelines/data_dashboards/sources/<name>/`): a `source.toml` manifest, `assets.py`, and optionally a `dbt/` package and a `migrations/` folder. The folder name must match the manifest's `name`, and no two sources (here or in the platform) may share a name. List the source in `ENABLED_SOURCES` in `.env`, then run `scripts/sync`.

It loads as `dd_instance.sources.<name>`. Import platform helpers by their full name (`from data_dashboards.framework.db import ...`), not with relative imports that climb out of this folder.

**This code runs inside the pipelines container, with that container's secrets and database access. Put only code you trust here.** The folder is mounted read-only, and a symlink anywhere inside a source folder is refused.

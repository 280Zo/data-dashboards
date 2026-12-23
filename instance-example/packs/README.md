# Your packs

Each folder here is one pack, laid out like the platform's (`pipelines/data_dashboards/packs/<name>/`): a `pack.toml` manifest, and optionally a `dbt/` package, a `migrations/` folder, forecast series and `dashboards/`. The folder name must match the manifest's `name`. List the pack in `ENABLED_PACKS` in `.env`, with every source it requires in `ENABLED_SOURCES`, then run `scripts/sync`.

A pack's seeds live in its own dbt package, in `dbt/seeds/` (dbt reads them in place, so an edited seed is picked up by the next refresh). Keep `seed-paths` relative to the package: dbt writes each seed's run output under its target folder by that path, so an absolute path would point it at the seed file itself. Give the package a `.dbtignore` with patterns like `seeds/*[!A-Za-z0-9_.]*` and `seeds/*.*.csv`, so a stray copy in that folder never breaks the build. The instance's top-level `seeds/` folder holds only the seeds platform projects own.

**This code runs inside the pipelines container (and its dashboards inside Superset), with those containers' secrets and database access. Put only code you trust here.** The folder is mounted read-only, and a symlink anywhere inside a pack folder is refused.

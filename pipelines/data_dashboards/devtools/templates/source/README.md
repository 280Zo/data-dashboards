# @@title@@

Made by `scripts/new-source @@name@@`. It already runs: each refresh stores two example items
in `raw_@@name@@.items`, and dbt builds the view `staging.stg_@@name@@__items`.

To make it real:

1. In `assets.py`, replace `fetch()` with calls to the service: return every item it holds
   now, each a dict with a stable `"id"`.
2. If it needs credentials, list their file names in `source.toml` (`secrets`), run
   `scripts/setup.sh` (it creates them empty under `secrets/sources/`), fill them in, and
   check them in `is_configured()`.
3. Add the fields you need to `dbt/models/stg_@@name@@__items.sql`, and models or a pack on
   top of them.
4. Keep `tests/` passing; it runs with the instance's other tests.

It loads while `@@name@@` is in `ENABLED_SOURCES` in `.env`. After editing `source.toml`, run
`scripts/sync`.

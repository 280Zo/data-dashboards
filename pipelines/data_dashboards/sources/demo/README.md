# Demo source: a made-up support desk

Generates data instead of collecting it, so a new install has something to look at before any
real source is turned on. It needs no account, has no secrets and sends nothing anywhere.

**What it makes** (`generate.py`): four teams; tickets (team, priority, channel, category and a
made-up customer); each ticket's events (opened, assigned, first response, resolved, sometimes
reopened and resolved again); and satisfaction survey answers (1 to 5). Volume grows slowly,
dips at weekends and peaks for two weeks every four months. Every name comes from fixed
made-up lists in `generate.py`.

**How it behaves like a real source:** each refresh generates the data as of the start of the
day (UTC) and stores what's new in `raw_demo`, through the same raw store, collection runs and
presence tracking as the others. The same `DEMO_SEED` always gives the same data, and a new day
only adds records: a ticket never changes, its lifecycle is events, and an event or survey
answer appears once its time has passed. A second refresh on the same day stores nothing.

**Settings** (`.env`): `DEMO_SEED` (default 42), `DEMO_MONTHS` (how many months of tickets it
keeps, default 18; an older ticket leaves the generated window but stays in raw history) and
`DEMO_REFRESH_INTERVAL_MINUTES`.

**dbt:** the `demo` package's staging views `stg_demo__teams`, `stg_demo__tickets`,
`stg_demo__ticket_events` and `stg_demo__csat`, one row per stored version.

Turn it off by leaving `demo` out of `ENABLED_SOURCES`; its raw tables stay, unused.

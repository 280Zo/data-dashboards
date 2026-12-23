# Data and dashboards

Data and dashboards collects data from the services a team uses, keeps every version of it in a Postgres warehouse, models it with dbt, and shows it in Superset dashboards. It runs on one machine with Docker Compose: Postgres, Dagster (collection and scheduling), and Superset. It's licensed under Apache-2.0.

**How the parts fit.** A *source* collects one service's data into raw history, storing a record again only when it changes and noting when records appear or disappear. A *pack* adds meaning on top: dbt models, forecasts and dashboard pages. Built in are a demo (made-up support tickets, no account needed), HackerOne, GitHub, and public vulnerability catalogs (CISA KEV, EPSS, CWE, OWASP Top 10, OSV), plus a pipeline health page that every install gets. An install keeps its own sources, packs, seeds and dashboards in a separate *instance folder* (`INSTANCE_DIR`), so this repository holds only what anyone can use. Each source refreshes every four hours by default, and a source without credentials is skipped, never failed.

**Who can see what.** Every page needs a login, and Superset can read only the `marts` schema, through a read-only database login. Credentials live in files under `secrets/`, never in `.env`. Code in your instance folder runs inside the pipelines container with its secrets and database access, so put only code you trust there. [Security notes](#security-notes) has the details, and `SECURITY.md` says how to report a problem.

**Where to start.** [Try it in 10 minutes](#try-it-in-10-minutes) with the demo. Then turn on a built-in source, [add your own](#adding-a-source), or [write a pack](#write-a-pack). [First run](#first-run), [Daily use](#daily-use) and [Common tasks](#common-tasks) cover running an install; [Fast workflow](#fast-workflow) covers changing the code. `CONTRIBUTING.md` explains how to contribute.

## Try it in 10 minutes

The demo needs no account: a made-up support desk (teams, tickets, their events, satisfaction surveys) generated from a seed, with three example pages. With Docker and python3 (3.11 or later):

```fish
git clone <this repository> data-dashboards
cd data-dashboards
scripts/setup.sh --demo
```

- **What it does:** creates `.env` with `ENABLED_SOURCES=demo` and `ENABLED_PACKS=demo` (it refuses a `.env` that already lists its own), generates the internal passwords into `./secrets`, and starts `postgres`, `pipelines`, `dagster-webserver`, `dagster-daemon` and `superset` (never `backup`).
- **Then:** the first refresh makes the data (a few minutes after the images are built). Superset then builds the demo's pages: "Support desk", "Support backlog" and "Support demand", plus "Data pipeline health". Open http://127.0.0.1:8088 and sign in as `admin` with the password in `secrets/superset_admin_password`. New pages are drafts until you publish them, which `admin` can see.
- **Next:** turn on a real source (the sections below), [add your own](#adding-a-source), or [write a pack](#write-a-pack). List them in `ENABLED_SOURCES` and `ENABLED_PACKS`; once the lists name your own, the demo is off.

## Turning on HackerOne

1. In HackerOne, create an organization API token with read access to your programs. Some datasets need the API user's group to have **Program Management** (bounty table, and the audit log, allowed reporters, swag, campaigns and billing, which are off by default), **Report Management** (integrations, off by default) or to be a **Program Member** (hacker invitations, off by default); without them those datasets are recorded `skipped` / `not_entitled` and everything else is still collected.
2. Put the API identifier (not your email) in `secrets/sources/hackerone_api_username` and the token in `secrets/sources/hackerone_api_token`. One line each.
3. Refresh `pipelines.env` and restart the code location: `scripts/sync --env-only && docker compose up -d --force-recreate pipelines`.

The next refresh backfills every program and, by default, these datasets under it: structured scopes, weaknesses, thanks, reporters, CVE requests, bounty table, scope exclusions, triage reviews, activities, reports, the `/reports` listing records, and bounty suggestions for each fetched report. The eleven datasets that are off by default (listed below) are neither backfilled nor read; turn one on and the next refresh backfills it (payment transactions month by month since the program was created). After that, activities and reports pull only changes each refresh; the per-program datasets are read in full each run (raw storage only keeps what changed). It uses 90% of HackerOne's published limits by default (540 reads/min, 270 report pages/min; payment transactions stay at 5 pages/min), so a large backfill can take a while. The limits belong to the token: when installs share one, divide `HACKERONE_RATE_SHARE` (a percent, 1 to 90) between them in each install's `.env`. A bad value skips HackerOne as `invalid_configuration`; the rest of the refresh runs. Until the files are filled in, HackerOne is recorded as `skipped` and refreshes still succeed.

Reports, `/reports` listing records, activities, bounty suggestions, triage reviews and reporters are stored without people's names, bios, locations, websites, profile picture links or emails; users keep their id, reputation and role flags, and only a report's own reporter and each reporters record keep a username. Versions stored before this change was deployed still hold those details, and each such record is stored once more, without them, the next time it's fetched. Free text (report and comment text) can still contain names or @mentions.

One program failing doesn't hold back the others: its error is logged and counted (`failed_programs:<n>` in `ops.collection_runs`), the rest are kept, and the phase is marked failed. Within a program, one report that errors (a 5xx, 400 or timeout) is skipped, counted (`skipped_reports:<n>`) and retried next run; the program fails only if every report, or more than half of 10 or more, failed. Reports are saved every 200, so an interrupted backfill picks up where it stopped. When turned on, payment transactions are read last, at most 12 months per program per run (`HACKERONE_TRANSACTION_MONTHS_PER_RUN`), so their slow backfill spreads over several runs.

Eleven datasets are off by default (`HACKERONE_DISABLED_DATASETS`, empty = these): `billing_balance`, `billing_transactions`, `members`, `audit_log`, `allowed_reporters`, `allowed_reporters_history`, `hacker_invitations`, `swag`, `campaigns`, `integrations` and `common_responses`. They're financial, access and program-administration data that no findings story uses, and several need extra roles. A dataset turned off sends no request, writes no listing (so nothing in it is marked gone), and is recorded as `skipped` / `turned_off`, which never counts as failing. `none` collects everything; any other list replaces the default. An unknown name fails HackerOne with `invalid_configuration`, even before credentials are entered.

If `/me/programs` suddenly returns no programs, HackerOne is recorded `skipped` / `no_programs`, nothing is marked gone, and the refresh shows red (see below).

### Attachments

Attachment files aren't downloaded: reports and activities keep their attachment details (name, type, size, the expiring link) as received, but the files themselves aren't fetched or stored. An opt-in export that fetches them with the report is planned, not built: it would write one archive outside the platform, encrypted with an age passphrase that the person exporting types (or accepts as generated) for each export. The safe downloader it will use (`pipelines/data_dashboards/attachments/download.py`) stays.

## Turning on GitHub

1. Use a GitHub App installed on the org with read-only permissions (Contents, Pull requests, Metadata, Actions, Deployments). If `secrets/sources/` doesn't have the three `github_*` files yet, re-run `./scripts/setup.sh`: it creates them empty (existing files are kept).
2. Put the App ID in `secrets/sources/github_app_id`, the installation ID in `secrets/sources/github_installation_id`, and the app's private key (the whole `.pem` file) in `secrets/sources/github_app_private_key`. In `.env`, set `GITHUB_ORG` to the org's login name; `GITHUB_BACKFILL_MONTHS` (default 12) sets how far back the first pull goes. See `.env.example` for where each value is.
3. Refresh `pipelines.env` and restart the code location: `scripts/sync --env-only && docker compose up -d --force-recreate pipelines`.

Until `GITHUB_ORG` and the three files are filled in, GitHub is recorded as `skipped` / `not_configured`. A bad `GITHUB_ORG`, `GITHUB_BACKFILL_MONTHS`, `GITHUB_COLLECT_MINUTES_PER_RUN` or private key fails GitHub with `invalid_configuration` (the setting is named in the log); the rest of the refresh runs.

**What's collected** (`raw_github`, one phase each in `ops.collection_runs`), with fixed field lists:

- `repositories`: the org's whole listing every refresh (id, name, full name, default branch, archived, disabled, fork, visibility, created, pushed and updated times). Listings are recorded in `observations.presence_events`, so a deleted or transferred-out repository shows as gone. A rename or transfer keeps GitHub's id, so it's a new version of the same repository. If the listing comes back empty when it had repositories before, nothing is marked gone (`skipped` / `no_repositories`).
- `pull_requests`: id, number, repository, state (`open` or `closed`; merged ones are closed with `merged_at`), draft, created/updated/closed/merged times, the merge commit (once merged), base and head branch names and the author's GitHub username (login). No title, body, labels, commits or reviews.
- `commits`: the default branch's commits: sha, repository, author and committer dates, the author's and committer's GitHub usernames (logins), and the number of parents. **Usernames are kept; no commit message, and no author or committer name or email address**: messages carry names and emails (`Co-authored-by`, `Signed-off-by`) and sometimes pasted secrets, and no commit carries hook trailers yet. Archived, disabled and empty repositories, and those not pushed within the window, have no commit pull.

A push isn't a new repository version: a repository's `pushed_at` and `updated_at` are stored as received but left out of the content hash, so only a real change (a rename, archiving, a new default branch) stores a new version. Their latest values are kept in `ops.github_repository_activity` (one row per repository, overwritten on each listing), which `core.github_repositories` reads, and the commit pull reads `pushed_at` from each refresh's listing. A pull request whose only change is `updated_at` (comments, labels) isn't stored again either.

**How a refresh pulls it.** The first pull reads each repository's pull requests back to the window start (newest update first) and its default branch back to the window start; after that a repository's pull requests come from one org-wide search for pull requests updated since the last refresh (a search window with more than GitHub's 1,000 results is split in two until it fits; `search_capped` if even a minute holds more), and its commits are read only when its `pushed_at` moved: the branch head is read (one request) and, if it moved, the commits between the stored head and the new one. When the stored head no longer exists (a force push), the branch is listed again back to the window start (`relisted_after_force_push:<n>`); stored commits are never removed, and nothing claims a commit is gone. The cursors are in `ops.source_cursors` (`pull_requests:search`, `pull_requests:backfill:<repo id>`, `commits:<repo id>`).

**GitHub can't hold up the refresh.** The whole GitHub collection gets `GITHUB_COLLECT_MINUTES_PER_RUN` (default 20, 5 to 150) minutes a refresh. Updates come first (the pull-request search, then commits of repositories already pulled), then the first pull of repositories not pulled yet. The time is checked between repositories and before each further page of a listing, so one large repository can't overrun it either: a listing stopped between pages keeps what it read and its next page number (`ops.source_cursors`, `<cursor>:resume`), and carries on there next refresh. The stop is noted `time_budget_reached` (with `backfill_in_progress` when first pulls remain) on a successful phase, so it never fails the refresh. Each repository commits on its own. The repository listing itself (about a minute) isn't interrupted. GitHub's budget (15,000 requests an hour for the installation, shared by every install using the app) is read from each answer: at 10% left the phase stops cleanly (`budget_reserved`), keeping its cursors, and the next refresh continues. One refresh sends at most 12,000 requests (`request_cap`). Requests are paced at 10 a second, under GitHub's secondary limit. One repository failing is counted (`failed_repositories:<n>`, the phase shows failed) and the others carry on; an empty repository (`empty_repositories:<n>`), one without its default branch (`no_default_branch:<n>`) or one GitHub has blocked (`blocked_repositories:<n>`, a 451 or a 403 that isn't about permissions) is noted and skipped, not failed. A 403 about permissions counts as `denied_repositories:<n>`, or `not_entitled` when it's every repository.

The first pull's size depends on your org: roughly one request per 100 pull requests or commits in the window, plus one per repository. GitHub usually answers in 0.3 to 0.8 seconds, so a large org's first pull can take a few hours of work, spread over refreshes of up to `GITHUB_COLLECT_MINUTES_PER_RUN` each, and a very large repository's commit history is split across refreshes too. Measure your org before the first pull (below) to see its requests and storage. Later refreshes take a few hundred requests (`GITHUB_REFRESH_INTERVAL_MINUTES`, empty = `REFRESH_INTERVAL_MINUTES`).

The models:

- `staging.stg_github__repositories`, `stg_github__pull_requests`, `stg_github__commits`: one row per stored version. Models built on them (repositories, pull-request timing, weekly commits) belong to a pack.

### Measuring the org first

A read-only command measures the org, so its scope can be set from real numbers: `docker compose exec pipelines python -m data_dashboards.sources.github.sizing`.

It prints counts of repositories (next to the number each other source lists now, such as a cloud scanner's, read from the warehouse when it's reachable, otherwise "not available"), default-branch commits and pull requests in the window, a pull-request sample (commits and reviews per pull request), average record sizes, the `core` and `graphql` budgets, and estimated requests and storage for a first pull and per day after, one line per kind of record. It only reads, stores nothing, and prints no record contents; `--show-names` adds repository names. It sends at most 600 HTTP requests in all, counting retries, rate-limit re-sends and token requests; on reaching that it stops and prints the partial numbers. It also stops at 10% of a budget left. A `403` or `429` with `x-ratelimit-remaining: 0` (or a GraphQL `RATE_LIMITED` error with it) waits until GitHub's reset time, which can be up to an hour. A secondary rate limit that names no wait is waited out for 1, 2 and then 4 minutes; a fourth one in a row for the same request ends the run. A query that times out even at 25 per page leaves that part incomplete (named in the output) and the command goes on.

Exit status: `0` complete (parts named as incomplete may still be listed); `1` an error from GitHub, including that fourth secondary limit, naming only the kind of error; `2` a missing or invalid setting, which is named; `3` stopped early by the 600-request cap or a budget's 10% reserve, with the partial numbers printed. It draws on the same hourly budget as the refresh.

## Reference catalogs

Public catalogs that let findings be labeled with weakness type, OWASP category, known exploitation and exploit likelihood from the catalogs themselves, next to what the sources say. They need no credentials. The `reference` job loads them once a day at `REFERENCE_HOUR` (default 3, in `TZ`); if the stack is off then, it runs once when it next comes up. Refresh and reference runs run one at a time: both jobs carry the run tag `dd/warehouse-writer`, which `pipelines/dagster/dagster.yaml` limits to one run, so Dagster's run queue starts them in the order they were requested (runs launched by hand too). Neither sensor skips because the other job is busy, so neither can starve the other; each only avoids requesting a second run of its own job. A long first OSV load can delay a refresh, and a refresh can delay the reference job.

Because of that shared slot, a run left `STARTING`, `STARTED` or `CANCELING` without a live process (after a reboot or a killed container; the run launcher can't tell that its worker is gone) would hold the shared slot, and every later refresh and reference run would wait behind it as `QUEUED`. So each time the `pipelines` container starts, before the code server, `data_dashboards.startup` marks every such run failed with "Run worker lost: code server restarted": with Dagster's default run launcher each run is a subprocess of the code server, so none of them can still be running. It then closes the `ops.collection_runs` rows such runs left at `running` as `failure` with `error_class` `abandoned`, but only rows started before this container start whose run Dagster had already finished before it; rows of the runs it has just failed wait for the next start (see the CLI exception below), and a row whose run Dagster doesn't know is never changed. (With any other run launcher it changes nothing.) The cleanup can't tell where a run executes: a run started with the `dagster` CLI in another container (for example `dagster job execute` in `dagster-daemon`) that is still going when `pipelines` restarts is marked failed too, though it keeps running; avoid restarting `pipelines` during such a run. If that check can't reach Dagster's database, it logs why and the code server starts anyway; Dagster's run monitoring then still ends such a run once `max_runtime_seconds` (24 hours from its start) has passed (by the clock, sleep included; a shorter sleep only pauses a run), and a run stuck `CANCELING` is failed after `cancel_timeout_seconds` (180). A `QUEUED` run is never timed out: `start_timeout_seconds` (180) applies only to runs that are starting, so a queue held up this way waits until the stuck run ends. Its very first run waits until a refresh has finished after the code location loaded, so migrations and the staging columns it reads are in place; after a failed run it tries again the same day once a refresh has finished, but not within 4 hours of the failure, and after two failed runs in a day it waits for the next day's `REFERENCE_HOUR`. It's separate from `refresh` and doesn't rebuild models: the `stg_reference__*` views read the raw tables directly. Launch it from Dagster's Jobs page to load them now.

| Dataset | From | What's kept | How often |
|---|---|---|---|
| `kev` | CISA Known Exploited Vulnerabilities (JSON) | Every entry, as received, one per CVE | Daily; an unchanged file isn't read again |
| `epss` | EPSS daily scores (CSV) | Only CVEs named in the sources' data ("in our data", below); a new version only when the score or percentile moved by at least 0.001, or the model version changed | Daily |
| `cwe` | MITRE CWE (`cwec_latest.xml.zip`) | Weaknesses and categories: name, abstraction, status, description, parent and child ids | Weekly; an unchanged file isn't read again |
| `owasp` | OWASP Top 10 2025, the "Mapped CWEs" section of each category page in the `OWASP/Top10` repository | Each category's CWE ids, its page link and the commit read | Weekly; read only when that folder has a new commit |
| `osv` | OSV, one archive per ecosystem (`REFERENCE_OSV_ECOSYSTEMS`, default npm, Maven, PyPI, Go, NuGet, RubyGems) | A shortened record (id, aliases, dates, withdrawn, summary, severity, CWE ids, package names) for advisories whose id or an alias is in our data | First run and weekly: the whole archive; daily: only advisories changed since |

"In our data" means the CVE and GHSA ids in the staging columns each enabled source names in its `source.toml` (`[[vulnerability_ids]]`: `relation`, `column`, and `separator = ","` for a list; HackerOne names `stg_hackerone__reports.cve_ids`), read once per run. With none at all, EPSS and OSV store nothing and succeed (`empty_interest_set`). EPSS scores CVEs only, so a finding named by a GHSA id gets its score through the CVE alias of its OSV advisory: OSV runs first, and EPSS also scores the CVE aliases of stored advisories whose id or an alias is in our data. An id that newly appears in our data gets its EPSS score with the next daily file: an EPSS file unchanged since the last run isn't read again, so a new id's score can lag a day. OSV's daily read checks advisory ids only (an advisory's aliases are known only once it's fetched), so an advisory is picked up between weekly rescans only if its own id is in our data or already stored; a new GHSA advisory for a CVE already in our data, or an unchanged advisory for an id new to our data, waits for the next weekly archive read.

Each download has a size cap (KEV 20 MB, EPSS and CWE 50 MB, an OSV archive 1 GB); a file over it fails that dataset with `too_large` and stores nothing. A file that isn't in the shape the parser knows (including XML that declares a DOCTYPE or entities, or an OWASP page without its "Mapped CWEs" section, or not exactly ten categories) fails with `format_changed`. Files are kept in a temporary folder inside the container only while they're read. Each dataset is a row in `ops.collection_runs` (source `reference`) and in `marts.source_freshness`; a failed one turns the `reference` run red but never the refresh. `REFERENCE_DATASETS` turns catalogs off (recorded `skipped` / `turned_off`). KEV, CWE and OWASP are read whole, so an entry that leaves them is marked gone in `observations.presence_events`; EPSS and OSV are filtered, so a missing record never means gone.

Without NVD, a CVE gets a catalog CWE only from KEV's `cwes` or from an OSV advisory's CWE ids (mostly GitHub advisories). Otherwise the sources' own data is all there is.

Attribution and licenses. This repository holds only the code that fetches these catalogs, never their data:

- **CWE** is © The MITRE Corporation and used under MITRE's CWE terms of use, which require that any copy reproduce MITRE's copyright designation and the license (the terms of use themselves). CWE is a trademark of The MITRE Corporation. CWE marks its OWASP views as prohibited for mapping vulnerabilities, so the OWASP lists are used only to group CWEs, never to assign one.
- **EPSS** scores come from the Exploit Prediction Scoring System (FIRST's EPSS special interest group). EPSS asks to be credited wherever its scores are shown.
- **CISA KEV** is public (CC0). Don't use CISA or DHS logos with it.
- **OWASP Top 10** content is © the OWASP Foundation under CC BY-SA 4.0; only category titles and their CWE lists are stored, with a link to each page and the commit read, and anything shared from them needs that attribution and license.
- **OSV** records carry the license of each source database (for example CC-BY-4.0, CC0, CC-BY-SA, and CC-BY-NC-ND for some), so OSV data stays in the local warehouse and must not be redistributed from this repository or any copy of it.

## Adding a source

For an install's own source, start with `scripts/new-source <name> ["<Title>"]`. It writes `sources/<name>/` in your instance folder (`INSTANCE_DIR`; it refuses the example folder and never overwrites), from the platform's template: a manifest, an `assets.py` whose `fetch()` returns two example items, a migration for `raw_<name>.items`, a dbt package with `stg_<name>__items`, tests and a README saying what to fill in. It runs and passes its tests as made. Add the name to `ENABLED_SOURCES` and run `scripts/sync`.

Each folder under `pipelines/data_dashboards/sources/` that holds a `source.toml` is a source; nothing else lists them. The manifest gives its name (the folder's name), title, raw schema, pool, schedule, secret file names and settings with their defaults (see `hackerone/source.toml` for an interval source, `reference/source.toml` for a daily one). Its `assets_module` (default `assets`) exposes `ASSETS` and, when it needs credentials, `is_configured()`.
- An `interval` source joins the `refresh` job and has its own `<NAME>_REFRESH_INTERVAL_MINUTES`.
- A `daily` source gets its own job (`schedule.job`), asset group (its name; every one of its assets must be in it) and sensor `<name>_when_due`, which starts the job once a day at `schedule.hour_setting`, as `reference` does.
- A setting that is unset or empty in `.env` takes the manifest default.
- Unknown keys, bad names and duplicate sources stop the code location with a message naming the file.
- `ENABLED_SOURCES` in `.env` (comma-separated) chooses which sources load; empty means the demo alone. `scripts/go-live.sh` refuses to deploy while `ENABLED_SOURCES` or `ENABLED_PACKS` is empty, so an install is never swapped for the demo by accident.

Compose never hands the code location the whole `.env`. `scripts/sync` writes `pipelines.env` (in this folder, next to `.env`; gitignored; generated, don't edit), holding only the source settings and `ENABLED_SOURCES` that `.env` sets, each single-quoted so compose takes it literally. `pipelines` gets it as its `env_file` (required: compose stops without it) and as a read-only mount, and the code location refuses to load if that file holds any other key. `setup.sh`, `go-live.sh` and `test-changed.sh` run `scripts/sync --env-only` first, which writes only `pipelines.env`, so it always matches `.env`. After editing `.env` by hand, run it yourself before recreating `pipelines`. A new source's settings need no line in `compose.yaml`. `.env` holds settings only, never secrets.

Manifests are checked strictly:
- A setting may not use a reserved name: `*_PASSWORD`, `*_TOKEN`, `*_SECRET`, `*_KEY`, `*PROXY*`, `SSL_*`, `REQUESTS_*`, `PYTHON*`, `LD_*`, `*SECRETS_DIR`, `SUPERSET_URL`, `WAREHOUSE_*`, `PG*` or `ENABLED_SOURCES`.
- Titles, help and defaults may not hold control characters (write help on one line; in TOML end a line with `\` to continue it), and a default may not start with `=`.
- A source folder, its `source.toml` and its `migrations` or `dbt_package` folder may not be symlinks, and each must resolve inside its root.
- A secret name may not be a core secret's name (`etl_db_password` and the like), and no two sources may declare the same one.

See the adapter contract in `pipelines/data_dashboards/sources/__init__.py`. List the credential file names under `secrets` in `source.toml` and read them with `framework.secrets.read_source_secret`. After any change to a `source.toml`, run `scripts/sync`: it regenerates `.env.example`'s source sections (between the `# >>> sources` and `# <<< sources` markers, from each manifest's `title` and settings' `help`; the rest of the file is kept) and `scripts/secret-files.txt`, the list `setup.sh` creates (core secrets, then `sources/<name>`, created empty). `scripts/sync --check` writes nothing and exits 1 naming any stale file; the test suite runs the same check for the two tracked files. The two kinds of secret never share a folder: `read_source_secret` reads only `secrets/sources/<name>` (flat, one file per name; mounted read-only into `pipelines` only, at `/run/secrets/sources`), and `read_secret` reads only core secrets directly under `/run/secrets`. A source whose files are missing, empty or unreadable counts as not configured and is skipped.

## Packs

A pack adds meaning on top of sources: dbt models and seeds, forecast series and dashboards. Each folder under `pipelines/data_dashboards/packs/` or the instance's `packs/` with a `pack.toml` is one. The platform has two:
- `pipeline_health`: always on, needs no source; its page shows freshness, refreshes, gaps and source changes.
- `demo`: needs the `demo` source; three example pages on its made-up support desk, and a weekly forecast.

`ENABLED_PACKS` in `.env` (comma-separated) chooses the packs; empty means the `demo` pack when the `demo` source is enabled, else none. The always-on ones load anyway. A pack whose required source isn't enabled is refused at load, and the code location shows `pack <name> needs source <source>; add it to ENABLED_SOURCES`. A platform pack may not require an instance source, and no two sources or packs may declare the same setting. Pack settings work like source settings: `pipelines.env` carries what `.env` sets, `pack.toml` gives the default, and `scripts/sync` writes their section of `.env.example` between `# >>> packs` and `# <<< packs`.

The forecast step runs the series of every enabled pack at the pack's `INTERVAL_LEVEL`; with none, it writes nothing. With only `pipeline_health` enabled, the root project and the source packages still build (a test parses them with no pack package in `packages.yml`). Industry priors (`reference.industry_priors`, a pack's seed) are read only when a `share` series runs.

### Write a pack

Start from the `demo` pack (`pipelines/data_dashboards/packs/demo/`); an install's own goes in its instance folder's `packs/<name>/`:
- **`pack.toml`:** `name` (the folder's), `title`, `requires_sources`, and optionally `dbt_package`, `migrations`, `forecast_series` (`"module:ATTR"`), `dashboards` and `settings`.
- **`dbt/`:** a dbt package whose models read the sources' staging views (`ref('stg_<source>__...')`), with `+schema: marts` for what pages read; `reader`, and so Superset, reads `marts` only.
- **`forecast_series.py`:** a list of `SeriesSpec` (kind `count`, `share`, `hit_probability` or `readiness_only`) and the module's `INTERVAL_LEVEL`. The forecast step writes `marts.forecast_ranges`, `forecast_backtests` and `forecast_readiness`, and a range that fails its own backtest is withheld (`not_reliable`).
- **`dashboards/`:** `__init__.py` maps page names to modules (`PAGES`). Each page module has `TITLE`, `PREVIEW = True`, `SERIES_LABELS`, `COLOR_LABEL_QUERIES` and a `build()` using the toolkit's `Page` (`superset/toolkit/README.md`), and `palette.py` colors every label by meaning.
- **Its tests:** a page's dry run (`toolkit.dryrun.record(page.build)`: every request recorded, nothing sent) compared with a golden file, as in `packs/demo/dashboards/tests/`. Run them with `python -m toolkit.run_tests <pack>` in the Superset container.

Build a page with `python -m toolkit.preview build <pack>/<page>`, check the preview, then `promote` it. A new install without a dashboards bundle builds every enabled pack's pages by itself after its first refresh (`superset/first_start.py`).

## Your own sources and packs

An install keeps its own sources and packs in its instance folder (`INSTANCE_DIR`), in `sources/<name>/` and `packs/<name>/`, laid out like the platform's; see `instance-example/sources/README.md` and `instance-example/packs/README.md`. Compose mounts the folder read-only at `/opt/instance` into `pipelines` (and the `ci` container) only; runs execute there, never in the webserver or the daemon. They load as `dd_instance.sources.<name>` and `dd_instance.packs.<name>`, beside the platform's: a name both hold stops the load, and an enabled name no folder holds says `(is INSTANCE_DIR mounted?)`.

**That code runs with the pipelines container's secrets and database access: put only code you trust there.** A symlink anywhere inside an instance source or pack folder is refused, and so is a symlinked instance folder, `sources/` or `packs/`.

`scripts/sync` writes `pipelines.env` with the instance's settings too, and `scripts/sync --secret-files` lists its sources' secret files for `setup.sh`; the tracked files (`.env.example`, `scripts/secret-files.txt`, `packages.yml`) describe the platform alone. `go-live.sh` notices a change in the instance's `sources/` or `packs/` (a fingerprint saved at each deploy) and recreates the services without a build, applying their migrations. `test-changed.sh` runs the instance's tests in a run of their own.

A pack's pages (its `dashboards/` folder, named in `pack.toml`) are built inside Superset with the dashboard toolkit (`superset/toolkit/README.md`). `scripts/sync --env-only` also writes two gitignored files for that: `superset-packs.json` (the enabled packs, their titles and whether they have pages) and `compose.override.yaml`, which compose loads on every command and which only adds read-only mounts to `superset`: that file, and each enabled instance pack's `dashboards/` folder, nothing else of the instance. It never defines another service (`scripts/sync` refuses an override that defines `backup`), and a hand-written override without its first line is left alone. Without the override Superset starts as before, with no pack pages. The publish check refuses any `sources/<name>/` or `packs/<name>/` folder `scripts/publishable-folders.txt` doesn't declare.

## Stack

| Service | Role | URL |
|---|---|---|
| `postgres` (18.7) | The warehouse (`WAREHOUSE_DB`, default `warehouse`), plus metadata databases for Dagster and Superset | not published |
| `pipelines` | Dagster code location: framework, dlt sources, dbt project | internal |
| `dagster-webserver` | Pipeline UI: runs, freshness, lineage | http://127.0.0.1:3000 |
| `dagster-daemon` | Runs the refresh and reference sensors | internal |
| `superset` (6.1.0) | Dashboards (read-only, `marts` schema only) | http://127.0.0.1:8088 |
| `backup` | Daily `pg_dump` of the warehouse into `./backups` (keeps 14); optionally an `age`-encrypted copy for remote storage (see Common tasks) | n/a |
| (watchdog) | `scripts/watchdog.sh` inside every service except `backup`: restarts a hung service (see Daily use) | n/a |

Every component is open source. Images are pinned by digest, and Python packages are hash-locked (`pipelines/uv.lock`, `superset/requirements.txt`).

## First run

```fish
./scripts/setup.sh              # generates internal passwords into ./secrets (never committed)
docker compose up -d --build postgres pipelines dagster-webserver dagster-daemon superset
docker compose up -d --build backup   # only if you want the hourly encrypted backups
```

Always name the services: a bare `docker compose up` also starts `backup`, which an install may keep stopped on purpose.

Superset login: `admin`, with the password in `secrets/superset_admin_password`.

Handlebars charts need `SUPERSET_ALLOW_UNSAFE_EVAL=true` in `.env` (default `false`), which adds `'unsafe-eval'` to Superset's script policy; see `.env.example` for the risk.

`SUPERSET_BRAND_COLORS` in `.env` (comma-separated `#RRGGBB`, 1 to 12, default empty) adds the color schemes "Brand" and "Brand (single color)" for charts to select; see `.env.example`.

Themes are chosen in Superset, not in `.env`: an admin adds a theme (Ant Design tokens as JSON) under Settings > Themes and sets it as the default light or dark theme there; everyone keeps the light/dark switch. Chart series keep their color scheme in both modes. Upgrading: `SUPERSET_THEME_FILE` and `SUPERSET_DARK_THEME_FILE` were removed. A `.env` that still sets either stops Superset at startup until that line is removed, so add the theme under Settings > Themes first.

The dashboard's what-if sidebar controls need `SUPERSET_ENABLE_TEMPLATE_PROCESSING=true` in `.env` (default `false`), which turns on Jinja in Superset's SQL; see `.env.example` for the risk.

`SUPERSET_CHART_DATA_RATE_LIMIT` in `.env` (default `200 per second`) is the rate limit for signed-in users' chart-data requests; Superset's own 50 per second for all requests shows "429 Too Many Requests" on some charts of a large dashboard. Other requests, including login, keep Superset's limits; see `.env.example`.

`SUPERSET_WORKERS` (default 4) is checked against `POSTGRES_MAX_CONNECTIONS` (default 150) when Superset starts. Each worker runs 10 threads and can hold up to 20 connections: its metadata pool (5, growing to 10) and one warehouse query per thread (Superset opens a new connection per query and closes it after). Superset refuses to start, naming the value to set, unless `SUPERSET_WORKERS` × 20 + 40 for the pipelines + 3 reserved for superusers fits in `POSTGRES_MAX_CONNECTIONS`, so no worker count can use up Postgres's connection slots ("remaining connection slots are reserved"). 150 allows 5 workers (4 need 123, 5 need 143); 8 workers need 203, so `POSTGRES_MAX_CONNECTIONS=210`. The 40 is an allowance, not a limit Postgres enforces. It comes from sampling `pg_stat_activity` every 2 seconds while a full refresh ran and two dashboards loaded every minute: the pipelines' side peaked at 24 connections (etl 20, dagster 2, postgres 2) and Superset's at 27 (superset 22, reader 5). The 40 leaves room for a second concurrent job.

Chart results are cached in files on the `superset_data_cache` volume, which every Superset worker shares. It is mounted into the `superset` container only, at `/app/superset_data_cache`, owned by the `superset` user with mode `0700`; never mount it into another container, since it holds query results from the warehouse. Each refresh starts a new data generation, and results are stored per generation, so a chart never shows data from before the latest refresh. Older generations' folders are deleted about two minutes after the last write to them, and each generation keeps at most 2,000 files. After the generation is written, the refresh's `platform/dashboard_warmup` step requests every chart of every published dashboard (never a " (preview)" one), with each page's default filters, using the saved queries from the instance's exported dashboards. It signs in as its own bot, never as a person's account.
  - **The bot:** `warmup_bot`, set up by `superset/analyst_access.py` at Superset's start. Its role, `Warm-up` (`DD_WARMUP_ROLE`), may only read platform dashboards and charts (`can_read` on Dashboard and Chart, `can_dashboard`) and the datasets behind them. It has no SQL Lab, no write, no Gamma or `sql_lab` role, and can't change a password. Its role is listed on every platform dashboard.
  - **Password:** the `superset_warmup_password` secret (`scripts/setup.sh` generates it; only Superset and the pipelines service mount it). It's read from the file, sent only in the sign-in request body, and held in memory with the token; never logged. Signed-in work stops a minute before the token expires.
  - **Shared keys:** this instance has no row-level security and no per-user caching. Jinja macros such as `filter_values`, `url_param`, `get_filters` and `get_time_filter` vary per request, not per user. So a chart's cache key is the same for every reader, and what the bot warms is what signed-in people get. If a dataset in the bundle uses a per-user macro (`current_user*`, `current_username`), nothing is warmed.
  - **No account:** without the secret (or if it's unreadable), or when Superset refuses the sign-in, nothing is warmed; the run is `failed` and its detail says why (`signed-in: not warmed (...)`).

It then repeats a sample of 5 and counts how many come back from the cache (`is_cached`). This makes a refresh up to about 12 minutes longer (a 20-second wait for the workers to see the new generation, then at most 10 minutes of requests and their timeouts). The step never fails a refresh. Each run's outcome is a row in `ops.dashboard_warmup_runs`: `success` only when every chart answered and every sampled repeat was a cache hit; `uncached` when the charts answered but no repeat was a hit; also `partial`, `failed` (also when the bot is missing or opens no dashboard) and `no_bundle`. Rows from before template P5.R may say `not_public`, which no run writes now.

**Shared analyst account.** `analyst` (`DD_ANALYST_USER`) is one login for the team that works with the data, with its password in `secrets/superset_analyst_password` (made by `scripts/setup.sh`; Superset never prints or logs it). To read it, from the repo folder (fish): `cat secrets/superset_analyst_password; echo`. Being shared, it leaves no per-person trail; Superset logs everything under the one name.
- **What it can do:** read every dashboard, chart and dataset, which means the `marts` schema (the Postgres login `reader` can read nothing else, by design: `ops`, raw, staging and core stay hidden); create and edit its own charts and dashboards; save SQL Lab results as its own datasets; and run SQL in SQL Lab on its own connection, "Warehouse (analyst SQL)" (the warehouse connection's label, `DD_WAREHOUSE_LABEL`, plus " (analyst SQL)"). That connection logs in as `reader`, with no DML, CTAS, CVAS or file upload, a 120-second statement timeout and read-only transactions. Jinja in SQL is on for everyone when `SUPERSET_ENABLE_TEMPLATE_PROCESSING=true`; it still runs as `reader`.
- **What it can't do:** change, delete or take ownership of anything `admin` or the dashboard builder owns (Superset's ownership checks). A request guard (`superset_config.py`, rules in `analyst_access.py`) also refuses, for any signed-in account but the platform's:
  - putting a chart on a dashboard it doesn't own (Superset only checks view access there);
  - imports (`/api/v1/{dashboard,chart,dataset,assets,saved_query,database}/import/`);
  - dataset duplicates;
  - SQL Lab or new datasets on the dashboards' connection;
  - any SQL but one plain `SELECT` (no `SET`, `RESET`, `BEGIN`, `set_config()` or blocked functions, which saved datasets would otherwise skip);
  - changes to its own password or profile.

  Each start, the sync also takes any chart the platform accounts don't own off the platform's dashboards, and logs mixed ownership.
- **Database login and timeouts:** the analyst's connection logs in as `reader`, the same login as the dashboards (`marts` only, no writes). It sets a 120-second `statement_timeout` and read-only transactions on its own sessions, which the analyst can't change: SQL Lab takes only one plain `SELECT`. `reader` itself has a `statement_timeout` of `READER_STATEMENT_TIMEOUT` (default `60s`), set by `postgres/init/02-reader-timeout.sh`. A new data volume runs that script by itself; an existing install runs it once: `docker compose exec -T -e WAREHOUSE_DB=<database> postgres bash /docker-entrypoint-initdb.d/02-reader-timeout.sh`.
- **Password and sessions:** an empty `superset_analyst_password` deactivates the account at the next start. Changing the password (replace the file, restart) doesn't end sessions already signed in: their cookies and tokens stay valid until they expire. To end them sooner, deactivate the account (empty the file and restart), or change `superset_secret_key`, which signs everyone out.
- **Jinja:** for a template on a dataset of your own that takes request values, use the allow-list-and-cast pattern: `{% set grain = url_param('grain') if url_param('grain') in ['week', 'month'] else 'week' %}` for words, and `{{ url_param('days') | int }}` for numbers. Never paste a value into SQL as it arrives.
- **How it's kept:** the account, its role (`Gamma` + `sql_lab` + `Analyst`, from `DD_ANALYST_ROLE`, the last granting the analyst connection and each warehouse dataset by name) and the connection are set on every Superset start by `superset/analyst_access.py sync`, after the dashboard import. A dataset the build scripts add is granted at the next start. To change the password, replace the secret file and restart Superset. With no secret, there's no account.
- **Risk:** its work lives only in Superset's metadata database. While backups are stopped, nothing else keeps a copy of it, and the dashboard export deliberately leaves it out.

**Read-only viewer login.** `viewer` is a login for people who should only read the dashboards, such as auditors. Its password is in `secrets/superset_viewer_password` (made by `scripts/setup.sh`; Superset never prints or logs it). To read it, from the repo folder (fish): `cat secrets/superset_viewer_password; echo`. An empty or unreadable file deactivates the account at the next start.
- **What it can do:** open every published platform dashboard and see its charts. Its role, `Viewer`, is 19 of Gamma's read permissions, listed one by one in `superset/viewer_access.py`, so a Superset upgrade that adds to Gamma adds nothing to it. It follows Superset's own view-only pattern: a copy of Gamma without the write and Explore permissions (Superset documentation, Security Configurations, ["A view-only dashboard role"](https://github.com/apache/superset/blob/master/docs/admin_docs/security/security.mdx#a-view-only-dashboard-role)). It holds no dataset or database access of its own: Superset's `DASHBOARD_RBAC` (always on) opens a published dashboard, with its charts' data, to the roles the dashboard lists, and the sync lists `Viewer` on every platform dashboard.
- **What it can't do:** SQL Lab, Explore, edits, CSV or Excel downloads, dashboard and chart exports, samples and drill to detail, the dataset and database lists, or changing its own password or profile. It may save a dashboard's filter state (a key the page's address points to) and the browser's event log; neither changes any data.
- **Accepted, Superset's own behavior:** through the chart-data API the viewer can ask a dashboard's own datasets for other columns, metrics or SQL expressions than its charts show, and for raw rows (`samples`, `drill_detail`) or a chart's SQL (`query`); `/api/v1/dashboard/<id>/datasets` shows those datasets' SQL. All of it stays within the datasets behind the dashboards it can open.
- **How it's kept:** `superset/viewer_access.py sync` sets the role, the account and the dashboards' role lists on every Superset start, after the dashboard import.

**No anonymous access.** Nothing opens without a login. Anonymous visitors get Superset's default Public role, which holds no permission, and `superset_config.py` sets neither `AUTH_ROLE_PUBLIC` nor `PUBLIC_ROLE_LIKE`. `docker compose exec -T superset python /app/platform/viewer_access.py check-public` exits 1 if the Public role holds anything, a dashboard lists it, or embedded dashboards (guest tokens) are on.

**The access gate.** `scripts/go-live.sh` ends with `superset/check_access.py`, run in the Superset container: logged out, the APIs answer 401 and a dashboard sends to the login page; as `viewer`, every published dashboard and its chart data load, and everything under "What it can't do" is refused; every dashboard lists the viewer, warm-up and analyst roles. It prints one line per check and `<ok> of <total> checks as expected`, naming any failure. Run it alone with `docker compose exec -T superset python /app/platform/check_access.py`.
- **XML functions:** PostgreSQL's `query_to_xml` and the `table_`, `schema_`, `database_` and `cursor_to_xml` families run any query, or read any table, as the caller, so a chart's own SQL expression on the `reader` login could read every `marts` table. `postgres/init/03-revoke-xml-functions.sh` takes them from every login but the superuser (nothing here uses them). A new data volume runs it by itself; an existing install runs it once, when its owner decides: `docker compose exec -T -e WAREHOUSE_DB=<database> postgres bash /docker-entrypoint-initdb.d/03-revoke-xml-functions.sh`. Until then the gate fails on one named check, `XML functions still callable`.

**Names.** Every name the stack gives a thing others refer to is a setting with a neutral default (`.env.example`, "Names"): the compose project (`COMPOSE_PROJECT_NAME`, default `data-dashboards`), the warehouse database (`WAREHOUSE_DB`, `warehouse`), the Dagster code location (`DAGSTER_LOCATION_NAME`, `data_dashboards`), the root dbt project (`DBT_PROJECT_NAME`, `data_dashboards`; dbt's node ids carry it), and in Superset the warehouse connection's label (`DD_WAREHOUSE_LABEL`, `Warehouse`), the analyst account and role (`DD_ANALYST_USER` and `DD_ANALYST_ROLE`: `analyst`, `Analyst`), the warm-up bot's role (`DD_WARMUP_ROLE`, `Warm-up`) and the admin's display name (`DD_ADMIN_NAME`, `Admin`). A new install leaves them unset. An install made before they were settings must set each to the name it already has, before it deploys a version with these settings, or it would start under new names: new, empty Docker volumes, Dagster schedules and sensors without their state, new Superset accounts and roles beside the old ones. The image's revision comes from `DD_REVISION`; run tags are `dd/job`, `dd/warehouse-writer`, `dd/sources`, `dd/dbt_unknown_seeds` and `dd/deploy`.

## Daily use

```fish
docker compose up -d postgres pipelines dagster-webserver dagster-daemon superset   # start; a refresh runs within about a minute if data is over four hours old
docker compose stop      # stop; data stays in the pgdata volume
```

Each source is collected on startup when its last collection is older than its interval, then every interval while the stack is up: `REFRESH_INTERVAL_MINUTES` (default 240) for all, or `<SOURCE>_REFRESH_INTERVAL_MINUTES` (such as `GITHUB_REFRESH_INTERVAL_MINUTES`) for one source. A refresh collects only the sources that are due, then rebuilds every model. To refresh everything now, launch the `refresh` job from Dagster's Jobs page. There's no catch-up of missed refreshes, because a single refresh resumes from stored cursors. Run the stack at least every couple of days: some sources purge resolved findings within days, so a longer gap can lose those fixes. Each time the host is off, that stretch shows up in `marts.coverage_gaps`; a single source that stops collecting shows up in `marts.source_coverage_gaps`. A `degraded` refresh (models rebuilt, a source failed) counts as fresh, so it doesn't trigger extra refreshes.

The code location runs as one `dagster api grpc` process. (`dagster code-server start` ran the code in a worker that shut itself down after 30 seconds without a heartbeat, which a laptop suspend causes, and never restarted it. The container still reported healthy while every sensor and run failed.) If the process dies, the container exits and Docker's restart policy starts it again. Its healthcheck (`python -m data_dashboards.healthcheck`) asks the code location to list its definitions, so `docker compose ps` shows `pipelines` unhealthy whenever the code can't be served. A code server that stops answering is restarted by the watchdog (below); one that answers with a definitions error isn't, because a restart wouldn't fix it. A bad setting (for example `REFRESH_INTERVAL_MINUTES=abc`) keeps `pipelines` up but unhealthy: a running Dagster UI shows the error, but on a fresh start the webserver and daemon wait for a healthy `pipelines` and don't start, so read the error with `docker compose logs pipelines`. The `refresh_overdue` sensor fails its tick (red on Dagster's Automation page) when no refresh has succeeded for more than twice the shortest refresh interval, counted from when the code location loaded. A refresh in flight that started within that time keeps it green; a degraded refresh doesn't count as a success. Its command and healthcheck use modules inside the image, so after pulling a new version, always rebuild: `docker compose up -d --build postgres pipelines dagster-webserver dagster-daemon superset` (and `backup` if you run it).

Docker restarts a container whose process exits, never one that is only unhealthy. So `postgres`, `superset`, `pipelines`, `dagster-webserver` and `dagster-daemon` run under `scripts/watchdog.sh` (mounted read-only), between Docker's `init` (tini) and the service. It runs the service as its child and checks it on a timer; after several failed checks in a row it stops the service (and kills it if it doesn't stop, as a frozen process doesn't), then exits, and `restart: unless-stopped` starts the container again. It needs no Docker socket and no extra container. `docker compose stop` still stops a service for good. `WATCHDOG_ENABLED=false` in `.env` runs every service directly.

| Service | Check | Restarted after |
|---|---|---|
| `postgres` | `pg_isready` on the local socket; "rejecting connections" (crash recovery after a restart) counts as alive | 10 failed checks, 30 s apart, from 5 minutes after start; stopped with SIGINT (fast shutdown), killed after 60 s |
| `superset` | `/health` answers | 10 failed checks, 30 s apart, from 10 minutes after start (first start upgrades its database and imports dashboards) |
| `pipelines` | `python -m data_dashboards.healthcheck --alive`: the code server answers at all | 5 failed checks, 60 s apart (each up to 30 s), from 2 minutes after start |
| `dagster-webserver` | `/server_info` answers (also its Docker healthcheck) | 5 failed checks, 60 s apart, from 2 minutes after start |
| `dagster-daemon` | `dagster-daemon liveness-check`: every daemon wrote a heartbeat in the last 30 minutes (Dagster's default) | 5 failed checks, 60 s apart, from 3 minutes after start, so about 35 minutes after the daemon froze |
| `backup` | none: a shell loop; a dump (or its export's encryption) that takes over `BACKUP_TIMEOUT_MINUTES` (120) is ended and retried next hour | n/a |

What a restart costs, and its limits:

- Restarting `pipelines` ends every run in progress (each run is a child of the code server); on start they're marked "Run worker lost: code server restarted". A GitHub backfill resumes from its last saved page on the next refresh.
- Restarting `postgres` is an abrupt stop: Postgres recovers from its write-ahead log, but runs writing at that moment fail.
- Superset re-imports the exported dashboards from the instance folder on every start, so a restart rolls back dashboard edits not yet exported. Export after every edit (see Common tasks).
- `pg_isready` answers normally when Postgres is out of connection slots, so that never restarts it; a Postgres stuck shutting down reports "rejecting connections" and isn't restarted either.
- A lasting outside cause (a full disk, say) restarts a service every few minutes. Each restart logs `watchdog:` lines (`docker compose logs <service>`) and raises the container's `RestartCount` (`docker inspect -f '{{.RestartCount}}' <container>`); set `WATCHDOG_ENABLED=false` to stop it.

Settings (refresh interval, failure retry delay, backups kept, ports) are in `.env`.

Dashboard settings:

- `seeds/dashboard_markers.csv` in the instance folder: dated events shown on the trend charts (`marker_date`, `label`, `kind` one of `process_change`, `epss_model`, `data`, and `scope`: `all` for every chart, or a scope a pack's charts name), so a step in a line can be read against what changed.
- `seeds/news_watch.csv` in the instance folder: a log of current infosec events that may move a forecast (`event_date`, `headline` in your own words, `publisher`, `source_url`, `kind` one of `exploited_cve`, `campaign`, `vendor_change`, `program_change`, `regulation`, `other`, `affects_series`, `expected_direction` `up`/`down`/`unclear`, `reviewer`, `reviewed_date`). Events are drawn as `news` markers on the trend charts (`marts.dashboard_markers`) and listed in `marts.news_watch` (without link or reviewer); they never change a number.

A pack's own settings and seeds are described with the pack.

Forecasts: after dbt, the asset `platform/forecasts` (`pipelines/data_dashboards/forecast/`) runs every enabled pack's forecast series and rewrites `marts.forecast_ranges` (next period's range per series, never a single number; null with a status when the series isn't ready, has too few events, or its backtest caught clearly too few past periods), `marts.forecast_backtests` and `marts.forecast_readiness`. Counts use a Poisson rate with a Jeffreys-style Gamma prior (a negative binomial forecast); shares a Beta interval. No cost or dollar forecast is made.

## Fast workflow

Two scripts shorten the loop from a change to a checked deploy. The full suite (a throwaway Postgres, a full `dbt build`, the integration tests, every unit test and the publish check) stays the gate before you save a round.

**One-time setup:** create the CI role in the running warehouse, with postgres up. Re-running is safe.

```fish
scripts/create-ci-role.sh
```

- **Password:** generated into `secrets/ci_db_password` and never shown. Postgres gets only a SCRAM-SHA-256 verifier, computed by the script and sent on stdin, so the plaintext never reaches the server, its logs or a command line. dbt reads it as `DBT_ENV_SECRET_CI_DB_PASSWORD`, which it scrubs from its logs.
- **Schemas:** `ci_builder` has no `CREATE` on the database. Its `ci_*` schemas come from `ci_admin.create_schema()` and go back through `ci_admin.drop_schema()`: superuser-owned `SECURITY DEFINER` functions with a pinned `search_path` that accept only `ci_<lower case, digits, _>` names. The `ci` dbt target calls them instead of `create schema`.
- **Grants:** an event trigger (pinned `search_path`, qualified operators) refuses any schema DDL, `GRANT` or `ALTER DEFAULT PRIVILEGES` that `ci_builder` runs itself, so its objects never reach `reader` or `PUBLIC`. The CI sweep also fails loudly if `reader` can use any `ci_*` schema.
- **`$user` schemas:** empty superuser-owned schemas `postgres`, `etl`, `reader`, `dagster` and `superset` exist with no grants. A role without `USAGE` skips its `$user` schema, so production is unchanged, and no one can create such a schema later.
- **Reads:** `ci_builder` reads every schema `etl` owns: the warehouse, including raw payloads and `ops` (no migration defines a credential, token or key column; `ops.source_cursors` holds pagination positions). It has a 15-minute statement timeout and at most 4 connections.
- **Network:** the script creates the internal `ci` network and connects the running postgres to it without a restart; compose attaches postgres by itself the next time it's recreated. The `ci` container runs only on that network, with no capabilities, a read-only root filesystem and a tmpfs `/tmp`.

**Test what changed:** `scripts/test-changed.sh [denylist-file]` runs against the running stack and never starts or restarts a service.
- **dbt:** dbt's Slim CI, `dbt build --select state:modified+ --defer --state <production manifest>`, with the `ci` target. The changed models and all their children are built into `ci_<id>_*` schemas; unchanged parents are read from production. The schemas are dropped afterwards, and any older than a day are swept. The `ci` target refuses any schema that isn't `ci_<id>`, and the CI tools refuse to run as any role that can write production.
- **Tests:** the unit test files that import a changed module (a changed dbt file adds the dbt and repo guards), the shell tests of changed scripts, then the publish check, always.
- **Verdict:** `pass`, `fail`, or `rerun` when a refresh ran during the check (allowed, but production tables may have been swapped meanwhile).
- **Production manifest:** saved by each successful refresh's dbt step into the `dbt_state` volume, but only when the code that ran is the deployed revision (`data_dashboards/prod_state.py`). Without one, the script says so; run the full suite instead.

**Go live:** `scripts/go-live.sh [--assets k1,k2] [--no-refresh] [--expect-public N] [--dry-run]` deploys the committed code: the working tree must be clean, so commit first. It stops if a refresh is running.
- **Selection:** before anything is built, it works out the refresh: every dbt model changed against the saved production manifest plus all its children (`state:modified+`), nothing else. A change outside dbt (a Python asset) needs its assets named with `--assets`. More than 40 models is refused.
- **Deploy:** it builds the pipelines image only when its code changed (tagged with the git revision), then runs `docker compose up -d --wait --no-deps pipelines dagster-webserver dagster-daemon`. It never touches backup or any other service.
- **Refresh:** ONE refresh run of exactly those assets, plus the dashboard data generation and the warm-up. It's never a full refresh and never a source pull. It stops before the refresh if a refresh saved new production state since the selection.
- **Report:** the run, its asset checks, and the dbt tests Dagster logs as observations (multi-parent singular tests; a failing one still fails the run). Then the warm-up (read as `etl` inside the pipelines container, never as the Postgres superuser), the access gate (`superset/check_access.py`; any failed check fails the go-live and is named), and the host port.
- **Heavy queue:** set `HEAVY_QUEUE` to a command prefix to queue the heavy steps (image builds, test containers) on a busy machine.

**Baseline for larger changes:** `PYTHONPATH=pipelines python3 -m data_dashboards.devtools.baseline snapshot --label L --out FILE` records, read-only:
- the row count of every `raw_*` table and of nine key marts;
- the asset keys with their last materialization times;
- the repository, job, sensor and schedule names and states;
- Superset's dashboard ids, slugs and published flags (no titles).

`compare FILE [--pre FILE]` prints `OK` or one line per problem: a raw table shrank or went missing, a key mart's count differs from the pre-snapshot, an asset key or instigator was added, removed or changed state, a dashboard's slug or published flag changed, or a source was last collected earlier than before. Warehouse reads run as `etl` in a read-only transaction and only ever send `SELECT`. The snapshot describes one install, so keep it in the instance repo, not here.

**Typical times on a laptop (wall clock), against about 15 minutes for the full suite:**
- **`go-live.sh`:** about 100 s for one targeted refresh: image build 3 s (layers cached), `up --wait` 18 s, the refresh run 62 s, then the access gate. the rest under 2 s. The refresh run and the restart dominate.
- **`test-changed.sh` with nothing changed:** 9 s (dbt 7 s, publish check 2 s).
- **One mart changed:** 43 s. Test image rebuild 14 s (a dbt file changed), dbt 8 s, the related unit tests 19 s, publish check 2 s. The unit tests and the image rebuild dominate.

## Common tasks

Run the unit tests (the repo is mounted read-only so the checks on `compose.yaml` and `scripts/` run too; without it they're skipped):

```fish
docker build --target test -t data-dashboards/pipelines:test pipelines
docker run --rm --tmpfs /tmp:rw,exec,size=1g -v $PWD:/repo:ro -e REPO_ROOT=/repo data-dashboards/pipelines:test
```

`--tmpfs /tmp` keeps the tests' throwaway Dagster instances (SQLite with an fsync per event) in memory. Without it, the tests that run a Dagster step take minutes each and can stall the host's disk.

Integration tests and dbt unit tests need a scratch database. Never point them at the warehouse; the integration tests run only on a database whose name ends in `_test`.

Always start from a freshly created `warehouse_test`: the integration tests use fixed run IDs. The network below is the compose project's (`<project>_default`; `data-dashboards_default` unless `COMPOSE_PROJECT_NAME` is set).

Each model and seed sets its own statement timeout (`dbt_statement_timeout` in `pipelines/dbt/dbt_project.yml`, 15 minutes), but dbt runs no hooks for data tests. The refresh's dbt step therefore also gives every dbt connection the same value as a session timeout through `PGOPTIONS` (dbt-postgres has no profile setting for connection options); a dbt run by hand, like the one below, passes it itself.

```fish
docker compose exec postgres createdb -U postgres -O etl warehouse_test
docker compose exec postgres psql -U postgres -d warehouse_test -c "SET ROLE etl; CREATE SCHEMA ops; CREATE SCHEMA observations; CREATE SCHEMA reference; CREATE SCHEMA staging; CREATE SCHEMA core; CREATE SCHEMA correlation; CREATE SCHEMA marts;"
docker run --rm --network data-dashboards_default -e WAREHOUSE_DB=warehouse_test \
    -e PGOPTIONS='-c statement_timeout=15min' \
    -v $PWD/secrets/etl_db_password:/run/secrets/etl_db_password:ro data-dashboards/pipelines:test \
    sh -c 'pytest -q -m integration tests/integration && cd dbt && ETL_DB_PASSWORD=$(cat /run/secrets/etl_db_password) dbt build --profiles-dir .'
docker compose exec postgres dropdb -U postgres warehouse_test
```

Export dashboards into your instance folder (`INSTANCE_DIR`, see `instance-example/README.md`); they're re-imported on startup. The folder is mounted read-only, so export inside the container and copy the file out. The export takes only dashboards owned by `admin` and the dashboard builder alone, never the analyst's, then checks the file and deletes it if any dashboard, chart or dataset in it has another owner (the startup import runs as `admin` and would overwrite and co-own whatever the file holds):

```fish
docker compose exec superset python /app/platform/analyst_access.py export --file /tmp/dashboards.zip
docker compose cp superset:/tmp/dashboards.zip $INSTANCE_DIR/superset/assets/dashboards.zip
```

To check a file already in the instance folder: `docker compose exec superset python /app/platform/analyst_access.py check-bundle --file /app/assets/dashboards.zip`.

Superset's dashboard export leaves out annotation layers (a chart's shaded bands and event lines) and charts not placed on a dashboard (for example a table that only feeds annotations), so the startup import doesn't recreate them. On a fresh install, after the first startup, run the instance's dashboard build script once (it creates or updates everything by name, so running it again is safe); see that script for how to run it.

Keep every seed CSV in the instance folder's `seeds/`, even with only their header row; without one, dbt can't build the models that use it, and the refresh shows red. The folder is mounted whole, so an edited CSV is picked up on the next refresh.

Running `dbt seed --full-refresh` by hand drops and recreates the seed tables with `CASCADE`, so it also drops the staging views that read them; for example, `asset_map` takes `staging.stg_hackerone__report_signals` with it. They come back with the next refresh, or run `dbt build` right after. A refresh never drops a seed in advance: it runs its normal `dbt build` first, so a failure leaves every view with its last data. Only if that build fails on a seed whose CSV header names other columns than its table has (compared in `information_schema`; a platform version added a column, say) does it reload that seed with `dbt seed --full-refresh` and straight away run `dbt build --select <seed>+`, which recreates the views the drop removed (dagster-dbt adds the run's own selection to that `--select`, so this rebuild may run more models than those; each model's result is reported to Dagster once, the first build's if it had one); a warning in the run log names the seed and those models. If the reload or that rebuild fails, the step fails and its warning names the models that may now be missing (views) or out of date (tables) until a refresh succeeds (the models `dbt ls --select <seed>+ --resource-type model` lists). A run that builds only some models (a partial materialization) never reloads, and says so. Any other failure fails the step as before.

Adding a seed: put its CSV in the instance folder's `seeds/` first, then deploy the platform version that adds it. Each refresh's dbt step compares the folder with the seeds the deployed image knows:

- A CSV the image doesn't know yet is skipped (not loaded), and the run says so: a warning in its log and the run tag `dd/dbt_unknown_seeds` naming the files. Everything else builds as usual. A file whose name isn't letters, digits and `_` (a copy such as `x (copy).csv`, `asset_map-old.csv`) is never read by dbt (`pipelines/dbt/.dbtignore`) and is named in the same warning and tag. Dotfiles (such as macOS `._asset_map.csv`) and files ending `.draft.csv` are ignored without a warning, and never count as the seed itself.
- A seed the image knows but the folder lacks fails the dbt step with a message naming the file; the dashboard keeps the tables from the last good build until you add it.

Restore a backup into a scratch database to check it:

```fish
docker compose cp backups/<file>.dump postgres:/tmp/restore.dump
docker compose exec postgres createdb -U postgres restore_check
docker compose exec postgres pg_restore -U postgres -d restore_check --no-owner /tmp/restore.dump
```

To replace the live database, stop `pipelines`, `dagster-*` and `superset`. Then drop and recreate the warehouse database (`WAREHOUSE_DB`, owner `etl`) and restore into it.

### Encrypted export for remote copies

Losing the private key file `$HOME/.config/data-dashboards-backup/age-key.txt` makes every export unreadable. It has no passphrase and exists only on the host that made it, so keep that disk encrypted and keep a copy of the key somewhere safe and separate from the exports: if the host is lost with the only key, the remote copies can't be decrypted.

The `./backups` dumps are unencrypted and stay on the host. With `BACKUP_EXPORT_DIR` set, the `backup` service also encrypts a new dump every `BACKUP_EXPORT_EVERY_DAYS` (default 7) with [age](https://age-encryption.org) to a public key, and writes `<database>-<time>.dump.age` plus `<database>-<time>.dump.age.sha256` into that folder (the database is `WAREHOUSE_DB`), keeping the newest `BACKUP_EXPORT_KEEP` (default 2) pairs. You upload them by hand to remote storage of your choosing. Each file is a full copy of the warehouse, HackerOne report text and vulnerability details included, so pick storage that's allowed to hold that. The container only holds the public key, so nothing in the running stack can decrypt an export. A wrong setting (a recipient that isn't an `age1...` key, a missing or unwritable folder) logs one `backup export skipped:` line and writes nothing; the daily dump still runs. Check with `docker compose logs backup`.

1. One-time key, after `docker compose build backup`:

   ```fish
   mkdir -p $HOME/.config/data-dashboards-backup; chmod 700 $HOME/.config/data-dashboards-backup
   docker compose run --rm --no-deps -v $HOME/.config/data-dashboards-backup:/k --entrypoint age-keygen backup -o /k/age-key.txt
   chmod 600 $HOME/.config/data-dashboards-backup/age-key.txt
   ```

   The second command prints `Public key: age1...`; that public key goes in `.env`. The container runs as `HOST_UID`, so you own the file. Never copy the key file into this repo or the instance folder.
2. Create the export folder yourself (Docker would create a missing one as root, and the export would then be skipped as not writable), and set both values in `.env`, then restart the service:

   ```fish
   mkdir -p $HOME/data-dashboards-exports
   # .env: BACKUP_EXPORT_DIR=/home/<you>/data-dashboards-exports (absolute path)
   #       BACKUP_EXPORT_RECIPIENT=age1...
   docker compose up -d backup
   ```

   The export is written after the next daily dump. To get one sooner, set `BACKUP_EXPORT_EVERY_DAYS=0` and delete the newest dump in `./backups` (or wait for the next one), then put the setting back.
3. Upload both files of the newest pair by hand.
4. Restore from a copy downloaded back from the remote storage:
   1. Create `./restore` first (`mkdir -p restore`; it's gitignored). The container runs as `HOST_UID`, and a folder Docker creates belongs to root.
   2. Put the downloaded `.age` and `.sha256` in it, and check them there: `cd restore; sha256sum -c <file>.dump.age.sha256; cd ..`
   3. Decrypt:

      ```fish
      docker compose run --rm --no-deps -v $HOME/.config/data-dashboards-backup:/k:ro -v (pwd)/restore:/r --entrypoint age backup -d -i /k/age-key.txt -o /r/warehouse.dump /r/<file>.dump.age
      ```

      This runs `age -d` inside the backup image, so the host needs no `age` of its own.
   4. Follow the scratch-database restore steps above, with `restore/warehouse.dump` in place of `backups/<file>.dump`.
   5. Afterwards drop `restore_check`, and delete `restore/warehouse.dump` (it's unencrypted) and `/tmp/restore.dump` in the postgres container (`docker compose exec postgres rm /tmp/restore.dump`).

Re-lock Python dependencies after editing `pipelines/pyproject.toml`. This takes `uv` from its pinned image, so nothing gets installed on the host:

```fish
set cid (docker create ghcr.io/astral-sh/uv:0.13.6); docker cp $cid:/uv /tmp/uv; docker rm $cid
docker run --rm -u (id -u):(id -g) -e HOME=/tmp -v /tmp/uv:/usr/local/bin/uv:ro \
    -v $PWD/pipelines:/src -w /src python:3.13.13-slim-trixie uv lock
```

## Layout

```
compose.yaml
postgres/init/            roles, databases, schemas (runs once, on a new volume)
pipelines/
  data_dashboards/
    attachments/          safe downloader for the planned HackerOne export
    framework/            secrets, rate limiter, HTTP client, raw store, presence log, run records
    migrations/           core migrations (ops, observations and the core marts tables)
    sources/<name>/migrations/  each source's own migrations (its raw schema)
    sources/<name>/dbt/   each source's dbt package: its raw source and stg_<name>__* models
    packs/<name>/         a platform pack (pipeline_health); an install's own packs live
                          in its instance folder
    sources/hackerone/    client (pagination, rate budgets, pinned host), collector, Dagster asset
    sources/github/       GitHub App client, read-only sizing command, collector, Dagster asset
    sources/reference/    public catalogs (KEV, EPSS, CWE, OWASP 2025, OSV): capped
                          downloader, one parser per catalog, collector, Dagster asset
    definitions.py        Dagster assets, refresh and reference jobs, sensors
  dbt/                    root dbt project: the platform's own marts (source health, refresh history,
                          dashboard markers), shared macros, packages.yml (generated)
  tests/                  unit tests
superset/                 image, config, bootstrap
instance-example/         empty instance folder: sources, packs, seeds and exported
                          dashboards for one install
backup/                   backup image: the pinned postgres image plus Debian's age
scripts/                  setup.sh, backup-loop.sh, watchdog.sh, check-publishable.sh,
                          test-check-publishable.sh, test-backup-export.sh
```

## Warehouse schemas

| Schema | Contents |
|---|---|
| `raw_<source>` | Every distinct payload as received, append-only (insert-only on content hash); `raw_hackerone.attachment_files` is kept but unused (attachments aren't downloaded); `raw_reference` holds the reference catalogs |
| `observations` | Scope listings and the presence change log (appeared, changed, disappeared) |
| `ops` | Refresh runs, per-source collection runs, schema drift, migrations |
| `reference` | Seeds: the root project's `dashboard_markers` and `news_watch`, HackerOne's `asset_map`, and the enabled packs' seeds |
| `staging` | Each source's `stg_<source>__*` views |
| `core`, `correlation`, ... | A pack's dbt models |
| `marts` | Dashboard-ready tables; the only schema Superset can read |

## Migrations

Each folder holds `NNNN_<name>_<what>.sql` files, applied once each, in this order: the core folder (`pipelines/data_dashboards/migrations/`), then each enabled source's `migrations` folder (named in its `source.toml`), platform sources before instance ones, then by name. `warehouse_schema` applies them under an advisory lock in one transaction and lists the applied stems in its metadata; `ops.schema_migrations` records each stem. Stems are unique across all folders: a duplicate stops the step and names both files.

Each folder starts with a `0000_<name>_baseline.sql` that creates its tables' current end state. The 19 shared-folder migrations it replaces are gone from the tree (they're in git history), and its manifest's `[replaces]` table (the core's `CORE_REPLACES` in `discovery.py`) names them. When all the stems a baseline replaces are already in `ops.schema_migrations`, the baseline is recorded without running, and the metadata shows it as `<stem> (recorded)`: an existing install changes nothing. On a fresh database it runs. When only some are applied, nothing runs and the step fails, naming the missing ones; update such an install to the last version with the shared folder first, so the chain is complete, then to this one.

`pipelines/tests/integration/test_baseline_schema.py` builds a scratch database from the baselines and compares its tables, columns, defaults, constraints, indexes and sequences with `pipelines/tests/golden/schema_public.txt`, described from a database built through the old chain (`python3 -m data_dashboards.devtools.schema_diff describe public --db <db>`, catalog reads only). An install describes its own sources' tables with `schema_diff describe custom --schemas S1,S2 --only S.TABLE,...` and checks them in its own tests. `schema_diff dump-diff DB_A DB_B SCHEMA...` compares two databases' normalized `pg_dump --schema-only` output, for example one migrated through the old chain and one from the baselines.

A new migration goes into the folder that owns the tables, with the next number there.

## dbt packages

The root dbt project (`pipelines/dbt`, named `data_dashboards`, or `DBT_PROJECT_NAME` when an install keeps its own; the image build sets it) holds only the platform's own marts (`source_freshness`, `source_collection_daily`, `source_api_changes_daily`, `source_coverage_gaps`, `platform_refresh_history`, `mart_dashboard_markers`), the shared macros and the generic tests, and names no source. Everything else is a local package listed in `pipelines/dbt/packages.yml`, which `scripts/sync` writes from the source manifests (`dbt_package`) and the packs:
- each source's `sources/<name>/dbt`: the `raw_<name>` source (and any of its own `ops` tables), its `stg_<name>__*` views in `staging`, their unit tests and any macros only it uses;
- each pack's `packs/<name>/dbt`: its models, macros, data and unit tests, seed definitions and vars.

An instance source's or pack's package isn't in the image: when one is enabled, the code location's start rewrites `packages.yml` for the enabled packages and runs `dbt deps` and `dbt parse` before the code server loads (`data_dashboards.startup`); a failure is served as the code location's error.

`dbt deps` links them (no download): the image build runs it before `dbt parse`, and `test-changed.sh` and `go-live.sh` run it in the `ci` container. Root macros (`dbt_statement_timeout`, `generate_schema_name`, the `json_*` helpers) resolve unqualified from every package; a package's own macros don't resolve from another package. Asset keys stay `[schema, name]` whatever package a model is in (`PinnedKeyTranslator`); `pipelines/tests/golden/asset_keys.txt` guards them.

Seeds: the three files of the install's flat `INSTANCE_DIR/seeds` folder that platform projects own are mounted on their own: `dashboard_markers.csv` and `news_watch.csv` over the root project's (its `dashboard_markers` mart reads both) and `asset_map.csv` over the HackerOne package's (its staging reads it). An instance pack keeps its own seeds in its dbt package's `seeds/` folder (see `instance-example/packs/README.md`). The dbt step checks each package's folder against that package's seeds: a new identifier-named CSV is skipped and named in the run tag as `package/file`, a file another package owns isn't reported, and a known seed missing from the folder stops the step naming `INSTANCE_DIR/seeds/<file>`. Each package has a `.dbtignore` for strays. A new identifier-named CSV already there when the code location starts with an instance package becomes a seed (the start parses dbt again).

## Security notes

- All published ports bind to `127.0.0.1`.
- `secrets/` is mode 700. The files inside are 644 so the container users can read them. `secrets/sources/` (source credentials) is 711: the `pipelines` container mounts that folder and runs as another uid, so it may open the files by name but not list them. Other accounts on the host still can't get past `secrets/`.
- Source credentials live flat in `secrets/sources/<name>` (one file per name, no per-source folders). Upgrading from the older layout (`secrets/hackerone_api_token` and so on): re-run `./scripts/setup.sh` before you recreate `pipelines`. It copies each existing source credential into `secrets/sources/` (`cp -p`; it never overwrites one there) and says the old copy should go. Compose no longer mounts the old copies, and nothing reads them. Once the sources show configured, `./scripts/setup.sh --migrate` deletes each old copy whose `secrets/sources/` copy has the same SHA-256 and names any that differ. It never prints a value.
- `setup.sh` and `scripts/sync` need `python3` 3.11 or later on the host.
- `pipelines.env` holds this install's source settings (an org name, a tenant URL), not secrets. It is 644 because the `pipelines` container, another uid, reads its mounted copy.
- Each service has its own database role. Superset's role can only `SELECT` from `marts`.
- Dagster telemetry and dbt usage stats are turned off.

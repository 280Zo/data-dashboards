# Contributing

Thanks for helping. This page covers how the code is laid out, how to check a change, and one rule that matters more than the others.

## The rule: no install's data in the platform

This repository is the shared platform. An install keeps its own sources, packs, seeds, exported dashboards and settings in its own instance folder (`INSTANCE_DIR`), in a separate repository. Nothing from a real install belongs in a commit here: no names of organizations, people, apps or repositories, no measured figures, no data, not in code, docs, test fixtures or commit messages.

Before you open a pull request, run the publish check. It fails on files that belong to an install, now or anywhere in history:

```fish
scripts/check-publishable.sh --history-folders
```

If you keep a private denylist (one owner-specific string per line), pass it as the last argument. Keep that file out of this repository.

## Public or instance root

- **The platform root** (`pipelines/data_dashboards/sources/` and `packs/`) is for sources and packs anyone can use: public services, generic pages, the demo.
- **The instance root** (`sources/` and `packs/` in your instance folder) is for everything that belongs to one install. Code there runs inside the pipelines container with its secrets and database access, so it must be trusted code.

A new source starts from the template:

```fish
scripts/new-source <name> "<Title>"
```

It writes a working skeleton into your instance folder, with tests and a README that says what to fill in. For a pack, start from `pipelines/data_dashboards/packs/demo/` (README: Write a pack).

## Checking a change

- **Lint:** `ruff check` with the repository's `ruff.toml` (CI pins the version).
- **Unit tests:** build the test image and run the suite in it (README: Common tasks). The toolkit's tests and every platform pack's page tests run with it.
- **Against a running stack:** `scripts/test-changed.sh` builds only the changed dbt models into throwaway CI schemas, runs the tests that cover the changed files, and runs the publish check. It never starts or restarts a service.
- **Script tests:** `scripts/test-*.sh` run without a stack (docker is stubbed).
- **Generated files:** after editing a `source.toml` or `pack.toml`, run `scripts/sync` and commit what it changes; CI runs `scripts/sync --check`.
- **The demo, end to end:** `scripts/demo-smoke.sh` runs it as its own compose project and removes everything afterwards.

A change to a page's code changes its dry-run golden file (`dashboards/tests/golden/`). Regenerate it with `UPDATE_GOLDEN=1` and review the diff: it shows exactly what Superset will receive.

## Pull requests

Keep a pull request to one change, with tests. Describe what changes for someone running an install, especially anything that renames, migrates or deletes. Security issues go through the private channel in `SECURITY.md`, never a pull request.

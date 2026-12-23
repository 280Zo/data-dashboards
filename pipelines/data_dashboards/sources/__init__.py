"""Source adapters (HackerOne, GitHub, ...) register their Dagster assets here.

Contract for every adapter (design doc §9.3):
- Fetch through framework.http.ApiClient with a TokenBucket sized well under the vendor limit.
- Store every payload with framework.raw_store (raw_<source> schema, insert-only by content hash).
- Record each scope listing with framework.presence.record_listing, marking it complete only when
  every page was read without error.
- Wrap each dataset in framework.runs.collection_run so ops.collection_runs shows its health.
- Declare `pool=f"source_{name}"` on its assets so only one request stream per source runs at once.
- Depend on the platform tables published by `warehouse_schema` (e.g. ["ops", "collection_runs"]).
"""

import os

from .. import discovery

# Every source is found by its source.toml (discovery). Empty or missing settings get their
# manifest defaults before any source module is imported.
_MANIFESTS = discovery.sources()
# The settings compose handed this container (pipelines.env, mounted read-only) may be only
# source settings and ENABLED_SOURCES; anything else stops the code location here. Checked
# against every platform manifest, since pipelines.env is generated from all of them.
discovery.check_env_file(discovery.all_manifests(discovery._instance_base()))
# The enabled packs' settings (EPSS_PRIORITY_THRESHOLD, ...) get their defaults too; dbt, which
# runs in this process's environment, reads them.
discovery.apply_setting_defaults(os.environ, [*_MANIFESTS, *discovery.packs()])
_LOADED = {m.name: discovery.import_assets(m) for m in _MANIFESTS}
_INTERVAL = [m.name for m in _MANIFESTS if m.schedule.kind == "interval"]

# Sources collected by the refresh job: their assets, by the name used in their
# <NAME>_REFRESH_INTERVAL_MINUTES setting, and whether their credentials are filled in now.
ASSETS: list = [a for name in _INTERVAL for a in _LOADED[name][0]]
ASSETS_BY_SOURCE: dict[str, list] = {name: _LOADED[name][0] for name in _INTERVAL}
CONFIGURED: dict = {name: _LOADED[name][1] for name in _INTERVAL}
# Sources with a daily schedule, each collected by its own job.
DAILY_ASSETS_BY_SOURCE: dict[str, list] = {m.name: _LOADED[m.name][0] for m in _MANIFESTS
                                           if m.schedule.kind == "daily"}

"""dbt asset keys pinned to the shape the live install has always had (template plan, Task 3.1).

Dagster keys run history, sensor state and asset checks by asset key, so a key must never change
when a model moves into another dbt package (P3: one package per source, one per pack) or
when dagster-dbt changes its default. The rule, written out here instead of inherited:
- a node with `meta.dagster.asset_key` keeps that key;
- a source is [source name, table name];
- a versioned model is [alias];
- any other node is [its configured schema, its name], or [its name] without one.
The package name is never part of a key.
"""

from collections.abc import Mapping
from typing import Any

import dagster as dg
from dagster_dbt import DagsterDbtTranslator


class PinnedKeyTranslator(DagsterDbtTranslator):
    def get_asset_key(self, dbt_resource_props: Mapping[str, Any]) -> dg.AssetKey:
        config = dbt_resource_props.get("config") or {}
        meta = config.get("meta") or dbt_resource_props.get("meta") or {}
        pinned = (meta.get("dagster") or {}).get("asset_key")
        if pinned:
            return dg.AssetKey(pinned)
        if dbt_resource_props["resource_type"] == "source":
            return dg.AssetKey([dbt_resource_props["source_name"], dbt_resource_props["name"]])
        if dbt_resource_props.get("version"):
            return dg.AssetKey([dbt_resource_props["alias"]])
        schema = config.get("schema")
        name = dbt_resource_props["name"]
        return dg.AssetKey([schema, name] if schema is not None else [name])

"""PinnedKeyTranslator (template plan, Task 3.1): dbt asset keys never depend on the package a node
lives in, so moving models into per-source and pack packages (P3) keeps every key, and with it
Dagster's history and sensor state."""

import json
from pathlib import Path

import dagster as dg
import pytest

from data_dashboards.dbt_translator import PinnedKeyTranslator

MANIFEST = Path(__file__).resolve().parent.parent / "dbt" / "target" / "manifest.json"


def _model(package, schema="staging", name="stg_hackerone__reports", **extra):
    return {"resource_type": "model", "package_name": package, "name": name,
            "unique_id": f"model.{package}.{name}", "fqn": [package, "staging", name],
            "config": {"schema": schema, "meta": {}}, "meta": {}, **extra}


def _source(package):
    return {"resource_type": "source", "package_name": package, "source_name": "raw_hackerone",
            "name": "reports", "unique_id": f"source.{package}.raw_hackerone.reports",
            "fqn": [package, "raw_hackerone", "reports"], "config": {"meta": {}}, "meta": {}}


def test_model_key_ignores_package():
    t = PinnedKeyTranslator()
    assert (t.get_asset_key(_model("legacy")) == t.get_asset_key(_model("hackerone"))
            == dg.AssetKey(["staging", "stg_hackerone__reports"]))


def test_source_key_ignores_package():
    t = PinnedKeyTranslator()
    assert (t.get_asset_key(_source("legacy")) == t.get_asset_key(_source("hackerone"))
            == dg.AssetKey(["raw_hackerone", "reports"]))


def test_seed_and_unconfigured_schema_keys():
    t = PinnedKeyTranslator()
    seed = _model("main_pack", schema="reference", name="asset_map", resource_type="seed")
    assert t.get_asset_key(seed) == dg.AssetKey(["reference", "asset_map"])
    bare = _model("x", name="m")
    bare["config"] = {"meta": {}}
    assert t.get_asset_key(bare) == dg.AssetKey(["m"])


def test_a_configured_dagster_key_wins():
    node = _model("x")
    node["config"]["meta"] = {"dagster": {"asset_key": ["custom", "key"]}}
    assert PinnedKeyTranslator().get_asset_key(node) == dg.AssetKey(["custom", "key"])


def test_same_keys_as_the_default_on_todays_project():
    if not MANIFEST.exists():
        pytest.skip("no dbt manifest in this image")
    from dagster_dbt import DagsterDbtTranslator

    default, pinned = DagsterDbtTranslator(), PinnedKeyTranslator()
    manifest = json.loads(MANIFEST.read_text())
    nodes = [*manifest["nodes"].values(), *manifest["sources"].values()]
    checked = 0
    for node in nodes:
        if node["resource_type"] in ("model", "seed", "snapshot", "source"):
            assert pinned.get_asset_key(node) == default.get_asset_key(node), node["unique_id"]
            checked += 1
    assert checked > 50


def test_definitions_use_the_translator():
    text = (Path(__file__).resolve().parent.parent / "data_dashboards" / "definitions.py"
            ).read_text()
    assert "dagster_dbt_translator=PinnedKeyTranslator()" in text

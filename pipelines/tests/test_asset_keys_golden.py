"""Template plan P0 guard: the asset keys, asset checks, sensor, schedule, job and repository
names (Dagster keys run history and sensor/schedule state by these names) and the dbt models'
names, schemas and materializations must not change unless a task says so. UPDATE_GOLDEN=1
rewrites the golden files from today's code; without it the tests compare."""

import json
import os
from pathlib import Path

GOLDEN = Path(__file__).resolve().parent / "golden"
ASSET_KEYS = GOLDEN / "asset_keys.txt"
DBT_MODELS = GOLDEN / "dbt_models.txt"
MANIFEST = Path(__file__).resolve().parent.parent / "dbt" / "target" / "manifest.json"


def _check_or_update(path: Path, lines: list[str]) -> None:
    text = "".join(f"{line}\n" for line in lines)
    if os.environ.get("UPDATE_GOLDEN") == "1":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    expected = path.read_text().splitlines()
    added = sorted(set(lines) - set(expected))
    removed = sorted(set(expected) - set(lines))
    assert not added and not removed, {"added": added, "removed": removed}


def definition_lines() -> list[str]:
    from data_dashboards.definitions import defs

    graph = defs.resolve_asset_graph()
    repo = defs.get_repository_def()
    lines = [f"asset {k.to_user_string()}" for k in graph.get_all_asset_keys()]
    lines += [f"check {c.asset_key.to_user_string()}:{c.name}" for c in graph.asset_check_keys]
    lines += [f"sensor {s.name}" for s in repo.sensor_defs]
    lines += [f"schedule {s.name}" for s in repo.schedule_defs]
    lines += [f"job {name}" for name in repo.job_names if not name.startswith("__")]
    lines.append(f"repository {repo.name}")
    return sorted(set(lines))


def dbt_model_lines() -> list[str]:
    nodes = json.loads(MANIFEST.read_text())["nodes"].values()
    return sorted(f"{n['name']}\t{n['schema']}\t{n['config']['materialized']}"
                  for n in nodes if n["resource_type"] == "model")


def test_asset_keys_match_golden():
    lines = definition_lines()
    assert any(line.startswith("sensor ") for line in lines)
    assert any(line.startswith("job ") for line in lines)
    _check_or_update(ASSET_KEYS, lines)


def test_dbt_models_match_golden():
    lines = dbt_model_lines()
    assert lines
    _check_or_update(DBT_MODELS, lines)

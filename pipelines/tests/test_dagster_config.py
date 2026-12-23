import os
from pathlib import Path

import yaml

# A run is stopped once this many hours have passed since it started, sleep included.
SLEEP_LIMIT_HOURS = 24


def test_warehouse_writer_runs_are_serialized_by_the_run_queue():
    # Refresh and reference runs share a tag limited to one run at a time, so the run queue
    # orders them (first come, first served) instead of the sensors skipping each other.
    root = Path(os.environ.get("REPO_ROOT") or Path(__file__).resolve().parents[2])
    config = yaml.safe_load((root / "pipelines" / "dagster" / "dagster.yaml").read_text())
    limits = config["concurrency"]["runs"]["tag_concurrency_limits"]
    assert {"key": "dd/warehouse-writer", "value": "1", "limit": 1} in limits
    from data_dashboards.definitions import WAREHOUSE_WRITER_TAG

    assert WAREHOUSE_WRITER_TAG == {"dd/warehouse-writer": "1"}


def test_run_monitoring_frees_slots_and_allows_sleep():
    home = os.environ.get("DAGSTER_HOME")
    assert home, "DAGSTER_HOME is not set; the image copies dagster.yaml there"
    config = yaml.safe_load((Path(home) / "dagster.yaml").read_text())
    monitoring = config["run_monitoring"]
    assert monitoring["enabled"] is True
    # A killed or failed run's pool slots are freed, so it can't block later runs.
    assert monitoring.get("free_slots_after_run_end_seconds") == 300
    assert monitoring.get("max_runtime_seconds") == SLEEP_LIMIT_HOURS * 3600
    # Set explicitly (Dagster's default too): a CANCELING run is failed after 3 minutes.
    assert monitoring.get("cancel_timeout_seconds") == 180

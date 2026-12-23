"""The package and project names (template P6.3): the code is data_dashboards, the compose
project and images data-dashboards, and the root dbt project's name comes from DBT_PROJECT_NAME
(an install made before keeps its own: dbt's node ids, and so CI's state comparison against
production, carry that name)."""

import os
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(os.environ.get("REPO_ROOT") or Path(__file__).resolve().parents[2])
OLD = "app" + "sec" + "_platform"
SKIP_DIRS = {".git", "target", "dbt_packages", "logs", "__pycache__", ".pytest_cache", "node_modules",
             "secrets", "backups"}
# A checkout's own gitignored settings, written from its .env (scripts/sync): never published.
LOCAL_FILES = {".env", "pipelines.env", "superset-packs.json", "compose.override.yaml"}


def _repo_files():
    for path in ROOT.rglob("*"):
        rel = path.relative_to(ROOT)
        if (path.is_file() and not SKIP_DIRS & set(rel.parts)
                and rel.as_posix() not in LOCAL_FILES):
            yield path


def test_no_old_package_name_left():
    found = []
    for path in _repo_files():
        try:
            if OLD in path.read_text():
                found.append(str(path.relative_to(ROOT)))
        except (UnicodeDecodeError, PermissionError):
            continue
    assert not found, found
    assert not (ROOT / "pipelines" / OLD).exists()


WORD = "app" + "sec"
# Words tied to the install the template came from (spelled in pieces, so this file holds none).
INSTALL_WORDS = (WORD, "w" + "iz", "ci" + "so")


def test_no_install_name_anywhere():
    # The public template has no tie to the install it came from: no file, line or path holds
    # these words; absence checks build them from pieces, as here. (The owner's private
    # denylist, run by scripts/check-publishable.sh, covers names that can't be listed here.)
    found = []
    for path in _repo_files():
        rel = path.relative_to(ROOT).as_posix()
        try:
            lines = path.read_text().splitlines()
        except (UnicodeDecodeError, PermissionError):
            continue
        for number, line in enumerate(lines, 1):
            hits = [w for w in INSTALL_WORDS if w in line.lower()]
            if hits:
                found.append(f"{rel}:{number} ({', '.join(hits)})")
    assert not found, found
    assert not [w for w in INSTALL_WORDS if w in path_names()]


def path_names() -> str:
    return " ".join(p.relative_to(ROOT).as_posix().lower() for p in _repo_files())


def test_superset_files_live_in_a_neutral_folder():
    docker = (ROOT / "superset" / "Dockerfile").read_text()
    assert "/app/platform/bootstrap.sh" in docker and "/app/" + WORD not in docker
    assert "ENV SUPERSET_CONFIG_PATH=/app/platform/superset_config.py" in docker
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
    assert "/app/platform/bootstrap.sh" in compose["services"]["superset"]["command"]


def test_compose_project_and_images_are_neutral():
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
    assert compose["name"] == "data-dashboards"
    images = {n: s["image"] for n, s in compose["services"].items() if "image" in s and "build" in s}
    assert images and all(i.startswith("data-dashboards/") for i in images.values()), images
    args = compose["services"]["pipelines"]["build"]["args"]
    assert args["DBT_PROJECT_NAME"] == "${DBT_PROJECT_NAME:-data_dashboards}"
    assert compose["services"]["ci"]["environment"]["DBT_PROJECT_NAME"] == \
        "${DBT_PROJECT_NAME:-data_dashboards}"


def test_pyproject_names_the_package():
    project = tomllib.loads((ROOT / "pipelines" / "pyproject.toml").read_text())
    assert project["project"]["name"] == "data-dashboards"
    assert project["tool"]["dagster"]["module_name"] == "data_dashboards.definitions"
    assert "app" + "sec" not in project["project"].get("description", "").lower()


def test_the_dbt_project_and_profile_are_neutral():
    dbt = ROOT / "pipelines" / "dbt"
    project = yaml.safe_load((dbt / "dbt_project.yml").read_text())
    assert project["name"] == "data_dashboards" and project["profile"] == "data_dashboards"
    assert list(project["models"]) == ["data_dashboards"]
    assert list(project["seeds"]) == ["data_dashboards"]
    profiles = yaml.safe_load((dbt / "profiles.yml").read_text())
    assert list(profiles) == ["data_dashboards"]
    for target in profiles["data_dashboards"]["outputs"].values():
        assert target["dbname"] == "{{ env_var('WAREHOUSE_DB', 'warehouse') }}"


def test_the_image_renders_the_project_name_before_dbt_parses():
    docker = (ROOT / "pipelines" / "Dockerfile").read_text()
    assert "ARG DBT_PROJECT_NAME=data_dashboards" in docker
    assert "COPY data_dashboards ./data_dashboards" in docker
    render = docker.index("data_dashboards.devtools.dbt_workdir name dbt")
    assert render < docker.index("dbt parse")


def test_render_dbt_project_name():
    from data_dashboards.devtools.sync import render_dbt_project_name

    text = (ROOT / "pipelines" / "dbt" / "dbt_project.yml").read_text()
    assert render_dbt_project_name(text, "data_dashboards") == text
    out = render_dbt_project_name(text, "legacy")
    project = yaml.safe_load(out)
    assert project["name"] == "legacy" and project["profile"] == "data_dashboards"
    assert list(project["models"]) == ["legacy"] and list(project["seeds"]) == ["legacy"]
    assert project["models"]["legacy"] == yaml.safe_load(text)["models"]["data_dashboards"]
    assert render_dbt_project_name(out, "data_dashboards") == text  # and back
    for bad in ("", "Legacy", "1x", "a-b", "a b", "x;y", "a\nb"):
        with pytest.raises(ValueError, match="DBT_PROJECT_NAME"):
            render_dbt_project_name(text, bad)


def test_the_workdir_and_the_code_use_the_rendered_name(tmp_path, monkeypatch):
    from data_dashboards import definitions
    from data_dashboards.devtools import dbt_workdir

    project = yaml.safe_load((definitions.DBT_DIR / "dbt_project.yml").read_text())
    assert definitions.ROOT_PACKAGE == project["name"]
    assert definitions.SEEDS_DIRS[definitions.ROOT_PACKAGE] == definitions.DBT_DIR / "seeds"
    dbt = tmp_path / "dbt"
    dbt.mkdir()
    (dbt / "dbt_project.yml").write_text(
        (ROOT / "pipelines" / "dbt" / "dbt_project.yml").read_text())
    monkeypatch.setenv("DBT_PROJECT_NAME", "legacy")
    assert dbt_workdir.main(["name", str(dbt)]) == 0
    assert yaml.safe_load((dbt / "dbt_project.yml").read_text())["name"] == "legacy"
    monkeypatch.delenv("DBT_PROJECT_NAME")
    assert dbt_workdir.main(["name", str(dbt)]) == 0
    assert yaml.safe_load((dbt / "dbt_project.yml").read_text())["name"] == "data_dashboards"

"""The dbt target `ci` (scripts/test-changed.sh) builds only into ci_* schemas, the production
target keeps its schema names, and no model or hook names a warehouse schema directly, so a CI
build can't read or write production by accident."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

DBT = Path(__file__).resolve().parent.parent / "dbt"


def _model_files(pattern: str):
    """Files under every dbt model folder: the root project's and each source's or pack's
    package (data_dashboards/{sources,packs}/<name>/dbt/models)."""
    folders = [DBT / "models",
               *sorted((DBT.parent / "data_dashboards").glob("*/*/dbt/models"))]
    for folder in folders:
        yield from folder.rglob(pattern)
PRODUCTION_SCHEMAS = {"staging", "core", "correlation", "marts", "reference"}


def _parse(tmp_path: Path, target: str, ci_schema: str | None) -> subprocess.CompletedProcess:
    project = tmp_path / "dbt"
    shutil.copytree(DBT, project, ignore=shutil.ignore_patterns("target", "logs"))
    env = {**os.environ, "ETL_DB_PASSWORD": "parse-only", "CI_DB_PASSWORD": "parse-only"}
    env.pop("DBT_CI_SCHEMA", None)
    if ci_schema is not None:
        env["DBT_CI_SCHEMA"] = ci_schema
    return subprocess.run(
        ["dbt", "--no-use-colors", "parse", "--profiles-dir", ".", "--target", target,
         "--no-send-anonymous-usage-stats"],
        cwd=project, env=env, capture_output=True, text=True, timeout=300)


def _schemas(tmp_path: Path) -> set[str]:
    manifest = json.loads((tmp_path / "dbt" / "target" / "manifest.json").read_text())
    return {n["schema"] for n in manifest["nodes"].values()
            if n["resource_type"] in ("model", "seed", "snapshot")}


def test_ci_target_puts_every_node_in_a_ci_schema(tmp_path):
    result = _parse(tmp_path, "ci", "ci_test_x")
    assert result.returncode == 0, result.stdout[-2000:]
    schemas = _schemas(tmp_path)
    assert schemas and all(re.fullmatch(r"ci_test_x_[a-z_]+", s) for s in schemas), schemas


def test_warehouse_target_schemas_unchanged(tmp_path):
    result = _parse(tmp_path, "warehouse", None)
    assert result.returncode == 0, result.stdout[-2000:]
    assert _schemas(tmp_path) <= PRODUCTION_SCHEMAS
    assert {"staging", "marts"} <= _schemas(tmp_path)


@pytest.mark.parametrize("schema", ["marts", "", "ci_", "ci_Upper", "ci_x;drop"])
def test_ci_target_refuses_a_non_ci_schema(tmp_path, schema):
    result = _parse(tmp_path, "ci", schema)
    assert result.returncode != 0
    assert "ci_" in result.stdout


def test_ci_target_needs_its_schema(tmp_path):
    result = _parse(tmp_path, "ci", None)
    assert result.returncode != 0
    assert "DBT_CI_SCHEMA" in result.stdout


def test_ci_target_logs_in_as_its_own_role():
    profile = yaml.safe_load((DBT / "profiles.yml").read_text())["data_dashboards"]["outputs"]["ci"]
    assert profile["user"] == "{{ env_var('CI_DB_USER', 'ci_builder') }}"
    # DBT_ENV_SECRET_*: dbt scrubs the value from its logs and artifacts
    assert profile["password"] == "{{ env_var('DBT_ENV_SECRET_CI_DB_PASSWORD', '') }}"
    assert profile["threads"] == 2  # light on the live warehouse


def _macro(text: str, name: str) -> str:
    m = re.search(r"\{% macro " + name + r"\(.*?\{% endmacro %\}", text, re.S)
    assert m, name
    return m.group(0)


def test_ci_target_creates_and_drops_schemas_through_the_guarded_functions():
    # ci_builder has no CREATE on the database: a superuser-owned function makes ci_* schemas.
    import dbt.include.postgres as dbt_postgres

    ours = (DBT / "macros" / "ci_schemas.sql").read_text()
    upstream = (Path(dbt_postgres.__file__).parent / "macros" / "adapters.sql").read_text()
    for name, function in (("create_schema", "ci_admin.create_schema"),
                           ("drop_schema", "ci_admin.drop_schema")):
        macro = _macro(ours, f"postgres__{name}")
        ci, _, production = macro.partition("{%- else -%}")
        assert "target.name == 'ci'" in ci and function in ci
        # The production branch is dbt-postgres's own macro body, unchanged.
        body = _macro(upstream, f"postgres__{name}")
        body = body[body.index("%}") + 2:body.rindex("{% endmacro %}")]
        normalize = lambda s: re.sub(r"\s+", " ", s).strip()  # noqa: E731
        assert normalize(body) in normalize(production), name


_WAREHOUSE_SCHEMA = re.compile(r"\b(staging|core|correlation|marts|reference|ops|observations)\.\w")


def _without_jinja(text: str) -> str:
    return re.sub(r"\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}", "", text, flags=re.S)


def _without_comments(text: str) -> str:
    return re.sub(r"--[^\n]*", "", text)


def test_no_model_hard_codes_a_warehouse_schema():
    bad = []
    for path in [*_model_files("*.sql"), *(DBT / "tests").rglob("*.sql")]:
        text = _without_comments(_without_jinja(path.read_text()))
        # information_schema reads name a schema through {{ mart.schema }}, never literally
        if _WAREHOUSE_SCHEMA.search(text):
            bad.append(path.relative_to(DBT).as_posix())
    assert not bad, bad


# A hook may name a relation only through {{ this }}, ref(), source() or target.schema.
_RELATION_PLACEHOLDER = re.compile(
    r"\{\{\s*(this|ref\([^)]*\)|source\([^)]*\)|target\.schema)\s*\}\}")
_TAKES_A_RELATION = re.compile(
    r"\b(analyze|vacuum|truncate|from|join|into|update|table|on)\s+(?!__REL__)([A-Za-z_\"][\w.\"]*)",
    re.I)


def _hook_problems(hook: str) -> list[str]:
    sql = _RELATION_PLACEHOLDER.sub("__REL__", hook)
    sql = re.sub(r"\{\{.*?\}\}", "''", sql, flags=re.S)  # macro calls give values, not relations
    problems = [m.group(0) for m in _WAREHOUSE_SCHEMA.finditer(sql)]
    problems += [m.group(0) for m in _TAKES_A_RELATION.finditer(sql)
                 if m.group(2).lower() not in ("__rel__",)]
    return problems


def _yaml_hooks(node, path="") -> list[tuple[str, str]]:
    found = []
    if isinstance(node, dict):
        for key, value in node.items():
            where = f"{path}/{key}"
            if str(key).lstrip("+") in ("pre-hook", "post-hook", "pre_hook", "post_hook",
                                        "on-run-start", "on-run-end"):
                for hook in (value if isinstance(value, list) else [value]):
                    found.append((where, hook if isinstance(hook, str) else hook.get("sql", "")))
            else:
                found += _yaml_hooks(value, where)
    elif isinstance(node, list):
        for i, item in enumerate(node):
            found += _yaml_hooks(item, f"{path}[{i}]")
    return found


def test_hooks_name_only_this_or_target_schemas():
    hooks = _yaml_hooks(yaml.safe_load((DBT / "dbt_project.yml").read_text()), "dbt_project.yml")
    for path in sorted((DBT.parent / "data_dashboards").glob("*/*/dbt/dbt_project.yml")):
        hooks += _yaml_hooks(yaml.safe_load(path.read_text()), str(path.relative_to(DBT.parent)))
    for path in _model_files("*.yml"):
        hooks += _yaml_hooks(yaml.safe_load(path.read_text()) or {}, path.name)
    for path in _model_files("*.sql"):
        for m in re.finditer(r"(pre_hook|post_hook)\s*=\s*(\[[^\]]*\]|'[^']*'|\"[^\"]*\")",
                             path.read_text()):
            hooks.append((f"{path.name}:{m.group(1)}", m.group(2)))
    # The hooks are seen (the timeout pre-hooks everywhere; an install's packs add ANALYZE).
    assert any("statement_timeout" in h for _, h in hooks)
    bad = {where: problems for where, hook in hooks if (problems := _hook_problems(hook))}
    assert not bad, bad


@pytest.mark.parametrize("hook,ok", [
    ("analyze {{ this }}", True),
    ("set local statement_timeout = '{{ dbt_statement_timeout() }}'", True),
    ("analyze marts.findings", False),
    ("analyze findings", False),
    ("insert into ops.refresh_runs select 1", False),
    ("grant select on {{ this }} to reader", True),
])
def test_hook_rule(hook, ok):
    assert (not _hook_problems(hook)) is ok

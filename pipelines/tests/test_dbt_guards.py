"""Guards on the dbt build: a statement timeout on every model and seed, and planner statistics
on the tables other models read (after refresh 8d0b00a1 ran 35+ minutes on 2026-12-04)."""

import os
import re
from pathlib import Path
from types import SimpleNamespace

import jinja2
import pytest
import yaml

import data_dashboards

DBT = Path(data_dashboards.__file__).resolve().parent.parent / "dbt"
PLATFORM = DBT.parent / "data_dashboards"
# With INSTANCE_CODE_DIR set (the instance's tests), its sources' and packs' packages too.
INSTANCE = Path(os.environ["INSTANCE_CODE_DIR"]) if os.environ.get("INSTANCE_CODE_DIR") else None
INSTANCE_PROJECTS = sorted(INSTANCE.glob("*/*/dbt")) if INSTANCE else []
PACK = next((p for p in INSTANCE_PROJECTS if p.parent.name == "legacy"), DBT)
DBT_PROJECTS = [DBT, *sorted(PLATFORM.glob("*/*/dbt")), *INSTANCE_PROJECTS]


def _dbt(*parts) -> Path:
    """A dbt file by its path inside a project: the root's, else a platform package's, else an
    instance package's (template P3 split them; P4a moved an instance pack to the instance)."""
    for project in DBT_PROJECTS:
        if project.joinpath(*parts).exists():
            return project.joinpath(*parts)
    return DBT.joinpath(*parts)


def _dbt_glob(folder: str, pattern: str):
    for project in DBT_PROJECTS:
        yield from (project / folder).glob(pattern)


def _dbt_yaml(*parts) -> dict:
    """A schema file that the split left in several projects (the root's and the pack's
    models/marts/schema.yml, models/seeds.yml), its lists joined."""
    merged: dict = {}
    for project in DBT_PROJECTS:
        path = project.joinpath(*parts)
        if path.exists():
            for key, value in (yaml.safe_load(path.read_text()) or {}).items():
                if isinstance(value, list):
                    merged.setdefault(key, []).extend(value)
                else:
                    merged.setdefault(key, value)
    return merged


def _model_files(pattern: str):
    """Files under every dbt model folder: the root project's and each source's or pack's
    package (data_dashboards/{sources,packs}/<name>/dbt/models)."""
    folders = [p / "models" for p in DBT_PROJECTS]
    for folder in folders:
        yield from folder.rglob(pattern)
TIMEOUT_HOOK = "set local statement_timeout = '{{ dbt_statement_timeout() }}'"
ANALYZE_HOOK = "analyze {{ this }}"


class CompilerError(Exception):
    pass


def _render_timeout_macro(value, meta=None):
    # The dbt macro, rendered with plain Jinja and stand-ins for dbt's var/config/modules/
    # exceptions. `meta` is the model's meta config, as a hook sees it.
    def raise_compiler_error(msg):
        raise CompilerError(msg)

    def var(name, default=None):
        assert name == "dbt_statement_timeout"
        return default if value is None else value

    def config_get(name, default=None):
        assert name == "meta"
        return default if meta is None else meta

    text = (_dbt("macros", "dbt_statement_timeout.sql")).read_text()
    template = jinja2.Environment().from_string(text, globals={
        "var": var,
        "config": SimpleNamespace(get=config_get),
        "modules": SimpleNamespace(re=re),
        "exceptions": SimpleNamespace(raise_compiler_error=raise_compiler_error),
    })
    return str(template.module.dbt_statement_timeout())


def test_every_platform_model_and_seed_runs_under_the_statement_timeout():
    # The instance's packs are checked by their own tests.
    project = _project()
    assert project["vars"]["dbt_statement_timeout"] == "15min"
    # Inside each model's and seed's transaction (dbt's default for hooks), so `set local`
    # covers its CREATE ... AS SELECT and its post-hooks.
    assert TIMEOUT_HOOK in _hooks(project["models"][project["name"]], "+pre-hook")
    assert TIMEOUT_HOOK in _hooks(project["seeds"][project["name"]], "+pre-hook")
    for path in sorted(PLATFORM.glob("*/*/dbt/dbt_project.yml")):
        package = yaml.safe_load(path.read_text())
        assert TIMEOUT_HOOK in _hooks(package["models"][package["name"]], "+pre-hook"), path


def test_dbt_statement_timeout_macro_is_a_postgres_duration_or_fails():
    assert _render_timeout_macro(None) == "15min"
    assert _render_timeout_macro("") == "15min"
    assert _render_timeout_macro(" 10min ") == "10min"
    for good in ("90s", "500ms", "2h", "1d", "600000"):
        assert _render_timeout_macro(good) == good
    for bad in ("10 min", "10m", "-1", "abc", "0", "1min'; drop table x; --", "1.5h"):
        with pytest.raises(CompilerError, match="dbt_statement_timeout"):
            _render_timeout_macro(bad)


def test_a_model_meta_statement_timeout_overrides_the_default():
    assert _render_timeout_macro(None, {"statement_timeout": "60min"}) == "60min"
    assert _render_timeout_macro("15min", {"statement_timeout": "60min"}) == "60min"
    # Other meta keys, or none, leave the default.
    assert _render_timeout_macro(None, {"owner": "legacy"}) == "15min"
    assert _render_timeout_macro(None, {}) == "15min"
    for bad in ("0", "60 min", "1h'; drop table x; --"):
        with pytest.raises(CompilerError, match="statement_timeout"):
            _render_timeout_macro(None, {"statement_timeout": bad})


def _project():
    return yaml.safe_load((DBT / "dbt_project.yml").read_text())


def _pack_project():
    return yaml.safe_load((PACK / "dbt_project.yml").read_text())


def _hooks(config, key):
    hooks = config.get(key) or []
    return [hooks] if isinstance(hooks, str) else list(hooks)


def test_macro_comment_no_longer_says_tests_are_uncovered():
    text = (_dbt("macros", "dbt_statement_timeout.sql")).read_text()
    assert "Tests aren't covered" not in text and "PGOPTIONS" in text


def test_no_model_overrides_the_statement_timeout():
    # status_assertions needed 60 min while it took 296-329 s (2026-12-04); since 7bd963d it
    # takes about 10 s, so every model runs under the 15 min default. The override mechanism
    # stays (test_a_model_meta_statement_timeout_overrides_the_default) for a future slow model.
    overrides = {}
    for path in _model_files("*.yml"):
        for model in (yaml.safe_load(path.read_text()) or {}).get("models") or []:
            timeout = ((model.get("config") or {}).get("meta") or {}).get("statement_timeout")
            if timeout is not None:
                overrides[model["name"]] = timeout
    for path in _model_files("*.sql"):
        assert "statement_timeout" not in path.read_text(), path
    assert overrides == {}


def test_session_timeout_comes_from_the_same_var(tmp_path):
    from data_dashboards.definitions import dbt_session_timeout

    assert dbt_session_timeout() == _project()["vars"]["dbt_statement_timeout"] == "15min"
    for raw, expected in (("90s", "90s"), ("", "15min"), (" 2h ", "2h")):
        path = tmp_path / f"p{len(raw)}.yml"
        path.write_text(yaml.safe_dump({"vars": {"dbt_statement_timeout": raw}}))
        assert dbt_session_timeout(path) == expected
    for bad in ("10 min", "0", "15min -c search_path=x", "1h'; drop table x; --"):
        path = tmp_path / "bad.yml"
        path.write_text(yaml.safe_dump({"vars": {"dbt_statement_timeout": bad}}))
        with pytest.raises(ValueError, match="dbt_statement_timeout"):
            dbt_session_timeout(path)


def test_dbt_connections_get_the_timeout_only_while_dbt_starts(monkeypatch):
    # dbt runs no hooks for data tests, and dbt-postgres has no profile `options`; libpq reads
    # PGOPTIONS, and dagster-dbt passes a copy of os.environ to the dbt process it starts.
    import os
    from types import SimpleNamespace

    import dagster as dg

    from data_dashboards import definitions as mod

    seen = {}

    class Dbt:
        def cli(self, args, context=None, raise_on_error=True):
            seen["pgoptions"] = os.environ.get("PGOPTIONS")
            return SimpleNamespace(stream=lambda: iter(()), is_successful=lambda: True,
                                   target_path="/nonexistent-dbt-target")

    monkeypatch.setenv("PGOPTIONS", "-c application_name=x")
    list(mod.dbt_models(dg.build_asset_context(), dbt=Dbt()))
    assert seen["pgoptions"] == "-c application_name=x -c statement_timeout=15min"
    assert os.environ["PGOPTIONS"] == "-c application_name=x"
    monkeypatch.delenv("PGOPTIONS")
    list(mod.dbt_models(dg.build_asset_context(), dbt=Dbt()))
    assert seen["pgoptions"] == "-c statement_timeout=15min"
    assert "PGOPTIONS" not in os.environ


def _unit_test_names():
    for path in _model_files("*.yml"):
        for test in (yaml.safe_load(path.read_text()) or {}).get("unit_tests") or []:
            yield test["name"]


# Names from before the 50-character rule (2026-12-08); new tests must stay under it.
LONG_TEST_NAMES = {
    "code_finding_outcomes_judge_each_period_by_its_own_status",
    "code_finding_versions_package_name_and_fixed_version",
    "code_findings_current_deadlines_exploit_and_funnel",
    "code_findings_current_package_name_and_fixed_version",
    "code_findings_current_package_name_has_no_stray_slash",
    "code_findings_current_rule_name_from_the_latest_version",
    "exploit_prioritized_flow_weekly_new_closed_and_open",
    "exploit_prioritized_weekly_versions_and_carry_forward",
    "finding_periods_closes_from_state_when_no_close_activity",
    "finding_periods_triaged_after_not_applicable_reopens",
    "findings_hackerone_follows_last_period_and_availability",
    "h1_scanner_visibility_validated_without_timing_fails_safe",
    "hackerone_signals_url_hosts_cap_keeps_mapped_hosts",
    "mart_findings_days_open_unknown_without_a_close_time",
    "remediation_health_closures_capacity_and_recurrence",
    "source_freshness_repeated_introspection_refusal_and_cap",
    "source_freshness_turned_off_dataset_is_not_failing",
    "status_assertions_use_activity_times_and_main_state",
    "stg_scanner__sast_findings_cwe_order_and_missing_weaknesses",
    "stg_scanner__vulnerability_findings_types_exploit_fields",
    "scanner_last_seen_counts_unchanged_listings_without_a_row",
    "scanner_last_seen_uses_sightings_not_incomplete_listings",
    "scanner_move_between_projects_in_one_run_is_not_a_close",
    "scanner_sighting_in_incomplete_listing_moves_last_seen",
    "scanner_unconfirmed_disappearance_then_reappearance_is_one_period",
}


def test_dbt_test_names_stay_under_50_characters():
    names = [*_unit_test_names(), *(p.stem for p in _dbt_glob("tests", "*.sql"))]
    assert names
    assert [n for n in names if len(n) >= 50 and n not in LONG_TEST_NAMES] == []


HEALTH_MARTS = {
    "source_collection_daily": ["source", "dataset", "run_date", "status", "runs",
                                "abandoned_runs", "records_seen", "records_new", "requests",
                                "http_429", "failed_requests"],
    "source_api_changes_daily": ["source", "dataset", "change_date", "change_kind", "changes"],
}
NOT_FOR_READER = re.compile(
    r"(error|message|url|host|payload|note|text|reason|detail|request_id|^id$|_id$|^change$)")


def test_source_health_marts_copy_only_counts_codes_dates_and_names():
    allow = (_dbt("tests", "source_health_marts_allowed_columns.sql")).read_text()
    marts = _dbt_yaml("models", "marts", "schema.yml")
    documented = {m["name"]: [c["name"] for c in m.get("columns") or []] for m in marts["models"]}
    for name, columns in HEALTH_MARTS.items():
        sql = (_dbt("models", "marts", f"{name}.sql")).read_text()
        assert "source('ops'" in sql
        # The singular test holds the same allow-list, checked against the built relation.
        assert f"ref('{name}')" in allow
        listed = re.search(rf"'{name}'[^\]]*\[([^\]]*)\]", allow)
        assert listed, f"{name} has no allow-list in the singular test"
        assert re.findall(r"'([a-z0-9_]+)'", listed.group(1)) == columns
        assert documented.get(name) == columns
        assert [c for c in columns if NOT_FOR_READER.search(c)] == []
    # error_class is read only to count the startup's 'abandoned' code, never copied.
    daily = (_dbt("models", "marts", "source_collection_daily.sql")).read_text()
    daily = "\n".join(ln for ln in daily.splitlines() if not ln.lstrip().startswith("--"))
    uses = re.findall(r"error_class[^\n]*", daily)
    assert uses and all("= 'abandoned'" in u for u in uses)
    # The drift payload (type and field names, Scanner request ids) gives only a fixed-vocabulary code.
    changes = (_dbt("models", "marts", "source_api_changes_daily.sql")).read_text()
    assert re.findall(r"change->>'(\w+)'", changes) and "else 'other'" in changes
    assert {"source_collection_daily_counts_per_day",
            "source_api_changes_daily_kinds"} <= set(_unit_test_names())


def _core_sql(name):
    return (_dbt("models", "core", f"{name}.sql")).read_text()


H1_DASHBOARD_MARTS = ("h1_outcomes_quarterly", "h1_report_clocks", "h1_payouts",
                      "h1_weakness_families_quarterly", "h1_assets", "h1_reporter_concentration")


SUPERSET_TABLES_FROM_VIEWS = ("mart_findings", "mart_finding_periods", "epss_sensitivity")


def _marts_models(manifest):
    # dbt's own answer: config.materialized after model config(), schema.yml and the folder
    # defaults; depends_on.nodes from every ref() and source().
    return {n["name"]: n for n in manifest["nodes"].values()
            if n["resource_type"] == "model" and n["fqn"][1] == "marts"}


def _exposed_marts_views(manifest):
    return {name: sorted(dep.split(".")[-1] for dep in node["depends_on"]["nodes"]
                         if not dep.startswith(("seed.", "source.")))
            for name, node in _marts_models(manifest).items()
            if node["config"]["materialized"] == "view"
            and any(not d.startswith(("seed.", "source.")) for d in node["depends_on"]["nodes"])}


def _parse(project):
    import json
    import os
    import subprocess

    env = {**os.environ, "ETL_DB_PASSWORD": "parse-only"}
    subprocess.run(["dbt", "parse", "--profiles-dir", ".", "--no-send-anonymous-usage-stats"],
                   cwd=project, env=env, check=True, capture_output=True, timeout=300)
    return json.loads((project / "target" / "manifest.json").read_text())


RATINGS = ["confirmed", "likely", "possible", "unlikely", "rejected"]
WEAKNESS_CLASSES = ["xss", "sql_injection", "command_injection", "code_injection",
                    "path_traversal", "ssrf", "xxe", "open_redirect", "csrf", "deserialization",
                    "access_control", "authentication", "resource_exhaustion",
                    "information_exposure", "cryptography", "none"]
SAST_VISIBILITY_COLUMNS = [
    "report_id", "program_handle", "severity", "weakness_class", "submitted_at", "asset_tier",
    "sast_status", "best_rating", "is_checked", "confirmed_links", "likely_links",
    "possible_links", "unlikely_links", "rejected_links", "rated_links", "unrated_links",
    "too_broad_links", "candidate_count", "link_basis", "method_score", "days_scanner_ahead",
    "timing", "scanner_first_detected_at", "method_version"]


def _seed_header(path):
    return path.read_text().splitlines()


def _seed_tests(name):
    seeds = _dbt_yaml("models", "seeds.yml")["seeds"]
    return {s["name"]: s for s in seeds}[name]


PLAN_STOPLIST = {"api", "www", "home", "index", "html", "htm", "aspx", "php", "jsp", "login",
                 "signin", "account", "search", "product", "products", "static", "assets",
                 "images", "img", "content", "app", "apps", "web", "public", "common", "shared",
                 "default", "main", "src", "lib", "page", "pages"}


G2_COLUMNS = ["quarter_start", "is_overall", "valid_reports", "reports_without_cwe",
              "reports_without_class", "reports_with_class", "covered_reports", "coverage_pct",
              "is_thin", "low_confidence_reports", "seed_confidence_marked",
              "language_covered_reports", "language_not_covered_reports",
              "language_unknown_reports"]
G3_SUMMARY_COLUMNS = ["finding_type", "periods", "fixed_events", "censored_open",
                      "censored_other_closure", "median_days", "median_lower_90",
                      "median_upper_90", "is_thin", "as_of"]
G3_WEEKLY_COLUMNS = ["finding_type", "week", "day", "at_risk", "fixed_to_date", "survival",
                     "lower_90", "upper_90", "is_thin"]


def _allow_list(test_name):
    text = (_dbt("tests", f"{test_name}.sql")).read_text()
    return text

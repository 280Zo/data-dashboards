"""Checks on files outside the pipelines image (compose.yaml, scripts/). They run when the repo
is mounted and REPO_ROOT points at it, for example:
docker run --rm -v "$PWD:/repo:ro" -e REPO_ROOT=/repo data-dashboards/pipelines:test \
    pytest -q tests/test_repo_files.py"""

import copy
import importlib.util
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = os.environ.get("REPO_ROOT")
pytestmark = pytest.mark.skipif(not ROOT, reason="REPO_ROOT not set (repo not mounted)")


def test_compose_has_no_attachment_secret_service_or_volume():
    text = (Path(ROOT) / "compose.yaml").read_text()
    compose = yaml.safe_load(text)
    assert "attachment-backup" not in compose["services"]
    assert "attachment_key" not in (compose.get("secrets") or {})
    for name, service in compose["services"].items():
        assert "attachment_key" not in (service.get("secrets") or []), name
        assert not any("/data/attachments" in str(v) for v in service.get("volumes") or []), name
    assert "ATTACHMENT_" not in text


GITHUB_SECRETS = ["github_app_id", "github_installation_id", "github_app_private_key"]


def test_the_warmup_bot_password_reaches_superset_and_the_warm_up_only():
    # P-B3 (security review): the warm-up signs in as its own read-only bot, never as the
    # shared human analyst account, whose password stays with Superset alone.
    compose = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())

    def holders(secret):
        return {n for n, s in compose["services"].items() if secret in (s.get("secrets") or [])}

    assert holders("superset_warmup_password") == {"superset", "pipelines"}
    assert holders("superset_analyst_password") == {"superset"}
    assert compose["secrets"]["superset_warmup_password"] == {
        "file": "./secrets/superset_warmup_password"}
    listed = (Path(ROOT) / "scripts" / "secret-files.txt").read_text().splitlines()
    assert "superset_warmup_password" in listed  # setup.sh creates every core one listed


SOURCES_MOUNT = "./secrets/sources:/run/secrets/sources:ro"
SOURCE_PREFIXES = ("HACKERONE_", "SCANNER_", "GITHUB_", "REFERENCE_")


def _source_manifests():
    from data_dashboards import discovery

    return discovery.load_sources([discovery.PLATFORM_ROOT], None)


def test_source_secrets_mounted_only_into_pipelines():
    # Source credentials reach the code location only, through one read-only folder mount;
    # the webserver and daemon never see them, and compose names none of them.
    compose = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())
    source_secrets = {s for m in _source_manifests() for s in m.secrets}
    assert set(GITHUB_SECRETS) <= source_secrets
    assert not source_secrets & set(compose["secrets"])
    for name, service in compose["services"].items():
        assert not source_secrets & set(service.get("secrets") or []), name
        mounts = [str(v) for v in service.get("volumes") or [] if "secrets/sources" in str(v)]
        assert mounts == ([SOURCES_MOUNT] if name == "pipelines" else []), name


def test_test_container_keeps_tmp_in_memory():
    # dg.instance_for_test() keeps Dagster's event log in SQLite under /tmp, with an fsync per
    # write. On the container's overlay layer each dg.materialize test took ~100 s and a run
    # sat in uninterruptible disk wait for over an hour (2026-12-14); tmpfs makes it seconds.
    script = (Path(ROOT) / "scripts" / "test-changed.sh").read_text().replace("\\\n", " ")
    text = " ".join(script.split())
    run = text[text.index("heavy docker run --rm"):text.index('"$image" pytest')]
    assert "--tmpfs /tmp:rw,exec" in run
    # The README's unit-test command (the full suite) too.
    readme = (Path(ROOT) / "README.md").read_text()
    commands = [line for line in readme.splitlines()
                if line.startswith("docker run --rm") and "pipelines:test" in line]
    assert commands
    for command in commands:
        assert "--tmpfs /tmp:rw,exec" in command, command


@pytest.mark.parametrize("script, name, ends", [
    ("test-changed.sh", "runner", "--no-send-anonymous-usage-stats"),
    ("go-live.sh", "ls_runner", "--output json"),
])
def test_ci_runner_strings_are_whole(script, name, ends):
    # Each runner is one single-quoted string sent to the ci container: an apostrophe in a
    # comment inside it ends the string early, and the rest runs on the host (2026-12-15).
    text = (Path(ROOT) / "scripts" / script).read_text()
    start = text.index(f"{name}='") + len(name) + 2
    body = text[start:text.index("'", start)]
    assert body.rstrip().endswith(ends), (script, body[-80:])
    assert "dbt --quiet deps" in body and "devtools.dbt_workdir /tmp /src/dbt" in body


@pytest.mark.parametrize("script", ["go-live.sh", "test-changed.sh", "setup.sh"])
def test_scripts_sync_before_compose(script):
    # pipelines.env is always current when compose reads it, and a script never rewrites a
    # tracked file (go-live needs a clean tree).
    text = (Path(ROOT) / "scripts" / script).read_text()
    lines = [line.strip() for line in text.splitlines() if not line.strip().startswith("#")]
    sync_at = next(i for i, line in enumerate(lines) if "scripts/sync --env-only" in line)
    compose_at = [i for i, line in enumerate(lines) if "docker compose" in line]
    assert all(sync_at < i for i in compose_at), script
    # Every sync call writes no tracked file: --env-only, or --secret-files (prints only).
    calls = [line for line in lines if "scripts/sync" in line]
    assert all("scripts/sync --env-only" in c or "scripts/sync --secret-files" in c
               for c in calls), (script, calls)


def test_compose_has_no_source_settings():
    # Source settings and their defaults live in each source.toml; the code location fills in
    # defaults for unset or empty values.
    compose = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())
    for name, service in compose["services"].items():
        env = service.get("environment") or {}
        assert not [k for k in env if k.startswith(SOURCE_PREFIXES)], name
    # Never the whole .env: scripts/sync writes pipelines.env with only the source settings and
    # a short core allow-list, and the code location checks the same file at load.
    pipelines = compose["services"]["pipelines"]
    assert pipelines["env_file"] == [{"path": "pipelines.env", "required": True}]
    assert "./pipelines.env:/run/config/pipelines.env:ro" in pipelines["volumes"]
    # The ci container builds dbt with the same settings (P4: pack settings too); nothing else
    # gets the file, webserver and daemon included.
    others = [n for n, s in compose["services"].items() if n != "pipelines" and "env_file" in s]
    assert others == ["ci"], others
    assert compose["services"]["ci"]["env_file"] == [{"path": "pipelines.env", "required": True}]
    assert "/pipelines.env" in (Path(ROOT) / ".gitignore").read_text().splitlines()
    # Core settings stay in compose; pack settings don't.
    env = pipelines["environment"]
    assert env["REFRESH_INTERVAL_MINUTES"] == "${REFRESH_INTERVAL_MINUTES:-240}"
    for name, service in compose["services"].items():
        assert "EPSS_PRIORITY_THRESHOLD" not in (service.get("environment") or {}), name


def test_env_example_holds_no_secret_names():
    example = (Path(ROOT) / ".env.example").read_text()
    for m in _source_manifests():
        for secret in m.secrets:
            assert secret not in example, secret
    assert "secrets/sources/" in example


def test_github_collector_settings_reach_the_code_location_and_are_documented():
    compose = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())
    env = compose["services"]["pipelines"]["environment"]
    assert "GITHUB_BACKFILL_MINUTES_PER_RUN" not in env
    example = (Path(ROOT) / ".env.example").read_text()
    for name in ("GITHUB_COLLECT_MINUTES_PER_RUN=20", "GITHUB_REFRESH_INTERVAL_MINUTES="):
        assert re.search(rf"^{name}$", example, re.MULTILINE), name
    assert "GITHUB_BACKFILL_MINUTES_PER_RUN" not in example
    assert "Not collected yet" not in example


def test_reference_settings_reach_the_code_location_and_are_documented():
    example = (Path(ROOT) / ".env.example").read_text()
    for name in ("REFERENCE_DATASETS=", "REFERENCE_OSV_ECOSYSTEMS=", "REFERENCE_HOUR=3"):
        assert f"\n{name}" in example
    readme = (Path(ROOT) / "README.md").read_text()
    # Attribution and license notes the sources ask for.
    assert "MITRE" in readme and "EPSS" in readme and "must not be redistributed" in readme
    # MITRE's terms: keep both the copyright designation and the license with copies.
    assert "copyright designation and the license" in readme
    assert "CC BY-SA 4.0" in readme
    # A GHSA id gets its EPSS score through the OSV advisory's CVE alias; OSV's daily read
    # checks advisory ids only.
    assert "GHSA id" in readme and "CVE alias" in readme
    assert "checks advisory ids only" in readme
    # An unchanged EPSS file isn't read again, so a new id's score can wait a day.
    assert "can lag a day" in readme
    # The jobs are serialized by the run queue (a shared tag), not by the sensors.
    assert "`dd/warehouse-writer`" in readme and "one at a time" in readme
    # A run left STARTED by a dead worker holds the slot; a QUEUED run never times out.
    assert "hold the shared slot" in readme and "max_runtime_seconds" in readme
    assert "start_timeout_seconds" in readme and "QUEUED" in readme
    assert "not within 4 hours of the failure" in readme


def test_readme_says_the_dashboard_export_is_incomplete():
    readme = " ".join((Path(ROOT) / "README.md").read_text().split())
    assert "annotation layers" in readme and "not placed on a dashboard" in readme
    assert "run the instance's dashboard build script once" in readme


def test_manual_dbt_runs_pass_the_test_timeout():
    readme = (Path(ROOT) / "README.md").read_text()
    assert "-e PGOPTIONS='-c statement_timeout=15min'" in readme
    assert "dbt runs no hooks for data tests" in " ".join(readme.split())


def test_pyproject_says_what_cryptography_is_for():
    # Attachments aren't stored any more; the GitHub App client signs its JWTs with it.
    text = (Path(ROOT) / "pipelines" / "pyproject.toml").read_text()
    assert "attachments at rest" not in text
    assert "# RS256 signing of GitHub App JWTs" in text
    assert '"cryptography==50.0.2"' in text


def test_seed_guard_leniency_is_documented():
    readme = " ".join((Path(ROOT) / "README.md").read_text().split())
    assert "`.draft.csv`" in readme and "Dotfiles" in readme and ".dbtignore" in readme
    assert "fails the step instead" not in readme


def test_hackerone_rate_share_reaches_pipelines_and_is_documented():
    # The setting reaches pipelines through env_file, its default through hackerone's manifest.
    (hackerone,) = [m for m in _source_manifests() if m.name == "hackerone"]
    assert {s.name: s.default for s in hackerone.settings}["HACKERONE_RATE_SHARE"] == "90"
    example = (Path(ROOT) / ".env.example").read_text()
    assert "\nHACKERONE_RATE_SHARE=90\n" in example
    # Installs sharing one token share HackerOne's limits.
    assert "share a token" in " ".join(example.split())
    readme = " ".join((Path(ROOT) / "README.md").read_text().split())
    assert "HACKERONE_RATE_SHARE" in readme and "540 reads/min" in readme
    assert "half of HackerOne's limits" not in readme


def _watched_command(argv):
    """The service's own command, after the watchdog's `--`."""
    assert argv[0] == "/scripts/watchdog.sh"
    return argv[argv.index("--") + 1:]


def test_code_location_fails_lost_runs_before_it_starts():
    compose = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())
    command = _watched_command(compose["services"]["pipelines"]["command"])
    assert command[:3] == ["python", "-m", "data_dashboards.startup"]
    assert command[3:6] == ["dagster", "api", "grpc"]
    assert "data_dashboards.definitions" in command
    readme = " ".join((Path(ROOT) / "README.md").read_text().split())
    assert "Run worker lost: code server restarted" in readme
    assert "report_run_failed" not in readme
    # The cleanup can't tell a run launched by the dagster CLI elsewhere from a lost one.
    assert "started with the `dagster` CLI in another container" in readme


def test_code_location_is_one_process_without_a_heartbeat():
    # dagster code-server start runs the code in a worker that shuts itself down after 30 s
    # without a heartbeat (a laptop suspend) and is never restarted; the proxy kept answering
    # the old healthcheck. One `dagster api grpc` process without --heartbeat has no such
    # timer, and if it dies the container exits and the restart policy brings it back.
    service = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())["services"]["pipelines"]
    command = _watched_command(service["command"])
    assert command[:3] == ["python", "-m", "data_dashboards.startup"]
    assert command[3:6] == ["dagster", "api", "grpc"]
    assert "code-server" not in command
    assert not any(a.startswith("--heartbeat") for a in command)
    assert command[command.index("-p") + 1] == "4000"
    # Without it a definitions import error exits the process: a crash loop, and the webserver
    # and daemon never start. With it the error is served, shown in Dagster, and the
    # healthcheck reports it.
    assert "--lazy-load-user-code" in command
    assert service["restart"] == "unless-stopped"
    # tini as PID 1: forwards SIGTERM to the server and reaps dbt's orphaned children.
    assert service["init"] is True
    # The healthcheck lists the code location's definitions, not just a proxy ping.
    assert service["healthcheck"]["test"] == ["CMD", "python", "-m", "data_dashboards.healthcheck"]
    readme = " ".join((Path(ROOT) / "README.md").read_text().split())
    assert "`refresh_overdue`" in readme and "data_dashboards.healthcheck" in readme
    assert "docker compose up -d --build" in readme


WATCHDOG_MOUNT = "./scripts/watchdog.sh:/scripts/watchdog.sh:ro"


def _url_probe(url):
    return ["python", "-c", f"import urllib.request; urllib.request.urlopen('{url}', timeout=5)"]


# Probe, then (interval, failures, start grace, probe timeout, stop signal, kill after), from
# the plan's table (2026-12-09). Postgres counts pg_isready's 1 (in crash recovery) as alive.
WATCHED = {
    "postgres": (["pg_isready", "-q", "-h", "/var/run/postgresql", "-U", "postgres",
                  "-d", "postgres", "-t", "5"], ("30", "10", "300", "10", "INT", "60")),
    "superset": (_url_probe("http://localhost:8088/health"),
                 ("30", "10", "600", "15", "TERM", "30")),
    "pipelines": (["python", "-m", "data_dashboards.healthcheck", "--alive"],
                  ("60", "5", "120", "30", "TERM", "30")),
    "dagster-webserver": (_url_probe("http://localhost:3000/server_info"),
                          ("60", "5", "120", "15", "TERM", "30")),
    "dagster-daemon": (["dagster-daemon", "liveness-check"],
                       ("60", "5", "180", "30", "TERM", "30")),
}


def _watchdog_argv(service):
    # postgres keeps the image's argument handling: the watchdog is its entrypoint and the
    # postgres options stay the command.
    return (service.get("entrypoint") or []) + service["command"]


def test_watchdog_wraps_each_long_running_service():
    services = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())["services"]
    for name, (probe, timings) in WATCHED.items():
        service = services[name]
        assert service["init"] is True, name
        assert service["restart"] == "unless-stopped", name
        assert WATCHDOG_MOUNT in service["volumes"], name
        argv = _watchdog_argv(service)
        assert argv[0] == "/scripts/watchdog.sh", name
        assert argv[1:argv.index("--")] == probe, name
        env = service["environment"]
        assert env["WATCHDOG_ENABLED"] == "${WATCHDOG_ENABLED:-true}", name
        names = ("INTERVAL", "FAILURES", "START_SECONDS", "PROBE_TIMEOUT", "STOP_SIGNAL",
                 "KILL_AFTER")
        assert tuple(env[f"WATCHDOG_{n}"] for n in names) == timings, name
        assert env.get("WATCHDOG_OK_CODES") == ("0 1" if name == "postgres" else None), name
    postgres = services["postgres"]
    # docker stop (and a reboot) must let a fast shutdown finish, past the watchdog's own
    # KILL_AFTER, instead of Docker's 10 s default SIGKILL forcing crash recovery every time.
    assert postgres["stop_grace_period"] == "120s"
    assert int(postgres["environment"]["WATCHDOG_KILL_AFTER"]) < 120
    assert postgres["entrypoint"][0] == "/scripts/watchdog.sh"
    assert postgres["entrypoint"][-2:] == ["--", "docker-entrypoint.sh"]
    assert postgres["command"][0] == "postgres"
    assert services["superset"]["command"][-2:] == ["--", "/app/platform/bootstrap.sh"]
    assert _watched_command(services["dagster-webserver"]["command"])[0] == "dagster-webserver"
    assert _watched_command(services["dagster-daemon"]["command"])[:2] == ["dagster-daemon",
                                                                           "run"]
    # The pipelines image's entrypoint loads the secrets first, then runs the watchdog.
    assert services["pipelines"]["volumes"][-1] == WATCHDOG_MOUNT
    # the instance folder (its sources, packs and seeds; template P4a), the seeds platform
    # projects own (dashboard_markers.csv and news_watch.csv for the root project, asset_map.csv
    # for the HackerOne package), the dashboards bundle for the warm-up (read-only), the saved
    # production dbt state (scripts/test-changed.sh, go-live.sh), the source credentials,
    # pipelines.env, the watchdog
    assert len(services["pipelines"]["volumes"]) == 9
    assert services["pipelines"]["volumes"][0] == "${INSTANCE_DIR:-./instance-example}:/opt/instance:ro"
    assert services["pipelines"]["environment"]["INSTANCE_CODE_DIR"] == "/opt/instance"
    seeds = [v for v in services["pipelines"]["volumes"] if "/seeds" in v]
    instance = "${INSTANCE_DIR:-./instance-example}/seeds"
    assert seeds == [
        f"{instance}/dashboard_markers.csv:/opt/app/dbt/seeds/dashboard_markers.csv:ro",
        f"{instance}/news_watch.csv:/opt/app/dbt/seeds/news_watch.csv:ro",
        f"{instance}/asset_map.csv:"
        "/opt/app/data_dashboards/sources/hackerone/dbt/seeds/asset_map.csv:ro"]
    assert "dbt_state:/opt/app/state" in services["pipelines"]["volumes"]
    for name in ("dagster-webserver", "dagster-daemon", "superset", "postgres", "backup"):
        assert "dbt_state" not in json.dumps(services[name]), name
    # The image carries its git revision (go-live passes it), so the saved state can be matched
    # to the code that wrote it.
    # DD_REVISION (template P6)
    assert services["pipelines"]["build"]["args"]["REVISION"] == \
        "${DD_REVISION:-unknown}"


def _bare_ups(text: str) -> list[str]:
    """`docker compose up` commands that name no service (they'd start backup too)."""
    bad = []
    for m in re.finditer(r"docker compose up\b([^`\n#\"]*)", text):
        if text[max(0, m.start() - 6):m.start()] == "bare `":
            continue  # the sentence warning against one
        words = [w for w in m.group(1).split() if not w.startswith("-")]
        if not words:
            bad.append(m.group(0).strip())
    return bad


def test_no_bare_compose_up_is_ever_suggested(tmp_path):
    # A bare `docker compose up` starts backup too, which an install may keep stopped (owner,
    # 2026-12-16): docs and scripts always name the services.
    assert _bare_ups("docker compose up -d --build\n") == ["docker compose up -d --build"]
    assert _bare_ups("`docker compose up -d --no-deps superset`") == []
    paths = ["README.md", ".env.example", "scripts/setup.sh",
             *[p.relative_to(ROOT).as_posix() for p in (Path(ROOT) / "instance-example").rglob(
                 "*.md")]]
    found = {p: _bare_ups((Path(ROOT) / p).read_text()) for p in paths}
    assert not {p: b for p, b in found.items() if b}
    _, out = _run_setup(tmp_path)
    assert ("docker compose up -d --build postgres pipelines dagster-webserver dagster-daemon "
            "superset") in out
    assert "docker compose up -d --build backup" in out
    assert not _bare_ups(out)


def test_instance_mounts_read_only():
    # Template P4a: the instance folder (its code runs with the container's secrets) is mounted
    # read-only wherever it's mounted, whole only where code loads (pipelines, ci), and never
    # into the webserver or the daemon (runs execute in pipelines' code server).
    services = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())["services"]
    whole = "${INSTANCE_DIR:-./instance-example}:/opt/instance:ro"
    for name, service in services.items():
        for volume in service.get("volumes", []):
            if isinstance(volume, str) and volume.startswith("${INSTANCE_DIR"):
                assert volume.endswith(":ro"), (name, volume)
        assert (whole in service.get("volumes", [])) == (name in ("pipelines", "ci")), name
    for name in ("dagster-webserver", "dagster-daemon"):
        assert "INSTANCE" not in json.dumps(services[name]), name
    assert services["ci"]["environment"]["INSTANCE_CODE_DIR"] == "/opt/instance"
    # Security review P4a, finding 1: Superset gets no instance code (sources/, packs/) until
    # the toolkit needs a pack's dashboards (P5); then only those folders.
    for volume in services["superset"]["volumes"]:
        if isinstance(volume, str) and volume.startswith("${INSTANCE_DIR"):
            host = volume.split(":/app", 1)[0]
            assert "/packs" not in host and "/sources" not in host, volume
            assert host != "${INSTANCE_DIR:-./instance-example}", volume


def test_ci_service_is_isolated_and_hardened():
    compose = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())
    ci = compose["services"]["ci"]
    assert ci["profiles"] == ["ci"]
    assert ci["networks"] == ["ci"]  # shared only with postgres
    assert compose["networks"]["ci"]["internal"] is True
    assert set(compose["services"]["postgres"]["networks"]) == {"default", "ci"}
    others = [n for n, s in compose["services"].items()
              if n not in ("ci", "postgres") and "ci" in (s.get("networks") or [])]
    assert not others, others
    assert ci["cap_drop"] == ["ALL"]
    assert ci["read_only"] is True
    assert ci["security_opt"] == ["no-new-privileges:true"]
    tmp = [v for v in ci["volumes"] if isinstance(v, dict) and v.get("type") == "tmpfs"]
    assert tmp and tmp[0]["target"] == "/tmp"
    assert ci["environment"]["HOME"] == "/tmp"
    assert all(str(v).endswith(":ro") for v in ci["volumes"] if isinstance(v, str))
    assert ci["secrets"] == ["ci_db_password"]


def test_dockerignore_keeps_ignored_and_secret_files_out_of_the_image():
    ignored = (Path(ROOT) / "pipelines" / ".dockerignore").read_text().split()
    for pattern in (".venv", "**/__pycache__", "**/*.pyc", ".pytest_cache", "dbt/target",
                    "dbt/logs", "dbt/dbt_packages", "**/.env", "**/*.pem", "**/*.key",
                    "**/secrets", "**/.git"):
        assert pattern in ignored, pattern
    # every root .gitignore entry under pipelines/ is covered
    for line in (Path(ROOT) / ".gitignore").read_text().splitlines():
        if line.startswith("pipelines/"):
            assert line.removeprefix("pipelines/").rstrip("/") in ignored, line


def test_webserver_has_a_healthcheck():
    service = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())["services"][
        "dagster-webserver"]
    assert service["healthcheck"]["test"] == ["CMD", *_url_probe(
        "http://localhost:3000/server_info")]


def test_backup_has_no_watchdog():
    service = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())["services"]["backup"]
    assert "watchdog" not in json.dumps(service)


def test_backup_dump_has_a_timeout():
    service = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())["services"]["backup"]
    assert service["environment"]["BACKUP_TIMEOUT_MINUTES"] == "${BACKUP_TIMEOUT_MINUTES:-120}"
    script = (Path(ROOT) / "scripts" / "backup-loop.sh").read_text()
    assert re.search(r'^\s*if timeout "\$\{TIMEOUT_MINUTES\}m" pg_dump ', script, re.MULTILINE)
    assert "\nBACKUP_TIMEOUT_MINUTES=120\n" in (Path(ROOT) / ".env.example").read_text()


def test_backup_image_pins_age_on_postgres():
    services = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())["services"]
    dockerfile = (Path(ROOT) / "backup" / "Dockerfile").read_text()
    base = re.search(r"^FROM (\S+)$", dockerfile, re.MULTILINE)
    assert base and base.group(1) == services["postgres"]["image"]
    assert re.search(r"\bage=[0-9][0-9A-Za-z.+~-]*\b", dockerfile)
    assert services["backup"]["build"]["context"] == "./backup"
    assert services["backup"]["image"] == "data-dashboards/backup:local"
    # Root only for the install; the image's default user is the unprivileged postgres user.
    users = re.findall(r"^USER (\S+)$", dockerfile, re.MULTILINE)
    assert users and users[-1] == "postgres"


def test_backup_export_settings_are_wired():
    service = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())["services"]["backup"]
    env = service["environment"]
    assert env["BACKUP_EXPORT_DIR"] == "${BACKUP_EXPORT_DIR:-}"
    assert env["BACKUP_EXPORT_RECIPIENT"] == "${BACKUP_EXPORT_RECIPIENT:-}"
    assert env["BACKUP_EXPORT_EVERY_DAYS"] == "${BACKUP_EXPORT_EVERY_DAYS:-7}"
    assert env["BACKUP_EXPORT_KEEP"] == "${BACKUP_EXPORT_KEEP:-2}"
    assert env["BACKUP_TIMEOUT_MINUTES"] == "${BACKUP_TIMEOUT_MINUTES:-120}"
    assert "${BACKUP_EXPORT_DIR:-./backups/.export-off}:/export" in service["volumes"]
    assert service["secrets"] == ["postgres_password"]
    example = (Path(ROOT) / ".env.example").read_text()
    assert "\nBACKUP_EXPORT_DIR=\n" in example
    assert "\nBACKUP_EXPORT_RECIPIENT=\n" in example
    # Every file but local data and secrets (dumps, secrets/, .env, restores).
    skip = {".git", "backups", "secrets", "restore", ".venv", "node_modules", "__pycache__"}
    for path in Path(ROOT).rglob("*"):
        if (path.is_file() and not skip & set(path.relative_to(ROOT).parts)
                and not (path.name.startswith(".env") and path.name != ".env.example")
                and path.name != "test_repo_files.py"):
            assert b"BACKUP_EXPORT_PASSPHRASE" not in path.read_bytes(), path
    readme = (Path(ROOT) / "README.md").read_text()
    assert "age -d" in readme and "sha256sum -c" in readme
    script = (Path(ROOT) / "scripts" / "backup-loop.sh").read_text()
    assert re.search(r'timeout "\$\{TIMEOUT_MINUTES\}m" age -r ', script)
    assert "set -x" not in script


def test_no_service_mounts_the_docker_socket():
    compose = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())
    for name, service in compose["services"].items():
        assert not any("docker.sock" in str(v) for v in service.get("volumes") or []), name
    assert "docker.sock" not in (Path(ROOT) / "compose.yaml").read_text()


def test_watchdog_is_documented():
    assert "\nWATCHDOG_ENABLED=true\n" in (Path(ROOT) / ".env.example").read_text()
    readme = " ".join((Path(ROOT) / "README.md").read_text().split())
    for text in ("scripts/watchdog.sh", "WATCHDOG_ENABLED", "restart: unless-stopped",
                 "re-imports the exported dashboards", "RestartCount", "liveness-check",
                 "out of connection slots"):
        assert text in readme, text
    assert "Docker doesn't restart an unhealthy container by itself" not in readme


INSTANCE_SEEDS = {
    "remediation_deadlines.csv": "severity,deadline_days\ncritical,7\nhigh,30\n",
    "dashboard_markers.csv": "marker_date,label,kind,scope\n",
    "h1_weakness_families.csv": "weakness_name,family,practice\n",
    "h1_excluded_programs.csv": "program_handle,reason\n",
    "news_watch.csv": ("event_date,headline,publisher,source_url,kind,affects_series,"
                       "expected_direction,reviewer,reviewed_date\n"),
}


def test_instance_settings_seeds_exist_with_their_tests():
    # The seeds platform projects own: the example instance and the image's own copy (used when
    # no instance is mounted, as in the scratch dbt build) match. A pack's seeds are tested
    # with the pack.
    for name, folder in (("dashboard_markers.csv", "pipelines/dbt/seeds"),
                         ("news_watch.csv", "pipelines/dbt/seeds"),
                         ("asset_map.csv", "pipelines/data_dashboards/sources/hackerone/dbt/seeds")):
        content = (Path(ROOT) / "instance-example" / "seeds" / name).read_text()
        assert (Path(ROOT) / folder / name).read_text() == content, name
        assert content.count("\n") == 1, name  # header only
    assert (Path(ROOT) / "pipelines/dbt/seeds/dashboard_markers.csv").read_text() == (
        INSTANCE_SEEDS["dashboard_markers.csv"])
    seeds = {s["name"]: s for s in yaml.safe_load(
        (Path(ROOT) / "pipelines/dbt/models/seeds.yml").read_text())["seeds"]}
    markers = {c["name"]: c for c in seeds["dashboard_markers"]["columns"]}
    assert ({"accepted_values": {"arguments": {"values": ["process_change", "epss_model", "data"]}}}
            in markers["kind"]["data_tests"])


def _run_setup(tmp_path, *args):
    # Runs the real script in a copy of the repo layout, so nothing in the repo is touched.
    # scripts/sync is a stand-in here (sync has its own tests); setup must call it.
    (tmp_path / "scripts").mkdir(exist_ok=True)
    for name in ("setup.sh", "secret-files.txt"):
        shutil.copy(Path(ROOT) / "scripts" / name, tmp_path / "scripts" / name)
    # --secret-files: the platform's list plus an instance source's secret.
    (tmp_path / "scripts" / "sync").write_text(
        "#!/bin/sh\nif [ \"$1\" = --secret-files ]; then cat scripts/secret-files.txt; "
        "echo sources/alpha_client_id; else echo \"$@\" > sync-ran; fi\n")
    (tmp_path / "scripts" / "sync").chmod(0o755)
    shutil.copy(Path(ROOT) / ".env.example", tmp_path / ".env.example")
    result = subprocess.run(["bash", str(tmp_path / "scripts" / "setup.sh"), *args], check=True,
                            capture_output=True, text=True, timeout=60, cwd=tmp_path)
    assert (tmp_path / "sync-ran").read_text().strip() == "--env-only"
    return tmp_path / "secrets", result.stdout + result.stderr


def test_setup_script_creates_the_source_secret_files_empty(tmp_path):
    secrets, _ = _run_setup(tmp_path)
    sources = secrets / "sources"
    for m in _source_manifests():
        for name in m.secrets:
            assert (sources / name).read_text() == "", name
            assert not (secrets / name).exists(), name
            assert (sources / name).stat().st_mode & 0o777 == 0o644, name
    # secrets/ stays 700 (no other account on the laptop gets in); sources/ is 711 so the
    # container user, another uid, can open its files by name through the folder mount.
    assert secrets.stat().st_mode & 0o777 == 0o700
    assert sources.stat().st_mode & 0o777 == 0o711
    assert (secrets / "etl_db_password").stat().st_size > 0
    assert "GITHUB_ORG=" in (tmp_path / ".env").read_text()


def test_setup_script_copies_an_existing_flat_secret_into_sources(tmp_path):
    # An install from before secrets/sources keeps its filled-in credentials: an empty
    # sources/ file would win over them and turn the source off.
    (tmp_path / "secrets").mkdir(mode=0o700)
    (tmp_path / "secrets" / "github_app_id").write_text("s3cr3t-123\n")
    secrets, out = _run_setup(tmp_path)
    assert (secrets / "sources" / "github_app_id").read_text() == "s3cr3t-123\n"
    assert (secrets / "github_app_id").read_text() == "s3cr3t-123\n"  # the old copy is left alone
    # It says the flat copy should go, and how; never the value.
    assert "delete secrets/github_app_id" in out and "--migrate" in out
    assert "s3cr3t" not in out
    (secrets / "sources" / "github_app_id").write_text("456\n")
    _run_setup(tmp_path)
    assert (secrets / "sources" / "github_app_id").read_text() == "456\n"  # never overwritten


def test_setup_migrate_removes_flat_copies_only_when_they_match(tmp_path):
    (tmp_path / "secrets").mkdir(mode=0o700)
    (tmp_path / "secrets" / "github_app_id").write_text("s3cr3t-123\n")
    # An instance source's flat copy is migrated the same way (sync --secret-files lists it).
    (tmp_path / "secrets" / "alpha_client_id").write_text("old-id\n")
    secrets, _ = _run_setup(tmp_path)
    (secrets / "sources" / "alpha_client_id").write_text("new-id\n")  # changed since the copy
    secrets, out = _run_setup(tmp_path, "--migrate")
    assert not (secrets / "github_app_id").exists()
    assert (secrets / "sources" / "github_app_id").read_text() == "s3cr3t-123\n"
    assert (secrets / "alpha_client_id").read_text() == "old-id\n"  # differs: kept
    assert "removed  secrets/github_app_id" in out
    assert "secrets/alpha_client_id differs" in out
    for value in ("s3cr3t", "old-id", "new-id"):
        assert value not in out
    # Core secrets are never touched.
    assert (secrets / "etl_db_password").stat().st_size > 0


def test_setup_refuses_an_unknown_option(tmp_path):
    with pytest.raises(subprocess.CalledProcessError):
        _run_setup(tmp_path, "--delete-everything")


def test_secret_files_list_covers_core_and_source_secrets():
    lines = [line for line in (Path(ROOT) / "scripts" / "secret-files.txt").read_text()
             .splitlines() if line and not line.startswith("#")]
    sources = [line.removeprefix("sources/") for line in lines if line.startswith("sources/")]
    core = [line for line in lines if not line.startswith("sources/")]
    assert sources == [s for m in _source_manifests() for s in m.secrets]
    assert {"etl_db_password", "superset_warmup_password", "ci_db_password"} <= set(core)
    assert all(re.fullmatch(r"[a-z][a-z0-9_]*", name) for name in core + sources)
    # Core secrets are listed before source ones.
    assert lines == core + [f"sources/{s}" for s in sources]


def _talisman_policy():
    path = Path(ROOT) / "superset" / "talisman_policy.py"
    spec = importlib.util.spec_from_file_location("talisman_policy", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Shape of Superset 6.1's default (superset.config.TALISMAN_CONFIG), trimmed.
SUPERSET_DEFAULT_TALISMAN = {
    "content_security_policy": {
        "default-src": ["'self'"],
        "object-src": "'none'",
        "style-src": ["'self'", "'unsafe-inline'"],
        "script-src": ["'self'", "'strict-dynamic'"],
    },
    "content_security_policy_nonce_in": ["script-src"],
    "force_https": False,
}


@pytest.mark.parametrize("raw", [None, "", "false", "0", "no", "FALSE", " No "])
def test_talisman_policy_is_strict_by_default(raw):
    config = _talisman_policy().build_talisman_config(SUPERSET_DEFAULT_TALISMAN, raw)
    assert config == SUPERSET_DEFAULT_TALISMAN
    assert "'unsafe-eval'" not in config["content_security_policy"]["script-src"]


@pytest.mark.parametrize("raw", ["true", "1", "yes", "TRUE", " Yes "])
def test_talisman_policy_allows_eval_only_when_enabled(raw):
    default = copy.deepcopy(SUPERSET_DEFAULT_TALISMAN)
    config = _talisman_policy().build_talisman_config(default, raw)
    assert config["content_security_policy"]["script-src"] == [
        "'self'", "'strict-dynamic'", "'unsafe-eval'"]
    # Everything else is unchanged, and Superset's own default isn't modified.
    expected = copy.deepcopy(SUPERSET_DEFAULT_TALISMAN)
    expected["content_security_policy"]["script-src"].append("'unsafe-eval'")
    assert config == expected
    assert default == SUPERSET_DEFAULT_TALISMAN


def test_talisman_policy_adds_unsafe_eval_once():
    default = copy.deepcopy(SUPERSET_DEFAULT_TALISMAN)
    default["content_security_policy"]["script-src"].append("'unsafe-eval'")
    config = _talisman_policy().build_talisman_config(default, "true")
    assert config["content_security_policy"]["script-src"].count("'unsafe-eval'") == 1


@pytest.mark.parametrize("raw", ["ture", "on", "2", "enabled", "true false"])
def test_talisman_policy_rejects_other_values(raw):
    with pytest.raises(ValueError, match="SUPERSET_ALLOW_UNSAFE_EVAL"):
        _talisman_policy().build_talisman_config(SUPERSET_DEFAULT_TALISMAN, raw)


def test_unsafe_eval_setting_reaches_superset_only_and_is_documented():
    compose = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())
    for name, service in compose["services"].items():
        env = service.get("environment") or {}
        if name == "superset":
            assert env["SUPERSET_ALLOW_UNSAFE_EVAL"] == "${SUPERSET_ALLOW_UNSAFE_EVAL:-false}"
        else:
            assert "SUPERSET_ALLOW_UNSAFE_EVAL" not in env, name
    assert "\nSUPERSET_ALLOW_UNSAFE_EVAL=false\n" in (Path(ROOT) / ".env.example").read_text()
    assert "SUPERSET_ALLOW_UNSAFE_EVAL" in (Path(ROOT) / "README.md").read_text()
    config = (Path(ROOT) / "superset" / "superset_config.py").read_text()
    assert "build_talisman_config" in config and "SUPERSET_ALLOW_UNSAFE_EVAL" in config
    dockerfile = (Path(ROOT) / "superset" / "Dockerfile").read_text()
    assert "COPY talisman_policy.py /app/platform/talisman_policy.py" in dockerfile


def _brand_colors():
    path = Path(ROOT) / "superset" / "brand_colors.py"
    spec = importlib.util.spec_from_file_location("brand_colors", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("raw", [None, "", "  "])
def test_brand_colors_register_nothing_by_default(raw):
    assert _brand_colors().build_color_schemes(raw) == []


def test_brand_colors_register_brand_and_single_color_schemes():
    schemes = _brand_colors().build_color_schemes(" #112233, #aabbcc ,#445566")
    by_id = {s["id"]: s for s in schemes}
    assert set(by_id) == {"brand", "brand_single"}
    assert by_id["brand"]["colors"] == ["#112233", "#AABBCC", "#445566"]
    assert by_id["brand_single"]["colors"] == ["#112233"]
    for scheme in schemes:
        assert scheme["isDefault"] is False
        assert scheme["label"] and "description" in scheme


@pytest.mark.parametrize("raw", [
    "#12345", "123456", "#GGGGGG", "#112233,", "#112233,,#445566", "#1122334",
    ",".join(["#112233"] * 13),
])
def test_brand_colors_reject_bad_values(raw):
    with pytest.raises(ValueError, match="SUPERSET_BRAND_COLORS"):
        _brand_colors().build_color_schemes(raw)


def test_brand_colors_setting_reaches_superset_only_and_is_documented():
    compose = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())
    for name, service in compose["services"].items():
        env = service.get("environment") or {}
        if name == "superset":
            assert env["SUPERSET_BRAND_COLORS"] == "${SUPERSET_BRAND_COLORS:-}"
        else:
            assert "SUPERSET_BRAND_COLORS" not in env, name
    assert "\nSUPERSET_BRAND_COLORS=\n" in (Path(ROOT) / ".env.example").read_text()
    assert "SUPERSET_BRAND_COLORS" in (Path(ROOT) / "README.md").read_text()
    config = (Path(ROOT) / "superset" / "superset_config.py").read_text()
    assert "EXTRA_CATEGORICAL_COLOR_SCHEMES" in config and "SUPERSET_BRAND_COLORS" in config
    dockerfile = (Path(ROOT) / "superset" / "Dockerfile").read_text()
    assert "COPY brand_colors.py /app/platform/brand_colors.py" in dockerfile


def _theme_settings():
    path = Path(ROOT) / "superset" / "theme_settings.py"
    spec = importlib.util.spec_from_file_location("theme_settings", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


REMOVED_THEME_SETTINGS = ("SUPERSET_THEME_FILE", "SUPERSET_DARK_THEME_FILE")


@pytest.mark.parametrize("env", [{}, {"SUPERSET_THEME_FILE": ""},
                                 {"SUPERSET_DARK_THEME_FILE": "  ", "SUPERSET_THEME_FILE": None}])
def test_removed_theme_settings_are_fine_when_empty(env):
    assert _theme_settings().reject_removed_settings(env) is None


@pytest.mark.parametrize("name", REMOVED_THEME_SETTINGS)
def test_removed_theme_settings_stop_startup_and_point_to_the_themes_page(name):
    with pytest.raises(ValueError) as err:
        _theme_settings().reject_removed_settings({name: "/app/instance/dark_theme.json"})
    message = str(err.value)
    assert f"{name} was removed" in message
    assert "Settings > Themes" in message and f"remove the {name} line from .env" in message


def test_dataset_datetime_format_detection_is_off():
    # Superset 6.1's detector passes the schema as the catalog (get_df(sql, dataset.schema)), so on
    # Postgres it logs in to a database named after the schema and fails on every dataset refresh.
    config = (Path(ROOT) / "superset" / "superset_config.py").read_text()
    assert re.search(r"^DATASET_AUTO_DETECT_DATETIME_FORMATS = False$", config, re.MULTILINE)


def test_themes_are_chosen_in_superset_not_in_config():
    config = (Path(ROOT) / "superset" / "superset_config.py").read_text()
    # Config themes stay Superset's own, so a theme an admin picks isn't laid over another one.
    assert not re.search(r"^\s*THEME_(DEFAULT|DARK)\b.*=", config, re.MULTILINE)
    assert re.search(r"^ENABLE_UI_THEME_ADMINISTRATION = True$", config, re.MULTILINE)
    assert re.search(r"reject_removed_settings\(os\.environ\)", config)
    assert not (Path(ROOT) / "superset" / "theme_file.py").exists()
    dockerfile = (Path(ROOT) / "superset" / "Dockerfile").read_text()
    assert "COPY theme_settings.py /app/platform/theme_settings.py" in dockerfile
    assert "theme_file.py" not in dockerfile


def test_removed_theme_settings_reach_superset_only_to_be_refused_and_are_documented():
    compose = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())
    for name, service in compose["services"].items():
        env = service.get("environment") or {}
        for setting in REMOVED_THEME_SETTINGS:
            if name == "superset":
                assert env[setting] == f"${{{setting}:-}}"
            else:
                assert setting not in env, name
    example = (Path(ROOT) / ".env.example").read_text()
    readme = (Path(ROOT) / "README.md").read_text()
    # The README's upgrade note: both settings named as removed, a leftover line stops Superset,
    # and the theme moves to Settings > Themes. Checked by meaning, not one wording.
    note = re.search(r"Upgrading: (.*?Settings > Themes)", " ".join(readme.split()))
    assert note, "README lost the theme settings' upgrade note"
    note = note.group(1)
    assert "removed" in note and "stops Superset at startup" in note
    for setting in REMOVED_THEME_SETTINGS:
        assert not re.search(rf"^{setting}=", example, re.MULTILINE)
        assert f"{setting} was removed" in example
        assert setting in note
    assert "Settings > Themes" in example
    # The instance folder stays mounted read-only for instance scripts' files (a theme to add).
    volumes = compose["services"]["superset"]["volumes"]
    assert "${INSTANCE_DIR:-./instance-example}/superset:/app/instance:ro" in volumes


def _feature_flags():
    path = Path(ROOT) / "superset" / "feature_flags.py"
    spec = importlib.util.spec_from_file_location("feature_flags", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


TEMPLATE_SETTING = "SUPERSET_ENABLE_TEMPLATE_PROCESSING"


@pytest.mark.parametrize("raw", [None, "", "false", "0", "no", " No "])
def test_template_processing_is_off_by_default(raw):
    enabled = _talisman_policy().parse_bool(TEMPLATE_SETTING, raw)
    assert enabled is False
    assert "ENABLE_TEMPLATE_PROCESSING" not in _feature_flags().build_feature_flags({}, enabled)


@pytest.mark.parametrize("raw", ["true", "1", "yes", " TRUE "])
def test_template_processing_sets_the_flag_when_enabled(raw):
    enabled = _talisman_policy().parse_bool(TEMPLATE_SETTING, raw)
    flags = _feature_flags().build_feature_flags({}, enabled)
    assert flags == {"ENABLE_TEMPLATE_PROCESSING": True}


@pytest.mark.parametrize("enabled", [True, False])
def test_template_processing_keeps_other_feature_flags(enabled):
    existing = {"DASHBOARD_RBAC": True, "ALERT_REPORTS": False}
    flags = _feature_flags().build_feature_flags(existing, enabled)
    assert flags["DASHBOARD_RBAC"] is True and flags["ALERT_REPORTS"] is False
    assert flags.get("ENABLE_TEMPLATE_PROCESSING", False) is enabled
    assert existing == {"DASHBOARD_RBAC": True, "ALERT_REPORTS": False}


@pytest.mark.parametrize("raw", ["ture", "on", "2", "enabled", "true false"])
def test_template_processing_rejects_other_values(raw):
    with pytest.raises(ValueError, match=TEMPLATE_SETTING):
        _talisman_policy().parse_bool(TEMPLATE_SETTING, raw)


def test_template_processing_setting_reaches_superset_only_and_is_documented():
    compose = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())
    for name, service in compose["services"].items():
        env = service.get("environment") or {}
        if name == "superset":
            assert env[TEMPLATE_SETTING] == "${SUPERSET_ENABLE_TEMPLATE_PROCESSING:-false}"
        else:
            assert TEMPLATE_SETTING not in env, name
    assert f"\n{TEMPLATE_SETTING}=false\n" in (Path(ROOT) / ".env.example").read_text()
    assert TEMPLATE_SETTING in (Path(ROOT) / "README.md").read_text()
    config = (Path(ROOT) / "superset" / "superset_config.py").read_text()
    assert "FEATURE_FLAGS" in config and "build_feature_flags" in config
    assert TEMPLATE_SETTING in config
    dockerfile = (Path(ROOT) / "superset" / "Dockerfile").read_text()
    assert "COPY feature_flags.py /app/platform/feature_flags.py" in dockerfile


# No anonymous access (template P5.R): Superset's own login and roles only. Anonymous visitors
# get the empty Public role; nothing of ours filters their requests or opens a page to them.
GONE_SETTINGS = ("SUPERSET_PUBLIC_DASHBOARDS", "SUPERSET_ANALYST_PUBLIC_DASHBOARDS")


def test_no_anonymous_access_code_or_setting_is_left():
    assert not (Path(ROOT) / "superset" / "public_dashboards.py").exists()
    config = (Path(ROOT) / "superset" / "superset_config.py").read_text()
    for gone in ("_PUBLIC_DASHBOARDS", "_refuse_anonymous", "anonymous_chart_data",
                 "public_dashboards", "_ANALYST_MAY_PUBLISH", "check_publish_bind", *GONE_SETTINGS):
        assert gone not in config, gone
    assert re.search(r"^FLASK_APP_MUTATOR = _app_mutator$", config, re.MULTILINE)
    assert 'FEATURE_FLAGS["DASHBOARD_RBAC"] = True' in config
    compose = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())
    for name, service in compose["services"].items():
        env = service.get("environment") or {}
        for setting in GONE_SETTINGS:
            assert setting not in env, (name, setting)
    example = (Path(ROOT) / ".env.example").read_text()
    for setting in GONE_SETTINGS:
        assert setting not in example, setting
    dockerfile = (Path(ROOT) / "superset" / "Dockerfile").read_text()
    assert "public_dashboards" not in dockerfile


def _sql_functions():
    path = Path(ROOT) / "superset" / "sql_functions.py"
    spec = importlib.util.spec_from_file_location("sql_functions", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Superset 6.1's default postgresql set (superset/config.py), and the shape of the rest.
SUPERSET_DEFAULT_POSTGRES_FUNCTIONS = {
    "current_database", "current_schema", "current_user", "session_user", "current_setting",
    "version", "inet_client_addr", "inet_client_port", "inet_server_addr", "inet_server_port",
    "pg_read_file", "pg_ls_dir", "pg_read_binary_file", "database_to_xml",
    "database_to_xmlschema", "query_to_xml", "query_to_xmlschema", "table_to_xml",
    "table_to_xml_and_xmlschema", "query_to_xml_and_xmlschema", "table_to_xmlschema",
    "pg_sleep", "pg_terminate_backend",
}


def test_disallowed_sql_functions_keep_supersets_defaults_and_add_postgres_ones():
    default = {"postgresql": set(SUPERSET_DEFAULT_POSTGRES_FUNCTIONS), "mysql": {"user"},
               "sqlite": {"sqlite_version"}}
    result = _sql_functions().build_disallowed_functions(default)
    assert result["postgresql"] > SUPERSET_DEFAULT_POSTGRES_FUNCTIONS
    assert result["mysql"] == {"user"} and result["sqlite"] == {"sqlite_version"}
    for name in ("cursor_to_xml", "cursor_to_xmlschema", "schema_to_xml", "dblink",
                 "dblink_exec", "pg_stat_file", "lo_import", "lo_export", "lo_get", "lo_put",
                 "lo_from_bytea", "pg_ls_logdir", "set_config"):
        assert name in result["postgresql"], name
    assert default["postgresql"] == SUPERSET_DEFAULT_POSTGRES_FUNCTIONS  # not modified


def test_superset_config_extends_supersets_disallowed_functions():
    config = (Path(ROOT) / "superset" / "superset_config.py").read_text()
    assert "from superset.config import DISALLOWED_SQL_FUNCTIONS as _DEFAULT_DISALLOWED" in config
    assert re.search(r"^DISALLOWED_SQL_FUNCTIONS = .*build_disallowed_functions\(", config,
                     re.MULTILINE)
    dockerfile = (Path(ROOT) / "superset" / "Dockerfile").read_text()
    assert "COPY sql_functions.py /app/platform/sql_functions.py" in dockerfile


def _rate_limits():
    path = Path(ROOT) / "superset" / "rate_limits.py"
    spec = importlib.util.spec_from_file_location("rate_limits", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CHART_DATA_SETTING = "SUPERSET_CHART_DATA_RATE_LIMIT"
SUPERSET_APPLICATION_LIMIT = "50 per second"


def _limit_for(raw, path, authenticated):
    limit = _rate_limits().build_application_limit(
        SUPERSET_APPLICATION_LIMIT, raw, lambda: (path, authenticated))
    return limit()


@pytest.mark.parametrize("raw", [None, "", "  "])
def test_chart_data_limit_defaults_to_200_per_second(raw):
    assert _limit_for(raw, "/api/v1/chart/data", True) == "200 per second"


@pytest.mark.parametrize("raw, expected", [
    ("500 per second", "500 per second"), (" 300 PER Minute ", "300 per minute"),
    ("1 per hour", "1 per hour"), ("10000 per second", "10000 per second"),
])
def test_chart_data_limit_accepts_count_per_unit(raw, expected):
    assert _limit_for(raw, "/api/v1/chart/data", True) == expected


@pytest.mark.parametrize("path", [
    "/api/v1/chart/data", "/api/v1/chart/data/", "/api/v1/chart/data/abc123",
    "/api/v1/chart/42/data/", "/api/v1/chart/42/data",
])
def test_chart_data_limit_applies_to_authenticated_chart_data(path):
    assert _limit_for("300 per second", path, True) == "300 per second"


@pytest.mark.parametrize("path, authenticated", [
    ("/api/v1/chart/data", False),
    ("/api/v1/chart/42/data/", False),
    ("/login/", True), ("/login/", False),
    ("/api/v1/security/login", False),
    ("/api/v1/chart/", True), ("/api/v1/chart/datasets", True),
    ("/api/v1/dashboard/1/charts", True), ("/x/api/v1/chart/data", True),
])
def test_other_requests_keep_supersets_application_limit(path, authenticated):
    assert _limit_for("300 per second", path, authenticated) == SUPERSET_APPLICATION_LIMIT


def test_the_chart_data_limit_never_counts_anonymous_requests():
    import inspect

    assert "anonymous" not in inspect.signature(
        _rate_limits().build_application_limit).parameters.__repr__()


@pytest.mark.parametrize("raw", [
    "0 per second", "-5 per second", "10001 per second", "200", "per second", "200 per day",
    "200/second", "200 per second; 5 per minute", "2e2 per second", "200 per  second x",
])
def test_chart_data_limit_rejects_other_values(raw):
    with pytest.raises(ValueError, match=CHART_DATA_SETTING):
        _rate_limits().build_application_limit(SUPERSET_APPLICATION_LIMIT, raw, lambda: ("", False))


def test_superset_worker_count_is_a_documented_setting():
    # One gunicorn worker serialized a 24-chart dashboard on one core (2026-12-09).
    compose = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())
    env = compose["services"]["superset"]["environment"]
    assert env["SERVER_WORKER_AMOUNT"] == "${SUPERSET_WORKERS:-4}"
    assert "\nSUPERSET_WORKERS=4\n" in (Path(ROOT) / ".env.example").read_text()


def _connection_budget():
    path = Path(ROOT) / "superset" / "connection_budget.py"
    spec = importlib.util.spec_from_file_location("connection_budget", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_metadata_pool_is_explicit_and_never_exceeds_threads():
    # Before: SQLAlchemy's default 5 + 10 overflow per worker, beside up to 20 warehouse
    # connections (Superset opens analytics databases with NullPool), so 8 workers held 40 idle
    # metadata connections and charts hit "remaining connection slots are reserved" (2026-12-09).
    options = _connection_budget().metadata_engine_options(10)
    assert options["pool_size"] + options["max_overflow"] == 10
    assert options["pool_size"] == 5


def test_pipelines_reserve_covers_the_measured_peak():
    # Measured 2026-12-09 18:10-18:15, full refresh with both dashboards loading every minute:
    # etl 20 + dagster 2 + postgres 2 = 24; 40 leaves room for a second concurrent job.
    assert _connection_budget().OTHER_SERVICES_RESERVE == 40


@pytest.mark.parametrize("workers, max_connections", [("4", "150"), ("5", "150"), ("8", "210"),
                                                      ("1", "100"), (None, None), ("", "")])
def test_connection_budget_accepts_workers_that_fit(workers, max_connections):
    budget = _connection_budget()
    budget.check_connection_budget(workers, "10", max_connections)


@pytest.mark.parametrize("workers, max_connections, needed", [
    ("6", "150", "163"), ("8", "150", "203"), ("8", "200", "203"), ("5", "100", "143"),
    ("16", "200", "363"),
])
def test_connection_budget_refuses_workers_that_could_exhaust_postgres(
        workers, max_connections, needed):
    with pytest.raises(ValueError, match=rf"SUPERSET_WORKERS={workers}.*POSTGRES_MAX_CONNECTIONS"
                                         rf"={needed}"):
        _connection_budget().check_connection_budget(workers, "10", max_connections)


def test_no_accepted_worker_count_can_exhaust_postgres():
    budget = _connection_budget()
    for max_connections in range(budget.MIN_MAX_CONNECTIONS, budget.MAX_MAX_CONNECTIONS + 1):
        for workers in range(1, budget.MAX_WORKERS + 1):
            try:
                budget.check_connection_budget(str(workers), "10", str(max_connections))
            except ValueError:
                continue
            options = budget.metadata_engine_options(10)
            per_worker = options["pool_size"] + options["max_overflow"] + 10
            assert (workers * per_worker + budget.OTHER_SERVICES_RESERVE
                    + budget.SUPERUSER_RESERVED <= max_connections), (workers, max_connections)


@pytest.mark.parametrize("workers, threads, max_connections, setting", [
    ("0", "10", "150", "SUPERSET_WORKERS"), ("abc", "10", "150", "SUPERSET_WORKERS"),
    ("-1", "10", "150", "SUPERSET_WORKERS"), ("33", "10", "5000", "SUPERSET_WORKERS"),
    ("4", "0", "150", "SERVER_THREADS_AMOUNT"), ("4", "x", "150", "SERVER_THREADS_AMOUNT"),
    ("4", "10", "abc", "POSTGRES_MAX_CONNECTIONS"), ("4", "10", "10", "POSTGRES_MAX_CONNECTIONS"),
    ("4", "10", "5001", "POSTGRES_MAX_CONNECTIONS"),
])
def test_connection_budget_rejects_bad_values(workers, threads, max_connections, setting):
    with pytest.raises(ValueError, match=setting):
        _connection_budget().check_connection_budget(workers, threads, max_connections)


def test_connection_budget_is_wired_and_documented():
    compose = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())
    postgres = compose["services"]["postgres"]["command"]
    assert "max_connections=${POSTGRES_MAX_CONNECTIONS:-150}" in postgres
    env = compose["services"]["superset"]["environment"]
    assert env["POSTGRES_MAX_CONNECTIONS"] == "${POSTGRES_MAX_CONNECTIONS:-150}"
    assert env["SERVER_THREADS_AMOUNT"] == "10"
    example = (Path(ROOT) / ".env.example").read_text()
    assert "\nPOSTGRES_MAX_CONNECTIONS=150\n" in example
    readme = (Path(ROOT) / "README.md").read_text()
    assert "POSTGRES_MAX_CONNECTIONS" in readme
    # The reserve and the measurement behind it are documented, not a bare guess.
    for text in (example, readme):
        assert "pg_stat_activity" in text and "+ 40" in text and "24" in text
    config = (Path(ROOT) / "superset" / "superset_config.py").read_text()
    assert "SQLALCHEMY_ENGINE_OPTIONS = " in config and "check_connection_budget" in config
    dockerfile = (Path(ROOT) / "superset" / "Dockerfile").read_text()
    assert "COPY connection_budget.py /app/platform/connection_budget.py" in dockerfile


def test_chart_data_limit_setting_reaches_superset_only_and_is_documented():
    compose = yaml.safe_load((Path(ROOT) / "compose.yaml").read_text())
    for name, service in compose["services"].items():
        env = service.get("environment") or {}
        if name == "superset":
            assert env[CHART_DATA_SETTING] == "${SUPERSET_CHART_DATA_RATE_LIMIT:-200 per second}"
        else:
            assert CHART_DATA_SETTING not in env, name
    assert f"\n{CHART_DATA_SETTING}=200 per second\n" in (Path(ROOT) / ".env.example").read_text()
    assert CHART_DATA_SETTING in (Path(ROOT) / "README.md").read_text()
    config = (Path(ROOT) / "superset" / "superset_config.py").read_text()
    assert "RATELIMIT_APPLICATION = " in config and CHART_DATA_SETTING in config
    assert "build_application_limit" in config
    # Login limits stay Superset's own.
    assert not re.search(r"^(AUTH_RATE_LIMIT|AUTH_RATE_LIMITED|RATELIMIT_ENABLED)\b", config,
                         re.MULTILINE)
    dockerfile = (Path(ROOT) / "superset" / "Dockerfile").read_text()
    assert "COPY rate_limits.py /app/platform/rate_limits.py" in dockerfile


def test_setup_script_makes_no_attachment_key():
    text = (Path(ROOT) / "scripts" / "setup.sh").read_text()
    assert "attachment_key" not in text
    assert "attachments" not in text

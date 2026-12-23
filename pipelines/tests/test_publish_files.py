"""Publish readiness (template P8): the license and the docs a stranger needs, the CI workflow's
pinning and permissions, and no measured org figure in the README."""

import hashlib
import os
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(os.environ.get("REPO_ROOT") or Path(__file__).resolve().parents[2])
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
# SHA-256 of https://www.apache.org/licenses/LICENSE-2.0.txt
APACHE_2 = "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"


def test_publish_docs_exist():
    assert hashlib.sha256((ROOT / "LICENSE").read_bytes()).hexdigest() == APACHE_2
    notice = (ROOT / "NOTICE").read_text()
    for name in ("Apache Superset", "Dagster", "dbt", "psycopg2"):
        assert name in notice, name
    security = (ROOT / "SECURITY.md").read_text()
    assert "security advisor" in security.lower() and "latest" in security.lower()
    contributing = (ROOT / "CONTRIBUTING.md").read_text()
    for text in ("scripts/new-source", "scripts/test-changed.sh", "scripts/check-publishable.sh",
                 "instance", "ruff"):
        assert text in contributing, text


def test_readme_has_no_measured_org_numbers():
    # A private list of the org's measured figures, kept in the instance repo, never here.
    path = os.environ.get("ORG_NUMBERS_FILE")
    if not path:
        pytest.skip("ORG_NUMBERS_FILE not set")
    figures = [line.strip() for line in Path(path).read_text().splitlines()
               if line.strip() and not line.startswith("#")]
    readme = (ROOT / "README.md").read_text()
    found = [f for f in figures if re.search(rf"(?<![\w.]){re.escape(f)}(?![\w])", readme)]
    assert not found, f"{len(found)} measured figure(s) in the README"


def _uses():
    flow = yaml.safe_load(WORKFLOW.read_text())
    return flow, [step["uses"] for job in flow["jobs"].values()
                  for step in job.get("steps", []) if "uses" in step]


def test_actions_pinned_by_sha():
    _, uses = _uses()
    assert uses
    for ref in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+(/[\w./-]+)?@[0-9a-f]{40}", ref), ref
    # each pin names its release in a comment on the same line
    for line in WORKFLOW.read_text().splitlines():
        if "uses:" in line:
            assert re.search(r"@[0-9a-f]{40} # v\d", line), line


def test_ci_has_no_secrets():
    flow, _ = _uses()
    text = WORKFLOW.read_text()
    assert "secrets." not in text and "pull_request_target" not in text
    assert flow["permissions"] == {"contents": "read"}
    for job in flow["jobs"].values():
        assert "permissions" not in job or job["permissions"] == {"contents": "read"}
    # never a bare compose up (it would start backup); the demo smoke owns its own project
    assert "docker compose up" not in text


def test_ruff_config_targets_the_python_in_use():
    config = (ROOT / "ruff.toml").read_text()
    assert 'target-version = "py313"' in config
    assert "ruff==" not in (ROOT / "pipelines" / "pyproject.toml").read_text()  # CI pins it
    assert re.search(r"version: \"\d+\.\d+\.\d+\"", WORKFLOW.read_text())

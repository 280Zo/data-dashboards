"""The dashboard toolkit's own tests (superset/toolkit/tests, template P5), run in this image:
the toolkit needs only the standard library and requests, which this image has too."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = os.environ.get("REPO_ROOT")


@pytest.mark.skipif(not ROOT, reason="REPO_ROOT not set (repo not mounted)")
def test_toolkit_suite_passes():
    superset = Path(ROOT) / "superset"
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "toolkit/tests"],
        cwd=superset, env={**os.environ, "PYTHONPATH": str(superset),
                           "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-1000:]
    assert " passed" in done.stdout


@pytest.mark.skipif(not ROOT, reason="REPO_ROOT not set (repo not mounted)")
def test_the_superset_image_carries_the_toolkit():
    # Into the folder the base image already puts on PYTHONPATH (/app/pythonpath), every module
    # file named, so a new toolkit module fails this test until the image copies it.
    dockerfile = (Path(ROOT) / "superset" / "Dockerfile").read_text().replace("\\\n", " ")
    line = next(ln for ln in dockerfile.splitlines() if "/app/pythonpath/toolkit/" in ln)
    copied = {p.split("/")[-1] for p in line.split()[1:-1] if not p.startswith("--")}
    modules = {p.name for p in (Path(ROOT) / "superset" / "toolkit").glob("*.py")}
    assert copied == modules
    assert "ENV PYTHONPATH" not in dockerfile  # the base image's stays as it is
    # COPY --chmod=0644 also set the folder to 0644 (deploy of 2026-12-16): no --chmod on that
    # copy, and the folder made searchable after it.
    assert "--chmod" not in line
    assert "chmod 0755 /app/pythonpath/toolkit " in dockerfile
    themes = next(ln for ln in dockerfile.splitlines() if "/app/pythonpath/toolkit/themes/" in ln
                  and ln.startswith("COPY"))
    shipped = {p.name for p in (Path(ROOT) / "superset" / "toolkit" / "themes").glob("*.json")}
    assert {p.split("/")[-1] for p in themes.split()[1:-1]} == shipped
    assert "/app/pythonpath/toolkit/themes \\" in (Path(ROOT) / "superset" / "Dockerfile"
                                                   ).read_text()

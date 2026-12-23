"""The dbt work folder scripts/test-changed.sh and go-live.sh build in the ci container, laid
out as the live install has it: a copy of the root project and, beside it, of the platform
package (packages.yml names platform packages as ../data_dashboards/...); the seeds the live
install mounts as single files copied where it mounts them (compose.yaml: pipelines); and
packages.yml rewritten for the enabled sources and packs, the instance's included (those stay
in the read-only instance mount; an instance pack reads its seeds from the instance's seeds
folder itself).

  python -m data_dashboards.devtools.dbt_workdir <work folder> <root project> <seeds folder>

Prints the dbt project folder. Both it and the image (Dockerfile) give the root project the
install's name (DBT_PROJECT_NAME), so dbt's node ids match production's:

  python -m data_dashboards.devtools.dbt_workdir name <root project>
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from .. import discovery
from .sync import DBT_PROJECT_DEFAULT, render_dbt_project_name, render_packages_yml

PLATFORM = Path(__file__).resolve().parents[1]
# Seeds of the instance's flat seeds folder that platform projects own, and where (relative to
# the work folder) compose mounts each.
SINGLE_SEEDS = {
    "dashboard_markers.csv": "dbt/seeds",
    "news_watch.csv": "dbt/seeds",
    "asset_map.csv": "data_dashboards/sources/hackerone/dbt/seeds",
}


def prepare(work: Path, root_project: Path, seeds: Path) -> Path:
    dbt, platform = work / "dbt", work / "data_dashboards"
    for folder in (dbt, platform):
        shutil.rmtree(folder, ignore_errors=True)
    shutil.copytree(root_project, dbt,
                    ignore=shutil.ignore_patterns("target", "logs", "seeds", "dbt_packages"))
    shutil.copytree(PLATFORM, platform, ignore=shutil.ignore_patterns("__pycache__", "target",
                                                                     "dbt_packages", "logs"))
    for name, folder in SINGLE_SEEDS.items():
        (work / folder).mkdir(parents=True, exist_ok=True)
        shutil.copyfile(seeds / name, work / folder / name)
    (dbt / "packages.yml").write_text(
        render_packages_yml(discovery.sources(), discovery.packs(), dbt))
    set_project_name(dbt)
    return dbt


def set_project_name(dbt: Path) -> str:
    name = (os.environ.get("DBT_PROJECT_NAME") or "").strip() or DBT_PROJECT_DEFAULT
    project = dbt / "dbt_project.yml"
    project.write_text(render_dbt_project_name(project.read_text(), name))
    return name


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "name":
        try:
            print(f"dbt project name: {set_project_name(Path(argv[1]))}")
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 1
        return 0
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    print(prepare(Path(argv[0]), Path(argv[1]), Path(argv[2])))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

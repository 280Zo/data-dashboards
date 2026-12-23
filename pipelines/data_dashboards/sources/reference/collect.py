"""Collect the reference catalogs, one phase (ops.collection_runs row) per dataset.

A dataset failing doesn't stop the others. The interest set (CVE and GHSA ids in our data)
is read once per run, only when EPSS or OSV runs; if staging can't be read, those two fail
with interest_set_unavailable and the complete catalogs still load."""

import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from ...framework.http import RequestStats
from ...framework.runs import CollectionRun, collection_run
from . import common, cwe, epss, kev, osv, owasp
from .common import DATASETS, SOURCE, InterestUnavailable

log = logging.getLogger(__name__)


def parse_datasets(raw: str | None) -> tuple[str, ...]:
    """REFERENCE_DATASETS: comma-separated names; empty = all five, "none" = none."""
    raw = (raw or "").strip()
    if not raw:
        return DATASETS
    if raw.lower() == "none":
        return ()
    names = [v.strip() for v in raw.split(",")]
    for name in names:
        if name not in DATASETS:
            raise ValueError(f"REFERENCE_DATASETS: {name[:63]!r} isn't one of "
                             f"{', '.join(DATASETS)}")
    return tuple(d for d in DATASETS if d in names)


def _delta(before: RequestStats, after: RequestStats) -> RequestStats:
    return RequestStats(requests=after.requests - before.requests,
                        retries=after.retries - before.retries,
                        http_429=after.http_429 - before.http_429,
                        http_errors=after.http_errors - before.http_errors)


def collect(conn, downloader, run_id: str, now: datetime, datasets: tuple[str, ...],
            ecosystems: tuple[str, ...], workdir: Path,
            interest_loader: Callable | None = None) -> dict[str, dict]:
    results: dict[str, dict] = {}
    interest: dict = {}

    def interest_set() -> set[str]:
        if not interest:
            try:
                interest["ids"] = (interest_loader or common.interest_ids)(conn)
            except InterestUnavailable as err:
                interest["error"] = str(err)
        if "error" in interest:
            raise InterestUnavailable(interest["error"])
        return interest["ids"]

    def turned_off(run):
        run.status_override, run.error_class = "skipped", "turned_off"

    bodies = {
        "kev": lambda run: kev.collect(conn, downloader, run, workdir, now),
        "epss": lambda run: epss.collect(conn, downloader, run, workdir, now, interest_set()),
        "cwe": lambda run: cwe.collect(conn, downloader, run, workdir, now),
        "owasp": lambda run: owasp.collect(conn, downloader, run, workdir, now),
        "osv": lambda run: osv.collect(conn, downloader, run, workdir, now, interest_set(),
                                       ecosystems),
    }
    for name in DATASETS:
        body = bodies[name] if name in datasets else turned_off
        before = RequestStats(**vars(downloader.stats))
        run = CollectionRun(run_id, SOURCE, name)
        try:
            with collection_run(conn, run_id, SOURCE, name) as run:
                try:
                    body(run)
                finally:
                    run.stats = _delta(before, downloader.stats)
        except Exception as exc:
            error_class = getattr(exc, "error_class", None) or type(exc).__name__
            log.warning("Reference dataset %s failed: %s", name, error_class)
            results[name] = {"status": "failure", "seen": run.records_seen,
                             "new": run.records_new, "error_class": error_class}
            continue
        results[name] = {"status": run.status_override or "success", "seen": run.records_seen,
                         "new": run.records_new, "error_class": run.error_class}
    return results

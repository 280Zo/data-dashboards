import json
from datetime import timedelta

import pytest
from reference_fixtures import NOW, FakeConn, FakeDownloader, install_store, new_run

from data_dashboards.sources.reference import owasp
from data_dashboards.sources.reference.common import FormatChanged
from data_dashboards.sources.reference.download import DownloadError

SHA = "0123456789abcdef0123456789abcdef01234567"

ACCESS = """# A01:2025 Broken Access Control ![icon](../assets/icon.png){: style="height:80px"}

## Background.

Access control enforces policy. CWE-200 is discussed here in passing.

## Score table.

| CWEs Mapped | Max Incidence Rate |
|---|---|
| 40 | 20.15% |

## List of Mapped CWEs

* [CWE-22 Improper Limitation of a Pathname to a Restricted Directory ('Path Traversal')](https://cwe.mitre.org/data/definitions/22.html)

* [CWE-23 Relative Path Traversal](https://cwe.mitre.org/data/definitions/23.html)

* [CWE-1275 Sensitive Cookie with Improper SameSite Attribute](https://cwe.mitre.org/data/definitions/1275.html)

* [CWE-23 Relative Path Traversal](https://cwe.mitre.org/data/definitions/23.html)
"""

INJECTION = """# A05:2025 Injection

## Description.

Text.

## Mapped CWEs

- CWE-79 Improper Neutralization of Input During Web Page Generation
- CWE-89 SQL Injection

## References

- See CWE-1000 for the research view.
"""

NAMES = ["A01_2025-Broken_Access_Control.md", "A02_2025-Security_Misconfiguration.md",
         "A03_2025-Software_Supply_Chain_Failures.md", "A04_2025-Cryptographic_Failures.md",
         "A05_2025-Injection.md", "A06_2025-Insecure_Design.md",
         "A07_2025-Authentication_Failures.md", "A08_2025-Software_or_Data_Integrity_Failures.md",
         "A09_2025-Security_Logging_and_Alerting_Failures.md",
         "A10_2025-Mishandling_of_Exceptional_Conditions.md"]


def generic(name):
    rank = name[1:3]
    return f"# A{rank}:2025\n\n## List of Mapped CWEs\n\n* [CWE-{rank}0 Something](x)\n"


def site(pages=None, names=NAMES, extra=("index.md", "A00_2025-Introduction.md", "assets")):
    pages = {**{n: generic(n) for n in names}, "A01_2025-Broken_Access_Control.md": ACCESS,
             "A05_2025-Injection.md": INJECTION, **(pages or {})}
    listing = [{"name": n, "type": "file"} for n in names]
    listing += [{"name": n, "type": "dir" if n == "assets" else "file"} for n in extra]
    files = {owasp.COMMITS_URL: json.dumps([{"sha": SHA}]).encode(),
             owasp.contents_url(SHA): json.dumps(listing).encode()}
    for name in names:
        files[owasp.raw_url(SHA, name)] = pages[name].encode()
    return files


@pytest.fixture
def store(monkeypatch):
    return install_store(monkeypatch)


def run_owasp(store, tmp_path, files):
    dl = FakeDownloader(files, store)
    run = new_run("owasp")
    owasp.collect(FakeConn(store), dl, run, tmp_path, NOW)
    return run, dl


def test_cwe_lists_of_the_ten_2025_categories_from_markdown(store, tmp_path):
    run, _ = run_owasp(store, tmp_path, site())
    records = {r["natural_id"]: r["payload"] for r in store.rows["owasp"]}
    assert sorted(records) == [f"2025:A{n:02d}" for n in range(1, 11)]
    assert records["2025:A01"] == {
        "category_id": "A01:2025", "edition": "2025", "rank": 1,
        "title": "Broken Access Control", "cwe_ids": ["CWE-22", "CWE-23", "CWE-1275"],
        "source_url": f"https://github.com/OWASP/Top10/blob/{SHA}/2025/docs/en/"
                      "A01_2025-Broken_Access_Control.md",
        "commit_sha": SHA,
    }
    assert records["2025:A05"]["cwe_ids"] == ["CWE-79", "CWE-89"]
    assert records["2025:A08"]["title"] == "Software or Data Integrity Failures"
    [listing] = store.listings
    assert listing["scope_id"] == "2025" and listing["complete"] is True
    assert store.cursors["owasp:commit"] == SHA
    assert run.records_seen == 10


def test_the_commit_sha_is_left_out_of_the_hash(store, tmp_path):
    run_owasp(store, tmp_path, site())
    from data_dashboards.framework.raw_store import content_hash

    row = store.rows["owasp"][0]
    moved = {**row["payload"], "commit_sha": "f" * 40, "source_url": "elsewhere"}
    assert row["content_hash"] == content_hash("owasp", row["natural_id"], moved,
                                               owasp.VOLATILE_KEYS)


def test_a_page_without_the_mapped_cwes_section_is_format_changed(store, tmp_path):
    page = ACCESS.split("## List of Mapped CWEs")[0]
    with pytest.raises(FormatChanged):
        run_owasp(store, tmp_path, site({"A01_2025-Broken_Access_Control.md": page}))
    assert store.rows == {}


def test_a_section_with_no_cwe_ids_is_format_changed(store, tmp_path):
    page = "# A05:2025 Injection\n\n## Mapped CWEs\n\nNone yet.\n\n## References\n\nCWE-79\n"
    with pytest.raises(FormatChanged):
        run_owasp(store, tmp_path, site({"A05_2025-Injection.md": page}))


@pytest.mark.parametrize("names", [NAMES[:9], NAMES + ["A11_2025-Extra.md"],
                                   NAMES[:9] + ["A09_2025-Duplicate.md"]])
def test_a_category_count_other_than_ten_is_format_changed(store, tmp_path, names):
    with pytest.raises(FormatChanged):
        run_owasp(store, tmp_path, site(names=names))


def test_an_unexpected_commit_answer_is_format_changed(store, tmp_path):
    files = site()
    files[owasp.COMMITS_URL] = json.dumps([{"sha": "not-a-sha"}]).encode()
    with pytest.raises(FormatChanged):
        run_owasp(store, tmp_path, files)


def test_same_commit_as_last_time_reads_no_pages(store, tmp_path):
    store.cursors["owasp:commit"] = SHA
    run, dl = run_owasp(store, tmp_path, site())
    assert dl.urls() == [owasp.COMMITS_URL]
    assert run.error_class == "unchanged" and store.rows == {}


def test_read_weekly(store, tmp_path):
    store.cursors["owasp:checked_at"] = (NOW - timedelta(days=1)).isoformat()
    run, dl = run_owasp(store, tmp_path, site())
    assert dl.calls == [] and run.error_class == "not_due"


def test_a_failed_page_download_stores_nothing(store, tmp_path):
    files = site()
    files[owasp.raw_url(SHA, NAMES[3])] = DownloadError("http_404")
    with pytest.raises(DownloadError):
        run_owasp(store, tmp_path, files)
    assert store.rows == {} and "owasp:commit" not in store.cursors

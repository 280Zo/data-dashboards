import io

import pytest
import requests
import requests.adapters
from requests.structures import CaseInsensitiveDict

from data_dashboards.sources.reference.download import DownloadError, Downloader, TooLarge


class FakeAdapter(requests.adapters.BaseAdapter):
    """url -> list of (status, headers, body), served in order (the last one repeats), or a
    callable taking the request."""

    def __init__(self, routes):
        super().__init__()
        self.routes = routes
        self.sent: list[requests.PreparedRequest] = []

    def send(self, request, **kwargs):
        self.sent.append(request)
        route = self.routes[request.url]
        if callable(route):
            status, headers, body = route(request)
        else:
            status, headers, body = route.pop(0) if len(route) > 1 else route[0]
        resp = requests.Response()
        resp.status_code = status
        resp.headers = CaseInsensitiveDict(headers)
        resp.raw = io.BytesIO(body)
        resp.url = request.url
        resp.request = request
        resp.connection = self
        return resp

    def close(self):
        pass


def downloader(routes, **kw):
    session = requests.Session()
    adapter = FakeAdapter(routes)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return Downloader(session=session, sleep=lambda s: None, **kw), adapter


URL = "https://example.test/feed.json"


def test_streamed_size_over_the_cap_is_too_large_and_nothing_is_kept(tmp_path):
    dl, _ = downloader({URL: [(200, {}, b"x" * 5000)]})
    dest = tmp_path / "feed.json"
    with pytest.raises(TooLarge) as err:
        dl.fetch(URL, dest, max_bytes=1000)
    assert err.value.error_class == "too_large"
    assert list(tmp_path.iterdir()) == []


def test_declared_size_over_the_cap_is_too_large_before_reading(tmp_path):
    dl, _ = downloader({URL: [(200, {"Content-Length": "5000"}, b"")]})
    with pytest.raises(TooLarge):
        dl.fetch(URL, tmp_path / "f", max_bytes=1000)
    assert list(tmp_path.iterdir()) == []


def test_a_file_within_the_cap_is_written_with_its_validators(tmp_path):
    dl, _ = downloader({URL: [(200, {"ETag": '"v1"', "Last-Modified": "Wed, 02 Dec 2026 10:00:00 GMT"},
                               b"hello")]})
    got = dl.fetch(URL, tmp_path / "f", max_bytes=5)
    assert not got.unchanged
    assert got.path.read_bytes() == b"hello" and got.size == 5
    assert got.validators == {"etag": '"v1"', "last_modified": "Wed, 02 Dec 2026 10:00:00 GMT"}
    assert dl.stats.requests == 1


def test_redirect_is_followed(tmp_path):
    other = "https://cdn.example.test/feed.json"
    dl, adapter = downloader({URL: [(302, {"Location": other}, b"")],
                              other: [(200, {}, b"data")]})
    got = dl.fetch(URL, tmp_path / "f", max_bytes=100)
    assert got.path.read_bytes() == b"data"
    assert [r.url for r in adapter.sent] == [URL, other]


def test_redirect_to_plain_http_is_refused(tmp_path):
    dl, _ = downloader({URL: [(301, {"Location": "http://example.test/feed.json"}, b"")]})
    with pytest.raises(DownloadError) as err:
        dl.fetch(URL, tmp_path / "f", max_bytes=100)
    assert err.value.error_class == "not_https"


def test_too_many_redirects(tmp_path):
    dl, _ = downloader({URL: [(302, {"Location": URL}, b"")]}, max_redirects=2)
    with pytest.raises(DownloadError) as err:
        dl.fetch(URL, tmp_path / "f", max_bytes=100)
    assert err.value.error_class == "too_many_redirects"


def test_not_modified_skips_the_body(tmp_path):
    def route(request):
        if request.headers.get("If-None-Match") == '"v1"':
            return 304, {}, b""
        return 200, {"ETag": '"v2"'}, b"new"

    dl, adapter = downloader({URL: route})
    got = dl.fetch(URL, tmp_path / "f", max_bytes=100, validators={"etag": '"v1"'})
    assert got.unchanged and got.path is None
    assert got.validators == {"etag": '"v1"'}
    assert not (tmp_path / "f").exists()
    assert adapter.sent[0].headers["If-None-Match"] == '"v1"'


def test_same_etag_on_a_full_answer_counts_as_unchanged(tmp_path):
    # A server that ignores conditional headers but still names the same version.
    dl, _ = downloader({URL: [(200, {"ETag": '"v1"'}, b"same")]})
    got = dl.fetch(URL, tmp_path / "f", max_bytes=100, validators={"etag": '"v1"'})
    assert got.unchanged
    assert not (tmp_path / "f").exists()


def test_same_last_modified_counts_as_unchanged(tmp_path):
    stamp = "Wed, 02 Dec 2026 10:00:00 GMT"
    dl, adapter = downloader({URL: [(200, {"Last-Modified": stamp}, b"same")]})
    got = dl.fetch(URL, tmp_path / "f", max_bytes=100, validators={"last_modified": stamp})
    assert got.unchanged
    assert adapter.sent[0].headers["If-Modified-Since"] == stamp


def test_http_errors_name_the_status(tmp_path):
    dl, _ = downloader({URL: [(404, {}, b"")]})
    with pytest.raises(DownloadError) as err:
        dl.fetch(URL, tmp_path / "f", max_bytes=100)
    assert err.value.error_class == "http_404"


def test_server_errors_are_retried(tmp_path):
    dl, adapter = downloader({URL: [(503, {}, b""), (200, {}, b"ok")]})
    got = dl.fetch(URL, tmp_path / "f", max_bytes=100)
    assert got.path.read_bytes() == b"ok"
    assert len(adapter.sent) == 2 and dl.stats.retries == 1


def test_only_https_urls(tmp_path):
    dl, _ = downloader({})
    with pytest.raises(DownloadError) as err:
        dl.fetch("http://example.test/x", tmp_path / "f", max_bytes=100)
    assert err.value.error_class == "not_https"

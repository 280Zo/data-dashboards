"""Download public catalog files to disk with a size cap.

ApiClient reads whole bodies into memory; catalog files run to a gigabyte (an OSV ecosystem),
so this streams each body to a file, counting bytes, and stops at the cap. https only, also
after redirects (followed by hand, at most max_redirects). With the validators of the last
download (ETag, Last-Modified), a 304 or a 200 naming the same version comes back as
`unchanged` without reading the body. Errors carry a short error_class (too_large, http_404,
not_https, ...)."""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests

from ...framework.http import RequestStats

log = logging.getLogger(__name__)

CHUNK = 1024 * 1024
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})


class DownloadError(RuntimeError):
    def __init__(self, error_class: str, message: str | None = None) -> None:
        super().__init__(message or error_class)
        self.error_class = error_class


class TooLarge(DownloadError):
    def __init__(self, message: str | None = None) -> None:
        super().__init__("too_large", message)


@dataclass
class Fetched:
    path: Path | None
    unchanged: bool
    validators: dict[str, str] = field(default_factory=dict)
    size: int = 0


def _validators(resp: requests.Response) -> dict[str, str]:
    out = {}
    if resp.headers.get("ETag"):
        out["etag"] = resp.headers["ETag"]
    if resp.headers.get("Last-Modified"):
        out["last_modified"] = resp.headers["Last-Modified"]
    return out


def _same_version(old: dict[str, str], new: dict[str, str]) -> bool:
    if old.get("etag") and new.get("etag"):
        return old["etag"] == new["etag"]
    return bool(old.get("last_modified")) and old.get("last_modified") == new.get("last_modified")


class Downloader:
    def __init__(self, session: requests.Session | None = None,
                 timeout: tuple[float, float] = (15.0, 120.0), max_redirects: int = 5,
                 max_retries: int = 2, sleep: Callable[[float], None] = time.sleep) -> None:
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": "data-dashboards-reference"})
        self.timeout = timeout
        self.max_redirects = max_redirects
        self.max_retries = max_retries
        self._sleep = sleep
        self.stats = RequestStats()

    def _get(self, url: str, headers: dict) -> requests.Response:
        attempt = 0
        while True:
            self.stats.requests += 1
            try:
                resp = self.session.get(url, headers=headers, stream=True, allow_redirects=False,
                                        timeout=self.timeout)
            except (requests.ConnectionError, requests.Timeout) as exc:
                if attempt >= self.max_retries:
                    raise DownloadError("timeout" if isinstance(exc, requests.Timeout)
                                        else "connection_error") from None
                self.stats.retries += 1
                self._sleep(5.0 * 2**attempt)
                attempt += 1
                continue
            if resp.status_code in RETRY_STATUSES and attempt < self.max_retries:
                if resp.status_code == 429:
                    self.stats.http_429 += 1
                resp.close()
                self.stats.retries += 1
                self._sleep(5.0 * 2**attempt)
                attempt += 1
                continue
            if resp.status_code >= 400:
                self.stats.http_errors += 1
            return resp

    def fetch(self, url: str, dest: Path, max_bytes: int, validators: dict | None = None,
              headers: dict | None = None) -> Fetched:
        """Write the body at `url` to `dest` (nothing is left there on failure)."""
        old = dict(validators or {})
        request_headers = dict(headers or {})
        if old.get("etag"):
            request_headers["If-None-Match"] = old["etag"]
        if old.get("last_modified"):
            request_headers["If-Modified-Since"] = old["last_modified"]
        for _ in range(self.max_redirects + 1):
            if urlsplit(url).scheme != "https":
                raise DownloadError("not_https")
            resp = self._get(url, request_headers)
            try:
                if resp.status_code in REDIRECT_STATUSES:
                    location = resp.headers.get("Location")
                    if not location:
                        raise DownloadError("redirect_without_location")
                    url = urljoin(url, location)
                    continue
                if resp.status_code == 304 and old:
                    return Fetched(None, True, old, 0)
                if resp.status_code != 200:
                    raise DownloadError(f"http_{resp.status_code}")
                new = _validators(resp)
                if old and _same_version(old, new):
                    return Fetched(None, True, old, 0)
                size = self._write(resp, dest, max_bytes)
                return Fetched(dest, False, new, size)
            finally:
                resp.close()
        raise DownloadError("too_many_redirects")

    @staticmethod
    def _write(resp: requests.Response, dest: Path, max_bytes: int) -> int:
        """Stream the body to `dest`, at most max_bytes. A Content-Encoding (gzip, deflate) is
        decoded by requests before the bytes are counted, so the cap holds for what lands on
        disk; a small compressed body can still take some work to decode, which is accepted
        because these are fixed, trusted public sources."""
        declared = resp.headers.get("Content-Length", "").strip()
        if declared.isdigit() and int(declared) > max_bytes:
            raise TooLarge("declared size over the cap")
        part = dest.with_name(dest.name + ".part")
        size = 0
        try:
            with part.open("wb") as out:
                for chunk in resp.iter_content(CHUNK):
                    size += len(chunk)
                    if size > max_bytes:
                        raise TooLarge("streamed size over the cap")
                    out.write(chunk)
        except requests.RequestException:
            part.unlink(missing_ok=True)
            raise DownloadError("read_error") from None
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        part.replace(dest)
        return size

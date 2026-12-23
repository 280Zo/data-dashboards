"""Download attachment files from signed links, safely.

- Its own requests session: no source API credentials, no Authorization or Cookie headers,
  and trust_env off (so ~/.netrc, proxy variables and the like are never applied).
- https only, default port, no user:password in the URL, ASCII host names only; every address
  the host resolves to must be public (no private, loopback, link-local, CGNAT, multicast or
  reserved range).
- The connection is pinned to one of the checked addresses (PinnedAdapter), so DNS can't
  answer differently between the check and the connect; SNI, the Host header and certificate
  verification still use the host name. No pin, no download.
- Redirects are followed by hand, at most MAX_REDIRECTS, each one re-checked and re-pinned.
- A Content-Encoding other than identity is refused; the body is read raw (read1, never
  decoded) with a size cap, connect/read timeouts, a floor of MIN_BYTES_PER_SECOND after
  MIN_RATE_AFTER_SECONDS, and a hard wall-clock deadline (_Watchdog shuts the sockets down).
- Its own rate bucket, so downloads never use a source API's budget.
- Errors name a short class (http_403, private_address, ...), never the signed URL;
  guard_http_logging keeps urllib3/requests above DEBUG and masks URL query strings.
"""

import ipaddress
import logging
import re
import socket
import threading
import time
from collections.abc import Callable
from http.cookiejar import DefaultCookiePolicy
from urllib.parse import urljoin, urlsplit

import requests
import requests.adapters
import urllib3
import urllib3.connection
import urllib3.connectionpool
import urllib3.exceptions
import urllib3.util.connection

from ..framework.http import RedactingFilter, RequestStats
from ..framework.ratelimit import per_minute

DOWNLOADS_PER_MINUTE = 60
MAX_REDIRECTS = 3
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
# A signed link that no longer works: S3 answers 403 once it expires.
EXPIRED_STATUSES = frozenset({401, 403, 404, 410})
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
CHUNK = 64 * 1024
# A body slower than this on average, once MIN_RATE_AFTER_SECONDS have passed, is dropped.
MIN_BYTES_PER_SECOND = 10 * 1024
MIN_RATE_AFTER_SECONDS = 30.0


# Loggers that can see a signed link (urllib3 logs the full request line at DEBUG and the URL
# in retry and connection warnings).
HTTP_LOGGERS = ["urllib3", "urllib3.connectionpool", "urllib3.connection", "urllib3.response",
                "urllib3.util.retry", "urllib3.poolmanager", "requests"]
_URL_QUERY = re.compile(r"((?:https?://|/)[^\s?\"'<>]*)\?[^\s\"'<>)]*")
_AMZ_PARAM = re.compile(r"(X-Amz-[A-Za-z-]+)\s*[=:]\s*[^\s&\"'<>]+", re.IGNORECASE)


class UrlQueryRedactingFilter(RedactingFilter):
    """Masks query strings of URLs (signed links carry their signature there) and any
    X-Amz-* parameter, in the message and in the traceback text."""

    def __init__(self) -> None:
        super().__init__([], key="attachment-urls")

    def redact(self, text: str) -> str:
        text = _URL_QUERY.sub(r"\1?[REDACTED]", text)
        return _AMZ_PARAM.sub(r"\1=[REDACTED]", text)


def guard_http_logging(extra_loggers: list[str]) -> None:
    """For attachment downloads (the planned export): urllib3 and requests log at INFO or
    above (never DEBUG, which prints each request line with its signed query), and
    attachment-related loggers redact URL query strings."""
    for name in HTTP_LOGGERS:
        logger = logging.getLogger(name)
        if logger.level < logging.INFO:  # NOTSET would inherit a DEBUG root
            logger.setLevel(logging.INFO)
    for name in HTTP_LOGGERS + list(extra_loggers):
        logger = logging.getLogger(name)
        for old in [f for f in logger.filters if isinstance(f, UrlQueryRedactingFilter)]:
            logger.removeFilter(old)
        logger.addFilter(UrlQueryRedactingFilter())


class DownloadError(RuntimeError):
    status = "download_failed"

    def __init__(self, error_class: str, message: str | None = None) -> None:
        super().__init__(message or error_class)
        self.error_class = error_class


class DownloadFailed(DownloadError):
    pass


class UnsafeUrl(DownloadFailed):
    pass


class Expired(DownloadError):
    status = "expired"


class TooLarge(DownloadError):
    status = "too_large"

    def __init__(self, message: str | None = None) -> None:
        super().__init__("too_large", message)


def _public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def check_url(url: str, resolve: Callable = socket.getaddrinfo) -> tuple[str, list[str]]:
    """(host, addresses): raise UnsafeUrl unless url is https on the default port, without
    credentials, on an ASCII host, and every address the host resolves to is public. The
    request must then connect only to one of the returned addresses (PinnedAdapter)."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise UnsafeUrl("bad_url") from None
    if parts.scheme != "https":
        raise UnsafeUrl("not_https")
    if parts.username is not None or parts.password is not None:
        raise UnsafeUrl("credentials_in_url")
    if port not in (None, 443):
        raise UnsafeUrl("non_default_port")
    host = parts.hostname
    if not host:
        raise UnsafeUrl("no_host")
    # requests would IDNA-encode a non-ASCII name before connecting, so the name checked here
    # and the name connected to could differ; signed links are ASCII.
    if not host.isascii():
        raise UnsafeUrl("non_ascii_host")
    try:
        infos = resolve(host, 443, 0, socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise DownloadFailed("dns_error") from None
    addresses = list(dict.fromkeys(info[4][0] for info in infos))
    if not addresses:
        raise DownloadFailed("dns_error")
    if not all(_public(a) for a in addresses):
        raise UnsafeUrl("private_address")
    # IPv4 first: containers often have no IPv6 route
    return host, sorted(addresses, key=lambda a: ":" in a)


def _peer_address(resp: requests.Response) -> str | None:
    """The address the response came from, when urllib3 exposes it (best effort)."""
    try:
        return resp.raw.connection.sock.getpeername()[0]
    except Exception:
        return None


class _Watchdog:
    """The hard wall-clock deadline of one download. When it passes, every socket the download
    opened is shut down, which wakes any blocked read: a server trickling its headers, its TLS
    handshake or its body can't hold a download longer than the deadline. It keeps a dup() of
    each socket, since the TLS wrap detaches the original socket object (shutdown acts on the
    connection, so any descriptor of it will do)."""

    def __init__(self, seconds: float) -> None:
        self.fired = False
        self._lock = threading.Lock()
        self._sockets: list[socket.socket] = []
        self._timer = threading.Timer(max(0.0, seconds), self._fire)
        self._timer.daemon = True
        self._timer.start()

    def add(self, sock: socket.socket) -> None:
        dup = sock.dup()
        with self._lock:
            self._sockets.append(dup)
            if self.fired:
                self._shutdown(dup)

    @staticmethod
    def _shutdown(sock: socket.socket) -> None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _fire(self) -> None:
        with self._lock:
            self.fired = True
            for sock in self._sockets:
                self._shutdown(sock)

    def close(self) -> None:
        self._timer.cancel()
        with self._lock:
            for sock in self._sockets:
                sock.close()
            self._sockets.clear()


class PinningError(requests.RequestException):
    """A request that the pinned adapter won't send (another host, or verification off)."""


class _PinnedHTTPSConnection(urllib3.connection.HTTPSConnection):
    """Connects its socket to `pinned_address` instead of resolving the host again. Everything
    else (SNI, Host header, certificate and hostname verification) still uses the hostname."""

    pinned_host = ""
    pinned_address = ""
    on_socket = None

    def _new_conn(self) -> socket.socket:
        if not self.pinned_address or self.host.rstrip(".").lower() != self.pinned_host:
            raise urllib3.exceptions.NewConnectionError(self, "connection is not pinned")
        try:
            sock = urllib3.util.connection.create_connection(
                (self.pinned_address, self.port), self.timeout,
                source_address=self.source_address, socket_options=self.socket_options)
        except socket.timeout as exc:
            raise urllib3.exceptions.ConnectTimeoutError(
                self, f"Connection to {self.host} timed out") from exc
        except OSError as exc:
            raise urllib3.exceptions.NewConnectionError(
                self, f"Failed to establish a new connection: {exc}") from exc
        if self.on_socket is not None:
            self.on_socket(sock)
        return sock


class PinnedAdapter(requests.adapters.HTTPAdapter):
    """An https-only adapter for one host whose connections go to one checked address."""

    def __init__(self, host: str, address: str, on_socket: Callable | None = None) -> None:
        self.pinned_address = str(ipaddress.ip_address(address))  # ValueError unless a literal
        self.pinned_host = host.rstrip(".").lower()
        connection_cls = type("PinnedHTTPSConnection", (_PinnedHTTPSConnection,), {
            "pinned_host": self.pinned_host, "pinned_address": self.pinned_address,
            "on_socket": staticmethod(on_socket) if on_socket else None})
        self._pool_cls = type("PinnedHTTPSConnectionPool",
                              (urllib3.connectionpool.HTTPSConnectionPool,),
                              {"ConnectionCls": connection_cls})
        super().__init__(pool_connections=1, pool_maxsize=1, max_retries=0)

    def init_poolmanager(self, *args, **kwargs) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"https": self._pool_cls}

    def send(self, request, **kwargs):
        parts = urlsplit(request.url)
        if parts.scheme != "https" or (parts.hostname or "").rstrip(".") != self.pinned_host:
            raise PinningError("request host differs from the pinned host")
        if kwargs.get("verify") is False:
            raise PinningError("certificate verification is required")
        return super().send(request, **kwargs)


class Downloader:
    def __init__(self, max_bytes: int, bucket=None, session: requests.Session | None = None,
                 resolve: Callable = socket.getaddrinfo,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic, max_redirects: int = MAX_REDIRECTS,
                 timeout: tuple[float, float] = (10.0, 60.0), deadline: float = 600.0,
                 max_retries: int = 2, min_rate: float = MIN_BYTES_PER_SECOND,
                 min_rate_after: float = MIN_RATE_AFTER_SECONDS,
                 adapter_factory: Callable = None) -> None:
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        self.max_bytes = max_bytes
        self.bucket = bucket or per_minute(DOWNLOADS_PER_MINUTE)
        session = session or requests.Session()
        session.trust_env = False
        session.auth = None
        session.cookies.clear()
        session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))  # keep none
        for name in ("Authorization", "Cookie", "Proxy-Authorization"):
            session.headers.pop(name, None)
        session.headers.update({"Accept-Encoding": "identity", "Accept": "*/*",
                                "User-Agent": "data-dashboards-attachments"})
        self.session = session
        self.max_redirects = max_redirects
        self.timeout = timeout
        self.deadline = deadline
        self.max_retries = max_retries
        self.min_rate = min_rate
        self.min_rate_after = min_rate_after
        # (host, address, on_socket) -> adapter that connects only to address
        self._adapter_factory = adapter_factory or PinnedAdapter
        self._resolve = resolve
        self._sleep = sleep
        self._clock = clock
        self.stats = RequestStats()

    def _past_deadline(self, started: float) -> bool:
        return self._clock() - started > self.deadline

    def _get(self, url: str, started: float, watchdog: _Watchdog) -> requests.Response:
        attempt = 0
        while True:
            if watchdog.fired or self._past_deadline(started):
                raise DownloadFailed("timeout")
            self.bucket.acquire()
            self.stats.requests += 1
            try:
                resp = self.session.get(url, stream=True, allow_redirects=False,
                                        timeout=self.timeout)
            except PinningError:
                raise DownloadFailed("pinning_failed") from None
            except (requests.ConnectionError, requests.Timeout) as exc:
                if watchdog.fired:
                    raise DownloadFailed("timeout") from None
                if attempt >= self.max_retries:
                    raise DownloadFailed("timeout" if isinstance(exc, requests.Timeout)
                                         else "connection_error") from None
                self.stats.retries += 1
                self._sleep(2.0 * 2**attempt)
                attempt += 1
                continue
            except requests.RequestException:
                raise DownloadFailed("request_error") from None
            if resp.status_code in RETRY_STATUSES and attempt < self.max_retries:
                if resp.status_code == 429:
                    self.stats.http_429 += 1
                resp.close()
                self.stats.retries += 1
                self._sleep(2.0 * 2**attempt)
                attempt += 1
                continue
            if resp.status_code >= 400:
                self.stats.http_errors += 1
            return resp

    def _read(self, resp: requests.Response, started: float) -> bytes:
        encoding = resp.headers.get("Content-Encoding")
        if encoding is not None and encoding.strip().lower() not in ("", "identity"):
            raise DownloadFailed("content_encoding")
        declared = resp.headers.get("Content-Length")
        if declared and declared.strip().isdigit() and int(declared) > self.max_bytes:
            raise TooLarge("declared size over the cap")
        raw = resp.raw
        body = bytearray()
        body_started = self._clock()
        try:
            while True:
                # read1: returns as soon as any bytes arrive (so a trickle is seen after one
                # byte, not after CHUNK bytes), never decoded
                chunk = raw.read1(CHUNK, decode_content=False)
                if not chunk:
                    break
                body += chunk
                if len(body) > self.max_bytes:
                    raise TooLarge("streamed size over the cap")
                now = self._clock()
                if now - started > self.deadline:
                    raise DownloadFailed("timeout")
                elapsed = now - body_started
                if elapsed > self.min_rate_after and len(body) < self.min_rate * elapsed:
                    raise DownloadFailed("too_slow")
        except (urllib3.exceptions.HTTPError, requests.RequestException, OSError):
            raise DownloadFailed("read_error") from None
        return bytes(body)

    def fetch(self, url: str) -> bytes:
        watchdog = _Watchdog(self.deadline)
        try:
            return self._fetch(url, watchdog)
        except DownloadError:
            if watchdog.fired:
                raise DownloadFailed("timeout") from None
            raise
        finally:
            watchdog.close()

    def _fetch(self, url: str, watchdog: _Watchdog) -> bytes:
        started = self._clock()
        for _ in range(self.max_redirects + 1):
            host, addresses = check_url(url, self._resolve)
            pinned = addresses[0]
            try:
                adapter = self._adapter_factory(host, pinned, watchdog.add)
            except Exception:
                raise DownloadFailed("pinning_failed") from None
            self.session.mount("https://", adapter)
            try:
                resp = self._get(url, started, watchdog)
                try:
                    self._check_peer(resp, pinned)
                    if resp.status_code in REDIRECT_STATUSES:
                        location = resp.headers.get("Location")
                        if not location:
                            raise DownloadFailed("redirect_without_location")
                        url = urljoin(url, location)
                        continue
                    if resp.status_code in EXPIRED_STATUSES:
                        raise Expired(f"http_{resp.status_code}")
                    if resp.status_code != 200:
                        raise DownloadFailed(f"http_{resp.status_code}")
                    return self._read(resp, started)
                finally:
                    resp.close()
            finally:
                adapter.close()
        raise DownloadFailed("too_many_redirects")

    @staticmethod
    def _check_peer(resp: requests.Response, pinned: str) -> None:
        peer = _peer_address(resp)
        if peer is None:  # not exposed; the adapter connected to `pinned` regardless
            return
        if not _public(peer):
            raise UnsafeUrl("private_address")
        try:
            same = ipaddress.ip_address(peer.split("%", 1)[0]) == ipaddress.ip_address(pinned)
        except ValueError:
            same = False
        if not same:
            raise UnsafeUrl("peer_mismatch")

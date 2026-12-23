import io
import socket
import time

import pytest
import requests
from requests.adapters import BaseAdapter
from requests.structures import CaseInsensitiveDict

from data_dashboards.attachments import download as mod

URL = "https://attachments.s3.amazonaws.com/abc?X-Amz-Signature=sig"
PUBLIC = "52.216.1.1"


def resolver(mapping=None, default=PUBLIC):
    calls = []

    def resolve(host, port, *args, **kwargs):
        calls.append(host)
        addrs = (mapping or {}).get(host, [default])
        if addrs is None:
            raise socket.gaierror("no such host")
        return [(socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "",
                 (a, port)) for a in addrs]

    resolve.calls = calls
    return resolve


class Raw(io.BytesIO):
    """A urllib3-like raw stream: records each read's decode_content argument."""

    def __init__(self, body, peer=None):
        super().__init__(body)
        self.decode_args = []
        if peer:
            sock = type("Sock", (), {"getpeername": lambda self: (peer, 443)})()
            self.connection = type("Conn", (), {"sock": sock})()

    def read(self, amt=None, decode_content=None, **kwargs):
        self.decode_args.append(decode_content)
        return super().read(amt)

    def read1(self, amt=None, decode_content=None):
        self.decode_args.append(decode_content)
        return super().read1(amt)


class FakeAdapter(BaseAdapter):
    """Answers from a list of (status, headers, body[, peer]) or exceptions, in order."""

    def __init__(self, answers):
        super().__init__()
        self.answers = list(answers)
        self.requests = []
        self.kwargs = []
        self.raws = []

    def send(self, request, **kwargs):
        self.requests.append(request)
        self.kwargs.append(kwargs)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        status, headers, body, *peer = answer
        resp = requests.Response()
        resp.status_code = status
        resp.headers = CaseInsensitiveDict(headers)
        resp.raw = body if isinstance(body, io.IOBase) else Raw(body, *peer)
        self.raws.append(resp.raw)
        resp.url = request.url
        resp.request = request
        return resp

    def close(self):
        pass


class CountingBucket:
    def __init__(self):
        self.taken = 0

    def acquire(self):
        self.taken += 1


def pinned_to(adapter):
    """An adapter factory handing out `adapter`, recording the (host, address) of each hop."""

    def factory(host, address, on_socket):
        adapter.pins.append((host, address))
        return adapter

    adapter.pins = []
    return factory


def downloader(answers, max_bytes=1000, resolve=None, **kw):
    adapter = FakeAdapter(answers)
    kw.setdefault("sleep", lambda s: None)
    dl = mod.Downloader(max_bytes, bucket=CountingBucket(), resolve=resolve or resolver(),
                        adapter_factory=pinned_to(adapter), **kw)
    return dl, adapter


def test_downloads_the_body():
    dl, adapter = downloader([(200, {"Content-Length": "5"}, b"hello")])
    assert dl.fetch(URL) == b"hello"
    assert dl.stats.requests == 1
    assert dl.bucket.taken == 1


def test_download_session_never_carries_authorization(tmp_path, monkeypatch):
    # a ~/.netrc entry for the host would make a default requests session add Basic auth
    netrc = tmp_path / ".netrc"
    netrc.write_text("machine attachments.s3.amazonaws.com login api-user password api-token\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NETRC", str(netrc))
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    dl, adapter = downloader([(302, {"Location": "https://cdn.example.com/f"}, b""),
                              (200, {}, b"ok")])
    assert dl.fetch(URL) == b"ok"
    for request in adapter.requests:
        assert "Authorization" not in request.headers
        assert "Cookie" not in request.headers
        assert request.headers.get("Accept-Encoding") == "identity"
    assert all(not kw.get("proxies") for kw in adapter.kwargs)


def test_a_session_passed_in_is_stripped_of_credentials():
    session = requests.Session()
    session.auth = ("api-user", "api-token")
    session.headers["Authorization"] = "Basic secret"
    adapter = FakeAdapter([(200, {}, b"ok")])
    dl = mod.Downloader(1000, bucket=CountingBucket(), session=session, resolve=resolver(),
                        adapter_factory=pinned_to(adapter))
    dl.fetch(URL)
    assert "Authorization" not in adapter.requests[0].headers


def test_requests_have_timeouts_and_never_follow_redirects_themselves():
    dl, adapter = downloader([(200, {}, b"ok")])
    dl.fetch(URL)
    assert adapter.kwargs[0]["timeout"] is not None
    assert adapter.kwargs[0]["stream"] is True


@pytest.mark.parametrize("url", [
    "http://attachments.s3.amazonaws.com/abc",
    "ftp://attachments.s3.amazonaws.com/abc",
    "https://user:pass@attachments.s3.amazonaws.com/abc",
    "https://attachments.s3.amazonaws.com:8443/abc",
    "https:///abc",
    "file:///etc/passwd",
])
def test_unsafe_urls_are_rejected_before_any_request(url):
    dl, adapter = downloader([(200, {}, b"ok")])
    with pytest.raises(mod.UnsafeUrl):
        dl.fetch(url)
    assert adapter.requests == []


@pytest.mark.parametrize("url", [
    "https://аttachments.s3.amazonaws.com/abc",  # Cyrillic 'а'
    "https://attachments.s3.amazonaws.com\u3002evil.example/abc",  # ideographic full stop
    "https://bücher.example/abc",
])
def test_non_ascii_hostnames_are_rejected_before_any_request(url):
    resolve = resolver()
    dl, adapter = downloader([(200, {}, b"ok")], resolve=resolve)
    with pytest.raises(mod.UnsafeUrl) as err:
        dl.fetch(url)
    assert err.value.error_class == "non_ascii_host"
    assert adapter.requests == [] and resolve.calls == []


@pytest.mark.parametrize("address", ["127.0.0.1", "10.1.2.3", "172.16.0.5", "192.168.1.1",
                                     "169.254.169.254", "100.64.0.1", "0.0.0.0", "::1",
                                     "fe80::1", "fc00::1", "::ffff:127.0.0.1", "224.0.0.1"])
def test_hosts_resolving_to_private_addresses_are_rejected(address):
    dl, adapter = downloader([(200, {}, b"ok")], resolve=resolver(default=address))
    with pytest.raises(mod.UnsafeUrl) as err:
        dl.fetch(URL)
    assert err.value.error_class == "private_address"
    assert adapter.requests == []


def test_one_private_address_among_public_ones_is_rejected():
    resolve = resolver({"attachments.s3.amazonaws.com": [PUBLIC, "10.0.0.7"]})
    dl, adapter = downloader([(200, {}, b"ok")], resolve=resolve)
    with pytest.raises(mod.UnsafeUrl):
        dl.fetch(URL)


def test_ip_literal_hosts_are_checked_too():
    dl, adapter = downloader([(200, {}, b"ok")], resolve=resolver(default="169.254.169.254"))
    with pytest.raises(mod.UnsafeUrl):
        dl.fetch("https://169.254.169.254/latest/meta-data/")
    assert adapter.requests == []


def test_unresolvable_host_fails():
    dl, adapter = downloader([], resolve=resolver({"attachments.s3.amazonaws.com": None}))
    with pytest.raises(mod.DownloadFailed) as err:
        dl.fetch(URL)
    assert err.value.error_class == "dns_error"


def test_connected_peer_on_a_private_address_is_rejected():
    # DNS answered a public address, but the connection landed on a private one (rebinding)
    dl, adapter = downloader([(200, {}, b"secret", "127.0.0.1")])
    with pytest.raises(mod.UnsafeUrl):
        dl.fetch(URL)


def test_each_hop_is_pinned_to_an_address_that_passed_the_check():
    resolve = resolver({"attachments.s3.amazonaws.com": ["2600:1f18::1", "52.216.1.1"],
                        "cdn.example.com": ["3.5.1.1"]})
    dl, adapter = downloader([(302, {"Location": "https://cdn.example.com/f"}, b""),
                              (200, {}, b"ok")], resolve=resolve)
    assert dl.fetch(URL) == b"ok"
    # IPv4 preferred among the checked addresses; one pin per hop, for that hop's host
    assert adapter.pins == [("attachments.s3.amazonaws.com", "52.216.1.1"),
                            ("cdn.example.com", "3.5.1.1")]


def test_when_pinning_cannot_be_set_up_the_download_fails_without_a_request():
    def broken_factory(host, address, on_socket):
        raise RuntimeError("no pinned adapter")

    dl = mod.Downloader(1000, bucket=CountingBucket(), resolve=resolver(),
                        adapter_factory=broken_factory)
    with pytest.raises(mod.DownloadFailed) as err:
        dl.fetch(URL)
    assert err.value.error_class == "pinning_failed"
    assert dl.stats.requests == 0


def test_a_pinning_error_while_connecting_fails_without_retries():
    dl, adapter = downloader([mod.PinningError("host differs from the pinned host")] * 3)
    with pytest.raises(mod.DownloadFailed) as err:
        dl.fetch(URL)
    assert err.value.error_class == "pinning_failed"
    assert len(adapter.requests) == 1


def test_a_peer_other_than_the_pinned_address_is_rejected():
    dl, adapter = downloader([(200, {}, b"body", "52.216.9.9")])
    with pytest.raises(mod.UnsafeUrl) as err:
        dl.fetch(URL)
    assert err.value.error_class == "peer_mismatch"


def test_the_default_adapter_is_the_pinned_one():
    dl = mod.Downloader(1000, bucket=CountingBucket(), resolve=resolver())
    assert dl._adapter_factory is mod.PinnedAdapter


def test_https_redirects_are_revalidated_and_followed_up_to_3():
    resolve = resolver()
    dl, adapter = downloader([
        (302, {"Location": "https://a.example.com/1"}, b""),
        (301, {"Location": "/2"}, b""),
        (307, {"Location": "https://b.example.com/3"}, b""),
        (200, {}, b"done"),
    ], resolve=resolve)
    assert dl.fetch(URL) == b"done"
    assert [r.url for r in adapter.requests][1:] == [
        "https://a.example.com/1", "https://a.example.com/2", "https://b.example.com/3"]
    assert resolve.calls == ["attachments.s3.amazonaws.com", "a.example.com", "a.example.com",
                             "b.example.com"]
    assert dl.bucket.taken == 4


def test_more_than_3_redirects_fail():
    dl, adapter = downloader([(302, {"Location": f"https://a.example.com/{i}"}, b"")
                              for i in range(4)])
    with pytest.raises(mod.DownloadFailed) as err:
        dl.fetch(URL)
    assert err.value.error_class == "too_many_redirects"
    assert len(adapter.requests) == 4


def test_redirect_to_http_is_rejected():
    dl, adapter = downloader([(302, {"Location": "http://attachments.example.com/f"}, b"")])
    with pytest.raises(mod.UnsafeUrl):
        dl.fetch(URL)
    assert len(adapter.requests) == 1


def test_redirect_to_a_private_host_is_rejected():
    resolve = resolver({"internal.example.com": ["10.0.0.1"]})
    dl, adapter = downloader([(302, {"Location": "https://internal.example.com/"}, b"")],
                             resolve=resolve)
    with pytest.raises(mod.UnsafeUrl):
        dl.fetch(URL)
    assert len(adapter.requests) == 1


def test_declared_size_over_the_cap_is_too_large_without_reading():
    dl, adapter = downloader([(200, {"Content-Length": "1001"}, b"x" * 1001)])
    with pytest.raises(mod.TooLarge):
        dl.fetch(URL)


def test_streamed_size_over_the_cap_is_too_large():
    dl, adapter = downloader([(200, {}, b"x" * 1001)])
    with pytest.raises(mod.TooLarge):
        dl.fetch(URL)


def test_exactly_the_cap_is_fine():
    dl, adapter = downloader([(200, {}, b"x" * 1000)])
    assert len(dl.fetch(URL)) == 1000


@pytest.mark.parametrize("encoding", ["gzip", "br", "deflate", "zstd", "gzip, identity", "x"])
def test_a_content_encoding_other_than_identity_is_refused_unread(encoding):
    dl, adapter = downloader([(200, {"Content-Encoding": encoding}, b"\x1f\x8b" + b"x" * 10)])
    with pytest.raises(mod.DownloadFailed) as err:
        dl.fetch(URL)
    assert err.value.error_class == "content_encoding"
    assert adapter.raws[0].decode_args == []


@pytest.mark.parametrize("headers", [{}, {"Content-Encoding": "identity"},
                                     {"Content-Encoding": " Identity "}])
def test_the_body_is_read_raw_without_decoding(headers):
    dl, adapter = downloader([(200, headers, b"\x1f\x8b raw bytes")])
    assert dl.fetch(URL) == b"\x1f\x8b raw bytes"
    assert adapter.raws[0].decode_args and set(adapter.raws[0].decode_args) == {False}


@pytest.mark.parametrize("status", [401, 403, 404, 410])
def test_refused_links_are_expired(status):
    dl, adapter = downloader([(status, {}, b"<Error>Request has expired</Error>")])
    with pytest.raises(mod.Expired):
        dl.fetch(URL)
    assert len(adapter.requests) == 1


def test_server_errors_are_retried_then_fail():
    dl, adapter = downloader([(503, {}, b""), (500, {}, b""), (502, {}, b"")])
    with pytest.raises(mod.DownloadFailed) as err:
        dl.fetch(URL)
    assert err.value.error_class == "http_502"
    assert dl.stats.retries == 2 and dl.stats.requests == 3


def test_a_retry_can_succeed():
    dl, adapter = downloader([requests.ConnectionError("reset"), (200, {}, b"ok")])
    assert dl.fetch(URL) == b"ok"


def test_connection_errors_fail_after_retries():
    dl, adapter = downloader([requests.Timeout("slow")] * 3)
    with pytest.raises(mod.DownloadFailed) as err:
        dl.fetch(URL)
    assert err.value.error_class == "timeout"


def test_slow_download_over_the_deadline_fails():
    calls = []

    def clock():
        calls.append(1)
        return 0.0 if len(calls) == 1 else 1000.0

    dl, adapter = downloader([(200, {}, b"x" * 10)], clock=clock, deadline=600)
    with pytest.raises(mod.DownloadFailed) as err:
        dl.fetch(URL)
    assert err.value.error_class == "timeout"


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class Trickle(io.RawIOBase):
    """A body that yields `step` bytes per read, each read taking `seconds` of fake time."""

    def __init__(self, clock, total, step=1, seconds=59.0):
        self.clock, self.left, self.step, self.seconds = clock, total, step, seconds
        self.reads = 0

    def read1(self, amt=None, decode_content=None):
        if self.left <= 0:
            return b""
        self.reads += 1
        self.clock.now += self.seconds
        n = min(self.step, self.left, amt or self.step)
        self.left -= n
        return b"x" * n

    def read(self, amt=None, decode_content=None, **kwargs):
        return self.read1(amt)


def test_a_server_trickling_one_byte_per_59s_is_cut_off_by_the_throughput_floor():
    clock = FakeClock()
    body = Trickle(clock, total=900)
    dl, adapter = downloader([(200, {}, body)], clock=clock)
    with pytest.raises(mod.DownloadFailed) as err:
        dl.fetch(URL)
    assert err.value.error_class == "too_slow"
    assert body.reads == 1  # stopped at the first read past 30 s, not after 10 minutes


def test_the_throughput_floor_only_applies_after_30_seconds():
    clock = FakeClock()
    # 10 bytes over 20 s, then done: slow, but never past the 30 s grace period
    body = Trickle(clock, total=10, step=1, seconds=2.0)
    dl, adapter = downloader([(200, {}, body)], clock=clock)
    assert dl.fetch(URL) == b"x" * 10


def test_a_steady_download_above_10_kib_per_second_is_fine():
    clock = FakeClock()
    body = Trickle(clock, total=900 * 1024, step=64 * 1024, seconds=4.0)  # 16 KiB/s for ~56 s
    dl, adapter = downloader([(200, {}, body)], max_bytes=1024 * 1024, clock=clock)
    assert len(dl.fetch(URL)) == 900 * 1024


def test_a_fast_enough_download_still_stops_at_the_deadline():
    clock = FakeClock()
    body = Trickle(clock, total=10 * 1024 * 1024, step=64 * 1024, seconds=2.0)  # 32 KiB/s
    dl, adapter = downloader([(200, {}, body)], max_bytes=20 * 1024 * 1024, clock=clock,
                             deadline=100)
    with pytest.raises(mod.DownloadFailed) as err:
        dl.fetch(URL)
    assert err.value.error_class == "timeout"
    assert clock.now <= 100 + 2.0


def test_the_watchdog_shuts_a_blocked_socket_down_at_the_deadline():
    a, b = socket.socketpair()
    try:
        watchdog = mod._Watchdog(0.2)
        watchdog.add(a)
        started = time.monotonic()
        assert a.recv(1) == b""  # blocked until the watchdog shut the connection down
        assert time.monotonic() - started < 3
        assert watchdog.fired
        watchdog.close()
    finally:
        a.close()
        b.close()


def test_the_watchdog_does_nothing_when_closed_in_time():
    a, b = socket.socketpair()
    try:
        watchdog = mod._Watchdog(0.2)
        watchdog.add(a)
        watchdog.close()
        time.sleep(0.4)
        b.sendall(b"x")
        assert a.recv(1) == b"x" and not watchdog.fired
    finally:
        a.close()
        b.close()


class StallingAdapter(BaseAdapter):
    """Connects (registering the socket like PinnedAdapter does), then waits for response
    headers that never come: a server trickling or withholding its headers."""

    def __init__(self, on_socket):
        super().__init__()
        self.on_socket = on_socket
        self.sends = 0

    def send(self, request, **kwargs):
        self.sends += 1
        a, b = socket.socketpair()
        try:
            self.on_socket(a)
            a.settimeout(30)  # far beyond the download deadline below
            if a.recv(1) == b"":
                raise requests.ConnectionError("connection closed")
            raise AssertionError("unexpected data")
        finally:
            a.close()
            b.close()

    def close(self):
        pass


def test_the_wall_clock_deadline_also_covers_stalled_headers():
    adapters = []

    def factory(host, address, on_socket):
        assert callable(on_socket)
        adapters.append(StallingAdapter(on_socket))
        return adapters[-1]

    dl = mod.Downloader(1000, bucket=CountingBucket(), resolve=resolver(), deadline=0.3,
                        sleep=lambda s: None, adapter_factory=factory)
    started = time.monotonic()
    with pytest.raises(mod.DownloadFailed) as err:
        dl.fetch(URL)
    assert err.value.error_class == "timeout"
    assert time.monotonic() - started < 5
    assert sum(a.sends for a in adapters) == 1  # not retried after the deadline


def test_retries_stop_at_the_deadline():
    clock = FakeClock()

    def slow_sleep(seconds):
        clock.now += 500

    dl, adapter = downloader([(503, {}, b""), (503, {}, b""), (200, {}, b"late")],
                             sleep=slow_sleep, clock=clock, deadline=600)
    with pytest.raises(mod.DownloadFailed) as err:
        dl.fetch(URL)
    assert err.value.error_class == "timeout"
    assert len(adapter.requests) == 2


def test_errors_never_carry_the_signed_url():
    dl, adapter = downloader([(500, {}, b"")] * 3)
    with pytest.raises(mod.DownloadFailed) as err:
        dl.fetch(URL)
    assert "Signature" not in str(err.value)

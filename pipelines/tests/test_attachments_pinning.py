"""PinnedAdapter against a real local TLS server: the connection goes to the pinned address,
while SNI, the Host header and certificate verification all use the original hostname."""

import datetime
import socket
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from data_dashboards.attachments import download as mod

# .test never resolves, so reaching the server at all proves the pinned address was used
HOST = "files.example.test"


def _name(cn):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _key_usage(**on):
    flags = dict.fromkeys(("digital_signature", "content_commitment", "key_encipherment",
                           "data_encipherment", "key_agreement", "key_cert_sign", "crl_sign",
                           "encipher_only", "decipher_only"), False)
    flags.update(on)
    return x509.KeyUsage(**flags)


def make_pki(directory, dns_name):
    now = datetime.datetime.now(datetime.timezone.utc)
    hour = datetime.timedelta(hours=1)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_ski = x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key())
    ca = (x509.CertificateBuilder().subject_name(_name("attachment test CA"))
          .issuer_name(_name("attachment test CA")).public_key(ca_key.public_key())
          .serial_number(1).not_valid_before(now - hour).not_valid_after(now + hour)
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
          .add_extension(_key_usage(digital_signature=True, key_cert_sign=True, crl_sign=True),
                         critical=True)
          .add_extension(ca_ski, critical=False)
          .sign(ca_key, hashes.SHA256()))
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = (x509.CertificateBuilder().subject_name(_name(dns_name)).issuer_name(ca.subject)
            .public_key(key.public_key()).serial_number(2)
            .not_valid_before(now - hour).not_valid_after(now + hour)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(dns_name)]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(_key_usage(digital_signature=True), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
                           critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                           critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski),
                           critical=False)
            .sign(ca_key, hashes.SHA256()))
    pem = serialization.Encoding.PEM
    (directory / "ca.pem").write_bytes(ca.public_bytes(pem))
    (directory / "leaf.pem").write_bytes(leaf.public_bytes(pem))
    (directory / "leaf.key").write_bytes(key.private_bytes(
        pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return directory / "ca.pem"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen["host"].append(self.headers.get("Host"))
        body = b"pinned ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def tls_server(tmp_path):
    servers = []

    def start(cert_name):
        ca = make_pki(tmp_path, cert_name)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.seen = {"host": [], "sni": []}
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(tmp_path / "leaf.pem", tmp_path / "leaf.key")
        ctx.sni_callback = lambda sock, name, context: server.seen["sni"].append(name)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server.server_address[1], ca, server.seen

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def session_with(adapter):
    session = requests.Session()
    session.trust_env = False
    session.mount("https://", adapter)
    return session


def test_connects_to_the_pinned_address_with_the_hostname_for_sni_host_and_tls(tls_server):
    port, ca, seen = tls_server(HOST)
    peers = []  # read at connect time: the TLS wrap detaches the raw socket object afterwards
    adapter = mod.PinnedAdapter(HOST, "127.0.0.1",
                                on_socket=lambda sock: peers.append(sock.getpeername()[:2]))
    resp = session_with(adapter).get(f"https://{HOST}:{port}/f?X-Amz-Signature=s",
                                     verify=str(ca), timeout=5)
    assert resp.status_code == 200 and resp.content == b"pinned ok"
    assert seen["sni"] == [HOST]
    assert seen["host"] == [f"{HOST}:{port}"]
    assert peers == [("127.0.0.1", port)]


def test_the_certificate_is_verified_against_the_hostname_not_the_address(tls_server):
    port, ca, seen = tls_server("other.example.test")
    adapter = mod.PinnedAdapter(HOST, "127.0.0.1")
    with pytest.raises(requests.exceptions.SSLError):
        session_with(adapter).get(f"https://{HOST}:{port}/f", verify=str(ca), timeout=5)
    assert seen["host"] == []


def test_an_untrusted_certificate_is_refused(tls_server):
    port, ca, seen = tls_server(HOST)
    adapter = mod.PinnedAdapter(HOST, "127.0.0.1")
    with pytest.raises(requests.exceptions.SSLError):
        session_with(adapter).get(f"https://{HOST}:{port}/f", timeout=5)  # system CAs only
    assert seen["host"] == []


def test_turning_verification_off_is_refused(tls_server):
    port, ca, seen = tls_server(HOST)
    adapter = mod.PinnedAdapter(HOST, "127.0.0.1")
    with pytest.raises(mod.PinningError):
        session_with(adapter).get(f"https://{HOST}:{port}/f", verify=False, timeout=5)
    assert seen["host"] == []


def test_a_request_for_another_host_is_refused_before_connecting(tls_server):
    port, ca, seen = tls_server(HOST)
    sockets = []
    adapter = mod.PinnedAdapter(HOST, "127.0.0.1", on_socket=sockets.append)
    with pytest.raises(mod.PinningError):
        session_with(adapter).get(f"https://evil.example.test:{port}/f", verify=str(ca),
                                  timeout=5)
    assert sockets == [] and seen["host"] == []


def test_the_watchdog_ends_a_stalled_tls_handshake_through_the_real_adapter():
    listener = socket.create_server(("127.0.0.1", 0))
    accepted = []
    threading.Thread(target=lambda: accepted.append(listener.accept()), daemon=True).start()
    watchdog = mod._Watchdog(0.3)
    adapter = mod.PinnedAdapter(HOST, "127.0.0.1", on_socket=watchdog.add)
    started = time.monotonic()
    try:
        with pytest.raises(requests.RequestException):
            # the server accepts, then never answers the ClientHello
            session_with(adapter).get(f"https://{HOST}:{listener.getsockname()[1]}/f",
                                      timeout=(30, 30))
        assert time.monotonic() - started < 5 and watchdog.fired
    finally:
        watchdog.close()
        listener.close()
        for conn, _ in accepted:
            conn.close()


@pytest.mark.parametrize("address", ["files.example.test", "", None, "999.1.1.1"])
def test_the_pinned_address_must_be_an_ip_literal(address):
    with pytest.raises(ValueError):
        mod.PinnedAdapter(HOST, address)

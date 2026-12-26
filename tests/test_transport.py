"""The connection a provider request uses: its deadline and its address."""

from __future__ import annotations

import socket
import ssl
import threading
import time
import urllib.request

import pytest

from llm_preflight import client, security

PUBLIC = "93.184.216.34"
HEAD = b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n"
CHUNKED = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
DELTA = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n'


class Server:
    """A loopback server that answers one request with `first`, then drips."""

    def __init__(self, first: bytes, drip: bytes = b""):
        self.first, self.drip = first, drip
        self.received = b""
        self.done = threading.Event()
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.port = self.listener.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        try:
            connection, _ = self.listener.accept()
            with connection:
                self.received = connection.recv(65536)
                connection.sendall(self.first)
                # A reply that does not end within the test's patience.
                end = time.monotonic() + 3
                while self.drip and time.monotonic() < end:
                    if self.done.wait(0.02):
                        return
                    connection.sendall(self.drip)
        except OSError:
            pass

    def close(self):
        self.done.set()
        self.listener.close()
        self.thread.join(5)


@pytest.fixture
def serve():
    servers = []

    def start(first, drip=b""):
        servers.append(Server(first, drip))
        return servers[-1]

    yield start
    for server in servers:
        server.close()


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)


@pytest.fixture
def dialed(monkeypatch):
    """`example.test` resolves to a public address that leads to the server."""
    addresses = []
    connect = socket.create_connection
    resolve = socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        if host == "example.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, port))]
        return resolve(host, port, *args, **kwargs)

    def create_connection(address, *args, **kwargs):
        addresses.append(address[0])
        return connect(("127.0.0.1", address[1]), *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", create_connection)
    return addresses


def get(server, scheme="http"):
    return urllib.request.Request(f"{scheme}://example.test:{server.port}/")


def ask(server):
    model = {
        "provider": "openai_compatible",
        "model": "m",
        "base_url": f"http://example.test:{server.port}/v1",
    }
    once = {"retry": {"max_attempts": 1}}
    return client.create_client(model, 0.3).run("hello", once)


@pytest.mark.parametrize(
    ("first", "drip"),
    [
        (HEAD, DELTA),
        (HEAD + b"data: ", b"x"),
        (b"HTTP/1.1 200 OK\r\n", b"X-Slow: 1\r\n"),
        *(
            (b"HTTP/1.1 %d No\r\nContent-Length: 9999\r\n\r\n" % status, b"x")
            for status in (401, 403, 404, 429, 500)
        ),
    ],
    ids=["lines", "bytes without a newline", "headers"]
    + [f"error body {status}" for status in (401, 403, 404, 429, 500)],
)
def test_dripped_reply_ends_at_the_deadline(monkeypatch, serve, dialed, first, drip):
    monkeypatch.setattr(security, "_ATTEMPT_SECONDS", 0.5)
    started = time.monotonic()

    result = ask(serve(first, drip))

    assert time.monotonic() - started < 2
    assert result["ok"] is False
    assert result["failure_category"] == "timeout"


@pytest.mark.parametrize(
    ("first", "drip"),
    [(HEAD, DELTA), (CHUNKED, b"%x\r\n%s\r\n" % (len(DELTA), DELTA))],
    ids=["plain", "chunked"],
)
def test_cut_reply_is_never_complete(monkeypatch, serve, dialed, first, drip):
    monkeypatch.setattr(security, "_ATTEMPT_SECONDS", 0.5)

    result = ask(serve(first, drip))

    assert result["ok"] is False
    assert "deadline" in result["error"]
    assert not result.get("response")


def test_a_stalled_tls_handshake_ends_at_the_deadline(monkeypatch, dialed):
    monkeypatch.setattr(security, "_ATTEMPT_SECONDS", 0.1)
    with socket.socket() as silent:  # the TCP connect succeeds, nothing answers
        silent.bind(("127.0.0.1", 0))
        silent.listen(1)
        url = f"https://example.test:{silent.getsockname()[1]}/"

        with pytest.raises(security.DeadlineExceeded):
            security.open_public_url(urllib.request.Request(url), timeout=0.5)


def test_a_longer_timeout_extends_the_deadline(monkeypatch, serve, dialed):
    monkeypatch.setattr(security, "_ATTEMPT_SECONDS", 0.1)
    server = serve(HEAD + b"late")

    with security.open_public_url(get(server), timeout=1) as response:
        time.sleep(0.3)
        assert response.read() == b"late"


def test_connects_to_the_checked_address(serve, dialed):
    server = serve(HEAD + b"ok")

    with security.open_public_url(get(server), timeout=1) as response:
        assert response.read() == b"ok"

    assert dialed == [PUBLIC]


def test_tls_still_verifies_the_host_name(monkeypatch, serve, dialed):
    seen = []
    handshake = ssl.SSLSocket.do_handshake

    def record(sock, *args):
        seen.append((sock.server_hostname, sock.context.check_hostname))
        return handshake(sock, *args)

    monkeypatch.setattr(ssl.SSLSocket, "do_handshake", record)
    server = serve(b"not TLS")

    with pytest.raises(OSError):
        security.open_public_url(get(server, "https"), timeout=1)

    assert seen == [("example.test", True)]
    assert dialed == [PUBLIC]


@pytest.mark.parametrize(
    ("scheme", "request_line"),
    [("http", b"GET http://example.test/ "), ("https", b"CONNECT example.test:443 ")],
)
def test_proxy_still_works(monkeypatch, serve, dialed, scheme, request_line):
    server = serve(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
    monkeypatch.setenv(f"{scheme}_proxy", f"http://127.0.0.1:{server.port}")
    request = urllib.request.Request(f"{scheme}://example.test/")

    try:
        security.open_public_url(request, timeout=1).close()
    except OSError:
        assert scheme == "https"  # the fake tunnel speaks no TLS

    assert server.received.startswith(request_line)
    assert dialed == ["127.0.0.1"]


@pytest.mark.parametrize("timeout,minutes", [(120, 30), (3600, 60)])
def test_an_attempt_ends_after_30_minutes_or_a_longer_timeout(timeout, minutes):
    assert security._Attempt(timeout).seconds == minutes * 60

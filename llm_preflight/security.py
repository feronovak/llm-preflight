from __future__ import annotations

import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from functools import partial
from ipaddress import ip_address
from typing import TYPE_CHECKING, Any, NoReturn

if TYPE_CHECKING:
    from email.message import Message
    from typing import IO


def require_http_url(url: str, *, resolve_host: bool = True) -> list[str]:
    """Reject local-file and ambiguous URLs; return the addresses checked."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL must not contain embedded credentials")
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("URL must use http or https with a host")
    try:
        address = ip_address(parsed.hostname)
    except ValueError:
        if not resolve_host:
            return []
        try:
            found = socket.getaddrinfo(parsed.hostname, parsed.port)
        except OSError as exc:
            raise ValueError(
                f"URL host could not be resolved: {parsed.hostname!r}"
            ) from exc
        addresses = list(dict.fromkeys(str(item[4][0]) for item in found))
        if not addresses or any(
            not ip_address(address).is_global for address in addresses
        ):
            raise ValueError("URL must use a public host") from None
        return addresses
    if not address.is_global:
        raise ValueError("URL must use a public host")
    return [str(address)]


_CREDENTIAL_HEADER_PARTS = ("auth", "key", "token", "secret", "password", "cookie")


def credential_field(model: dict[str, Any]) -> str | None:
    """Name the model field that makes a request carry a credential, if any."""
    if model.get("api_key_env"):
        return "api_key_env"
    for name in model.get("headers") or {}:
        if any(part in str(name).casefold() for part in _CREDENTIAL_HEADER_PARTS):
            return f"headers.{name}"
    return None


def require_https_for_credentials(model: dict[str, Any], url: str) -> None:
    """Refuse to send a key or credential header over plain http."""
    field = credential_field(model)
    if field and urllib.parse.urlsplit(url).scheme != "https":
        raise ValueError(f"base_url must use https when a credential is sent ({field})")


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail closed: provider calls must not cross an unvalidated redirect."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: Message,
        newurl: str,
    ) -> NoReturn:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            "redirects are not allowed for provider requests",
            headers,
            fp,
        )


# The wall-clock limit of one request attempt, unless its timeout is longer.
_ATTEMPT_SECONDS = 1800


class DeadlineExceeded(TimeoutError):
    """The attempt ran out of wall-clock time, so its reply is not complete."""


class _Socket(socket.socket):
    """Unlike `socket.socket`, it takes instance attributes."""


class _Attempt:
    """One request: its deadline and the addresses it may connect to."""

    def __init__(self, timeout: float):
        self.timeout = timeout
        self.seconds = max(_ATTEMPT_SECONDS, timeout)
        self.end = time.monotonic() + self.seconds
        self.addresses: list[str] = []  # none: connect by name, as to a proxy

    def left(self) -> float:
        """How long the next socket call may wait."""
        left = self.end - time.monotonic()
        if left <= 0:
            late = f"request timed out at its {self.seconds:g} second deadline"
            raise DeadlineExceeded(late)
        return min(self.timeout, left)

    def run(self, sock: socket.socket, call: Callable[..., Any], *args: Any) -> Any:
        sock.settimeout(self.left())
        try:
            return call(*args)
        except TimeoutError:
            self.left()  # raises once the deadline is what ran out
            raise

    def guard(self, sock: Any) -> Any:
        # `http.client` reads the status, headers and bodies with `recv_into`.
        for name in ("recv_into", "send", "sendall"):
            setattr(sock, name, partial(self.run, sock, getattr(sock, name)))
        return sock

    def dial(self, address: tuple[str, int], _timeout: Any, source: Any) -> Any:
        """Stands in for `socket.create_connection` in `http.client`."""
        host, port = address
        failure = OSError(f"no address to connect to for {host!r}")
        for target in self.addresses or [host]:
            try:
                made = socket.create_connection((target, port), self.left(), source)
            except OSError as exc:
                self.left()
                failure = exc
                continue
            sock = _Socket(fileno=made.detach())
            sock.settimeout(self.left())
            return self.guard(sock)
        raise failure

    def connection(self, http_class: Any, host: str, **options: Any) -> Any:
        """An `http.client` connection whose sockets keep to this attempt."""
        made = http_class(host, **options)
        connect = made.connect

        def guarded() -> None:
            connect()
            self.guard(made.sock)  # with TLS, a new socket

        made._create_connection, made.connect = self.dial, guarded
        return made


def _handler(base: Any, attempt: _Attempt, checked: list[str]) -> Any:
    # The base is whichever urllib handler is passed in.
    class Pinned(base):  # type: ignore[misc]
        def do_open(self, http_class: Any, req: Any, **kwargs: Any) -> Any:
            if not (req.has_proxy() or req._tunnel_host):
                attempt.addresses = checked
            connection = partial(attempt.connection, http_class)
            return super().do_open(connection, req, **kwargs)

    return Pinned()


def open_public_url(request: urllib.request.Request, timeout: float) -> Any:
    """Open a validated public URL without allowing redirect-based SSRF.

    It connects to an address that was checked, and reading the reply raises
    `DeadlineExceeded` once the attempt's wall-clock time is up.
    """
    attempt = _Attempt(timeout)
    checked = require_http_url(request.full_url)
    opener = urllib.request.build_opener(
        NoRedirectHandler(),
        _handler(urllib.request.HTTPHandler, attempt, checked),
        _handler(urllib.request.HTTPSHandler, attempt, checked),
    )
    try:
        return opener.open(request, timeout=timeout)
    except urllib.error.URLError as exc:
        # urllib wraps a failure to connect, TLS handshake included, or to send.
        if isinstance(exc.reason, TimeoutError):
            attempt.left()  # raises once the deadline is what ran out
        raise

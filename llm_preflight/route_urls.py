"""Parse route hosts and check whether HTTP can carry a URL without making a request."""

import urllib.parse


def url_host(url: str, *, sends: bool = True) -> str:
    """The host in `url`; the error never quotes the URL, unlike Python's own.

    With `sends`, also refuse what a request cannot carry: a bad port, and
    whitespace or a control character anywhere but at the start.
    """
    if not (sends and any(char <= " " or char == "\x7f" for char in url.lstrip())):
        try:
            parsed = urllib.parse.urlsplit(url)
            if sends:
                _ = parsed.port
            return (parsed.hostname or "").rstrip(".")
        except ValueError:
            pass
    raise ValueError("it is not a valid URL")


_ASCII_DELETE = 0x7F


def require_sendable(url: str) -> None:
    """Refuse a path, query or host name that a request cannot carry."""
    import http.client
    import urllib.request

    # A client appends a path, so whitespace that ends `url` is sent inside it;
    # `Request` would strip it from `url` alone.
    request = urllib.request.Request(url.rstrip("/") + "/models")
    if not request.selector.isascii():
        raise ValueError(
            "its path or query has a non-ASCII character; percent-encode it"
        )
    try:
        request.host.encode("latin-1")  # the `Host` header
        hostname = urllib.parse.urlsplit(request.full_url).hostname or ""
        looked_up = hostname.encode("idna")
        # Reads the port from the decoded host, where `%3A` is a colon.
        http.client.HTTPConnection(request.host)
    except (UnicodeError, http.client.InvalidURL):
        sendable = False
    else:
        # IDNA turns a no-break space into a space; `request.host` is
        # percent-decoded, so `%20` is one there.
        sendable = not any(
            byte <= ord(" ") or byte == _ASCII_DELETE
            for byte in looked_up + request.host.encode("latin-1")
        )
    if not sendable:
        raise ValueError("a request cannot carry its host name")

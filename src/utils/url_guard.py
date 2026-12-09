"""SSRF guard for server-side fetches of user- or crawl-supplied URLs.

Several features fetch a URL that did not come from the code itself: the report
page's "LLM assist" box, the chat web-fetch helper, the regulatory crawler
(links found on crawled pages and in search results) and the source checker.
Without a check, such a URL can point the server at itself or at the internal
network (``http://127.0.0.1:6006/``, a cloud metadata address, an intranet
host) and the response text is handed back to the requester.

``check_public_http_url`` is the single place that decides whether a URL may be
fetched.  It is deliberately conservative and has no side effects besides one
DNS lookup.  Callers that follow redirects must call it again for every hop —
a public URL may redirect to an internal one.

A plain check-then-fetch guard is open to DNS rebinding (the HTTP client would
resolve the name a second time for the real connection and could get another
answer).  :func:`fetch_public_text` and :func:`build_guarded_opener` therefore
close the gap at connect time: the connection classes resolve the host name
exactly once, vet every returned address and connect the socket to the vetted
IP itself (HTTPS keeps the host name for SNI and certificate verification).
Redirects go through the same connections, so every hop is vetted too, and the
opener has no ``file`` / ``ftp`` / ``data`` handlers.

Proxy exception: when the environment configures an HTTP(S) proxy for the
scheme (and the host is not bypassed) the client connects to the *proxy*, which
resolves the name itself, so a connect-time check is impossible.  In that case
the guard falls back to a pre-check with :func:`check_public_http_url` for the
request and for every redirect hop (each hop is a new request) before it is
sent through the proxy; the DNS-rebinding window of a check-then-fetch guard
remains for proxied requests only.  Network-level egress rules are still the
real defence in depth.
"""
from __future__ import annotations

import http.client
import ipaddress
import os
import re
import socket
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Optional, Union
from urllib.parse import urljoin, urlsplit

__all__ = [
    "ALLOW_PRIVATE_ENV",
    "check_public_http_url",
    "is_public_http_url",
    "host_matches_suffix",
    "UrlNotAllowedError",
    "FetchResult",
    "resolve_public_address",
    "GuardedHTTPConnection",
    "GuardedHTTPSConnection",
    "build_guarded_opener",
    "fetch_public_text",
    "check_http_url_syntax",
]

#: Set to ``true`` to allow RFC 1918 / unique-local *private* ranges (an
#: on-premises deployment that must reach an intranet document server).
#: Loopback, link-local (incl. cloud metadata), unspecified, multicast and
#: reserved addresses stay blocked regardless.
ALLOW_PRIVATE_ENV = "QMS_ALLOW_PRIVATE_URL_FETCH"

_ALLOWED_SCHEMES = ("http", "https")
_IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]

# "127.1", "2130706433", "0x7f000001", "0177.0.0.1": legacy spellings that many
# resolvers (and ``inet_aton``) accept as IPv4 addresses.
_LEGACY_IPV4_RE = re.compile(r"^(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+)){0,3}$", re.IGNORECASE)
_NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")


def _allow_private() -> bool:
    return os.getenv(ALLOW_PRIVATE_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def _embedded_ipv4(ip: _IPAddress) -> Optional[ipaddress.IPv4Address]:
    """IPv4 address carried inside an IPv6 one (mapped, NAT64, 6to4, Teredo)."""
    if not isinstance(ip, ipaddress.IPv6Address):
        return None
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip in _NAT64_PREFIX:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if ip.sixtofour is not None:
        return ip.sixtofour
    if ip.teredo is not None:
        return ip.teredo[1]
    return None


def _blocked_reason(ip: _IPAddress, allow_private: bool) -> str:
    """Why ``ip`` must not be fetched ("" when it may be)."""
    inner = _embedded_ipv4(ip)
    if inner is not None:
        ip = inner
    if ip.is_loopback:
        return "loopback address"
    if ip.is_link_local:
        return "link-local address"
    if ip.is_unspecified:
        return "unspecified address"
    if ip.is_multicast:
        return "multicast address"
    if ip.is_private:
        # ``is_private`` also covers documentation / benchmarking ranges; only
        # the genuine site-local ranges can be opened up by the operator.
        site_local = (
            ip in ipaddress.ip_network("10.0.0.0/8")
            or ip in ipaddress.ip_network("172.16.0.0/12")
            or ip in ipaddress.ip_network("192.168.0.0/16")
            if isinstance(ip, ipaddress.IPv4Address)
            else ip in ipaddress.ip_network("fc00::/7")
        )
        if allow_private and site_local:
            return ""
        return "private address"
    if ip.is_reserved:
        return "reserved address"
    if not ip.is_global:
        # e.g. the shared address space 100.64.0.0/10 (carrier-grade NAT).
        return "non-public address"
    return ""


def _literal_ip(host: str) -> Optional[_IPAddress]:
    """``host`` as an IP address when it is written as one (any spelling)."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    if _LEGACY_IPV4_RE.match(host):
        try:
            return ipaddress.IPv4Address(socket.inet_aton(host))
        except (OSError, ValueError):
            return None
    return None


def _split_target(url: object) -> tuple[str, str, Optional[int], str]:
    """``(reason, host, port, scheme)``; ``reason`` is "" when the syntax is fine."""
    if not isinstance(url, str) or not url.strip():
        return "empty URL", "", None, ""
    url = url.strip()
    if any(ch in url for ch in ("\r", "\n", "\t", "\x00")) or " " in url:
        return "malformed URL", "", None, ""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port  # raises ValueError for a malformed port
    except ValueError:
        return "malformed URL", "", None, ""
    scheme = parts.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        return "only http and https URLs are allowed", "", None, scheme
    if parts.username is not None or parts.password is not None:
        return "URLs with embedded credentials are not allowed", "", None, scheme
    if not host:
        return "URL has no host", "", None, scheme
    host = host.strip().rstrip(".").lower()
    if not host or "%" in host:  # empty after stripping, or an IPv6 zone id
        return "malformed host", "", None, scheme
    return "", host, port, scheme


def check_http_url_syntax(url: object) -> tuple[bool, str]:
    """Scheme / credentials / host syntax only — no DNS lookup."""
    reason, _host, _port, _scheme = _split_target(url)
    return (not reason), reason


def _resolve_vetted(host: str, port: int) -> tuple[str, list[str]]:
    """``(refusal, addresses)``: every address ``host`` resolves to, all vetted.

    ``refusal`` is "" when the host may be connected to; the address list is
    then non-empty.  One ``getaddrinfo`` call at most.
    """
    if host == "localhost" or host.endswith(".localhost"):
        return "loopback address", []
    allow_private = _allow_private()
    literal = _literal_ip(host)
    if literal is not None:
        reason = _blocked_reason(literal, allow_private)
        return reason, ([] if reason else [str(literal)])
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, OSError):
        return "host cannot be resolved", []
    if not infos:
        return "host cannot be resolved", []
    addresses: list[str] = []
    for info in infos:
        address = str(info[4][0]).split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return "host resolves to an unusable address", []
        reason = _blocked_reason(ip, allow_private)
        if reason:
            return f"host resolves to a {reason}", []
        if address not in addresses:
            addresses.append(address)
    return "", addresses


def check_public_http_url(url: object) -> tuple[bool, str]:
    """Decide whether ``url`` may be fetched by the server.

    Returns ``(True, "")`` for an ``http`` / ``https`` URL without embedded
    credentials whose host is a public address — for a host name: *every*
    address it resolves to is public.  Otherwise ``(False, reason)`` with a
    short reason that is safe to show to the user (it never echoes the URL).
    """
    reason, host, port, scheme = _split_target(url)
    if reason:
        return False, reason
    refusal, _addresses = _resolve_vetted(host, port or (443 if scheme == "https" else 80))
    if refusal:
        return False, refusal
    return True, ""


def is_public_http_url(url: object) -> bool:
    """Boolean form of :func:`check_public_http_url`."""
    return check_public_http_url(url)[0]


def host_matches_suffix(host: object, suffix: object) -> bool:
    """True when ``host`` is ``suffix`` or a sub-domain of it.

    The match is on a label boundary, so ``.gov`` matches ``www.fda.gov`` but
    neither ``x.gov.evil.com`` nor ``gov.example.com`` — a plain substring test
    (``".gov" in host``) accepts both and lets any site score as an official
    source.
    """
    if not isinstance(host, str) or not isinstance(suffix, str):
        return False
    h = host.strip().rstrip(".").lower()
    s = suffix.strip().strip(".").lower()
    if not h or not s:
        return False
    return h == s or h.endswith("." + s)


# ---------------------------------------------------------------------------
# Connect-time guard (DNS-rebinding safe) and the guarded fetch helpers
# ---------------------------------------------------------------------------


class UrlNotAllowedError(ValueError):
    """The URL (or a redirect hop) is not a public http(s) target.

    A ``ValueError`` on purpose: ``urllib`` wraps every ``OSError`` raised while
    connecting into a ``URLError``, which would hide a refusal among ordinary
    network failures.  ``reason`` is the same safe text
    :func:`check_public_http_url` returns.
    """

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class FetchResult:
    final_url: str
    status: int
    headers: dict  # lower-case header names
    body: bytes
    truncated: bool


def resolve_public_address(host: str, port: int) -> tuple[str, int]:
    """One vetted ``(ip, port)`` for ``host``; every resolved address must be public.

    Raises :class:`UrlNotAllowedError` otherwise.
    """
    return _vetted_endpoints(host, port)[0]


def _vetted_endpoints(host: str, port: int) -> list[tuple[str, int]]:
    host = str(host).strip().rstrip(".").lower()
    if not host or "%" in host:
        raise UrlNotAllowedError("malformed host")
    refusal, addresses = _resolve_vetted(host, int(port))
    if refusal:
        raise UrlNotAllowedError(refusal)
    return [(address, int(port)) for address in addresses]


def _connect_vetted(host: str, port: int, timeout, source_address) -> socket.socket:
    """Connect to an address that was vetted in this very call (one resolution)."""
    last_error: Optional[OSError] = None
    for ip, vetted_port in _vetted_endpoints(host, port):
        try:
            return socket.create_connection((ip, vetted_port), timeout, source_address)
        except OSError as exc:
            last_error = exc
    raise last_error if last_error else OSError("no address to connect to")


class GuardedHTTPConnection(http.client.HTTPConnection):
    """``HTTPConnection`` that connects to the vetted IP, never to the name."""

    def connect(self):
        self.sock = _connect_vetted(self.host, self.port, self.timeout, self.source_address)
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass


class GuardedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS twin: TLS is negotiated for the host NAME (SNI + certificate check)."""

    def connect(self):
        sock = _connect_vetted(self.host, self.port, self.timeout, self.source_address)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except Exception:
            sock.close()
            raise


def _is_proxied(req: urllib.request.Request) -> bool:
    # ProxyHandler rewrites the request: selector becomes the full URL (http) or
    # a CONNECT tunnel to the original host is set up (https).
    return bool(getattr(req, "_tunnel_host", None)) or req.selector == req.full_url


def _precheck_for_proxy(req: urllib.request.Request) -> None:
    ok, reason = check_public_http_url(req.full_url)
    if not ok:
        raise UrlNotAllowedError(reason)


class _GuardedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        if _is_proxied(req):
            _precheck_for_proxy(req)
            return self.do_open(http.client.HTTPConnection, req)
        return self.do_open(GuardedHTTPConnection, req)


class _GuardedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        if _is_proxied(req):
            _precheck_for_proxy(req)
            return self.do_open(http.client.HTTPSConnection, req, context=ssl.create_default_context())
        return self.do_open(GuardedHTTPSConnection, req, context=ssl.create_default_context())


class _GuardedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, max_redirects: int):
        self.max_redirections = max(0, int(max_redirects))
        self.max_repeats = max(1, int(max_redirects))

    def http_error_302(self, req, fp, code, msg, headers):
        # urllib itself rejects some schemes with a plain HTTPError; refuse every
        # non-http(s) / credential-carrying target with our own error instead.
        location = headers.get("location") or headers.get("uri")
        if location:
            ok, reason = check_http_url_syntax(urljoin(req.full_url, location))
            if not ok:
                raise UrlNotAllowedError(reason)
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        ok, reason = check_http_url_syntax(newurl)
        if not ok:
            raise UrlNotAllowedError(reason)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def build_guarded_opener(*, max_redirects: int = 5) -> urllib.request.OpenerDirector:
    """Opener that only talks http(s) to public addresses.

    Built from an empty ``OpenerDirector`` with explicit handlers: no ``file`` /
    ``ftp`` / ``data`` handlers.  See the module docstring for the proxy case.
    """
    opener = urllib.request.OpenerDirector()
    proxies = urllib.request.getproxies()
    if proxies:
        opener.add_handler(urllib.request.ProxyHandler(proxies))
    for handler in (
        _GuardedHTTPHandler(),
        _GuardedHTTPSHandler(),
        urllib.request.UnknownHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        _GuardedRedirectHandler(max_redirects),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener


def fetch_public_text(
    url: str,
    *,
    max_bytes: int = 1_000_000,
    timeout: float = 15.0,
    max_redirects: int = 5,
    method: str = "GET",
    headers: Optional[dict] = None,
) -> FetchResult:
    """Fetch ``url`` (at most ``max_bytes`` of the body) from a public http(s) host.

    Raises :class:`UrlNotAllowedError` when the URL or any redirect hop is not a
    public http(s) target; network errors (``OSError`` / ``URLError``) propagate.
    HTTP error statuses are returned, not raised.
    """
    ok, reason = check_http_url_syntax(url)
    if not ok:
        raise UrlNotAllowedError(reason)
    opener = build_guarded_opener(max_redirects=max_redirects)
    request = urllib.request.Request(url.strip(), headers=dict(headers or {}), method=method)
    try:
        response = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        response = exc  # an HTTPError is itself a readable response
    try:
        status = int(getattr(response, "status", None) or response.getcode())
        raw = response.read(max_bytes + 1) if method.upper() != "HEAD" else b""
        merged: dict[str, str] = {}
        for name, value in response.headers.items():
            key = name.lower()
            merged[key] = f"{merged[key]}, {value}" if key in merged else value
        return FetchResult(
            final_url=response.geturl() or url,
            status=status,
            headers=merged,
            body=raw[:max_bytes],
            truncated=len(raw) > max_bytes,
        )
    finally:
        response.close()

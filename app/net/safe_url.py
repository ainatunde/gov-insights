"""SSRF-safe validation and pinned-IP JSON delivery for user-supplied webhook URLs."""
from __future__ import annotations

import ipaddress
import socket
import unicodedata
from typing import Any
from urllib.parse import urlsplit

import httpcore
import httpx

MAX_URL_LENGTH = 2048
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal")


class UnsafeUrlError(ValueError):
    """Raised when a URL fails structural or public-IP SSRF checks."""


def _printable(text: str) -> bool:
    for char in text:
        if unicodedata.category(char) in ("Cc", "Cf", "Cs", "Co", "Cn"):
            return False
        if 0xFDD0 <= ord(char) <= 0xFDEF or (ord(char) & 0xFFFE) == 0xFFFE:
            return False
    return True


def is_public_ip(ip: str) -> bool:
    """True only if ``ip`` is a globally routable public IPv4 or IPv6 address."""
    if not ip or "%" in ip:
        return False
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    if addr.version == 4 and addr in _CGNAT_NETWORK:
        return False
    return (
        addr.is_global
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_reserved
        and not addr.is_multicast
        and not addr.is_unspecified
    )


def _validate_structure(raw: str) -> tuple[str, str]:
    text = (raw or "").strip()
    if not text:
        raise UnsafeUrlError("URL cannot be empty")
    if len(text) > MAX_URL_LENGTH:
        raise UnsafeUrlError(f"URL exceeds maximum length of {MAX_URL_LENGTH} characters")
    if any(c.isspace() for c in text) or not _printable(text):
        raise UnsafeUrlError("URL cannot contain whitespace or control characters")
    try:
        parts = urlsplit(text)
        host = parts.hostname
        userinfo = parts.username is not None or parts.password is not None
        port = parts.port
    except ValueError as exc:
        raise UnsafeUrlError("malformed URL") from exc

    if parts.scheme != "https":
        raise UnsafeUrlError("URL must use https scheme")
    if not host:
        raise UnsafeUrlError("URL must have a valid host")
    if userinfo:
        raise UnsafeUrlError("URL must not contain user credentials")
    if port is not None:
        raise UnsafeUrlError("URL must not specify an explicit port")
    if not host.isascii():
        raise UnsafeUrlError("international domains must be punycode encoded")

    host_norm = host.rstrip(".").lower()
    if not host_norm or host_norm == "localhost" or host_norm.endswith(_BLOCKED_HOST_SUFFIXES):
        raise UnsafeUrlError(f"host {host} is not allowed")
    return text, host_norm


def _resolve_public_ips(host: str, port: int = 443) -> tuple[str, ...]:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not is_public_ip(host):
            raise UnsafeUrlError("URL target IP address is not public")
        return (host,)

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError, ValueError) as exc:
        raise UnsafeUrlError(f"could not resolve host {host}") from exc
    ips = tuple(sorted({info[4][0] for info in infos if info[4]}))
    if not ips:
        raise UnsafeUrlError(f"host {host} resolved to no addresses")
    for ip in ips:
        if not is_public_ip(ip):
            raise UnsafeUrlError(f"host {host} resolves to a non-public address")
    return ips


def validate_public_https_url(raw: str) -> str:
    """Validate an HTTPS URL structurally and confirm every resolved IP is public."""
    text, host = _validate_structure(raw)
    _resolve_public_ips(host, 443)
    return text


class _PinnedPublicBackend(httpcore.NetworkBackend):
    """Connect only to pre-validated public IPs to prevent DNS rebinding."""

    def __init__(self, expected_host: str, pinned_ips: tuple[str, ...]) -> None:
        self._inner = httpcore.SyncBackend()
        self._expected_host = expected_host
        self._pinned_ips = pinned_ips

    def connect_tcp(self, host: str, port: int, timeout: float | None = None, local_address: str | None = None, socket_options: Any = None):
        target_host = self._pinned_ips[0] if host.lower() == self._expected_host else host
        return self._inner.connect_tcp(target_host, port, timeout=timeout, local_address=local_address, socket_options=socket_options)

    def connect_unix_socket(self, path: str, timeout: float | None = None, socket_options: Any = None):
        raise UnsafeUrlError("unix sockets are not permitted")

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


def post_json_public(url: str, payload: dict[str, Any], timeout: float = 5.0) -> httpx.Response:
    """POST JSON safely to a validated public HTTPS URL."""
    clean_url, host = _validate_structure(url)
    ips = _resolve_public_ips(host, 443)
    transport = httpx.HTTPTransport(retries=0)
    transport._pool._network_backend = _PinnedPublicBackend(host, ips)
    with httpx.Client(transport=transport, timeout=timeout, follow_redirects=False) as client:
        return client.post(clean_url, json=payload)

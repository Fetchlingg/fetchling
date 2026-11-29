"""SSRF guard shared by everything that fetches a URL (yt-dlp, photo posts, embed-fixer mirrors)."""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse

from .errors import UserFacingError


def _ip_is_public(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    # is_global also rejects shared/carrier ranges such as 100.64.0.0/10 that are neither private nor public
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def guard_url(url: str, *, allow_loopback: bool = False) -> None:
    """Raise UserFacingError('unsupported') if `url` targets a non-public address (SSRF guard).

    Blocks loopback, private, link-local (incl. 169.254.169.254 cloud metadata), reserved and
    multicast ranges, for both IP-literal and DNS-resolved hosts, and non-http(s) schemes.
    A host that cannot be resolved is refused (fail closed).
    NOTE: this is defense-in-depth only. It does not stop yt-dlp's own redirects or page-embedded URLs that
    resolve internally, and DNS rebinding can race it. The systemd unit's IPAddressDeny list is the
    authoritative control (see docs/privacy-and-security.md, 'Running it at home')."""
    try:
        parts = urlparse(url)
    except ValueError:
        raise UserFacingError("unsupported", "unparseable url") from None
    if parts.scheme not in ("http", "https"):
        raise UserFacingError("unsupported", f"scheme not allowed: {parts.scheme}")
    host = parts.hostname
    if not host:
        raise UserFacingError("unsupported", "url has no host")
    try:
        ipaddress.ip_address(host)
        is_literal = True
    except ValueError:
        is_literal = False
    if is_literal:
        # Only the configured cobalt origin may opt into literal loopback. User URLs never do.
        if allow_loopback and host in ("127.0.0.1", "::1"):
            return
        if not _ip_is_public(host):
            raise UserFacingError("unsupported", f"blocked internal address: {host}")
        return
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, ValueError, OSError):
        # fail closed: a host we cannot look up is not proven public
        raise UserFacingError("unsupported", f"cannot resolve host {host}") from None
    if not infos:
        raise UserFacingError("unsupported", f"cannot resolve host {host}")
    for info in infos:
        ip = info[4][0]
        if not _ip_is_public(ip):
            raise UserFacingError("unsupported", f"host {host} resolves to internal address {ip}")


# ----------------------------------------------------------------------------- process-wide connect guard
_ALLOWED: set[tuple[str, int]] = set()
_installed = False
_bypass = __import__("threading").local()  # socket.socketpair() on Windows connects over loopback
DEFAULT_LOOPBACK_PORTS = (4416,)  # the YouTube PO-token helper


def _canon(ip: str) -> str:
    try:
        a = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return ip
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped is not None:
        a = a.ipv4_mapped
    return str(a)


def allow_endpoint(url: str | None) -> None:
    """Let the bot reach one service the owner configured (proxy, cobalt, PO-token helper), even on a
    private or loopback address. Only that address and port: nothing else on that machine."""
    if not url:
        return
    try:
        parts = urlparse(url if "://" in url else "http://" + url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return
    if not host:
        return
    if port is None:
        port = {
            "https": 443,
            "http": 80,
            "socks5": 1080,
            "socks5h": 1080,
            "socks4": 1080,
            "socks4a": 1080,
            "socks": 1080,
        }.get(parts.scheme, 80)
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError, ValueError):
        return
    for info in infos:
        _ALLOWED.add((_canon(info[4][0]), int(port)))


def _check_addr(address) -> None:
    if not isinstance(address, tuple) or len(address) < 2:
        return
    host, port = address[0], int(address[1])
    try:
        ipaddress.ip_address(str(host).split("%", 1)[0])
        ips = [str(host)]
    except ValueError:
        try:
            ips = [i[4][0] for i in socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)]
        except OSError:
            raise ConnectionRefusedError(f"blocked: cannot resolve {host}") from None
    for ip in ips:
        if not _ip_is_public(ip) and (_canon(ip), port) not in _ALLOWED:
            raise ConnectionRefusedError(f"blocked connection to internal address {ip}:{port}")


def install_connect_guard(extra_urls=()) -> None:
    """Refuse every outgoing TCP/UDP connection from this process to a private, loopback or link-local
    address, except the services the owner configured. This also covers redirects and media URLs found
    inside pages, which a per-link check cannot see. Programs started by the bot (aria2c, ffmpeg) and the
    curl-based impersonation client have their own sockets: on Linux the systemd unit blocks those."""
    global _installed
    for port in DEFAULT_LOOPBACK_PORTS:
        _ALLOWED.update({("127.0.0.1", port), ("::1", port)})
    for u in extra_urls:
        allow_endpoint(u)
    if _installed:
        return
    _installed = True
    orig_connect, orig_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def connect(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and not getattr(_bypass, "on", False):
            _check_addr(address)
        return orig_connect(self, address)

    def connect_ex(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and not getattr(_bypass, "on", False):
            try:
                _check_addr(address)
            except ConnectionRefusedError:
                import errno

                return errno.ECONNREFUSED
        return orig_connect_ex(self, address)

    orig_pair = socket.socketpair

    def socketpair(*a, **k):  # the event loop's own wake-up pipe: a private pair, never a remote host
        _bypass.on = True
        try:
            return orig_pair(*a, **k)
        finally:
            _bypass.on = False

    socket.socketpair = socketpair
    socket.socket.connect = connect  # type: ignore[method-assign]
    socket.socket.connect_ex = connect_ex  # type: ignore[method-assign]


# ----------------------------------------------------------------------------- the owner's download proxy
_PROXY: str | None = None


def set_download_proxy(url: str | None) -> None:
    """PROXY from .env: every fetch for a link someone sent goes through it, not only yt-dlp's."""
    global _PROXY
    _PROXY = url or None


def download_proxy() -> str | None:
    return _PROXY

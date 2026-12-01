"""SSRF guard - resolve a URL's hostname and reject it if it points at a
private, link-local, loopback, CGNAT, or other non-global IP range (including
the cloud metadata address, which falls in link-local space).

Used anywhere the backend makes an outbound request to a URL an authenticated
user supplies (site crawling, webhook registration, WAHA endpoints) - without
this, a user could point the backend at internal infrastructure (Cloud Run's
own metadata server, other internal services on the VPC, localhost) that isn't
otherwise reachable from outside the deployment.

``assert_safe_url[_async]`` alone only checks the IP at validation time, not
connection time - a DNS-rebinding attacker can have their hostname resolve to a
public IP during this check and a private IP moments later, at actual
connection time, if the caller re-resolves DNS itself (e.g. by handing the
original URL straight to httpx). ``request()`` / ``request_async()`` /
``stream_async()`` close that window AND block redirect-based SSRF bypasses:
  * Resolve the hostname once, verify EVERY resolved IP is globally routable,
    and connect directly to the validated IP (with ``Host`` header + TLS
    ``sni_hostname`` pinned to the original hostname).
  * Always pass ``follow_redirects=False`` to httpx. When ``follow_redirects``
    is explicitly requested by a caller, follow redirects manually up to 3 hops,
    re-validating and re-pinning every hop and stripping ``Authorization`` /
    ``Cookie`` headers across host/origin boundaries.
"""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import ipaddress
import socket
from typing import Any
from urllib.parse import urljoin, urlparse, urlunparse

import httpx

MAX_REDIRECT_HOPS = 3
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_CROSS_HOST_STRIP_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})


class UnsafeURLError(ValueError):
    """Raised when a URL resolves to a non-public IP or uses a disallowed scheme."""


def _is_public_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False

    # Unwrap IPv4-mapped IPv6 addresses (e.g. ::ffff:127.0.0.1, ::ffff:100.64.0.1)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    # Reject IPv6 tunneling mechanisms that can embed private IPv4 targets
    if isinstance(ip, ipaddress.IPv6Address) and (
        ip.sixtofour is not None or ip.teredo is not None
    ):
        return False

    # Require ip.is_global — blocks RFC 1918, loopback, link-local (169.254.0.0/16),
    # CGNAT (100.64.0.0/10, RFC 6598), multicast, reserved, unspecified, docs, etc.
    return bool(
        ip.is_global
        and not (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
    )


def assert_safe_url(url: str) -> None:
    """Raise UnsafeURLError if ``url`` isn't a public http(s) URL.

    Resolves the hostname via DNS and checks every resolved address (a
    hostname can have multiple A/AAAA records) - rejects if the scheme isn't
    http/https, if the host is missing, or if ANY resolved address is
    non-global/private/loopback/link-local/CGNAT/reserved.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeURLError(f"disallowed URL scheme: {parsed.scheme!r}")
    host = parsed.hostname
    if not host:
        raise UnsafeURLError("URL has no host")

    try:
        addrinfo = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise UnsafeURLError(f"could not resolve host: {host}") from exc

    resolved_ips = {str(info[4][0]) for info in addrinfo}
    if not resolved_ips:
        raise UnsafeURLError(f"could not resolve host: {host}")
    for ip_str in resolved_ips:
        if not _is_public_ip(ip_str):
            raise UnsafeURLError(f"{host} resolves to a non-public address ({ip_str})")


async def assert_safe_url_async(url: str) -> None:
    """Async wrapper - DNS resolution is blocking, so this offloads it to a
    worker thread instead of blocking the event loop."""
    await asyncio.to_thread(assert_safe_url, url)


def _resolve_pinned_ip(host: str) -> str:
    """Resolve ``host`` once, ensure EVERY resolved address is globally routable,
    and return a single validated public IP.

    Prefers an IPv4 result (simplifies building the pinned URL - IPv6 literals
    need bracket syntax) and falls back to IPv6 if that's all there is.
    """
    try:
        addrinfo = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise UnsafeURLError(f"could not resolve host: {host}") from exc

    resolved_ips = [str(info[4][0]) for info in addrinfo]
    if not resolved_ips:
        raise UnsafeURLError(f"could not resolve host: {host}")

    # Reject if ANY resolved address is non-public (consistent with assert_safe_url)
    for ip in resolved_ips:
        if not _is_public_ip(ip):
            raise UnsafeURLError(f"{host} resolves to a non-public address ({ip})")

    for ip in resolved_ips:
        if ipaddress.ip_address(ip).version == 4:
            return ip
    return resolved_ips[0]


def _build_pinned_request(url: str) -> tuple[str, dict[str, str], dict[str, object]]:
    """Return (pinned_url, headers, extensions) for issuing ``url`` against a
    single already-validated IP instead of letting the HTTP client re-resolve
    the hostname itself."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeURLError(f"disallowed URL scheme: {parsed.scheme!r}")
    host = parsed.hostname
    if not host:
        raise UnsafeURLError("URL has no host")

    ip = _resolve_pinned_ip(host)
    ip_for_netloc = f"[{ip}]" if ":" in ip else ip
    netloc = ip_for_netloc
    if parsed.port:
        netloc = f"{ip_for_netloc}:{parsed.port}"
    if parsed.username:
        creds = parsed.username + (f":{parsed.password}" if parsed.password else "")
        netloc = f"{creds}@{netloc}"

    pinned_url = urlunparse(parsed._replace(netloc=netloc))
    host_header = f"{host}:{parsed.port}" if parsed.port else host
    headers = {"Host": host_header}
    extensions: dict[str, object] = {}
    if parsed.scheme == "https":
        extensions["sni_hostname"] = host
    return pinned_url, headers, extensions


def _origin_tuple(url: str) -> tuple[str, str, int]:
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    port = parsed.port or (443 if scheme == "https" else 80)
    return scheme, host, port


def _prepare_redirect_hop(
    current_url: str,
    current_method: str,
    status_code: int,
    location: str,
    headers: httpx.Headers,
    req_kwargs: dict[str, object],
) -> tuple[str, str, httpx.Headers, dict[str, object]]:
    next_url = urljoin(current_url, location.strip())
    next_headers = httpx.Headers(headers)

    # Always drop previous Host header so _build_pinned_request computes the new one
    if "host" in next_headers:
        del next_headers["host"]

    # Strip sensitive credentials on cross-origin / cross-host redirects
    if _origin_tuple(current_url) != _origin_tuple(next_url):
        for sensitive in _CROSS_HOST_STRIP_HEADERS:
            if sensitive in next_headers:
                del next_headers[sensitive]

    next_method = current_method
    next_kwargs = dict(req_kwargs)
    if status_code == 303 or (status_code in (301, 302) and current_method.upper() == "POST"):
        next_method = "GET"
        for body_key in ("content", "data", "json", "files"):
            next_kwargs.pop(body_key, None)
        for hdr in ("content-length", "content-type"):
            if hdr in next_headers:
                del next_headers[hdr]

    return next_method, next_url, next_headers, next_kwargs


def _is_redirect_response(response: httpx.Response) -> bool:
    status = getattr(response, "status_code", 0)
    headers = getattr(response, "headers", None)
    return status in _REDIRECT_STATUS_CODES and bool(headers and headers.get("location"))


def request(
    client: httpx.Client, method: str, url: str, **kwargs: Any
) -> httpx.Response:
    """Sync SSRF-safe request pinned to a validated public IP.

    Always enforces ``follow_redirects=False`` on the underlying httpx call.
    If ``follow_redirects=True`` is supplied, follows up to 3 hops manually,
    re-validating and re-pinning every hop and stripping ``Authorization`` /
    ``Cookie`` on cross-host redirects.
    """
    follow_redirects = bool(kwargs.pop("follow_redirects", False))
    requested_max = int(kwargs.pop("max_redirects", MAX_REDIRECT_HOPS))
    max_hops = min(max(0, requested_max), MAX_REDIRECT_HOPS) if follow_redirects else 0

    current_method = method
    current_url = url
    current_headers = httpx.Headers(kwargs.pop("headers", None))
    base_extensions = dict(kwargs.pop("extensions", None) or {})
    current_kwargs = dict(kwargs)

    for hop in range(max_hops + 1):
        pinned_url, host_header, extensions = _build_pinned_request(current_url)
        req_headers = httpx.Headers(current_headers)
        req_headers["Host"] = host_header["Host"]
        req_extensions = dict(base_extensions)
        req_extensions.pop("sni_hostname", None)
        req_extensions.update(extensions)

        response = client.request(
            current_method,
            pinned_url,
            headers=req_headers,
            extensions=req_extensions,
            follow_redirects=False,
            **current_kwargs,
        )
        if not follow_redirects or not _is_redirect_response(response):
            return response

        if hop >= max_hops:
            if hasattr(response, "close"):
                response.close()
            raise UnsafeURLError(f"Too many redirects (max {max_hops})")

        location = response.headers["location"]
        if hasattr(response, "close"):
            response.close()
        current_method, current_url, current_headers, current_kwargs = _prepare_redirect_hop(
            current_url,
            current_method,
            response.status_code,
            location,
            current_headers,
            current_kwargs,
        )

    raise UnsafeURLError("Redirect loop aborted")


async def request_async(
    client: httpx.AsyncClient, method: str, url: str, **kwargs: Any
) -> httpx.Response:
    """Async SSRF-safe request pinned to a validated public IP.

    Always sets ``follow_redirects=False`` on httpx so an attacker cannot bounce
    a request to an internal IP via 3xx redirects. When ``follow_redirects=True``
    is passed, executes a manual max-3-hop loop that re-validates and re-pins
    every hop and strips ``Authorization``/``Cookie`` on cross-host redirects.
    """
    follow_redirects = bool(kwargs.pop("follow_redirects", False))
    requested_max = int(kwargs.pop("max_redirects", MAX_REDIRECT_HOPS))
    max_hops = min(max(0, requested_max), MAX_REDIRECT_HOPS) if follow_redirects else 0

    current_method = method
    current_url = url
    current_headers = httpx.Headers(kwargs.pop("headers", None))
    base_extensions = dict(kwargs.pop("extensions", None) or {})
    current_kwargs = dict(kwargs)

    for hop in range(max_hops + 1):
        pinned_url, host_header, extensions = await asyncio.to_thread(_build_pinned_request, current_url)
        req_headers = httpx.Headers(current_headers)
        req_headers["Host"] = host_header["Host"]
        req_extensions = dict(base_extensions)
        req_extensions.pop("sni_hostname", None)
        req_extensions.update(extensions)

        response = await client.request(
            current_method,
            pinned_url,
            headers=req_headers,
            extensions=req_extensions,
            follow_redirects=False,
            **current_kwargs,
        )
        if not follow_redirects or not _is_redirect_response(response):
            return response

        if hop >= max_hops:
            if hasattr(response, "aclose"):
                await response.aclose()
            raise UnsafeURLError(f"Too many redirects (max {max_hops})")

        location = response.headers["location"]
        if hasattr(response, "aclose"):
            await response.aclose()
        current_method, current_url, current_headers, current_kwargs = _prepare_redirect_hop(
            current_url,
            current_method,
            response.status_code,
            location,
            current_headers,
            current_kwargs,
        )

    raise UnsafeURLError("Redirect loop aborted")


@asynccontextmanager
async def stream_async(
    client: httpx.AsyncClient, method: str, url: str, **kwargs: Any
):
    """Open a streaming request with DNS-pinned SSRF protection and safe manual
    redirect handling (``follow_redirects=False`` always enforced on httpx)."""
    follow_redirects = bool(kwargs.pop("follow_redirects", False))
    requested_max = int(kwargs.pop("max_redirects", MAX_REDIRECT_HOPS))
    max_hops = min(max(0, requested_max), MAX_REDIRECT_HOPS) if follow_redirects else 0

    current_method = method
    current_url = url
    current_headers = httpx.Headers(kwargs.pop("headers", None))
    base_extensions = dict(kwargs.pop("extensions", None) or {})
    current_kwargs = dict(kwargs)

    async with AsyncExitStack() as stack:
        for hop in range(max_hops + 1):
            pinned_url, host_header, extensions = await asyncio.to_thread(_build_pinned_request, current_url)
            req_headers = httpx.Headers(current_headers)
            req_headers["Host"] = host_header["Host"]
            req_extensions = dict(base_extensions)
            req_extensions.pop("sni_hostname", None)
            req_extensions.update(extensions)

            hop_stack = AsyncExitStack()
            response = await hop_stack.enter_async_context(
                client.stream(
                    current_method,
                    pinned_url,
                    headers=req_headers,
                    extensions=req_extensions,
                    follow_redirects=False,
                    **current_kwargs,
                )
            )
            if not follow_redirects or not _is_redirect_response(response):
                stack.push_async_callback(hop_stack.aclose)
                yield response
                return

            status_code = response.status_code
            location = response.headers["location"]
            await hop_stack.aclose()

            if hop >= max_hops:
                raise UnsafeURLError(f"Too many redirects (max {max_hops})")

            current_method, current_url, current_headers, current_kwargs = _prepare_redirect_hop(
                current_url,
                current_method,
                status_code,
                location,
                current_headers,
                current_kwargs,
            )

        raise UnsafeURLError("Redirect loop aborted")

"""Keeps AIRAG's own page reader away from your computer and your local network.

Pages are read for searches, "links in your question", shared links and (later) web tabs' Download page /
Add source. A link could point at this computer (127.0.0.1), the home router, a NAS or other devices on the
local network; reading those and sending the text to the AI would leak private data, so only public
http(s) addresses are read. Settings -> Searching -> "Read pages on my local network" (off) allows them.

Every redirect is checked too. Names are resolved and every address they resolve to must be public.
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from typing import Optional
from urllib.parse import urlsplit

MESSAGE = "Not read: this link points to your computer or local network"
LOCAL_SUFFIXES = (".local", ".localhost", ".lan", ".home", ".internal", ".intranet", ".corp", ".home.arpa")


def _bad_ip(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not ip.is_global or ip.is_multicast


def _literal_problem(url: str) -> tuple[Optional[str], Optional[str]]:
    """(problem, host to resolve)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "Not read: the link isn't a valid web address", None
    if parts.scheme not in ("http", "https"):
        return "Not read: only http and https links are read", None
    host = (parts.hostname or "").strip(".").lower()
    if not host:
        return "Not read: the link has no address", None
    if parts.username or parts.password:
        return "Not read: links with a user name or password aren't read", None
    if host == "localhost" or host.endswith(LOCAL_SUFFIXES) or "." not in host and ":" not in host:
        return MESSAGE, None          # single-label names (e.g. "router", "nas") are local
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        try:      # odd IPv4 spellings browsers accept: 2130706433, 0x7f.1, 127.1
            ip = ipaddress.ip_address(socket.inet_aton(host)) if all(c in "0123456789abcdefx." for c in host) else None
        except OSError:
            ip = None
    if ip is not None:
        return (MESSAGE if _bad_ip(ip) else None), None
    return None, host


def allowed_local(settings_fetch: Optional[dict]) -> bool:
    return bool((settings_fetch or {}).get("allow_local_network"))


def check_sync(url: str, allow_local: bool = False) -> Optional[str]:
    """A reason the URL must not be read, or None. Resolves the name (blocking)."""
    problem, host = _literal_problem(url)
    if problem and (problem != MESSAGE or not allow_local):
        return problem
    if host is None or allow_local:
        return None
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError):
        return None                     # can't resolve: the fetch itself will fail with its own error
    for info in infos:
        try:
            if _bad_ip(ipaddress.ip_address(info[4][0].split("%")[0])):
                return MESSAGE
        except ValueError:
            continue
    return None


async def check(url: str, allow_local: bool = False) -> Optional[str]:
    return await asyncio.to_thread(check_sync, url, allow_local)


# ------------------------------------------------------------------ checks while a page is being read
# The name is checked before connecting, but DNS can answer differently a moment later (a "rebinding" trick:
# public address for the check, 127.0.0.1 or 192.168.x.x for the real connection). So the address actually
# connected to is checked too, before anything is read from it. With a proxy the connection goes to the proxy,
# which resolves the name itself, so that check is skipped then.
def _via_proxy() -> bool:
    import os
    return any(os.environ.get(k) for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"))


def connected_problem(response) -> Optional[str]:
    """MESSAGE when the connection this response came over goes to this computer or the local network."""
    if _via_proxy():
        return None
    stream = (getattr(response, "extensions", None) or {}).get("network_stream")
    try:
        addr = stream.get_extra_info("server_addr") if stream is not None else None
    except Exception:
        addr = None
    if not addr:
        return None
    try:
        return MESSAGE if _bad_ip(ipaddress.ip_address(str(addr[0]).split("%")[0])) else None
    except ValueError:
        return None


def async_hooks(allow_local: bool = False) -> dict:
    """httpx event hooks: every address (redirects too) is checked before connecting, and the address really
    connected to before the answer is read."""
    import httpx

    async def before(request):
        problem = await check(str(request.url), allow_local)
        if problem:
            raise httpx.RequestError(problem, request=request)

    async def after(response):
        problem = None if allow_local else connected_problem(response)
        if problem:
            await response.aclose()
            raise httpx.RequestError(problem, request=response.request)
    return {"request": [before], "response": [after]}


def sync_hooks(allow_local: bool = False) -> dict:
    """The same for httpx.Client (blocking)."""
    import httpx

    def before(request):
        problem = check_sync(str(request.url), allow_local)
        if problem:
            raise httpx.RequestError(problem, request=request)

    def after(response):
        problem = None if allow_local else connected_problem(response)
        if problem:
            response.close()
            raise httpx.RequestError(problem, request=response.request)
    return {"request": [before], "response": [after]}

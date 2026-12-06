"""Site icons next to sources, fetched by AIRAG itself from the site's own /favicon.ico.

The page used to load them from a Google service, which told Google every site in your research (and did so
even in offline mode). Now the icon comes from the site the source is from (which AIRAG already read), through
the same local-network guard as page reading, with a small size cap, cached on this device. Nothing is fetched
in offline mode; sites without an icon get a blank one.
"""
from __future__ import annotations

import hashlib
import re
import time
from typing import Optional, Tuple

from . import paths

MAX_BYTES = 100_000
KEEP_DAYS = 30
MISSING_DAYS = 7
DIR = paths.LOCAL_DIR / "favicons"
_HOST = re.compile(r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
TYPES = {"image/x-icon": "image/x-icon", "image/vnd.microsoft.icon": "image/x-icon", "image/png": "image/png",
         "image/gif": "image/gif", "image/jpeg": "image/jpeg", "image/webp": "image/webp"}
# a 1x1 transparent PNG for sites without an icon (the page shows nothing instead of a broken picture)
BLANK = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                      "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")


def clean_host(d: str) -> Optional[str]:
    d = (d or "").strip().lower().rstrip(".")
    if d.startswith("www."):
        d = d[4:]
    return d if _HOST.match(d) else None


def _paths(host: str):
    k = hashlib.sha256(host.encode()).hexdigest()[:32]
    return DIR / (k + ".bin"), DIR / (k + ".type")


def _cached(host: str) -> Optional[Tuple[str, bytes]]:
    data, kind = _paths(host)
    try:
        age = time.time() - data.stat().st_mtime
        ctype = kind.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if ctype == "missing":
        return ("image/png", BLANK) if age < MISSING_DAYS * 86400 else None
    if age > KEEP_DAYS * 86400 or ctype not in TYPES.values():
        return None
    try:
        return ctype, data.read_bytes()
    except OSError:
        return None


def _store(host: str, ctype: str, body: bytes) -> None:
    data, kind = _paths(host)
    try:
        DIR.mkdir(parents=True, exist_ok=True)
        data.write_bytes(body)
        paths.atomic_write_text(kind, ctype)
    except OSError:
        pass


async def icon(d: str, settings: dict) -> Tuple[str, bytes]:
    """(content type, bytes); a blank picture when there's no icon, the name isn't a web site, or AIRAG is offline."""
    host = clean_host(d)
    if not host:
        return "image/png", BLANK
    got = _cached(host)
    if got:
        return got
    from . import netguard, offline
    if offline.blocked():
        return "image/png", BLANK
    import httpx
    allow_local = netguard.allowed_local(settings.get("fetch"))
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(6, connect=4), follow_redirects=True, max_redirects=3,
                                     headers={"User-Agent": "Mozilla/5.0 AIRAG"},
                                     event_hooks=netguard.async_hooks(allow_local)) as c:
            async with c.stream("GET", f"https://{host}/favicon.ico") as r:
                ctype = TYPES.get(r.headers.get("content-type", "").split(";")[0].strip().lower())
                if r.status_code == 200 and ctype and int(r.headers.get("content-length") or 0) <= MAX_BYTES:
                    buf = bytearray()
                    async for chunk in r.aiter_bytes():
                        buf += chunk
                        if len(buf) > MAX_BYTES:
                            break
                    if 0 < len(buf) <= MAX_BYTES:
                        _store(host, ctype, bytes(buf))
                        return ctype, bytes(buf)
    except (httpx.HTTPError, OSError):
        pass
    _store(host, "missing", b"")
    return "image/png", BLANK

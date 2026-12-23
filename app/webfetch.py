"""SSRF-pinned HTTP GET helpers — every redirect hop is re-validated.

Used for third-party cover fetches, dictionary lookups, and direct book-file
downloads (a compromised mirror cannot redirect the server at internal services).
"""
import asyncio
import ipaddress
import time

import httpx

MAX_COVER_BYTES = 5 * 1024 * 1024


async def resolve_public_ip(host: str) -> str | None:
    """THE single DNS resolution for a fetch — validation and dial use the
    same answer, so rebinding can't diverge them. Non-blocking (loop executor).
    None unless every resolved address is global (no loopback/private/link-local/reserved)."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None)
    except Exception:
        return None
    if not infos or not all(
        (addr := ipaddress.ip_address(i[4][0])).is_global
        and not addr.is_multicast
        and not addr.is_reserved
        for i in infos
    ):
        return None
    return infos[0][4][0]


async def fetch_bytes_with_meta(
    url: str,
    max_bytes: int = MAX_COVER_BYTES,
    on_progress=None,
    headers: dict[str, str] | None = None,
    allowed_hosts: set[str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[bytes, dict] | None:
    """SSRF-pinned streaming GET returning (bytes, meta) on HTTP 200, else None.
    meta carries the final URL and Content-Disposition header so downloaders can
    recover real filenames without relaxing redirect validation."""
    try:
        initial_origin: tuple[str, str, int | None] | None = None
        for _ in range(5):  # follow redirects manually: re-validate every hop
            u = httpx.URL(url)
            if u.scheme not in ("http", "https") or not u.host:
                return None
            host_low = u.host.lower()
            if allowed_hosts is not None and host_low not in allowed_hosts:
                return None
            origin = (u.scheme, host_low, u.port)
            if initial_origin is None:
                initial_origin = origin
            ip = await resolve_public_ip(u.host)
            if ip is None:
                return None
            # dial the validated IP directly; restore Host + TLS identity.
            # Fresh client per hop: pools key on the pinned origin, so a hop to
            # another host on the same IP must not reuse another name's TLS.
            pinned = u.copy_with(host=ip, username=None, password=None)
            ext = {"sni_hostname": u.host} if u.scheme == "https" else {}
            drop = {"host"}
            if origin != initial_origin:
                drop.update(("referer", "authorization", "cookie"))
            req_headers = {k: v for k, v in (headers or {}).items()
                           if k.lower() not in drop}
            req_headers["Host"] = u.netloc.decode("ascii")
            timeout = httpx.Timeout(connect=10.0, read=60.0, write=10.0, pool=10.0)
            try:
                async with httpx.AsyncClient(
                    timeout=timeout, follow_redirects=False, transport=transport
                ) as cx:
                    async with cx.stream("GET", str(pinned),
                                         headers=req_headers,
                                         extensions=ext) as r:
                        if r.status_code in (301, 302, 303, 307, 308):
                            loc = r.headers.get("location", "")
                            if not loc:
                                return None  # 3xx without Location: don't spin 5 hops
                            url = str(u.join(loc))
                            continue  # next hop: fresh client, re-validated pin
                        if r.status_code != 200:
                            return None
                        try:
                            total_len = int(r.headers.get("content-length") or 0)
                        except ValueError:
                            total_len = 0
                        if total_len < 0:
                            total_len = 0
                        if total_len > max_bytes:
                            return None
                        buf = bytearray()  # streamed: a lying Content-Length can't balloon RAM
                        last_tick = 0.0
                        async for chunk in r.aiter_bytes(1 << 16):
                            buf += chunk
                            if len(buf) > max_bytes:
                                return None
                            if on_progress:
                                now = time.monotonic()
                                if now - last_tick >= 0.5:
                                    last_tick = now
                                    on_progress(len(buf), total_len or None)
                        out = bytes(buf) or None
                        if out is None:
                            return None
                        if on_progress:
                            on_progress(len(out), total_len or len(out))
                        return out, {
                            "url": str(u),
                            "content_disposition": r.headers.get("content-disposition", ""),
                        }
            except httpx.HTTPError:
                return None
    except Exception:
        return None
    return None


async def fetch_bytes(
    url: str,
    max_bytes: int = MAX_COVER_BYTES,
    on_progress=None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> bytes | None:
    res = await fetch_bytes_with_meta(
        url, max_bytes=max_bytes, on_progress=on_progress, transport=transport
    )
    return res[0] if res else None

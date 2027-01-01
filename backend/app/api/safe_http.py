"""SSRF-hardened HTTP GET for user/LLM-supplied URLs.

Only http(s) URLs whose host resolves exclusively to public IP addresses are
fetched, and every redirect hop is re-validated. Errors raise ValueError.
"""
import ipaddress
import socket
import urllib.parse
import urllib.request

MAX_RESPONSE_BYTES = 5 * 1024 * 1024


def _ip_is_public(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
        or ip.is_reserved or ip.is_unspecified
    )


def require_public_http_url(url: str) -> None:
    try:
        pu = urllib.parse.urlparse(url or "")
    except ValueError:
        raise ValueError(f"invalid URL: {url!r}")
    if pu.scheme not in ("http", "https") or not pu.hostname:
        raise ValueError(f"refusing non-http(s) URL: {url!r}")
    try:
        infos = socket.getaddrinfo(pu.hostname, pu.port or (443 if pu.scheme == "https" else 80))
    except (socket.gaierror, UnicodeError) as e:
        raise ValueError(f"cannot resolve host {pu.hostname!r}: {e}")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not _ip_is_public(ip):
            raise ValueError(f"refusing non-public address for {pu.hostname!r}")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        require_public_http_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_SafeRedirectHandler)


def safe_get(url: str, headers: dict = None, timeout: int = 20,
             max_bytes: int = MAX_RESPONSE_BYTES) -> bytes:
    require_public_http_url(url)
    req = urllib.request.Request(url, headers=headers or {})
    with _opener.open(req, timeout=timeout) as resp:
        data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"response too large (> {max_bytes} bytes)")
    return data

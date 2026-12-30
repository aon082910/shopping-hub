"""Client address, trusted proxies and cross-site checks (S-NET-*, S-CSRF-*, S-PROXY-1).

Port of go/signin/net.go and the Origin checks in go/signin/session.go. Framework-neutral: pass
the connection's peer address as text (bare IP or "host:port") and the request headers as any
mapping or list of (name, value) pairs. Header names are matched without regard to case.

Turn off the web server's own proxy handling (uvicorn --no-proxy-headers, gunicorn
--forwarded-allow-ips="", no Werkzeug ProxyFix) so the peer address is the real socket peer.
"""

from __future__ import annotations

import ipaddress
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

# Headers that only a trusted proxy may set (S-NET-2).
FORWARDING_HEADERS = ("Forwarded", "X-Forwarded-For", "X-Real-IP", "Cf-Connecting-IP", "True-Client-IP")

# Loopback, private (RFC 1918, RFC 4193) and link-local (S-NET-4). Not ipaddress.is_private:
# that also counts documentation and other reserved ranges such as 203.0.113.0/24.
_LOCAL_NETS = tuple(
    ipaddress.ip_network(n)
    for n in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
              "::1/128", "fc00::/7", "fe80::/10")
)

_SAFE_METHODS = ("GET", "HEAD", "OPTIONS")

Headers = Mapping[str, Any] | Iterable[tuple[str, Any]] | None


def _unmap(a: IPAddress) -> IPAddress:
    """S-NET-5: ::ffff:a.b.c.d is the IPv4 address."""
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped is not None:
        return a.ipv4_mapped
    return a


def _parse_ip(text: str) -> IPAddress | None:
    try:
        return _unmap(ipaddress.ip_address(text))
    except ValueError:
        return None


def _header_lines(headers: Headers, name: str) -> list[str]:
    """The value of every line of a header, in order, matched without regard to case."""
    if headers is None:
        return []
    items = headers.items() if hasattr(headers, "items") else headers
    want = name.lower()
    lines = []
    for k, v in items:
        if isinstance(k, bytes):  # ASGI raw headers
            k = k.decode("latin-1")
        if k.lower() == want:
            if isinstance(v, bytes):
                v = v.decode("latin-1")
            lines.append(str(v))
    return lines


def _header(headers: Headers, name: str) -> str:
    """First value of a header; "" if missing."""
    return next(iter(_header_lines(headers, name)), "")


def _forwarded(headers: Headers) -> bool:
    """True if any line of a forwarding header has a value. An empty line above it hides nothing."""
    return any(line != "" for name in FORWARDING_HEADERS for line in _header_lines(headers, name))


def peer_ip(remote_addr: str) -> str:
    """Return the peer's address from a bare host, "host:port" or "[v6]:port" (S-NET-5)."""
    host = remote_addr.strip()
    if _parse_ip(host) is None:
        if host.startswith("["):
            end = host.find("]")
            if end > 0 and (end + 1 == len(host) or host[end + 1] == ":"):
                host = host[1:end]
        elif host.count(":") == 1:
            host = host.split(":", 1)[0]
    a = _parse_ip(host)
    return str(a) if a is not None else host


def _is_local(ip: str) -> bool:
    a = _parse_ip(ip)
    return a is not None and any(a in n for n in _LOCAL_NETS)


class Proxies:
    """The TRUSTED_PROXIES list (S-NET-1). Proxies() trusts nobody."""

    def __init__(self, networks: Iterable[IPNetwork] = ()) -> None:
        self.networks: tuple[IPNetwork, ...] = tuple(networks)

    @classmethod
    def parse(cls, entries: str | Iterable[str] | None) -> tuple["Proxies", list[str]]:
        """Read IPs and CIDRs, as a comma list ("172.18.0.0/16, 10.0.0.2") or a list of strings.

        Returns (proxies, bad): entries that do not parse are returned in bad so the app can log them.
        """
        if entries is None:
            entries = []
        elif isinstance(entries, str):
            entries = entries.split(",")
        nets: list[IPNetwork] = []
        bad: list[str] = []
        for raw in entries:
            f = raw.strip()
            if not f:
                continue
            try:
                if "/" in f:
                    nets.append(ipaddress.ip_network(f, strict=False))
                else:
                    a = _unmap(ipaddress.ip_address(f))
                    nets.append(ipaddress.ip_network(a))
            except ValueError:
                bad.append(f)
        return cls(nets), bad

    def trusted(self, ip: str) -> bool:
        """True if ip (text) is a trusted proxy."""
        a = _parse_ip(ip)
        return a is not None and any(a in n for n in self.networks)

    def client(self, remote_addr: str, headers: Headers) -> tuple[str, bool]:
        """Return (client address, is local) for a request (S-NET-3, S-NET-4, S-NET-6)."""
        peer = peer_ip(remote_addr)
        if not self.trusted(peer):
            # Forwarded by something we do not trust: never local.
            return peer, not _forwarded(headers) and _is_local(peer)
        client = peer
        found = False  # the walk reached an entry that is not a trusted proxy: the real client
        # A proxy may add its own X-Forwarded-For line below one from the client: all lines are one list.
        for part in reversed(",".join(_header_lines(headers, "X-Forwarded-For")).split(",")):
            a = _parse_ip(part.strip())
            if a is None:
                break  # broken header: stop at the last good hop
            client = str(a)
            if not self.trusted(client):
                found = True
                break
        if not found and _forwarded(headers):
            # S-NET-6 (1.0.2): a trusted proxy forwarded the request, but X-Forwarded-For is missing,
            # broken or names only trusted proxies, so the real client is unknown: never local.
            # A trusted peer with no forwarding header at all is the proxy's own request.
            return client, False
        return client, _is_local(client)

    def is_https(self, remote_addr: str, headers: Headers, tls: bool = False) -> bool:
        """True if the request came over HTTPS: TLS on the connection, or X-Forwarded-Proto
        from a trusted proxy (S-SESS-2)."""
        if tls:
            return True
        return self.trusted(peer_ip(remote_addr)) and _header(headers, "X-Forwarded-Proto").strip().lower() == "https"

    def proxy_user(self, remote_addr: str, headers: Headers, header: str) -> str:
        """Username from the proxy sign-in header (S-PROXY-1). Empty unless header is set, the
        peer is a trusted proxy and the header appears exactly once: of two lines, one may come from the
        client. A WSGI server (Flask, Django) joins repeated lines with a comma before this sees them, so there
        the result is a name like "a,b". The app must still check that the user exists and is active (S-PROXY-2)."""
        if not header or not self.trusted(peer_ip(remote_addr)):
            return ""
        names = _header_lines(headers, header)
        return names[0].strip() if len(names) == 1 else ""

    def check_origin(self, method: str, host: str, remote_addr: str, headers: Headers,
                     allowed: Iterable[str] = ()) -> bool:
        """S-CSRF-1 only: the Origin host must match the request host, X-Forwarded-Host from a
        trusted proxy, or an allowed origin (CORS_ORIGINS, full origins such as
        "https://phone.example"). Safe methods and a missing Origin pass. Meaning unchanged since
        1.0.0; check_write is the full check (S-CSRF-4, 1, 2)."""
        if method.upper() in _SAFE_METHODS:
            return True
        o = _header(headers, "Origin")
        if o == "":
            return True
        if o == "null":
            return False
        if _origin_allowed(o, allowed):
            return True
        try:
            netloc = urlsplit(o).netloc
        except ValueError:
            return False
        o_host = netloc.rpartition("@")[2]
        if not o_host:
            return False
        if o_host.lower() == host.lower():
            return True
        if self.trusted(peer_ip(remote_addr)):
            fh = _header(headers, "X-Forwarded-Host").split(",")[0].strip()
            return fh != "" and o_host.lower() == fh.lower()
        return False

    def check_write(self, method: str, host: str, remote_addr: str, headers: Headers,
                    allowed: Iterable[str] = (), script_headers: Iterable[str] = ()) -> bool:
        """S-CSRF-4, S-CSRF-1 and S-CSRF-2 for a cookie-authenticated request. Safe methods pass.

        - Sec-Fetch-Site other than same-origin or none fails, unless Origin is allowed (S-CSRF-4).
        - A present Origin must pass check_origin (S-CSRF-1); a match is enough, so HTML forms work.
        - Origin "null" passes only with Sec-Fetch-Site same-origin or none (S-CSRF-6).
        - With neither header, the request must send JSON or X-AoN-Request: 1 (S-CSRF-2), or one of the
          app's script_headers (S-CSRF-7, for example ["X-Mail-Hub"]) with a non-empty value. Names a page
          can send without a CORS preflight (Accept, Accept-Language, Content-Language, Content-Type,
          Range) are ignored.

        Requests with a bearer token and no cookie skip this check (S-CSRF-3)."""
        if method.upper() in _SAFE_METHODS:
            return True
        origin = _header(headers, "Origin")
        site = _header(headers, "Sec-Fetch-Site")
        if site not in ("", "same-origin", "none"):
            return origin != "" and _origin_allowed(origin, allowed)
        if origin == "null" and site != "":
            return True  # S-CSRF-6: Referrer-Policy no-referrer makes same-origin forms send Origin: null
        if origin != "":
            return self.check_origin(method, host, remote_addr, headers, allowed)
        if site != "":
            return True
        ct = _header(headers, "Content-Type").lower()
        if ct.startswith("application/json") or _header(headers, "X-AoN-Request") == "1":
            return True
        return any(name.strip().lower() not in _CORS_SAFELISTED and _header(headers, name).strip() != ""
                   for name in script_headers)


# Headers a page may send without a CORS preflight (S-CSRF-7).
_CORS_SAFELISTED = frozenset(("", "accept", "accept-language", "content-language", "content-type", "range"))

# Headers whose presence means a proxy may have forwarded the request (S-NET-7).
MACHINE_HEADERS = FORWARDING_HEADERS + ("X-Forwarded-Host", "X-Forwarded-Proto", "Via")


def _has_header(headers: Headers, name: str) -> bool:
    if headers is None:
        return False
    items = headers.items() if hasattr(headers, "items") else headers
    want = name.lower()
    for k, _ in items:
        if isinstance(k, bytes):
            k = k.decode("latin-1")
        if k.lower() == want:
            return True
    return False


def is_machine(remote_addr: str, headers: Headers) -> bool:
    """True if the request comes from this machine (S-NET-7): a loopback peer and none of MACHINE_HEADERS,
    whatever TRUSTED_PROXIES says. Use it, never local, for "this machine may skip sign-in"."""
    a = _parse_ip(peer_ip(remote_addr))
    if a is None or not a.is_loopback:
        return False
    return not any(_has_header(headers, n) for n in MACHINE_HEADERS)


def _origin_allowed(origin: str, allowed: Iterable[str]) -> bool:
    o = origin.rstrip("/").lower()
    return any(a.rstrip("/").lower() == o for a in allowed)

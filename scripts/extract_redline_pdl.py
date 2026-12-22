#!/usr/bin/env python3
"""
Nebraska Medicaid Preferred Drug List (PDL) Redline Extractor
-------------------------------------------------------------
Analyzes Nebraska DHHS PDL PDFs, extracts drug names printed in red text,
separates drug names from superscript reason codes (e.g., NR, CL, QL, AL),
classifies them by Preferred vs. Non-Preferred category, and exports to CSV/Excel.

Includes automatic discovery to find the newest monthly release dynamically.
"""

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import functools
from html.parser import HTMLParser
import http.client
import ipaddress
import math
import os
import re
import socket
import string
import sys
import tempfile
import urllib.error
import urllib.request
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple, Union
from urllib.parse import quote, urljoin, urlparse, urlunparse

import pandas as pd
import pdfplumber
from pdfplumber.utils.exceptions import PdfminerException

# Official Nebraska DHHS PDL Portal URL
NEBRASKA_PDL_LISTINGS_URL = "https://nebraska.fhsc.com/PDL/PDLlistings.asp"

# Fallback known URL in case portal is temporarily offline
FALLBACK_PDL_URL = "https://nebraska.fhsc.com/downloads/PDL/NE_PDL-20260803.pdf"

# Default column horizontal split boundaries (for standard 612pt Letter width)
DEFAULT_PREF_MAX_X = 218.0
DEFAULT_NONPREF_MAX_X = 398.0

# Vertical page margins to exclude headers and footers
DEFAULT_TOP_MARGIN = 100.0
DEFAULT_BOTTOM_MARGIN = 720.0

# Minimum horizontal gap (pt) separating distinct table columns on a single line
COLUMN_GAP_PT = 18.0

# Header band vertical bounds used to verify PDL table pages
_HEADER_CHARS_MAX_TOP = 175.0
_HEADER_WORDS_MAX_TOP = 160.0

# Upper bounds for page ranges and HTTP downloads
MAX_PAGE_NUMBER = 10000
MAX_PORTAL_HTML_BYTES = 2 * 1024 * 1024
MAX_PDF_BYTES = 50 * 1024 * 1024

COL_PREFERRED = "Preferred Agents"
COL_NON_PREFERRED = "Non-Preferred Agents"
COL_PAGE_NUMBER = "Page Number"
COL_DRUG_NAME = "Drug Name"
COL_REASON_CODE = "Reason Code / Suffix"
COL_CATEGORY = "Column Category"
OUTPUT_COLUMNS = (
    COL_PAGE_NUMBER,
    COL_DRUG_NAME,
    COL_REASON_CODE,
    COL_CATEGORY,
)

_HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

_NON_DRUG_PHRASES = (
    "only those products",
    "highlights",
    "consult the drug lookup",
    "all reviewed agents",
    "prior authorization / class criteria",
    "preferred drug list",
    "nebraska medicaid",
    "unless otherwise specified",
)

_PDL_FILENAME_RE = re.compile(r"(?:^|/)NE_PDL-(\d{8})\.pdf$", re.IGNORECASE | re.ASCII)
_WHITESPACE_RE = re.compile(r"\s+")
_SPACE_BEFORE_PAREN_RE = re.compile(r"([A-Za-z0-9])\(")
_SPACE_AFTER_PAREN_RE = re.compile(r"\)([A-Za-z0-9])")
_TRADEMARK_RE = re.compile(r"[®™℠]+")
_SUFFIX_SPLIT_RE = re.compile(r"[,/\s]+")
_CONTINUATION_PREFIX_RE = re.compile(
    r"^(XR|ER|ODT|SOLN|SUSP|CAP|TAB|CREAM|PATCH)",
    re.IGNORECASE,
)
_PAGE_SPEC_RE = re.compile(r"(\d+)(?:\s*-\s*(\d+))?", re.ASCII)


@dataclass(slots=True)
class _LineCluster:
    chars: List[Dict[str, Any]]
    top_sum: float
    bottom_sum: float


@dataclass(slots=True)
class _ParsedSegment:
    top: float
    bottom: float
    x0: float
    base_text: str
    suffix: Optional[str]
    column: str


class _PdlLinkParser(HTMLParser):
    """Collect (href, yyyymmdd) links to NE_PDL PDFs from HTML anchor tags."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: List[Tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag != "a":
            return
        for attr, val in attrs:
            if attr == "href":
                if val:
                    href = val.strip()
                    try:
                        parsed = urlparse(href)
                    except ValueError:
                        break
                    if not (parsed.params or parsed.query or parsed.fragment):
                        match = _PDL_FILENAME_RE.search(parsed.path)
                        if match:
                            self.links.append((href, match.group(1)))
                break


def _log_stderr(msg: str) -> None:
    """Print to stderr without crashing on narrow console encodings (e.g. Windows cp1252)."""
    try:
        print(msg, file=sys.stderr)
    except UnicodeEncodeError:
        encoding = getattr(sys.stderr, "encoding", None) or "utf-8"
        safe = msg.encode(encoding, errors="replace").decode(encoding, errors="replace")
        print(safe, file=sys.stderr)


_IPV6_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_IPV6_NAT64_LOCAL = ipaddress.IPv6Network("64:ff9b:1::/48")
_IPV6_SIIT_TRANSLATED = ipaddress.IPv6Network("::ffff:0:0:0/96")


def _is_public_ip(ip: Union[ipaddress.IPv4Address, ipaddress.IPv6Address]) -> bool:
    """Return True only if ip is globally routable (not private, loopback, link-local, etc.)."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.is_site_local or ip in _IPV6_NAT64_LOCAL or ip in _IPV6_SIIT_TRANSLATED:
            return False
        if ip.ipv4_mapped is not None:
            return _is_public_ip(ip.ipv4_mapped)
        if ip in _IPV6_NAT64_WELL_KNOWN:
            return _is_public_ip(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        if ip.sixtofour is not None and not _is_public_ip(ip.sixtofour):
            return False
        if ip.teredo is not None and not all(_is_public_ip(addr) for addr in ip.teredo):
            return False
    return ip.is_global and not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _parse_ip_literal(
    host: str,
) -> Optional[Union[ipaddress.IPv4Address, ipaddress.IPv6Address]]:
    """Parse standard or legacy numeric IP literals (stripping IPv6 zone IDs), or return None."""
    cleaned = host.split("%", 1)[0] if ":" in host else host
    try:
        return ipaddress.ip_address(cleaned)
    except ValueError:
        pass
    try:
        return ipaddress.IPv4Address(socket.inet_aton(cleaned))
    except OSError:
        return None


def _effective_port(parsed) -> int:
    """Return the explicit port or default port (443 for https, 80 for http)."""
    if parsed.port is not None:
        return parsed.port
    return 443 if parsed.scheme.lower() == "https" else 80


def _origin_constraints(parsed) -> Tuple[Set[str], Set[str], Set[int]]:
    """Derive (allowed_hosts, allowed_schemes, allowed_ports) pinning a validated URL's origin."""
    host = (parsed.hostname or "").lower()
    scheme = parsed.scheme.lower()
    port = _effective_port(parsed)
    allowed_schemes = {"https"} if scheme == "https" else {"http", "https"}
    allowed_ports = {port} if scheme == "https" or port != 80 else {80, 443}
    return {host}, allowed_schemes, allowed_ports


def _validate_http_url(
    url: str,
    allowed_hosts: Optional[Set[str]] = None,
    allowed_schemes: Optional[Set[str]] = None,
    allowed_ports: Optional[Set[int]] = None,
    allow_private_ips: bool = False,
) -> str:
    """Validate that a URL uses http/https with an allowed host, scheme, port, and IP policy."""
    if not isinstance(url, str):
        raise ValueError("URL must be a string")
    cleaned = url.strip()
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise ValueError("URL contains control characters or whitespace")
    parsed = urlparse(cleaned)
    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
    ):
        raise ValueError("URL must not contain userinfo/credentials")
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        raise ValueError(f"Invalid URL scheme/host: {url!r}")
    port = parsed.port
    if port is not None and not (1 <= port <= 65535):
        raise ValueError(f"Invalid port in URL: {url!r}")
    host = parsed.hostname.lower()
    if allowed_hosts is not None and host not in allowed_hosts:
        raise ValueError(f"Untrusted host in URL: {url!r}")
    if allowed_schemes is not None and scheme not in allowed_schemes:
        raise ValueError(f"Disallowed URL scheme in URL: {url!r}")
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    if allowed_ports is not None and effective_port not in allowed_ports:
        raise ValueError(f"Disallowed port in URL: {url!r}")
    if not allow_private_ips:
        host_nodot = host.rstrip(".")
        if not host_nodot or host_nodot == "localhost" or host_nodot.endswith(".localhost"):
            raise ValueError(f"Blocked non-public host in URL: {url!r}")
        ip = _parse_ip_literal(host_nodot)
        if ip is not None and not _is_public_ip(ip):
            raise ValueError(f"Blocked non-public IP in URL: {url!r}")
    return cleaned


def _create_public_connection(
    address: Tuple[str, int],
    timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,
    source_address: Optional[Tuple[str, int]] = None,
) -> socket.socket:
    """Resolve address once, verify every resolved IP is globally routable, and connect directly."""
    host, port = address
    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    if not infos:
        raise OSError(f"getaddrinfo returned no addresses for {host!r}")

    for _, _, _, _, sockaddr in infos:
        ip = _parse_ip_literal(sockaddr[0])
        if ip is None or not _is_public_ip(ip):
            raise ValueError(
                f"Blocked connection to non-public IP {sockaddr[0]!r} for host {host!r}"
            )

    err: Optional[OSError] = None
    for family, socktype, proto, _, sockaddr in infos:
        sock: Optional[socket.socket] = None
        try:
            sock = socket.socket(family, socktype, proto)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            err = exc
            if sock is not None:
                sock.close()
    if err is not None:
        raise err
    raise OSError(f"Failed to connect to {host!r}:{port}")


class _PublicHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection restricted to validated globally routable IP addresses."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _create_public_connection

    def set_tunnel(self, *args, **kwargs):
        raise ValueError(
            "HTTP CONNECT tunneling is disabled for public-IP-restricted connections"
        )


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection restricted to validated globally routable IP addresses."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _create_public_connection

    def set_tunnel(self, *args, **kwargs):
        raise ValueError(
            "HTTP CONNECT tunneling is disabled for public-IP-restricted connections"
        )


class _PublicHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_PublicHTTPConnection, req)


class _PublicHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_PublicHTTPSConnection, req, context=self._context)


def _is_uri(value: str) -> bool:
    """Return True if value has an explicit URI scheme (excluding 1-letter Windows drives)."""
    if "://" in value:
        return True
    parsed = urlparse(value)
    return bool(parsed.scheme) and len(parsed.scheme) > 1


def _read_bounded(resp: Any, max_bytes: int) -> bytes:
    """Read up to max_bytes from an HTTP response; raise ValueError if exceeded."""
    buf = bytearray()
    while True:
        chunk = resp.read(min(65536, max_bytes - len(buf) + 1))
        if not chunk:
            break
        if len(buf) + len(chunk) > max_bytes:
            raise ValueError(f"Response exceeded maximum allowed size of {max_bytes} bytes")
        buf.extend(chunk)
    return bytes(buf)


class _ValidatingRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every redirect hop before urllib follows it, without unbounded body drains."""

    def __init__(
        self,
        allowed_hosts: Optional[Set[str]] = None,
        allowed_schemes: Optional[Set[str]] = None,
        allowed_ports: Optional[Set[int]] = None,
        allow_private_ips: bool = False,
    ) -> None:
        self._allowed_hosts = allowed_hosts
        self._allowed_schemes = allowed_schemes
        self._allowed_ports = allowed_ports
        self._allow_private_ips = allow_private_ips

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never allow an HTTPS hop to downgrade to plaintext HTTP.
        req_scheme = urlparse(req.full_url).scheme.lower()
        effective_schemes = (
            {"https"} if req_scheme == "https" else self._allowed_schemes
        )
        try:
            validated = _validate_http_url(
                newurl,
                allowed_hosts=self._allowed_hosts,
                allowed_schemes=effective_schemes,
                allowed_ports=self._allowed_ports,
                allow_private_ips=self._allow_private_ips,
            )
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, validated)

    def http_error_302(self, req, fp, code, msg, headers):
        if "location" in headers:
            raw_location = headers["location"]
        elif "uri" in headers:
            raw_location = headers["uri"]
        else:
            return None

        try:
            urlparts = urlparse(raw_location)
        except ValueError:
            if fp is not None:
                fp.close()
            raise

        if not urlparts.path and urlparts.netloc:
            urlparts = urlparts._replace(path="/")
        newurl = urlunparse(urlparts)
        newurl = quote(newurl, encoding="iso-8859-1", safe=string.punctuation)
        newurl = urljoin(req.full_url, newurl)

        new = self.redirect_request(req, fp, code, msg, headers, newurl)
        if new is None:
            return None

        if hasattr(req, "redirect_dict"):
            visited = new.redirect_dict = req.redirect_dict
            if (
                visited.get(newurl, 0) >= self.max_repeats
                or len(visited) >= self.max_redirections
            ):
                if fp is not None:
                    fp.close()
                raise urllib.error.HTTPError(
                    req.full_url, code, self.inf_msg + msg, headers, None
                )
        else:
            visited = new.redirect_dict = req.redirect_dict = {}
        visited[newurl] = visited.get(newurl, 0) + 1

        # Close redirect body without calling unbounded fp.read(); urllib uses Connection: close.
        if fp is not None:
            fp.close()

        return self.parent.open(new, timeout=req.timeout)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _build_http_opener(
    *,
    allowed_hosts: Optional[Set[str]],
    allowed_schemes: Optional[Set[str]],
    allowed_ports: Optional[Set[int]],
    allow_private_ips: bool,
) -> urllib.request.OpenerDirector:
    """Build an HTTP/HTTPS-only OpenerDirector without proxy, file, ftp, or data handlers."""
    opener = urllib.request.OpenerDirector()
    http_handler = (
        urllib.request.HTTPHandler() if allow_private_ips else _PublicHTTPHandler()
    )
    https_handler = (
        urllib.request.HTTPSHandler() if allow_private_ips else _PublicHTTPSHandler()
    )
    for handler in (
        urllib.request.UnknownHandler(),
        http_handler,
        https_handler,
        _ValidatingRedirectHandler(
            allowed_hosts=allowed_hosts,
            allowed_schemes=allowed_schemes,
            allowed_ports=allowed_ports,
            allow_private_ips=allow_private_ips,
        ),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener


def _fetch_url_bytes(
    url: str,
    *,
    max_bytes: int,
    timeout: int,
    allowed_hosts: Optional[Set[str]] = None,
    allowed_schemes: Optional[Set[str]] = None,
    allowed_ports: Optional[Set[int]] = None,
    allow_private_ips: bool = False,
) -> bytes:
    """Fetch an HTTP(S) URL with per-hop redirect validation and a strict byte limit."""
    validated_url = _validate_http_url(
        url,
        allowed_hosts=allowed_hosts,
        allowed_schemes=allowed_schemes,
        allowed_ports=allowed_ports,
        allow_private_ips=allow_private_ips,
    )
    effective_schemes = (
        allowed_schemes
        if allowed_schemes is not None
        else ({"https"} if urlparse(validated_url).scheme.lower() == "https" else None)
    )
    req = urllib.request.Request(validated_url, headers=_HTTP_HEADERS)
    opener = _build_http_opener(
        allowed_hosts=allowed_hosts,
        allowed_schemes=effective_schemes,
        allowed_ports=allowed_ports,
        allow_private_ips=allow_private_ips,
    )
    with opener.open(req, timeout=timeout) as resp:
        final_url = resp.geturl() if hasattr(resp, "geturl") else None
        if final_url:
            _validate_http_url(
                final_url,
                allowed_hosts=allowed_hosts,
                allowed_schemes=effective_schemes,
                allowed_ports=allowed_ports,
                allow_private_ips=allow_private_ips,
            )
        return _read_bounded(resp, max_bytes)


def resolve_latest_pdl_url(
    portal_url: str = NEBRASKA_PDL_LISTINGS_URL,
    *,
    allow_private_ips: bool = False,
) -> Tuple[str, Optional[str]]:
    """
    Dynamically discover the newest published Nebraska Medicaid PDL PDF URL
    by checking the official DHHS listings portal (https://nebraska.fhsc.com/PDL/PDLlistings.asp).

    Scrapes all 'NE_PDL-YYYYMMDD.pdf' links, parses the YYYYMMDD date,
    and returns the latest release URL and date string.
    """
    validated_portal = _validate_http_url(
        portal_url, allow_private_ips=allow_private_ips
    )
    parsed_portal = urlparse(validated_portal)
    allowed_hosts, allowed_schemes, allowed_ports = _origin_constraints(parsed_portal)
    is_default_portal = validated_portal == NEBRASKA_PDL_LISTINGS_URL

    try:
        html = _fetch_url_bytes(
            validated_portal,
            max_bytes=MAX_PORTAL_HTML_BYTES,
            timeout=15,
            allowed_hosts=allowed_hosts,
            allowed_schemes=allowed_schemes,
            allowed_ports=allowed_ports,
            allow_private_ips=allow_private_ips,
        ).decode("utf-8", errors="ignore")
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as e:
        if not is_default_portal:
            raise
        _log_stderr(f"Notice: Dynamic portal resolution encountered: {e}. Using fallback URL.")
        return FALLBACK_PDL_URL, None

    parser = _PdlLinkParser()
    parser.feed(html)
    parser.close()

    if not parser.links:
        if not is_default_portal:
            raise ValueError(f"No NE_PDL PDF links found at {validated_portal!r}")
        return FALLBACK_PDL_URL, None

    latest_href, latest_date = max(parser.links, key=lambda m: int(m[1]))
    latest_url = _validate_http_url(
        urljoin(validated_portal, latest_href),
        allowed_hosts=allowed_hosts,
        allowed_schemes=allowed_schemes,
        allowed_ports=allowed_ports,
        allow_private_ips=allow_private_ips,
    )
    return latest_url, latest_date


def is_red_color(
    color: Any,
    r_min: float = 0.75,
    g_max: float = 0.25,
    b_max: float = 0.25,
) -> bool:
    """
    Determine whether a PDF character non_stroking_color represents Red.
    Handles RGB tuples (0.0-1.0 or 0-255) and CMYK tuples.
    """
    if not isinstance(color, (tuple, list)) or len(color) not in (3, 4):
        return False

    max_val = 0.0
    for v in color:
        if (
            isinstance(v, bool)
            or not isinstance(v, (int, float))
            or not math.isfinite(v)
            or not (0.0 <= v <= 255.0)
        ):
            return False
        if v > max_val:
            max_val = v

    scale = 255.0 if max_val > 1.0 else 1.0
    if len(color) == 3:
        r, g, b = color[0] / scale, color[1] / scale, color[2] / scale
        return r >= r_min and g <= g_max and b <= b_max

    # CMYK pure red is C=0, M=1, Y=1, K=0
    c, m, y, k = color[0] / scale, color[1] / scale, color[2] / scale, color[3] / scale
    return c <= 0.25 and m >= 0.75 and y >= 0.75 and k <= 0.25


_DEFAULT_IS_RED_COLOR = is_red_color


@functools.lru_cache(maxsize=256, typed=True)
def _is_red_color_tuple(*components: Any) -> bool:
    """Bounded, type-sensitive cache for unpacked color tuples using is_red_color."""
    return _DEFAULT_IS_RED_COLOR(components)


def is_non_drug_note(text: str) -> bool:
    """
    Check if the extracted text corresponds to a non-drug administrative note or header.
    """
    cleaned = text.strip().lower()
    if cleaned == "highlight":
        return True
    return any(p in cleaned for p in _NON_DRUG_PHRASES)


def clean_text_formatting(text: str) -> str:
    """
    Normalize whitespace and ensure appropriate spacing around parentheses and punctuation.
    """
    text = _SPACE_BEFORE_PAREN_RE.sub(r"\1 (", text)
    text = _SPACE_AFTER_PAREN_RE.sub(r") \1", text)
    return _WHITESPACE_RE.sub(" ", text).strip()


def parse_line_characters(
    line_chars: List[Dict[str, Any]],
) -> Tuple[str, Optional[str]]:
    """
    Given a list of character objects on a single line sorted by x0 (left-to-right),
    split the base drug characters from the superscript suffix characters.

    Detection strategy:
    - Base font size: maximum font size among non-whitespace characters on the line.
    - Superscript character: font size <= (base_size - 1.5pt) OR baseline y0 >= (min_base_y0 + 1.8pt).
    - Drug name is reconstructed from base characters.
    - Suffix codes are reconstructed from superscript characters.
    """
    non_ws = [c for c in line_chars if c["text"].strip()]
    if not non_ws:
        return "", None

    base_size = max(c["size"] for c in non_ws)
    min_base_y0 = min(c["y0"] for c in non_ws if c["size"] >= base_size - 0.5)

    base_text_parts: List[str] = []
    sup_text_parts: List[str] = []
    prev_is_sup: Optional[bool] = None

    for c in line_chars:
        text = c["text"]
        if not text.strip():
            # Keep spaces immediately following superscripts in sup_text_parts so space-separated
            # codes stay split; trailing spaces are stripped and SUP->BASE transitions insert a space.
            if prev_is_sup:
                sup_text_parts.append(" ")
            else:
                base_text_parts.append(" ")
            continue

        is_sup = (base_size - c["size"]) >= 1.5 or (c["y0"] - min_base_y0) >= 1.8
        if is_sup:
            if prev_is_sup is False and sup_text_parts and not sup_text_parts[-1].isspace():
                sup_text_parts.append(" ")
            sup_text_parts.append(text)
            prev_is_sup = True
        else:
            if prev_is_sup is True and base_text_parts and not base_text_parts[-1].isspace():
                base_text_parts.append(" ")
            base_text_parts.append(text)
            prev_is_sup = False

    drug_name = _WHITESPACE_RE.sub(" ", "".join(base_text_parts)).strip()
    sup_raw = _TRADEMARK_RE.sub(" ", "".join(sup_text_parts)).strip()

    codes = [token for token in _SUFFIX_SPLIT_RE.split(sup_raw) if token]
    return drug_name, (", ".join(codes) if codes else None)


def cluster_chars_into_lines(
    chars: List[Dict[str, Any]],
    overlap_tolerance: float = 1.0,
) -> List[List[Dict[str, Any]]]:
    """
    Group character objects into visual horizontal lines.
    Uses vertical bounding-box overlap so that characters on the same line
    (including shifted superscripts) are grouped together, while characters
    on separate lines are kept distinct.
    """
    if not chars:
        return []

    chars_sorted = sorted(chars, key=lambda c: c["top"])
    active: List[_LineCluster] = []
    completed: List[List[Dict[str, Any]]] = []

    for c in chars_sorted:
        c_top = c["top"]
        c_bottom = c["bottom"]
        still_active: List[_LineCluster] = []
        placed = False

        for cluster in active:
            count = len(cluster.chars)
            avg_bottom = cluster.bottom_sum / count
            # Since chars are sorted by ascending top, lines strictly above c can never match later chars.
            if c_top > avg_bottom - overlap_tolerance:
                completed.append(cluster.chars)
                continue

            if not placed and c_bottom >= (cluster.top_sum / count) + overlap_tolerance:
                cluster.chars.append(c)
                cluster.top_sum += c_top
                cluster.bottom_sum += c_bottom
                placed = True
            still_active.append(cluster)

        if not placed:
            still_active.append(_LineCluster(chars=[c], top_sum=c_top, bottom_sum=c_bottom))
        active = still_active

    completed.extend(cluster.chars for cluster in active)
    # Each line's first character has its minimum top because chars were appended in top-sorted order.
    completed.sort(key=lambda line: line[0]["top"])
    return completed


def _split_line_into_column_segments(
    line: List[Dict[str, Any]],
    pref_max_x: float,
    nonpref_max_x: float,
) -> List[List[Dict[str, Any]]]:
    """Split a visual line into column segments on wide x-gaps so adjacent columns do not bleed."""
    line.sort(key=lambda c: c["x0"])
    segments: List[List[Dict[str, Any]]] = []
    seg_max_x1 = 0.0
    for ch in line:
        ch_x1 = ch.get("x1", ch["x0"])
        if not segments:
            segments.append([ch])
            seg_max_x1 = ch_x1
            continue

        gap = ch["x0"] - seg_max_x1
        crosses_col = (
            seg_max_x1 < pref_max_x <= ch["x0"]
            or seg_max_x1 < nonpref_max_x <= ch["x0"]
        )
        if gap >= COLUMN_GAP_PT or (crosses_col and gap >= 8.0):
            segments.append([ch])
            seg_max_x1 = ch_x1
        else:
            segments[-1].append(ch)
            if ch_x1 > seg_max_x1:
                seg_max_x1 = ch_x1
    return segments


def _is_continuation_line(prev: _ParsedSegment, current: _ParsedSegment) -> bool:
    """Determine whether current is a wrapped continuation of prev within the same column."""
    vertical_gap = current.top - prev.bottom
    # Allow slight negative gap for tight glyph bounding-box overlap
    if not (-2.0 <= vertical_gap < 10.0):
        return False

    prev_text = prev.base_text
    curr_text = current.base_text
    return (
        prev_text.count("(") > prev_text.count(")")
        or prev_text.endswith("-")
        or prev_text.endswith("(")
        or curr_text.startswith(")")
        or bool(_CONTINUATION_PREFIX_RE.match(curr_text))
        or current.x0 > prev.x0 + 4.0
    )


def _merge_wrapped_entries(parsed_lines: List[_ParsedSegment]) -> List[_ParsedSegment]:
    """Merge multi-line drug entries per column so interleaved columns do not break wraps."""
    merged_entries: List[_ParsedSegment] = []
    last_by_col: Dict[str, _ParsedSegment] = {}
    for entry in parsed_lines:
        prev = last_by_col.get(entry.column)
        if prev is not None and _is_continuation_line(prev, entry):
            prev.base_text = f"{prev.base_text} {entry.base_text}".strip()
            if entry.suffix:
                prev.suffix = (
                    f"{prev.suffix}, {entry.suffix}"
                    if prev.suffix
                    else entry.suffix
                )
            prev.bottom = max(prev.bottom, entry.bottom)
        else:
            merged_entries.append(entry)
            last_by_col[entry.column] = entry
    return merged_entries


def _filter_red_body_chars(
    page_chars: List[Dict[str, Any]],
    top_margin: float,
    bottom_margin: float,
    color_checker,
) -> List[Dict[str, Any]]:
    """Return page body characters matching color_checker, using a type-safe bounded tuple cache."""
    if color_checker is _DEFAULT_IS_RED_COLOR:
        cached_tuple_check = _is_red_color_tuple
    else:
        @functools.lru_cache(maxsize=256, typed=True)
        def cached_tuple_check(*components: Any) -> bool:
            return color_checker(components)

    red_chars: List[Dict[str, Any]] = []
    for c in page_chars:
        if not (top_margin <= c["top"] <= bottom_margin):
            continue
        color = c.get("non_stroking_color")
        # Unpacking into a typed=True lru_cache prevents bool/int/float key aliasing
        # (e.g. (True, False, False) vs (1.0, 0.0, 0.0)) while bounding cache memory.
        if type(color) is tuple and len(color) <= 4:
            try:
                is_red = cached_tuple_check(*color)
            except TypeError:
                is_red = color_checker(color)
        else:
            is_red = color_checker(color)
        if is_red:
            red_chars.append(c)
    return red_chars


def _has_pdl_table_header(page_chars: List[Dict[str, Any]]) -> bool:
    """Return True if the page header band contains PDL Preferred/Non-Preferred column titles."""
    header_chars = [c for c in page_chars if c["top"] < _HEADER_CHARS_MAX_TOP]
    if not header_chars:
        return False
    header_words = pdfplumber.utils.extract_words(header_chars)
    upper_texts = [w["text"].upper() for w in header_words if w["top"] < _HEADER_WORDS_MAX_TOP]
    return any("PREFERRED" in t for t in upper_texts) and any(
        "NON" in t or "AGENTS" in t for t in upper_texts
    )


def _parse_line_segment(
    seg: List[Dict[str, Any]],
    pref_max_x: float,
    nonpref_max_x: float,
) -> Optional[_ParsedSegment]:
    """Parse a horizontal column segment into a _ParsedSegment, or None if non-drug/criteria."""
    non_ws = [c for c in seg if c["text"].strip()]
    if not non_ws:
        return None

    min_x = min(c["x0"] for c in non_ws)
    if min_x < pref_max_x:
        col_cat = COL_PREFERRED
    elif min_x < nonpref_max_x:
        col_cat = COL_NON_PREFERRED
    else:
        # Skip Prior Authorization / Criteria column
        return None

    drug_name_part, suffix_part = parse_line_characters(seg)
    if is_non_drug_note(drug_name_part) or (not drug_name_part and not suffix_part):
        return None

    return _ParsedSegment(
        top=min(c["top"] for c in non_ws),
        bottom=max(c["bottom"] for c in non_ws),
        x0=min_x,
        base_text=drug_name_part,
        suffix=suffix_part,
        column=col_cat,
    )


def extract_red_drugs_from_page(
    page: pdfplumber.page.Page,
    page_num: int,
    top_margin: float = DEFAULT_TOP_MARGIN,
    bottom_margin: float = DEFAULT_BOTTOM_MARGIN,
    pref_max_x: float = DEFAULT_PREF_MAX_X,
    nonpref_max_x: float = DEFAULT_NONPREF_MAX_X,
    color_checker=is_red_color,
) -> List[Dict[str, Any]]:
    """
    Extract redline drug records from an individual PDF page.
    """
    page_chars = page.chars
    red_chars = _filter_red_body_chars(page_chars, top_margin, bottom_margin, color_checker)
    if not red_chars or not _has_pdl_table_header(page_chars):
        return []

    # Cluster red characters into horizontal lines, then split each line into
    # column segments on wide x-gaps so same-row columns never bleed together
    # while allowing single entries that overflow their column edge (e.g. ALBENZA).
    parsed_lines: List[_ParsedSegment] = []
    for line in cluster_chars_into_lines(red_chars):
        for seg in _split_line_into_column_segments(line, pref_max_x, nonpref_max_x):
            parsed = _parse_line_segment(seg, pref_max_x, nonpref_max_x)
            if parsed is not None:
                parsed_lines.append(parsed)

    if not parsed_lines:
        return []

    records: List[Dict[str, Any]] = []
    for entry in _merge_wrapped_entries(parsed_lines):
        drug_name = clean_text_formatting(entry.base_text)
        if not drug_name or is_non_drug_note(drug_name):
            continue

        records.append(
            {
                COL_PAGE_NUMBER: page_num,
                COL_DRUG_NAME: drug_name,
                COL_REASON_CODE: entry.suffix,
                COL_CATEGORY: entry.column,
            }
        )

    return records


def _download_pdf_bytes(
    url: str,
    *,
    allowed_hosts: Optional[Set[str]] = None,
    allowed_schemes: Optional[Set[str]] = None,
    allowed_ports: Optional[Set[int]] = None,
    allow_private_ips: bool = False,
) -> bytes:
    """Validate an HTTP(S) PDF URL and download its bounded payload with origin/IP pinning."""
    validated_url = _validate_http_url(
        url,
        allowed_hosts=allowed_hosts,
        allowed_schemes=allowed_schemes,
        allowed_ports=allowed_ports,
        allow_private_ips=allow_private_ips,
    )
    default_hosts, default_schemes, default_ports = _origin_constraints(urlparse(validated_url))
    effective_hosts = allowed_hosts if allowed_hosts is not None else default_hosts
    effective_schemes = allowed_schemes if allowed_schemes is not None else default_schemes
    effective_ports = allowed_ports if allowed_ports is not None else default_ports
    _log_stderr(f"Downloading PDL from: {validated_url} ...")
    return _fetch_url_bytes(
        validated_url,
        max_bytes=MAX_PDF_BYTES,
        timeout=30,
        allowed_hosts=effective_hosts,
        allowed_schemes=effective_schemes,
        allowed_ports=effective_ports,
        allow_private_ips=allow_private_ips,
    )


@contextmanager
def _materialize_pdf_source(
    source: Optional[Union[str, os.PathLike, bytes]],
) -> Iterator[str]:
    """Resolve a path, URL, 'latest', or raw bytes into a local PDF path and clean up temp files."""
    if isinstance(source, os.PathLike):
        source = os.fsdecode(source)

    if isinstance(source, bytes):
        payload: Optional[bytes] = source
    elif source is None or (isinstance(source, str) and source.strip().lower() == "latest"):
        _log_stderr("Checking Nebraska DHHS portal for the latest monthly PDL release...")
        resolved_url, release_date = resolve_latest_pdl_url()
        if release_date:
            _log_stderr(f"Located latest release: {resolved_url} (Release: {release_date})")
        else:
            _log_stderr(f"Using default PDL URL: {resolved_url}")
        portal_hosts, portal_schemes, portal_ports = _origin_constraints(
            urlparse(NEBRASKA_PDL_LISTINGS_URL)
        )
        payload = _download_pdf_bytes(
            resolved_url,
            allowed_hosts=portal_hosts,
            allowed_schemes=portal_schemes,
            allowed_ports=portal_ports,
        )
    elif isinstance(source, str):
        cleaned = source.strip()
        if not cleaned:
            raise ValueError("source must be a non-empty file path, URL, 'latest', or None")
        if not _is_uri(cleaned):
            yield cleaned
            return
        payload = _download_pdf_bytes(cleaned)
    else:
        raise TypeError(f"Unsupported source type: {type(source).__name__}")

    fd, temp_file = tempfile.mkstemp(suffix=".pdf")
    try:
        try:
            f = os.fdopen(fd, "wb")
        except Exception:
            os.close(fd)
            raise
        with f:
            f.write(payload)
        payload = None
        yield temp_file
    finally:
        try:
            os.remove(temp_file)
        except OSError:
            pass


def _normalize_pages(pages: Optional[Iterable[int]]) -> Optional[List[int]]:
    """Validate, bound, and deduplicate an optional iterable of 1-indexed page numbers."""
    if pages is None:
        return None
    if isinstance(pages, (str, bytes, bytearray, memoryview)):
        raise TypeError(
            "pages must be an iterable of 1-indexed page numbers, not str, bytes, or bytearray"
        )
    page_list: List[int] = []
    seen: Set[int] = set()
    for count, p in enumerate(pages, start=1):
        if count > MAX_PAGE_NUMBER:
            raise ValueError(
                f"pages iterable exceeds maximum allowed length of {MAX_PAGE_NUMBER}"
            )
        if isinstance(p, bool) or not isinstance(p, int) or not (1 <= p <= MAX_PAGE_NUMBER):
            raise ValueError(f"Invalid page number: {p!r}")
        if p not in seen:
            seen.add(p)
            page_list.append(p)
    if not page_list:
        raise ValueError("pages must be a non-empty list of 1-indexed page numbers")
    return page_list


def extract_pdl_redline(
    source: Optional[Union[str, os.PathLike, bytes]] = None,
    pages: Optional[Iterable[int]] = None,
    top_margin: float = DEFAULT_TOP_MARGIN,
    bottom_margin: float = DEFAULT_BOTTOM_MARGIN,
    pref_max_x: float = DEFAULT_PREF_MAX_X,
    nonpref_max_x: float = DEFAULT_NONPREF_MAX_X,
) -> pd.DataFrame:
    """
    Extract all redline drugs from a Nebraska PDL PDF source.
    If source is None or 'latest', dynamically queries the Nebraska DHHS portal
    to locate and download the newest monthly PDF release.

    Returns a pandas DataFrame with columns:
      - Page Number
      - Drug Name
      - Reason Code / Suffix
      - Column Category
    """
    page_list = _normalize_pages(pages)
    all_records: List[Dict[str, Any]] = []
    with _materialize_pdf_source(source) as file_path, pdfplumber.open(file_path) as pdf:
        total_pages = len(pdf.pages)
        if page_list is None:
            if total_pages > MAX_PAGE_NUMBER:
                raise ValueError(
                    f"PDF has {total_pages} pages, exceeding maximum allowed limit of {MAX_PAGE_NUMBER}"
                )
            page_indices: Union[range, List[int]] = range(total_pages)
        else:
            out_of_range = [p for p in page_list if p > total_pages]
            if out_of_range:
                raise ValueError(
                    f"Requested page(s) out of range for {total_pages}-page PDF: {out_of_range}"
                )
            page_indices = [p - 1 for p in page_list]

        for page_idx in page_indices:
            page = pdf.pages[page_idx]
            try:
                page_records = extract_red_drugs_from_page(
                    page=page,
                    page_num=page_idx + 1,
                    top_margin=top_margin,
                    bottom_margin=bottom_margin,
                    pref_max_x=pref_max_x,
                    nonpref_max_x=nonpref_max_x,
                )
                all_records.extend(page_records)
            finally:
                page.flush_cache()

    return pd.DataFrame(all_records, columns=OUTPUT_COLUMNS)


def parse_page_range(arg: str) -> List[int]:
    """
    Parse a page range string like '1-5,8,11-15' into a sorted list of 1-indexed integers.
    Raises ValueError on empty, malformed, inverted, zero/negative, or oversized ranges.
    """
    if not isinstance(arg, str) or not arg.strip():
        raise ValueError("--pages must be a non-empty page specification")

    pages: Set[int] = set()
    for raw_part in arg.split(","):
        part = raw_part.strip()
        if not part:
            raise ValueError(f"Empty segment in --pages: {arg!r}")
        match = _PAGE_SPEC_RE.fullmatch(part)
        if not match:
            raise ValueError(f"Invalid page specification: {part!r}")
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) is not None else start
        if start < 1 or end < start or end > MAX_PAGE_NUMBER:
            raise ValueError(f"Page range out of bounds or inverted: {part!r}")
        pages.update(range(start, end + 1))

    return sorted(pages)


def _print_summary(df: pd.DataFrame) -> None:
    print("=== REDLINE DRUGS SUMMARY ===")
    print(f"Total redline drugs: {len(df)}")
    if not df.empty:
        print("\nBy Column Category:")
        print(df[COL_CATEGORY].value_counts().to_string())
        print("\nBy Reason Code / Suffix:")
        print(df[COL_REASON_CODE].fillna("None").value_counts().to_string())
        print("\nBy Page:")
        print(df[COL_PAGE_NUMBER].value_counts().sort_index().to_string())
    print("==============================\n")


def _write_output(df: pd.DataFrame, path: str) -> None:
    abs_path = os.path.abspath(path)
    if os.path.isdir(abs_path):
        raise IsADirectoryError(f"Output path is a directory: {path}")
    parent_dir = os.path.dirname(abs_path)
    os.makedirs(parent_dir, exist_ok=True)
    is_excel = path.lower().endswith(".xlsx")
    fd, tmp_path = tempfile.mkstemp(
        dir=parent_dir,
        prefix=".pdl_tmp_",
        suffix=".xlsx" if is_excel else ".csv",
    )
    os.close(fd)
    try:
        if is_excel:
            df.to_excel(tmp_path, index=False, engine="openpyxl")
        else:
            df.to_csv(tmp_path, index=False, encoding="utf-8")
        os.replace(tmp_path, abs_path)
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise
    if is_excel:
        print(f"Successfully saved {len(df)} records to Excel: {path}")
    else:
        print(f"Successfully saved {len(df)} records to CSV: {path}")


def _canonical_path(path: str) -> str:
    """Return a normalized real path suitable for equality checks across symlinks and case."""
    return os.path.normcase(os.path.realpath(path))


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Extract redline drug changes and superscript suffixes from Nebraska Medicaid PDL PDFs."
    )
    parser.add_argument(
        "input",
        nargs="?",
        default="latest",
        help="Path, URL, or 'latest' to automatically discover the newest Nebraska PDL PDF (default: 'latest').",
    )
    parser.add_argument(
        "-o",
        "--output",
        help="Output CSV (or .xlsx) file path.",
    )
    parser.add_argument(
        "--excel",
        metavar="XLSX_PATH",
        help="Export output to Excel (.xlsx) file at XLSX_PATH.",
    )
    parser.add_argument(
        "--pages",
        help="Specific pages to process, e.g. '1-10', '6,17,41', '1-5,8'.",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Display summary statistics of extracted records.",
    )
    return parser


def _parse_cli_args(
    parser: argparse.ArgumentParser,
) -> Tuple[str, Optional[List[int]], List[str], bool]:
    """Parse and validate CLI arguments, returning (input_arg, pages, output_targets, show_summary)."""
    args = parser.parse_args()

    input_arg = args.input.strip()
    if not input_arg:
        parser.error("input must be a non-empty path, URL, or 'latest'")

    pages: Optional[List[int]] = None
    if args.pages is not None:
        try:
            pages = parse_page_range(args.pages)
        except ValueError as e:
            parser.error(str(e))

    raw_targets: List[str] = []
    if args.output is not None:
        output_path = args.output.strip()
        if not output_path:
            parser.error("-o/--output must be a non-empty file path")
        raw_targets.append(output_path)

    if args.excel is not None:
        excel_path = args.excel.strip()
        if not excel_path:
            parser.error("--excel must be a non-empty .xlsx file path")
        if not excel_path.lower().endswith(".xlsx"):
            parser.error("--excel path must end with .xlsx")
        raw_targets.append(excel_path)

    input_real = (
        _canonical_path(input_arg)
        if input_arg.lower() != "latest" and not _is_uri(input_arg)
        else None
    )
    targets: List[str] = []
    seen_targets: Set[str] = set()
    for path in raw_targets:
        canonical = _canonical_path(path)
        if input_real is not None and canonical == input_real:
            parser.error(f"Output path cannot overwrite input file: {path}")
        if canonical not in seen_targets:
            seen_targets.add(canonical)
            targets.append(path)

    return input_arg, pages, targets, args.summary


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    input_arg, pages, targets, show_summary = _parse_cli_args(_build_arg_parser())

    try:
        df = extract_pdl_redline(input_arg, pages=pages)
    except (ValueError, TypeError, OSError, http.client.HTTPException, PdfminerException) as e:
        _log_stderr(f"Error: {e}")
        sys.exit(1)

    _log_stderr(f"Extraction complete. Found {len(df)} redline drug entries.\n")

    if show_summary:
        _print_summary(df)

    for path in targets:
        try:
            _write_output(df, path)
        except (OSError, ValueError) as e:
            _log_stderr(f"Error writing output '{path}': {e}")
            sys.exit(1)

    if not targets:
        if df.empty:
            print("No redline drugs found.")
        else:
            print(df.to_string(index=False))


if __name__ == "__main__":
    main()

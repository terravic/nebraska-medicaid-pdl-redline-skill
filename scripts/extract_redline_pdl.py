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
import http.client
import math
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple, Union
from urllib.parse import urljoin, urlparse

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

# Upper bounds for page ranges and HTTP downloads
MAX_PAGE_NUMBER = 10000
MAX_PORTAL_HTML_BYTES = 2 * 1024 * 1024
MAX_PDF_BYTES = 50 * 1024 * 1024

COL_PREFERRED = "Preferred Agents"
COL_NON_PREFERRED = "Non-Preferred Agents"
OUTPUT_COLUMNS = (
    "Page Number",
    "Drug Name",
    "Reason Code / Suffix",
    "Column Category",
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

_PDL_HREF_RE = re.compile(r'href=[\"\']([^\"\']*NE_PDL-(\d{8})\.pdf)[\"\']', re.IGNORECASE)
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

_KIND_WS = "ws"
_KIND_SUP = "sup"
_KIND_BASE = "base"


def _log_stderr(msg: str) -> None:
    """Print to stderr without crashing on narrow console encodings (e.g. Windows cp1252)."""
    try:
        print(msg, file=sys.stderr)
    except UnicodeEncodeError:
        encoding = getattr(sys.stderr, "encoding", None) or "utf-8"
        safe = msg.encode(encoding, errors="replace").decode(encoding, errors="replace")
        print(safe, file=sys.stderr)


def _validate_http_url(url: str, allowed_hosts: Optional[Set[str]] = None) -> str:
    """Validate that a URL uses http/https with a non-empty (and optionally allowlisted) host."""
    if not isinstance(url, str):
        raise ValueError(f"URL must be a string: {url!r}")
    cleaned = url.strip()
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise ValueError(f"URL contains control characters or whitespace: {url!r}")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        raise ValueError(f"Invalid URL scheme/host: {url!r}")
    port = parsed.port
    if port is not None and not (1 <= port <= 65535):
        raise ValueError(f"Invalid port in URL: {url!r}")
    if allowed_hosts is not None and parsed.hostname.lower() not in allowed_hosts:
        raise ValueError(f"Untrusted host in URL: {url!r}")
    return cleaned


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
    """Validate every redirect hop before urllib follows it."""

    def __init__(self, allowed_hosts: Optional[Set[str]] = None) -> None:
        self._allowed_hosts = allowed_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            validated = _validate_http_url(newurl, allowed_hosts=self._allowed_hosts)
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, validated)


def _fetch_url_bytes(
    url: str,
    *,
    max_bytes: int,
    timeout: int,
    allowed_hosts: Optional[Set[str]] = None,
) -> bytes:
    """Fetch an HTTP(S) URL with per-hop redirect validation and a strict byte limit."""
    validated_url = _validate_http_url(url, allowed_hosts=allowed_hosts)
    req = urllib.request.Request(validated_url, headers=_HTTP_HEADERS)
    opener = urllib.request.build_opener(_ValidatingRedirectHandler(allowed_hosts))
    with opener.open(req, timeout=timeout) as resp:
        final_url = resp.geturl() if hasattr(resp, "geturl") else None
        if final_url:
            _validate_http_url(final_url, allowed_hosts=allowed_hosts)
        return _read_bounded(resp, max_bytes)


def resolve_latest_pdl_url(
    portal_url: str = NEBRASKA_PDL_LISTINGS_URL,
) -> Tuple[str, Optional[str]]:
    """
    Dynamically discover the newest published Nebraska Medicaid PDL PDF URL
    by checking the official DHHS listings portal (https://nebraska.fhsc.com/PDL/PDLlistings.asp).

    Scrapes all 'NE_PDL-YYYYMMDD.pdf' links, parses the YYYYMMDD date,
    and returns the latest release URL and date string.
    """
    validated_portal = _validate_http_url(portal_url)
    portal_host = (urlparse(validated_portal).hostname or "").lower()
    allowed_hosts = {portal_host}
    is_default_portal = validated_portal == NEBRASKA_PDL_LISTINGS_URL

    try:
        html = _fetch_url_bytes(
            validated_portal,
            max_bytes=MAX_PORTAL_HTML_BYTES,
            timeout=15,
            allowed_hosts=allowed_hosts,
        ).decode("utf-8", errors="ignore")

        matches = _PDL_HREF_RE.findall(html)
        if matches:
            latest_href, latest_date = max(matches, key=lambda m: int(m[1]))
            latest_url = _validate_http_url(
                urljoin(validated_portal, latest_href.strip()),
                allowed_hosts=allowed_hosts,
            )
            return latest_url, latest_date
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as e:
        if not is_default_portal:
            raise
        _log_stderr(f"Notice: Dynamic portal resolution encountered: {e}. Using fallback URL.")
        return FALLBACK_PDL_URL, None

    if not is_default_portal:
        raise ValueError(f"No NE_PDL PDF links found at {validated_portal!r}")

    return FALLBACK_PDL_URL, None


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

    kinds: List[str] = []
    for c in line_chars:
        if not c["text"].strip():
            kinds.append(_KIND_WS)
        elif base_size - c["size"] >= 1.5 or (c["y0"] - min_base_y0) >= 1.8:
            kinds.append(_KIND_SUP)
        else:
            kinds.append(_KIND_BASE)

    # Precompute next non-whitespace classification so spaces between superscripts stay in sup_text_parts
    next_kind: List[Optional[str]] = [None] * len(kinds)
    upcoming: Optional[str] = None
    for i in range(len(kinds) - 1, -1, -1):
        if kinds[i] != _KIND_WS:
            upcoming = kinds[i]
        next_kind[i] = upcoming

    base_text_parts: List[str] = []
    sup_text_parts: List[str] = []
    prev_non_ws: Optional[str] = None

    for c, kind, upcoming_kind in zip(line_chars, kinds, next_kind):
        if kind == _KIND_WS:
            if prev_non_ws == _KIND_SUP and upcoming_kind == _KIND_SUP:
                sup_text_parts.append(" ")
            else:
                base_text_parts.append(" ")
        elif kind == _KIND_SUP:
            if prev_non_ws == _KIND_BASE and sup_text_parts and not sup_text_parts[-1].isspace():
                sup_text_parts.append(" ")
            sup_text_parts.append(c["text"])
            prev_non_ws = _KIND_SUP
        else:
            if prev_non_ws == _KIND_SUP and base_text_parts and not base_text_parts[-1].isspace():
                base_text_parts.append(" ")
            base_text_parts.append(c["text"])
            prev_non_ws = _KIND_BASE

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
    # Each active entry tracks [line_chars, top_sum, bottom_sum] for O(1) averages.
    active: List[List[Any]] = []
    completed: List[List[Dict[str, Any]]] = []

    for c in chars_sorted:
        c_top = c["top"]
        c_bottom = c["bottom"]
        still_active: List[List[Any]] = []
        placed = False

        for entry in active:
            line, top_sum, bottom_sum = entry
            count = len(line)
            avg_bottom = bottom_sum / count
            # Since chars are sorted by ascending top, lines strictly above c can never match later chars.
            if c_top > avg_bottom - overlap_tolerance:
                completed.append(line)
                continue

            if not placed and c_bottom >= (top_sum / count) + overlap_tolerance:
                line.append(c)
                entry[1] = top_sum + c_top
                entry[2] = bottom_sum + c_bottom
                placed = True
            still_active.append(entry)

        if not placed:
            still_active.append([[c], c_top, c_bottom])
        active = still_active

    completed.extend(entry[0] for entry in active)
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


def _is_continuation_line(prev: Dict[str, Any], current: Dict[str, Any]) -> bool:
    """Determine whether current is a wrapped continuation of prev within the same column."""
    vertical_gap = current["top"] - prev["bottom"]
    # Allow slight negative gap for tight glyph bounding-box overlap
    if not (-2.0 <= vertical_gap < 10.0):
        return False

    prev_text = prev["base_text"]
    curr_text = current["base_text"]
    return (
        prev_text.count("(") > prev_text.count(")")
        or prev_text.endswith("-")
        or prev_text.endswith("(")
        or curr_text.startswith(")")
        or bool(_CONTINUATION_PREFIX_RE.match(curr_text))
        or current["x0"] > prev["x0"] + 4.0
    )


def _merge_wrapped_entries(parsed_lines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Merge multi-line drug entries per column so interleaved columns do not break wraps."""
    merged_entries: List[Dict[str, Any]] = []
    last_by_col: Dict[str, Dict[str, Any]] = {}
    for entry in parsed_lines:
        prev = last_by_col.get(entry["column"])
        if prev is not None and _is_continuation_line(prev, entry):
            prev["base_text"] = f"{prev['base_text']} {entry['base_text']}".strip()
            if entry["suffix"]:
                prev["suffix"] = (
                    f"{prev['suffix']}, {entry['suffix']}"
                    if prev["suffix"]
                    else entry["suffix"]
                )
            prev["bottom"] = max(prev["bottom"], entry["bottom"])
        else:
            merged_entries.append(entry)
            last_by_col[entry["column"]] = entry
    return merged_entries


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
    color_cache: Dict[Any, bool] = {}
    red_chars: List[Dict[str, Any]] = []
    for c in page_chars:
        if not (top_margin <= c["top"] <= bottom_margin):
            continue
        color = c.get("non_stroking_color")
        # Avoid dict key aliasing between bool and int/float (e.g. (True, False, False) == (1.0, 0.0, 0.0))
        if type(color) is tuple and not any(type(v) is bool for v in color):
            try:
                is_red = color_cache[color]
            except KeyError:
                is_red = color_checker(color)
                color_cache[color] = is_red
            except TypeError:
                is_red = color_checker(color)
        else:
            is_red = color_checker(color)
        if is_red:
            red_chars.append(c)

    if not red_chars:
        return []

    # Only extract words from the header band once red body characters are confirmed present
    header_chars = [c for c in page_chars if c["top"] < 175]
    header_words = pdfplumber.utils.extract_words(header_chars)
    upper_texts = [w["text"].upper() for w in header_words if w["top"] < 160]
    has_table_header = any("PREFERRED" in t for t in upper_texts) and any(
        "NON" in t or "AGENTS" in t for t in upper_texts
    )
    if not has_table_header:
        return []

    # Cluster red characters into horizontal lines, then split each line into
    # column segments on wide x-gaps so same-row columns never bleed together
    # while allowing single entries that overflow their column edge (e.g. ALBENZA).
    lines = cluster_chars_into_lines(red_chars)

    parsed_lines: List[Dict[str, Any]] = []
    for line in lines:
        for seg in _split_line_into_column_segments(line, pref_max_x, nonpref_max_x):
            non_ws = [c for c in seg if c["text"].strip()]
            if not non_ws:
                continue

            min_x = min(c["x0"] for c in non_ws)
            if min_x < pref_max_x:
                col_cat = COL_PREFERRED
            elif min_x < nonpref_max_x:
                col_cat = COL_NON_PREFERRED
            else:
                # Skip Prior Authorization / Criteria column
                continue

            drug_name_part, suffix_part = parse_line_characters(seg)
            if is_non_drug_note(drug_name_part) or (not drug_name_part and not suffix_part):
                continue

            parsed_lines.append(
                {
                    "top": min(c["top"] for c in non_ws),
                    "bottom": max(c["bottom"] for c in non_ws),
                    "x0": min_x,
                    "base_text": drug_name_part,
                    "suffix": suffix_part,
                    "column": col_cat,
                }
            )

    if not parsed_lines:
        return []

    records: List[Dict[str, Any]] = []
    for entry in _merge_wrapped_entries(parsed_lines):
        drug_name = clean_text_formatting(entry["base_text"])
        if not drug_name or is_non_drug_note(drug_name):
            continue

        records.append(
            {
                OUTPUT_COLUMNS[0]: page_num,
                OUTPUT_COLUMNS[1]: drug_name,
                OUTPUT_COLUMNS[2]: entry["suffix"],
                OUTPUT_COLUMNS[3]: entry["column"],
            }
        )

    return records


@contextmanager
def _materialize_pdf_source(
    source: Optional[Union[str, os.PathLike, bytes]],
) -> Iterator[str]:
    """Resolve a path, URL, 'latest', or raw bytes into a local PDF path and clean up temp files."""
    if isinstance(source, os.PathLike):
        source = os.fsdecode(source)

    if source is None or (isinstance(source, str) and source.strip().lower() == "latest"):
        _log_stderr("Checking Nebraska DHHS portal for the latest monthly PDL release...")
        resolved_url, release_date = resolve_latest_pdl_url()
        if release_date:
            _log_stderr(f"Located latest release: {resolved_url} (Release: {release_date})")
        else:
            _log_stderr(f"Using default PDL URL: {resolved_url}")
        source = resolved_url
    elif isinstance(source, str):
        source = source.strip()
        if not source:
            raise ValueError("source must be a non-empty file path, URL, 'latest', or None")
    elif not isinstance(source, bytes):
        raise TypeError(f"Unsupported source type: {type(source).__name__}")

    payload: Optional[bytes] = None
    if isinstance(source, bytes):
        payload = source
    elif _is_uri(source):
        validated_url = _validate_http_url(source)
        _log_stderr(f"Downloading PDL from: {validated_url} ...")
        payload = _fetch_url_bytes(validated_url, max_bytes=MAX_PDF_BYTES, timeout=30)

    if payload is None:
        yield source
        return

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
    page_list: Optional[List[int]] = None
    if pages is not None:
        if isinstance(pages, (str, bytes)):
            raise TypeError("pages must be an iterable of 1-indexed page numbers, not str or bytes")
        page_list = list(pages)
        if not page_list:
            raise ValueError("pages must be a non-empty list of 1-indexed page numbers")
        invalid_pages = [
            p for p in page_list
            if isinstance(p, bool) or not isinstance(p, int) or not (1 <= p <= MAX_PAGE_NUMBER)
        ]
        if invalid_pages:
            raise ValueError(f"Invalid page number(s): {invalid_pages}")

    all_records: List[Dict[str, Any]] = []
    with _materialize_pdf_source(source) as file_path:
        with pdfplumber.open(file_path) as pdf:
            total_pages = len(pdf.pages)
            if page_list is None:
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
        print(df[OUTPUT_COLUMNS[3]].value_counts().to_string())
        print("\nBy Reason Code / Suffix:")
        print(df[OUTPUT_COLUMNS[2]].fillna("None").value_counts().to_string())
        print("\nBy Page:")
        print(df[OUTPUT_COLUMNS[0]].value_counts().sort_index().to_string())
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


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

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

    args = parser.parse_args()

    input_arg = args.input.strip()
    if not input_arg:
        parser.error("input must be a non-empty path, URL, or 'latest'")

    pages = None
    if args.pages is not None:
        try:
            pages = parse_page_range(args.pages)
        except ValueError as e:
            parser.error(str(e))

    output_path = None
    if args.output is not None:
        output_path = args.output.strip()
        if not output_path:
            parser.error("-o/--output must be a non-empty file path")

    excel_path = None
    if args.excel is not None:
        excel_path = args.excel.strip()
        if not excel_path:
            parser.error("--excel must be a non-empty .xlsx file path")
        if not excel_path.lower().endswith(".xlsx"):
            parser.error("--excel path must end with .xlsx")

    if input_arg.lower() != "latest" and not _is_uri(input_arg):
        input_real = os.path.normcase(os.path.realpath(input_arg))
        for target in (output_path, excel_path):
            if target and os.path.normcase(os.path.realpath(target)) == input_real:
                parser.error(f"Output path cannot overwrite input file: {target}")

    try:
        df = extract_pdl_redline(input_arg, pages=pages)
    except (ValueError, TypeError, OSError, http.client.HTTPException, PdfminerException) as e:
        _log_stderr(f"Error: {e}")
        sys.exit(1)

    _log_stderr(f"Extraction complete. Found {len(df)} redline drug entries.\n")

    if args.summary:
        _print_summary(df)

    targets: List[str] = []
    seen_targets: Set[str] = set()
    for path in (output_path, excel_path):
        if path is None:
            continue
        canonical = os.path.normcase(os.path.realpath(path))
        if canonical not in seen_targets:
            seen_targets.add(canonical)
            targets.append(path)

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

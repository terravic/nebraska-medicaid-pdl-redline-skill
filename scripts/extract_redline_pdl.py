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
import math
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Set, Tuple, Union
from urllib.parse import urljoin, urlparse

import pandas as pd
import pdfplumber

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
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        raise ValueError(f"Invalid URL scheme/host: {url!r}")
    if allowed_hosts is not None and parsed.hostname.lower() not in allowed_hosts:
        raise ValueError(f"Untrusted host in URL: {url!r}")
    return cleaned


def _read_bounded(resp: Any, max_bytes: int) -> bytes:
    """Read up to max_bytes from an HTTP response; raise ValueError if exceeded."""
    chunks: List[bytes] = []
    total = 0
    while True:
        chunk = resp.read(min(65536, max_bytes - total + 1))
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"Response exceeded maximum allowed size of {max_bytes} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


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

    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    try:
        req = urllib.request.Request(validated_portal, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            final_url = resp.geturl() if hasattr(resp, "geturl") else None
            if final_url:
                _validate_http_url(final_url, allowed_hosts=allowed_hosts)
            html = _read_bounded(resp, MAX_PORTAL_HTML_BYTES).decode("utf-8", errors="ignore")

        # Find all href links matching NE_PDL-YYYYMMDD.pdf
        matches = re.findall(
            r'href=[\"\']([^\"\']*NE_PDL-(\d{8})\.pdf)[\"\']',
            html,
            re.IGNORECASE,
        )
        if matches:
            # Sort by date integer (YYYYMMDD) descending to get the newest file
            sorted_matches = sorted(matches, key=lambda m: int(m[1]), reverse=True)
            latest_href, latest_date = sorted_matches[0]
            latest_url = _validate_http_url(
                urljoin(validated_portal, latest_href),
                allowed_hosts=allowed_hosts,
            )
            return latest_url, latest_date
    except (urllib.error.URLError, TimeoutError, OSError) as e:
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
    if any(
        isinstance(v, bool)
        or not isinstance(v, (int, float))
        or not math.isfinite(v)
        or not (0.0 <= v <= 255.0)
        for v in color
    ):
        return False

    # Handle RGB (3 components)
    if len(color) == 3:
        r, g, b = color
        # Normalize if in 0-255 scale
        if max(r, g, b) > 1.0:
            r, g, b = r / 255.0, g / 255.0, b / 255.0
        return r >= r_min and g <= g_max and b <= b_max

    # Handle CMYK (4 components) - Pure red is C=0, M=1, Y=1, K=0
    c, m, y, k = color
    if max(c, m, y, k) > 1.0:
        c, m, y, k = c / 255.0, m / 255.0, y / 255.0, k / 255.0
    return c <= 0.25 and m >= 0.75 and y >= 0.75 and k <= 0.25


def is_non_drug_note(text: str) -> bool:
    """
    Check if the extracted text corresponds to a non-drug administrative note or header.
    """
    cleaned = text.strip().lower()
    if cleaned in {"highlight", "highlights"}:
        return True
    phrases_to_exclude = [
        "only those products",
        "highlights",
        "consult the drug lookup",
        "all reviewed agents",
        "prior authorization / class criteria",
        "preferred drug list",
        "nebraska medicaid",
        "unless otherwise specified",
    ]
    return any(p in cleaned for p in phrases_to_exclude)


def clean_text_formatting(text: str) -> str:
    """
    Normalize whitespace and ensure appropriate spacing around parentheses and punctuation.
    """
    text = re.sub(r"\s+", " ", text).strip()
    # Add space before opening parenthesis if preceded by alphanumeric
    text = re.sub(r"([A-Za-z0-9])\(", r"\1 (", text)
    # Add space after closing parenthesis if followed by alphanumeric
    text = re.sub(r"\)([A-Za-z0-9])", r") \1", text)
    return re.sub(r"\s+", " ", text).strip()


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
    # Find baseline y0 for base size characters
    base_chars_y0 = [c["y0"] for c in non_ws if c["size"] >= base_size - 0.5]
    min_base_y0 = min(base_chars_y0) if base_chars_y0 else 0.0

    kinds: List[str] = []
    for c in line_chars:
        if not c["text"].strip():
            kinds.append("ws")
        elif base_size - c["size"] >= 1.5 or (c["y0"] - min_base_y0) >= 1.8:
            kinds.append("sup")
        else:
            kinds.append("base")

    # Precompute next non-whitespace classification so spaces between superscripts stay in sup_text_parts
    next_kind: List[Optional[str]] = [None] * len(kinds)
    upcoming: Optional[str] = None
    for i in range(len(kinds) - 1, -1, -1):
        if kinds[i] != "ws":
            upcoming = kinds[i]
        next_kind[i] = upcoming

    base_text_parts: List[str] = []
    sup_text_parts: List[str] = []
    prev_non_ws: Optional[str] = None

    for c, kind, nxt in zip(line_chars, kinds, next_kind):
        if kind == "ws":
            if prev_non_ws == "sup" and nxt == "sup":
                sup_text_parts.append(" ")
            else:
                base_text_parts.append(" ")
        elif kind == "sup":
            if prev_non_ws == "base" and sup_text_parts and not sup_text_parts[-1].isspace():
                sup_text_parts.append(" ")
            sup_text_parts.append(c["text"])
            prev_non_ws = "sup"
        else:
            if prev_non_ws == "sup" and base_text_parts and not base_text_parts[-1].isspace():
                base_text_parts.append(" ")
            base_text_parts.append(c["text"])
            prev_non_ws = "base"

    drug_name = re.sub(r"\s+", " ", "".join(base_text_parts)).strip()
    sup_raw = re.sub(r"[®™℠]+", " ", "".join(sup_text_parts)).strip()

    # Format suffix
    suffix = None
    if sup_raw:
        codes = [c.strip() for c in re.split(r"[,/\s]+", sup_raw) if c.strip()]
        if codes:
            suffix = ", ".join(codes)

    return drug_name, suffix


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

    # Sort characters from top to bottom
    chars_sorted = sorted(chars, key=lambda c: c["top"])
    lines: List[List[Dict[str, Any]]] = []

    for c in chars_sorted:
        placed = False
        for line in lines:
            avg_top = sum(ch["top"] for ch in line) / len(line)
            avg_bottom = sum(ch["bottom"] for ch in line) / len(line)
            # Check vertical overlap
            if not (
                c["bottom"] < avg_top + overlap_tolerance
                or c["top"] > avg_bottom - overlap_tolerance
            ):
                line.append(c)
                placed = True
                break
        if not placed:
            lines.append([c])

    # Sort lines by vertical position (min top coordinate)
    lines.sort(key=lambda l: min(c["top"] for c in l))
    return lines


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
    words = page.extract_words()

    # Check whether this page contains a PDL drug table (requires column headers)
    upper_texts = [w["text"].upper() for w in words if w["top"] < 160]
    has_table_header = any("PREFERRED" in t for t in upper_texts) and (
        any("NON-PREFERRED" in t or "NON" in t for t in upper_texts)
        or any("AGENTS" in t for t in upper_texts)
    )
    if not has_table_header:
        return []

    # Extract all body characters matching red color
    red_chars = [
        c
        for c in page.chars
        if top_margin <= c["top"] <= bottom_margin
        and color_checker(c.get("non_stroking_color"))
    ]

    if not red_chars:
        return []

    # Cluster red characters into horizontal lines, then split each line into
    # column segments on wide x-gaps so same-row columns never bleed together
    # while allowing single entries that overflow their column edge (e.g. ALBENZA).
    lines = cluster_chars_into_lines(red_chars)

    parsed_lines = []
    for line in lines:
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

        for seg in segments:
            non_ws = [c for c in seg if c["text"].strip()]
            if not non_ws:
                continue

            min_x = min(c["x0"] for c in non_ws)

            # Classify column
            if min_x < pref_max_x:
                col_cat = "Preferred Agents"
            elif min_x < nonpref_max_x:
                col_cat = "Non-Preferred Agents"
            else:
                # Skip Prior Authorization / Criteria column
                continue

            # Split base drug name and superscript suffix
            drug_name_part, suffix_part = parse_line_characters(seg)

            # Exclude administrative / general note texts
            if is_non_drug_note(drug_name_part):
                continue
            if not drug_name_part and not suffix_part:
                continue

            parsed_lines.append(
                {
                    "top": min(c["top"] for c in non_ws),
                    "bottom": max(c["bottom"] for c in non_ws),
                    "x0": min_x,
                    "x1": max(c.get("x1", c["x0"]) for c in non_ws),
                    "base_text": drug_name_part,
                    "suffix": suffix_part,
                    "column": col_cat,
                }
            )

    if not parsed_lines:
        return []

    # Merge multi-line drug entries per column so interleaved columns do not break wraps
    merged_entries: List[Dict[str, Any]] = []
    last_by_col: Dict[str, Dict[str, Any]] = {}
    for pl in parsed_lines:
        prev = last_by_col.get(pl["column"])
        if prev is None:
            merged_entries.append(pl)
            last_by_col[pl["column"]] = pl
            continue

        is_continuation = False
        # Vertically adjacent within the same column (allow small glyph overlap)
        if -2.0 <= (pl["top"] - prev["bottom"]) < 10.0:
            if (
                prev["base_text"].count("(") > prev["base_text"].count(")")
                or prev["base_text"].endswith("-")
                or prev["base_text"].endswith("(")
                or pl["base_text"].startswith(")")
                or re.match(r"^(XR|ER|ODT|SOLN|SUSP|CAP|TAB|CREAM|PATCH|FLEXTOUCH|COTEMPLA)", pl["base_text"], re.IGNORECASE)
                or pl["x0"] > prev["x0"] + 4.0
            ):
                is_continuation = True

        if is_continuation:
            prev["base_text"] = (prev["base_text"] + " " + pl["base_text"]).strip()
            # Combine suffixes if both lines had parts
            if pl["suffix"]:
                prev["suffix"] = (
                    (prev["suffix"] + ", " if prev["suffix"] else "") + pl["suffix"]
                ).strip()
            prev["bottom"] = max(prev["bottom"], pl["bottom"])
        else:
            merged_entries.append(pl)
            last_by_col[pl["column"]] = pl

    # Format final records
    records = []
    for entry in merged_entries:
        drug_name = clean_text_formatting(entry["base_text"])
        if not drug_name or is_non_drug_note(drug_name):
            continue

        records.append(
            {
                "Page Number": page_num,
                "Drug Name": drug_name,
                "Reason Code / Suffix": entry["suffix"],
                "Column Category": entry["column"],
            }
        )

    return records


def extract_pdl_redline(
    source: Optional[Union[str, os.PathLike, bytes]] = None,
    pages: Optional[List[int]] = None,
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
    if pages is not None:
        if not pages:
            raise ValueError("pages must be a non-empty list of 1-indexed page numbers")
        invalid_pages = [
            p for p in pages
            if isinstance(p, bool) or not isinstance(p, int) or not (1 <= p <= MAX_PAGE_NUMBER)
        ]
        if invalid_pages:
            raise ValueError(f"Invalid page number(s): {invalid_pages}")

    if isinstance(source, os.PathLike):
        source = os.fspath(source)

    # If no source provided or 'latest', dynamically resolve newest monthly PDF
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

    is_uri = False
    if isinstance(source, str):
        parsed = urlparse(source)
        # Treat explicit URI schemes (excluding 1-letter Windows drive letters) as URLs
        if "://" in source or (bool(parsed.scheme) and len(parsed.scheme) > 1):
            source = _validate_http_url(source)
            is_uri = True

    temp_file: Optional[str] = None
    all_records = []
    try:
        if isinstance(source, str) and is_uri:
            _log_stderr(f"Downloading PDL from: {source} ...")
            headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
            req = urllib.request.Request(source, headers=headers)
            with urllib.request.urlopen(req, timeout=30) as resp:
                final_url = resp.geturl() if hasattr(resp, "geturl") else None
                if final_url:
                    _validate_http_url(final_url)
                content = _read_bounded(resp, MAX_PDF_BYTES)
            fd, temp_file = tempfile.mkstemp(suffix=".pdf")
            with os.fdopen(fd, "wb") as f:
                f.write(content)
            file_path = temp_file
        elif isinstance(source, bytes):
            fd, temp_file = tempfile.mkstemp(suffix=".pdf")
            with os.fdopen(fd, "wb") as f:
                f.write(source)
            file_path = temp_file
        else:
            file_path = source

        with pdfplumber.open(file_path) as pdf:
            total_pages = len(pdf.pages)
            if pages is None:
                page_indices: Union[range, List[int]] = range(total_pages)
            else:
                out_of_range = [p for p in pages if p > total_pages]
                if out_of_range:
                    raise ValueError(
                        f"Requested page(s) out of range for {total_pages}-page PDF: {out_of_range}"
                    )
                page_indices = [p - 1 for p in pages]

            for page_idx in page_indices:
                page_num = page_idx + 1
                page = pdf.pages[page_idx]
                page_records = extract_red_drugs_from_page(
                    page=page,
                    page_num=page_num,
                    top_margin=top_margin,
                    bottom_margin=bottom_margin,
                    pref_max_x=pref_max_x,
                    nonpref_max_x=nonpref_max_x,
                )
                all_records.extend(page_records)
    finally:
        if temp_file and os.path.exists(temp_file):
            try:
                os.remove(temp_file)
            except OSError:
                pass

    columns = [
        "Page Number",
        "Drug Name",
        "Reason Code / Suffix",
        "Column Category",
    ]
    if not all_records:
        return pd.DataFrame(columns=columns)

    return pd.DataFrame(all_records, columns=columns)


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
        if "-" in part:
            bounds = [b.strip() for b in part.split("-")]
            if (
                len(bounds) != 2
                or not (bounds[0].isascii() and bounds[0].isdigit())
                or not (bounds[1].isascii() and bounds[1].isdigit())
            ):
                raise ValueError(f"Invalid page range: {part!r}")
            start, end = int(bounds[0]), int(bounds[1])
            if start < 1 or end < start or end > MAX_PAGE_NUMBER:
                raise ValueError(f"Page range out of bounds or inverted: {part!r}")
            pages.update(range(start, end + 1))
        else:
            if not (part.isascii() and part.isdigit()):
                raise ValueError(f"Invalid page number: {part!r}")
            page_num = int(part)
            if not (1 <= page_num <= MAX_PAGE_NUMBER):
                raise ValueError(f"Page number out of bounds: {part!r}")
            pages.add(page_num)

    return sorted(pages)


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

    input_arg = args.input.strip() if isinstance(args.input, str) else ""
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

    if input_arg.lower() != "latest" and "://" not in input_arg:
        input_abs = os.path.abspath(input_arg)
        for target in (output_path, excel_path):
            if target and os.path.abspath(target) == input_abs:
                parser.error(f"Output path cannot overwrite input file: {target}")

    try:
        df = extract_pdl_redline(input_arg, pages=pages)
    except (ValueError, TypeError, FileNotFoundError, urllib.error.URLError, OSError) as e:
        _log_stderr(f"Error: {e}")
        sys.exit(1)

    _log_stderr(f"Extraction complete. Found {len(df)} redline drug entries.\n")

    if args.summary:
        print("=== REDLINE DRUGS SUMMARY ===")
        print(f"Total redline drugs: {len(df)}")
        if len(df) > 0:
            print("\nBy Column Category:")
            print(df["Column Category"].value_counts().to_string())
            print("\nBy Reason Code / Suffix:")
            print(df["Reason Code / Suffix"].fillna("None").value_counts().to_string())
            print("\nBy Page:")
            print(df["Page Number"].value_counts().sort_index().to_string())
        print("==============================\n")

    if output_path is not None:
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        if output_path.lower().endswith(".xlsx"):
            df.to_excel(output_path, index=False, engine="openpyxl")
            print(f"Successfully saved {len(df)} records to Excel: {output_path}")
        else:
            df.to_csv(output_path, index=False)
            print(f"Successfully saved {len(df)} records to CSV: {output_path}")

    if excel_path is not None:
        os.makedirs(os.path.dirname(os.path.abspath(excel_path)), exist_ok=True)
        df.to_excel(excel_path, index=False, engine="openpyxl")
        print(f"Successfully saved {len(df)} records to Excel: {excel_path}")

    if output_path is None and excel_path is None:
        if df.empty:
            print("No redline drugs found.")
        else:
            print(df.to_string(index=False))


if __name__ == "__main__":
    main()

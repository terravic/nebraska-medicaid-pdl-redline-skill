"""
Unit and Integration Tests for Nebraska Medicaid PDL Redline Skill
"""

import http.client
import http.server
import io
import ipaddress
import itertools
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import pytest
import pandas as pd
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

# Add project root to sys.path
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import scripts.extract_redline_pdl as extractor
from scripts.extract_redline_pdl import (
    FALLBACK_PDL_URL,
    is_red_color,
    is_non_drug_note,
    clean_text_formatting,
    parse_line_characters,
    cluster_chars_into_lines,
    extract_pdl_redline,
    parse_page_range,
    resolve_latest_pdl_url,
)
from scripts.generate_sample_pdf import create_sample_pdl


# ----------------------------------------------------------------------
# 1. Color Filtering Unit Tests
# ----------------------------------------------------------------------
def test_is_red_color_rgb():
    assert is_red_color((1.0, 0.0, 0.0)) is True
    assert is_red_color((0.9, 0.05, 0.05)) is True
    assert is_red_color((255, 0, 0)) is True
    assert is_red_color((230, 20, 20)) is True

    # Non-red colors
    assert is_red_color((0.0, 0.0, 0.0)) is False # Black
    assert is_red_color((0.0, 0.0, 1.0)) is False # Blue
    assert is_red_color((0.0, 0.8, 0.0)) is False # Green
    assert is_red_color((0.95, 0.95, 0.95)) is False # Light gray
    assert is_red_color(None) is False
    assert is_red_color(0.5) is False
    assert is_red_color("red") is False


def test_is_red_color_cmyk():
    assert is_red_color((0.0, 1.0, 1.0, 0.0)) is True # Pure CMYK red
    assert is_red_color((0.0, 0.0, 0.0, 1.0)) is False # Black
    assert is_red_color((1.0, 0.0, 0.0, 0.0)) is False # Cyan


def test_is_red_color_invalid_and_pattern_tuples():
    assert is_red_color((1.0, 0.0, 0.0, "P1")) is False
    assert is_red_color((None, 0.0, 0.0)) is False
    assert is_red_color((True, False, False)) is False
    assert is_red_color((1.0, -5.0, -5.0)) is False
    assert is_red_color((float("inf"), 0.0, 0.0)) is False
    assert is_red_color((float("nan"), 0.0, 0.0)) is False
    assert is_red_color((300, 0, 0)) is False
    assert is_red_color((1.0, 0.0)) is False


# ----------------------------------------------------------------------
# 2. Text Formatting & Note Exclusion Unit Tests
# ----------------------------------------------------------------------
def test_is_non_drug_note():
    assert is_non_drug_note("Highlights") is True
    assert is_non_drug_note("Highlights indicate change from previous posting") is True
    assert is_non_drug_note("Only those products for review are listed.") is True
    assert is_non_drug_note("consult the Drug Lookup on the Nebraska Medicaid website") is True
    assert is_non_drug_note("Unless otherwise specified, the listing of a particular brand") is True

    # Valid drug names must NOT be excluded
    assert is_non_drug_note("buprenorphine PATCH") is False
    assert is_non_drug_note("tapentadol SOLN") is False
    assert is_non_drug_note("ALBENZA (albendazole)") is False
    assert is_non_drug_note("LIPFENDRA (enlicitide) TAB") is False


def test_clean_text_formatting():
    assert clean_text_formatting("tapentadol   SOLN") == "tapentadol SOLN"
    assert clean_text_formatting("LASOLEX(clotrimazole)") == "LASOLEX (clotrimazole)"
    assert clean_text_formatting("(clotrimazole)SOLN") == "(clotrimazole) SOLN"
    assert clean_text_formatting("  URSOLIGN (ursodiol) CAP  ") == "URSOLIGN (ursodiol) CAP"


# ----------------------------------------------------------------------
# 3. Superscript & Line Character Splitting Unit Tests
# ----------------------------------------------------------------------
def _make_line_chars(*runs):
    """Build synthetic pdfplumber character dicts from (text, is_superscript) tuples."""
    chars = []
    x = 10.0
    for text, is_sup in runs:
        size, y0, step = (6.5, 103.5, 4.0) if is_sup else (10.0, 100.0, 6.0)
        for ch in text:
            chars.append({"text": ch, "size": size, "y0": y0, "x0": x})
            x += step
    return chars


def test_parse_line_characters_trailing_suffix():
    chars = _make_line_chars(("tapentadol SOLN", False), ("NR", True))
    name, suffix = parse_line_characters(chars)
    assert name == "tapentadol SOLN"
    assert suffix == "NR"


def test_parse_line_characters_embedded_multi_suffix():
    chars = _make_line_chars(
        ("LIPFENDRA (enlicitide)", False),
        ("NR,QL", True),
        (" TAB", False),
    )
    name, suffix = parse_line_characters(chars)
    assert name == "LIPFENDRA (enlicitide) TAB"
    assert suffix == "NR, QL"


def test_parse_line_characters_no_suffix():
    chars = _make_line_chars(("ALBENZA (albendazole)", False))
    name, suffix = parse_line_characters(chars)
    assert name == "ALBENZA (albendazole)"
    assert suffix is None


def test_parse_line_characters_space_separated_and_embedded_superscripts():
    # Space-separated superscripts
    name, suffix = parse_line_characters(_make_line_chars(("drugA TAB", False), ("NR QL", True)))
    assert name == "drugA TAB"
    assert suffix == "NR, QL"

    # Embedded superscript without adjacent spaces
    name, suffix = parse_line_characters(
        _make_line_chars(("tapentadol", False), ("NR", True), ("SOLN", False))
    )
    assert name == "tapentadol SOLN"
    assert suffix == "NR"

    # Trademark superscript symbols should not be emitted as reason codes
    name, suffix = parse_line_characters(
        _make_line_chars(("BRAND", False), ("®", True), (" TAB", False))
    )
    assert name == "BRAND TAB"
    assert suffix is None


def test_parse_line_characters_repeated_sup_base_sup_transitions():
    # Multiple superscript runs separated by base text without intervening whitespace
    name, suffix = parse_line_characters(
        _make_line_chars(("drugA", False), ("NR", True), ("TAB", False), ("QL", True))
    )
    assert name == "drugA TAB"
    assert suffix == "NR, QL"

    # Intervening leading whitespace on the middle base run
    name, suffix = parse_line_characters(
        _make_line_chars(("drugA", False), ("NR", True), (" TAB", False), ("QL", True))
    )
    assert name == "drugA TAB"
    assert suffix == "NR, QL"

    # Intervening trailing whitespace before the second superscript run
    name, suffix = parse_line_characters(
        _make_line_chars(("drugA", False), ("NR", True), ("TAB ", False), ("QL", True))
    )
    assert name == "drugA TAB"
    assert suffix == "NR, QL"

    # Leading superscript followed by base text and another superscript
    name, suffix = parse_line_characters(
        _make_line_chars(("AL", True), ("drugA", False), ("QL", True))
    )
    assert name == "drugA"
    assert suffix == "AL, QL"


# ----------------------------------------------------------------------
# 4. Line Clustering Unit Tests
# ----------------------------------------------------------------------
def test_cluster_chars_into_lines():
    # Line 1 chars: top=200, bottom=210
    line1 = [{"text": "A", "top": 200.0, "bottom": 210.0, "x0": 10.0}]
    # Line 2 chars: top=230, bottom=240
    line2 = [{"text": "B", "top": 230.0, "bottom": 240.0, "x0": 10.0}]

    lines = cluster_chars_into_lines(line1 + line2)
    assert len(lines) == 2
    assert lines[0][0]["text"] == "A"
    assert lines[1][0]["text"] == "B"


def test_parse_page_range():
    assert parse_page_range("1-3,5,7-8") == [1, 2, 3, 5, 7, 8]
    assert parse_page_range("2") == [2]
    assert parse_page_range("4-6") == [4, 5, 6]


@pytest.mark.parametrize(
    "bad_spec",
    ["", "   ", ",,,", "1,,2", "5-2", "0", "0-3", "-1", "1-999999999", "abc", "1-2-3"],
)
def test_parse_page_range_rejects_invalid(bad_spec):
    with pytest.raises(ValueError):
        parse_page_range(bad_spec)


# ----------------------------------------------------------------------
# 5. Integration Tests on Sample PDF
# ----------------------------------------------------------------------
@pytest.fixture(scope="session")
def sample_pdf_path(tmp_path_factory):
    fn = tmp_path_factory.mktemp("data") / "sample_pdl.pdf"
    create_sample_pdl(str(fn))
    return str(fn)


def test_sample_pdf_extraction(sample_pdf_path):
    df = extract_pdl_redline(sample_pdf_path)

    # Expected columns
    expected_cols = ["Page Number", "Drug Name", "Reason Code / Suffix", "Column Category"]
    assert list(df.columns) == expected_cols

    # Expected count: exactly 8 redline drugs (Page 1 cover excluded, Page 3 note excluded)
    assert len(df) == 8

    # Page distribution: 4 on page 2, 4 on page 3
    assert len(df[df["Page Number"] == 2]) == 4
    assert len(df[df["Page Number"] == 3]) == 4
    assert len(df[df["Page Number"] == 1]) == 0

    # Verify Page 2 items
    p2 = df[df["Page Number"] == 2].reset_index(drop=True)
    assert p2.loc[0, "Drug Name"] == "buprenorphine PATCH"
    assert p2.loc[0, "Reason Code / Suffix"] == "QL"
    assert p2.loc[0, "Column Category"] == "Preferred Agents"

    assert p2.loc[1, "Drug Name"] == "tapentadol SOLN"
    assert p2.loc[1, "Reason Code / Suffix"] == "NR"
    assert p2.loc[1, "Column Category"] == "Non-Preferred Agents"

    assert p2.loc[2, "Drug Name"] == "LIPFENDRA (enlicitide) TAB"
    assert p2.loc[2, "Reason Code / Suffix"] == "NR, QL"
    assert p2.loc[2, "Column Category"] == "Non-Preferred Agents"

    assert p2.loc[3, "Drug Name"] == "ALBENZA (albendazole)"
    assert pd.isna(p2.loc[3, "Reason Code / Suffix"])
    assert p2.loc[3, "Column Category"] == "Non-Preferred Agents"

    # Verify Page 3 items
    p3 = df[df["Page Number"] == 3].reset_index(drop=True)
    # Multi-line item
    assert p3.loc[0, "Drug Name"] == "AWIQLI (insulin icodec-abae) FLEXTOUCH PEN"
    assert p3.loc[0, "Reason Code / Suffix"] == "NR"

    # Consecutive lines
    assert p3.loc[1, "Drug Name"] == "LASOLEX (clotrimazole) SOLN (OTC)"
    assert p3.loc[1, "Reason Code / Suffix"] == "NR"

    assert p3.loc[2, "Drug Name"] == "MICOCLEAR (clotrimazole) CREAM"
    assert p3.loc[2, "Reason Code / Suffix"] == "NR"

    # Multi-code suffix
    assert p3.loc[3, "Drug Name"] == "methylphenidate ER ODT (generic COTEMPLA XR)"
    assert p3.loc[3, "Reason Code / Suffix"] == "AL, NR, QL"


def test_page_filtering(sample_pdf_path):
    df_p2 = extract_pdl_redline(sample_pdf_path, pages=[2])
    assert len(df_p2) == 4
    assert all(df_p2["Page Number"] == 2)

    # One-shot generator / iterator must not be exhausted by validation
    df_gen = extract_pdl_redline(sample_pdf_path, pages=(p for p in [2]))
    assert len(df_gen) == 4
    assert all(df_gen["Page Number"] == 2)

    with pytest.raises(ValueError):
        extract_pdl_redline(sample_pdf_path, pages=[])
    with pytest.raises(ValueError):
        extract_pdl_redline(sample_pdf_path, pages=[999])
    with pytest.raises(TypeError):
        extract_pdl_redline(sample_pdf_path, pages=b"2")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        extract_pdl_redline(sample_pdf_path, pages="2")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        extract_pdl_redline(sample_pdf_path, pages=bytearray(b"2"))  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        extract_pdl_redline(sample_pdf_path, pages=memoryview(b"2"))  # type: ignore[arg-type]


def test_page_filtering_dedup_and_bounds(sample_pdf_path, monkeypatch):
    # Duplicate pages are deduplicated while preserving order and without duplicating output rows
    df_dup = extract_pdl_redline(sample_pdf_path, pages=[3, 2, 3, 2])
    assert df_dup["Page Number"].tolist() == [3, 3, 3, 3, 2, 2, 2, 2]

    # Infinite / oversized iterables are rejected lazily without exhausting memory
    monkeypatch.setattr(extractor, "MAX_PAGE_NUMBER", 2)
    with pytest.raises(ValueError, match="maximum allowed length"):
        extractor._normalize_pages(itertools.repeat(1))
    with pytest.raises(ValueError, match="Invalid page number"):
        extractor._normalize_pages(itertools.chain([0], itertools.repeat(1)))

    # PDF page count limit is enforced when pages is None (sample PDF has 3 pages > 2)
    with pytest.raises(ValueError, match="exceeding maximum allowed limit"):
        extract_pdl_redline(sample_pdf_path)

    # Explicit subset within MAX_PAGE_NUMBER still works
    df_sub = extract_pdl_redline(sample_pdf_path, pages=[2])
    assert len(df_sub) == 4


def test_color_cache_does_not_alias_bool_and_float_tuples():
    class _StubPage:
        def __init__(self, chars):
            self.chars = chars

    header_chars = [
        {"text": ch, "x0": 40.0 + i * 6.0, "x1": 46.0 + i * 6.0, "top": 140.0, "bottom": 150.0, "doctop": 140.0, "y0": 642.0, "size": 9.0, "upright": True, "direction": "ltr", "non_stroking_color": (0.0, 0.0, 0.0)}
        for i, ch in enumerate("Preferred Agents")
    ] + [
        {"text": ch, "x0": 226.0 + i * 6.0, "x1": 232.0 + i * 6.0, "top": 140.0, "bottom": 150.0, "doctop": 140.0, "y0": 642.0, "size": 9.0, "upright": True, "direction": "ltr", "non_stroking_color": (0.0, 0.0, 0.0)}
        for i, ch in enumerate("Non-Preferred Agents")
    ]
    bool_chars = [
        {"text": ch, "x0": 40.0 + i * 6.0, "x1": 46.0 + i * 6.0, "top": 200.0, "bottom": 210.0, "y0": 582.0, "size": 9.5, "non_stroking_color": (True, False, False)}
        for i, ch in enumerate("FAKEBOOL TAB")
    ]
    red_chars = [
        {"text": ch, "x0": 40.0 + i * 6.0, "x1": 46.0 + i * 6.0, "top": 220.0, "bottom": 230.0, "y0": 562.0, "size": 9.5, "non_stroking_color": (1.0, 0.0, 0.0)}
        for i, ch in enumerate("REALRED TAB")
    ]

    int_red_chars = [
        {"text": ch, "x0": 40.0 + i * 6.0, "x1": 46.0 + i * 6.0, "top": 240.0, "bottom": 250.0, "y0": 542.0, "size": 9.5, "non_stroking_color": (1, 0, 0)}
        for i, ch in enumerate("INTRED TAB")
    ]

    # Boolean tuple seen BEFORE real red float tuple must not poison cache for (1.0, 0.0, 0.0)
    extractor._is_red_color_tuple.cache_clear()
    recs_bool_first = extractor.extract_red_drugs_from_page(_StubPage(header_chars + bool_chars + red_chars), 1)
    assert [r["Drug Name"] for r in recs_bool_first] == ["REALRED TAB"]

    # Real red float tuple seen BEFORE boolean tuple must not classify (True, False, False) as red
    extractor._is_red_color_tuple.cache_clear()
    recs_red_first = extractor.extract_red_drugs_from_page(_StubPage(header_chars + red_chars + bool_chars), 1)
    assert [r["Drug Name"] for r in recs_red_first] == ["REALRED TAB"]

    # Boolean vs integer tuples must also not alias under cold-cache orderings
    extractor._is_red_color_tuple.cache_clear()
    recs_bool_int = extractor.extract_red_drugs_from_page(_StubPage(header_chars + bool_chars + int_red_chars), 1)
    assert [r["Drug Name"] for r in recs_bool_int] == ["INTRED TAB"]

    extractor._is_red_color_tuple.cache_clear()
    recs_int_bool = extractor.extract_red_drugs_from_page(_StubPage(header_chars + int_red_chars + bool_chars), 1)
    assert [r["Drug Name"] for r in recs_int_bool] == ["INTRED TAB"]


def test_color_checker_custom_cache_and_unhashable_tuples():
    class _StubPage:
        def __init__(self, chars):
            self.chars = chars

    header_chars = [
        {"text": ch, "x0": 40.0 + i * 6.0, "x1": 46.0 + i * 6.0, "top": 140.0, "bottom": 150.0, "doctop": 140.0, "y0": 642.0, "size": 9.0, "upright": True, "direction": "ltr", "non_stroking_color": (0.0, 0.0, 0.0)}
        for i, ch in enumerate("Preferred Agents")
    ] + [
        {"text": ch, "x0": 226.0 + i * 6.0, "x1": 232.0 + i * 6.0, "top": 140.0, "bottom": 150.0, "doctop": 140.0, "y0": 642.0, "size": 9.0, "upright": True, "direction": "ltr", "non_stroking_color": (0.0, 0.0, 0.0)}
        for i, ch in enumerate("Non-Preferred Agents")
    ]
    unhashable_chars = [
        {"text": ch, "x0": 40.0 + i * 6.0, "x1": 46.0 + i * 6.0, "top": 200.0, "bottom": 210.0, "y0": 582.0, "size": 9.5, "non_stroking_color": ([1.0], 0.0, 0.0)}
        for i, ch in enumerate("BADCOLOR TAB")
    ]
    blue_chars = [
        {"text": ch, "x0": 40.0 + i * 6.0, "x1": 46.0 + i * 6.0, "top": 220.0, "bottom": 230.0, "y0": 562.0, "size": 9.5, "non_stroking_color": (0.0, 0.0, 1.0)}
        for i, ch in enumerate("BLUEDRUG TAB")
    ]
    red_chars = [
        {"text": ch, "x0": 40.0 + i * 6.0, "x1": 46.0 + i * 6.0, "top": 240.0, "bottom": 250.0, "y0": 542.0, "size": 9.5, "non_stroking_color": (1.0, 0.0, 0.0)}
        for i, ch in enumerate("REDDRUG TAB")
    ]

    # Default checker safely falls back on unhashable tuple elements without raising TypeError
    recs_default = extractor.extract_red_drugs_from_page(
        _StubPage(header_chars + unhashable_chars + red_chars), 1
    )
    assert [r["Drug Name"] for r in recs_default] == ["REDDRUG TAB"]

    # Custom color_checker caches hashable tuples and still handles unhashable tuples
    calls = []

    def custom_blue_checker(color):
        calls.append(color)
        return color == (0.0, 0.0, 1.0)

    recs_custom = extractor.extract_red_drugs_from_page(
        _StubPage(header_chars + unhashable_chars + blue_chars),
        1,
        color_checker=custom_blue_checker,
    )
    assert [r["Drug Name"] for r in recs_custom] == ["BLUEDRUG TAB"]
    # (0.0, 0.0, 1.0) appeared across 12 chars of "BLUEDRUG TAB" but must be evaluated only once
    assert calls.count((0.0, 0.0, 1.0)) == 1
    assert calls.count(([1.0], 0.0, 0.0)) == len(unhashable_chars)


def test_column_separation_and_interleaved_wraps(tmp_path):
    pdf_path = tmp_path / "multi_col_adversarial.pdf"
    c = canvas.Canvas(str(pdf_path), pagesize=letter)
    black = (0.0, 0.0, 0.0)
    red = (1.0, 0.0, 0.0)

    # Table headers
    c.setFont("Helvetica-Bold", 9)
    c.setFillColorRGB(*black)
    c.drawString(40, 690, "Preferred Agents")
    c.drawString(226, 690, "Non-Preferred Agents")
    c.drawString(402, 690, "Prior Authorization/Class Criteria")

    # Row 1: Same-row red Preferred + red Non-Preferred
    c.setFillColorRGB(*red)
    c.setFont("Helvetica", 9.5)
    c.drawString(40, 660, "drugAlpha TAB")
    c.setFont("Helvetica", 6.5)
    c.drawString(110, 663.5, "QL")

    c.setFont("Helvetica", 9.5)
    c.drawString(226, 660, "drugBeta CAP")
    c.setFont("Helvetica", 6.5)
    c.drawString(295, 663.5, "NR")

    # Row 2: Same-row red Non-Preferred (9.5pt) + red Column 3 criteria (8pt)
    c.setFont("Helvetica", 9.5)
    c.drawString(226, 635, "drugGamma SOLN")
    c.setFont("Helvetica", 8.0)
    c.drawString(402, 635, "Requires PA criteria")

    # Row 3-4: Wrapped Col 1 drug interleaved with a Col 2 red drug
    c.setFont("Helvetica", 9.5)
    c.drawString(40, 605, "ALPHAWRAP (generic")
    c.drawString(226, 605, "BETAINTER CAP")
    c.setFont("Helvetica", 6.5)
    c.drawString(302, 608.5, "NR")

    c.setFont("Helvetica", 9.5)
    c.drawString(52, 593, "XR)")
    c.setFont("Helvetica", 6.5)
    c.drawString(72, 596.5, "QL")

    c.showPage()
    c.save()

    df = extract_pdl_redline(pdf_path)
    records = [
        {
            "Drug Name": row["Drug Name"],
            "Reason Code / Suffix": None if pd.isna(row["Reason Code / Suffix"]) else row["Reason Code / Suffix"],
            "Column Category": row["Column Category"],
        }
        for _, row in df.iterrows()
    ]
    assert records == [
        {"Drug Name": "drugAlpha TAB", "Reason Code / Suffix": "QL", "Column Category": "Preferred Agents"},
        {"Drug Name": "drugBeta CAP", "Reason Code / Suffix": "NR", "Column Category": "Non-Preferred Agents"},
        {"Drug Name": "drugGamma SOLN", "Reason Code / Suffix": None, "Column Category": "Non-Preferred Agents"},
        {"Drug Name": "ALPHAWRAP (generic XR)", "Reason Code / Suffix": "QL", "Column Category": "Preferred Agents"},
        {"Drug Name": "BETAINTER CAP", "Reason Code / Suffix": "NR", "Column Category": "Non-Preferred Agents"},
    ]


def test_export_csv_and_excel(sample_pdf_path, tmp_path):
    df = extract_pdl_redline(sample_pdf_path)
    csv_path = tmp_path / "out.csv"
    xlsx_path = tmp_path / "out.xlsx"

    df.to_csv(csv_path, index=False)
    df.to_excel(xlsx_path, index=False, engine="openpyxl")

    df_csv = pd.read_csv(csv_path)
    assert len(df_csv) == len(df)
    assert list(df_csv.columns) == list(df.columns)

    df_xlsx = pd.read_excel(xlsx_path, engine="openpyxl")
    assert len(df_xlsx) == len(df)
    assert list(df_xlsx.columns) == list(df.columns)


# ----------------------------------------------------------------------
# 6. Real PDL Verification (if downloaded)
# ----------------------------------------------------------------------
def test_real_pdl_extraction():
    real_pdf_path = REPO_ROOT / "sample_real_pdl.pdf"
    if not real_pdf_path.exists():
        pytest.skip("sample_real_pdl.pdf not present in local workspace")

    df = extract_pdl_redline(real_pdf_path)
    assert len(df) == 14

    # Verify key known redline drugs in the 99-page Nebraska PDL
    drug_names = df["Drug Name"].tolist()
    assert "tapentadol SOLN" in drug_names
    assert "ALBENZA (albendazole)" in drug_names
    assert "LASOLEX (clotrimazole) SOLN (OTC)" in drug_names
    assert "MICOCLEAR (clotrimazole) CREAM" in drug_names
    assert "URSOLIGN (ursodiol) CAP" in drug_names
    assert "AWIQLI (insulin icodec-abae) FLEXTOUCH PEN" in drug_names
    assert "LIPFENDRA (enlicitide) TAB" in drug_names
    assert "VEPPANU (vepdegestrant)" in drug_names
    assert "CAVHANZA ODT (nilotinib)" in drug_names
    assert "AZENTRA" in drug_names
    assert "PRENOVA" in drug_names
    assert "methylphenidate ER ODT (generic COTEMPLA XR)" in drug_names
    assert "atomoxetine (generic ATONCY)" in drug_names
    assert "doxycycline hyclate 75MG CAPS" in drug_names


# ----------------------------------------------------------------------
# 7. URL Validation, Bounded Reads & Source Handling Tests
# ----------------------------------------------------------------------
class _FakeHTTPResponse:
    def __init__(self, body: bytes, url: str):
        self._buf = io.BytesIO(body)
        self._url = url

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def geturl(self) -> str:
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_resolve_latest_pdl_url_mocked(monkeypatch):
    html = (
        b'<a href="/downloads/PDL/NE_PDL-20260701.pdf">July</a>'
        b'<a href="/downloads/PDL/NE_PDL-20260915.pdf">Sept</a>'
    )
    monkeypatch.setattr(
        urllib.request.OpenerDirector,
        "open",
        lambda self, req, timeout=15: _FakeHTTPResponse(html, req.full_url),
    )

    url, date_str = resolve_latest_pdl_url()
    assert url == "https://nebraska.fhsc.com/downloads/PDL/NE_PDL-20260915.pdf"
    assert date_str == "20260915"


def test_resolve_latest_pdl_url_fallback_and_fail_closed(monkeypatch):
    def fail_open(self, req, timeout=15):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", fail_open)

    # Default portal falls back gracefully on network outage
    url, date_str = resolve_latest_pdl_url()
    assert url == FALLBACK_PDL_URL
    assert date_str is None

    # Explicit portal_url override must fail closed
    with pytest.raises(urllib.error.URLError):
        resolve_latest_pdl_url("https://nonexistent.invalid/portal")


def test_resolve_latest_pdl_url_ssrf_and_bounded_reads(monkeypatch):
    # file:// scheme rejected before opener.open is called
    def fail_if_called(self, req, timeout=15):
        raise AssertionError("opener.open must not be called for non-http(s) schemes")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", fail_if_called)
    with pytest.raises(ValueError, match="Invalid URL scheme"):
        resolve_latest_pdl_url("file:///etc/passwd")

    # Cross-origin scraped href rejected
    evil_html = b'<a href="http://evil.example/NE_PDL-20991231.pdf">Evil</a>'
    monkeypatch.setattr(
        urllib.request.OpenerDirector,
        "open",
        lambda self, req, timeout=15: _FakeHTTPResponse(evil_html, req.full_url),
    )
    with pytest.raises(ValueError, match="Untrusted host"):
        resolve_latest_pdl_url()

    # Oversized HTML response rejected
    monkeypatch.setattr(extractor, "MAX_PORTAL_HTML_BYTES", 64)
    monkeypatch.setattr(
        urllib.request.OpenerDirector,
        "open",
        lambda self, req, timeout=15: _FakeHTTPResponse(b"x" * 100, req.full_url),
    )
    with pytest.raises(ValueError, match="maximum allowed size"):
        resolve_latest_pdl_url()


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://example.com:99999/a.pdf",
        "http://example.com:abc/a.pdf",
        "http://example.com:0/a.pdf",
        "http://example.com/a\r\nb.pdf",
        "http://example.com/a\x00b.pdf",
        "http://example.com/my file.pdf",
    ],
)
def test_validate_http_url_rejects_invalid_ports_and_control_chars(bad_url, monkeypatch):
    def fail_if_called(self, req, timeout=15):
        raise AssertionError("opener.open must not be called for malformed URLs")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", fail_if_called)
    with pytest.raises(ValueError):
        extractor._validate_http_url(bad_url)
    with pytest.raises(ValueError):
        resolve_latest_pdl_url(bad_url)


def test_resolve_latest_pdl_url_http_exception_and_whitespace_href(monkeypatch):
    def raise_incomplete(self, req, timeout=15):
        raise http.client.IncompleteRead(b"partial")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", raise_incomplete)

    # Default portal falls back on HTTPException (e.g. IncompleteRead)
    url, date_str = resolve_latest_pdl_url()
    assert url == FALLBACK_PDL_URL
    assert date_str is None

    # Explicit override fails closed on HTTPException
    with pytest.raises(http.client.IncompleteRead):
        resolve_latest_pdl_url("https://nonexistent.invalid/portal")

    # Leading whitespace inside href attribute is stripped before urljoin
    html_ws = b'<a href=" /downloads/PDL/NE_PDL-20260915.pdf">Sept</a>'
    monkeypatch.setattr(
        urllib.request.OpenerDirector,
        "open",
        lambda self, req, timeout=15: _FakeHTTPResponse(html_ws, req.full_url),
    )
    url, date_str = resolve_latest_pdl_url()
    assert url == "https://nebraska.fhsc.com/downloads/PDL/NE_PDL-20260915.pdf"
    assert date_str == "20260915"


def test_pdl_link_parser_html_edge_cases_and_smuggling_defense(monkeypatch):
    # Comments, scripts, non-<a> tags, duplicate hrefs, query/fragment smuggling,
    # non-boundary filenames, non-ASCII digits, and malformed URLs must all be ignored
    # in favor of legitimate anchor tags (including uppercase/unquoted/single-quoted/entity hrefs).
    html = (
        '<!-- <a href="/downloads/PDL/NE_PDL-20991231.pdf">Comment</a> -->'
        '<script>var u = "<a href=\\"/downloads/PDL/NE_PDL-20991230.pdf\\">";</script>'
        '<link href="/downloads/PDL/NE_PDL-20991229.pdf">'
        '<a href="/redirect?to=http://evil.example/x.pdf#NE_PDL-20991228.pdf">Frag</a>'
        '<a href="/search?q=NE_PDL-20991227.pdf">Query</a>'
        '<a href="/downloads/PDL/NE_PDL-20991226.pdf;param=1">Param</a>'
        '<a href="/downloads/PDL/fakeNE_PDL-20991225.pdf">Prefix</a>'
        '<a href="/downloads/PDL/NE_PDL-\u0669\u0669\u0669\u0669\u0669\u0669\u0669\u0669.pdf">ArabicDigits</a>'
        '<a href="http://[::1">BrokenIPv6</a>'
        '<a href="" href="/downloads/PDL/NE_PDL-20991224.pdf">EmptyFirstHref</a>'
        '<a href="/downloads/PDL/NE_PDL-20260701.pdf" href="/downloads/PDL/NE_PDL-20991223.pdf">DupHref</a>'
        "<a href=' /downloads/PDL/NE_PDL-20260801.pdf '>SingleQuoted</a>"
        '<a href=/downloads/PDL/NE_PDL-20260815.pdf>Unquoted</a>'
        '<A HREF="/downloads/PDL/NE&#95;PDL-20260920.pdf ">EntityAndUpper</A>'
    ).encode("utf-8")
    monkeypatch.setattr(
        urllib.request.OpenerDirector,
        "open",
        lambda self, req, timeout=15: _FakeHTTPResponse(html, req.full_url),
    )
    url, date_str = resolve_latest_pdl_url()
    assert url == "https://nebraska.fhsc.com/downloads/PDL/NE_PDL-20260920.pdf"
    assert date_str == "20260920"

    # Empty-links HTML falls back on default portal, fails closed on custom portal
    monkeypatch.setattr(
        urllib.request.OpenerDirector,
        "open",
        lambda self, req, timeout=15: _FakeHTTPResponse(b"<html><body>No links</body></html>", req.full_url),
    )
    assert resolve_latest_pdl_url() == (FALLBACK_PDL_URL, None)
    with pytest.raises(ValueError, match="No NE_PDL PDF links found"):
        resolve_latest_pdl_url("https://custom.example/portal")


def test_resolve_latest_pdl_url_rejects_https_downgrade_and_port_change(monkeypatch):
    # Same-host HTTP downgrade from HTTPS portal must be rejected
    downgrade_html = b'<a href="http://nebraska.fhsc.com/downloads/PDL/NE_PDL-20260915.pdf">HTTP</a>'
    monkeypatch.setattr(
        urllib.request.OpenerDirector,
        "open",
        lambda self, req, timeout=15: _FakeHTTPResponse(downgrade_html, req.full_url),
    )
    with pytest.raises(ValueError, match="Disallowed URL scheme"):
        resolve_latest_pdl_url()

    # Same-host unexpected port on scraped link must be rejected
    bad_port_html = b'<a href="https://nebraska.fhsc.com:8080/downloads/PDL/NE_PDL-20260915.pdf">Port</a>'
    monkeypatch.setattr(
        urllib.request.OpenerDirector,
        "open",
        lambda self, req, timeout=15: _FakeHTTPResponse(bad_port_html, req.full_url),
    )
    with pytest.raises(ValueError, match="Disallowed port"):
        resolve_latest_pdl_url()


def test_redirect_handler_blocks_https_downgrade_and_port_switch():
    handler = extractor._ValidatingRedirectHandler(
        allowed_hosts={"nebraska.fhsc.com"},
        allowed_schemes={"https"},
        allowed_ports={443},
        allow_private_ips=False,
    )
    req = urllib.request.Request("https://nebraska.fhsc.com/downloads/PDL/NE_PDL-20260803.pdf")

    with pytest.raises(ValueError, match="Disallowed URL scheme"):
        handler.redirect_request(
            req, None, 302, "Found", {}, "http://nebraska.fhsc.com/downloads/PDL/NE_PDL-20260803.pdf"
        )
    with pytest.raises(ValueError, match="Disallowed port"):
        handler.redirect_request(
            req, None, 302, "Found", {}, "https://nebraska.fhsc.com:8443/downloads/PDL/NE_PDL-20260803.pdf"
        )
    with pytest.raises(ValueError, match="Untrusted host"):
        handler.redirect_request(
            req, None, 302, "Found", {}, "https://evil.example/downloads/PDL/NE_PDL-20260803.pdf"
        )

    # Even when handler starts with allowed_schemes=None, an HTTPS request cannot downgrade to HTTP
    permissive = extractor._ValidatingRedirectHandler()
    with pytest.raises(ValueError, match="Disallowed URL scheme"):
        permissive.redirect_request(
            req, None, 302, "Found", {}, "http://nebraska.fhsc.com/downloads/PDL/NE_PDL-20260803.pdf"
        )


def test_download_pdf_bytes_enforces_origin_pinning_and_ssrf_blocking(sample_pdf_path, monkeypatch):
    # Literal private, loopback, link-local/metadata, NAT64, SIIT, site-local,
    # localhost, and obfuscated IPv4 URLs fail closed
    for ssrf_url in [
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1/secret.pdf",
        "http://[::1]/secret.pdf",
        "http://[::ffff:127.0.0.1]/secret.pdf",
        "http://[64:ff9b::169.254.169.254]/latest/meta-data/",
        "http://[64:ff9b::127.0.0.1]/secret.pdf",
        "http://[64:ff9b::10.0.0.1]/internal.pdf",
        "http://[64:ff9b:1::10.0.0.1]/internal.pdf",
        "http://[::ffff:0:127.0.0.1]/secret.pdf",
        "http://[fec0::1]/internal.pdf",
        "http://10.0.0.1/internal.pdf",
        "http://localhost/internal.pdf",
        "http://2130706433/secret.pdf",
        "http://0x7f000001/secret.pdf",
    ]:
        with pytest.raises(ValueError, match="Blocked non-public"):
            extractor._download_pdf_bytes(ssrf_url)
        with pytest.raises(ValueError, match="Blocked non-public"):
            resolve_latest_pdl_url(ssrf_url)

    # Public NAT64 well-known prefix embedding a public IPv4 remains allowed;
    # local-use NAT64, SIIT, and site-local IPv6 are always rejected
    assert extractor._is_public_ip(ipaddress.ip_address("64:ff9b::93.184.216.34")) is True
    assert extractor._is_public_ip(ipaddress.ip_address("64:ff9b:1::93.184.216.34")) is False
    assert extractor._is_public_ip(ipaddress.ip_address("::ffff:0:93.184.216.34")) is False
    assert extractor._is_public_ip(ipaddress.ip_address("fec0::1")) is False

    # Validation and transport helpers fail closed (allow_private_ips=False) by default
    with pytest.raises(ValueError, match="Blocked non-public"):
        extractor._validate_http_url("http://127.0.0.1/pdl.pdf")
    with pytest.raises(ValueError, match="Blocked non-public"):
        extractor._fetch_url_bytes("http://127.0.0.1/pdl.pdf", max_bytes=1024, timeout=5)
    with pytest.raises(ValueError, match="Blocked non-public"):
        extractor._ValidatingRedirectHandler().redirect_request(
            urllib.request.Request("http://example.com/start"),
            None,
            302,
            "Found",
            {},
            "http://127.0.0.1/internal",
        )

    # Userinfo / embedded credentials are rejected without echoing secrets in error messages
    for cred_url in [
        "https://user:s3cr3t@nebraska.fhsc.com/pdl.pdf",
        "https://user@nebraska.fhsc.com/pdl.pdf",
        "https://@nebraska.fhsc.com/pdl.pdf",
        "https://user:s3cr3t@nebraska.fhsc.com:99999/pdl.pdf",
        "https://user:s3cr3t@nebraska.fhsc.com/a\nb.pdf",
    ]:
        with pytest.raises(ValueError) as exc_info:
            extractor._validate_http_url(cred_url)
        assert "s3cr3t" not in str(exc_info.value)

    # DNS resolution returning private/metadata IP (or mixed public+private) is blocked before socket connect
    def fake_getaddrinfo_private(host, port, family=0, type=0):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port)),
        ]

    def fail_socket(*args, **kwargs):
        raise AssertionError("socket.socket must not be created when DNS resolves to non-public IP")

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo_private)
    monkeypatch.setattr(socket, "socket", fail_socket)
    with pytest.raises(ValueError, match="Blocked connection to non-public IP"):
        extractor._create_public_connection(("rebind.example", 443), timeout=5)

    # 'latest' download pins allowed_hosts/allowed_schemes/allowed_ports to the official portal origin
    sample_bytes = Path(sample_pdf_path).read_bytes()
    captured = {}

    def fake_fetch(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return sample_bytes

    monkeypatch.setattr(
        extractor,
        "resolve_latest_pdl_url",
        lambda: ("https://nebraska.fhsc.com/downloads/PDL/NE_PDL-20260915.pdf", "20260915"),
    )
    monkeypatch.setattr(extractor, "_fetch_url_bytes", fake_fetch)

    df = extract_pdl_redline("latest")
    assert len(df) == 8
    assert captured["allowed_hosts"] == {"nebraska.fhsc.com"}
    assert captured["allowed_schemes"] == {"https"}
    assert captured["allowed_ports"] == {443}
    assert captured["allow_private_ips"] is False

    # Explicit caller-supplied URL also pins redirects to its own host/scheme/port and blocks private IPs
    captured.clear()
    df_explicit = extract_pdl_redline("https://cdn.example.org:8443/pdl.pdf")
    assert len(df_explicit) == 8
    assert captured["allowed_hosts"] == {"cdn.example.org"}
    assert captured["allowed_schemes"] == {"https"}
    assert captured["allowed_ports"] == {8443}
    assert captured["allow_private_ips"] is False


def test_fetch_url_bytes_enforces_public_handlers_and_ignores_proxies(monkeypatch):
    # Ambient proxy settings pointing to a public IP must NOT bypass public-IP enforcement
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(var, "http://93.184.216.34:8080")
    for var in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(var, raising=False)

    resolved_hosts = []

    def fake_getaddrinfo(host, port, family=0, type=0):
        resolved_hosts.append((host, port))
        assert host != "93.184.216.34", "Opener attempted to connect to ambient proxy"
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port)),
        ]

    def fail_socket(*args, **kwargs):
        raise AssertionError("socket.socket must not be created when DNS resolves to non-public IP")

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(socket, "socket", fail_socket)

    # Exercise both HTTP and HTTPS end-to-end through the real OpenerDirector
    with pytest.raises(ValueError, match="Blocked connection to non-public IP"):
        extractor._fetch_url_bytes(
            "http://rebind.example/pdl.pdf", max_bytes=1024, timeout=5, allow_private_ips=False
        )
    with pytest.raises(ValueError, match="Blocked connection to non-public IP"):
        extractor._fetch_url_bytes(
            "https://rebind.example/pdl.pdf", max_bytes=1024, timeout=5, allow_private_ips=False
        )
    assert ("rebind.example", 80) in resolved_hosts
    assert ("rebind.example", 443) in resolved_hosts

    # Opener never registers ProxyHandler, FileHandler, FTPHandler, or DataHandler
    opener = extractor._build_http_opener(
        allowed_hosts=None, allowed_schemes=None, allowed_ports=None, allow_private_ips=False
    )
    disallowed_types = (
        urllib.request.ProxyHandler,
        urllib.request.FileHandler,
        urllib.request.FTPHandler,
        urllib.request.DataHandler,
    )
    assert not any(isinstance(h, disallowed_types) for h in opener.handlers)

    # Direct HTTP CONNECT tunneling is disabled on public connection classes
    with pytest.raises(ValueError, match="tunneling is disabled"):
        extractor._PublicHTTPConnection("example.com").set_tunnel("169.254.169.254", 80)
    with pytest.raises(ValueError, match="tunneling is disabled"):
        extractor._PublicHTTPSConnection("example.com").set_tunnel("169.254.169.254", 443)


def test_redirect_handler_closes_without_unbounded_body_read():
    class _NoReadFP:
        def __init__(self):
            self.closed = False

        def read(self, *args, **kwargs):
            raise AssertionError("fp.read() must not be called on redirect responses")

        def close(self):
            self.closed = True

    class _FakeParent:
        def __init__(self):
            self.opened_urls = []

        def open(self, req, timeout=None):
            self.opened_urls.append(req.full_url)
            return _FakeHTTPResponse(b"ok", req.full_url)

    handler = extractor._ValidatingRedirectHandler(
        allowed_hosts={"nebraska.fhsc.com"},
        allowed_schemes={"https"},
        allowed_ports={443},
        allow_private_ips=False,
    )
    parent = _FakeParent()
    handler.add_parent(parent)

    req = urllib.request.Request("https://nebraska.fhsc.com/start")
    req.timeout = 5
    fp = _NoReadFP()

    resp = handler.http_error_302(
        req, fp, 302, "Found", {"location": "/downloads/PDL/NE_PDL-20260915.pdf"}
    )
    assert fp.closed is True
    assert parent.opened_urls == ["https://nebraska.fhsc.com/downloads/PDL/NE_PDL-20260915.pdf"]
    assert resp.read() == b"ok"


def test_fetch_url_bytes_validates_redirects_before_following(monkeypatch):
    # Isolate ambient proxy environment variables so loopback traffic is direct
    for var in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    # Raw TCP listener to verify blocked ftp:// redirects never initiate a connection
    tcp_hits = []
    tcp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    tcp_sock.bind(("127.0.0.1", 0))
    tcp_sock.listen(5)
    tcp_sock.settimeout(0.2)
    tcp_port = tcp_sock.getsockname()[1]
    stop_tcp = threading.Event()

    def _accept_loop():
        while not stop_tcp.is_set():
            try:
                conn, _ = tcp_sock.accept()
                tcp_hits.append(True)
                conn.close()
            except socket.timeout:
                continue
            except OSError:
                break

    tcp_thread = threading.Thread(target=_accept_loop, daemon=True)
    tcp_thread.start()

    class _RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/to-ftp":
                self.send_response(302)
                self.send_header("Location", f"ftp://127.0.0.1:{tcp_port}/secret.pdf")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif self.path == "/to-untrusted":
                self.send_response(302)
                self.send_header("Location", "http://evil.invalid/bounce")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif self.path == "/to-local":
                self.send_response(302)
                self.send_header("Location", "/portal")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif self.path == "/to-local-large-body":
                junk = b"A" * 16384
                self.send_response(302)
                self.send_header("Location", "/portal")
                self.send_header("Content-Length", str(len(junk)))
                self.end_headers()
                try:
                    self.wfile.write(junk)
                except OSError:
                    pass
            elif self.path == "/portal":
                body = b'<a href="/downloads/PDL/NE_PDL-20260915.pdf">Sept</a>'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RedirectHandler)
    server.daemon_threads = True
    port = server.server_address[1]
    http_thread = threading.Thread(target=server.serve_forever, daemon=True)
    http_thread.start()

    try:
        # 0. Loopback portal URL is blocked by default when allow_private_ips=False
        with pytest.raises(ValueError, match="Blocked non-public"):
            resolve_latest_pdl_url(f"http://127.0.0.1:{port}/portal")

        # 1. Redirect to ftp:// is rejected BEFORE connecting to the target port
        with pytest.raises(ValueError, match="Invalid URL scheme"):
            extractor._fetch_url_bytes(
                f"http://127.0.0.1:{port}/to-ftp",
                max_bytes=1024,
                timeout=5,
                allow_private_ips=True,
            )
        assert tcp_hits == []

        # 2. Cross-host redirect is rejected BEFORE connecting to the untrusted host
        with pytest.raises(ValueError, match="Untrusted host"):
            resolve_latest_pdl_url(
                f"http://127.0.0.1:{port}/to-untrusted", allow_private_ips=True
            )

        # 3. Same-host relative redirect succeeds (including when redirect carries a large body)
        url, date_str = resolve_latest_pdl_url(
            f"http://127.0.0.1:{port}/to-local", allow_private_ips=True
        )
        assert url == f"http://127.0.0.1:{port}/downloads/PDL/NE_PDL-20260915.pdf"
        assert date_str == "20260915"

        body = extractor._fetch_url_bytes(
            f"http://127.0.0.1:{port}/to-local-large-body",
            max_bytes=1024,
            timeout=5,
            allow_private_ips=True,
        )
        assert b"NE_PDL-20260915.pdf" in body
    finally:
        server.shutdown()
        server.server_close()
        stop_tcp.set()
        tcp_sock.close()
        http_thread.join(timeout=2)
        tcp_thread.join(timeout=2)


def test_extract_source_path_https_and_bounded_pdf(sample_pdf_path, monkeypatch):
    # pathlib.Path works
    df_path = extract_pdl_redline(Path(sample_pdf_path))
    assert len(df_path) == 8

    # Empty string and non-http(s) URI fail closed
    with pytest.raises(ValueError):
        extract_pdl_redline("")
    with pytest.raises(ValueError, match="Invalid URL scheme"):
        extract_pdl_redline("file:///etc/passwd")
    with pytest.raises(TypeError):
        extract_pdl_redline(12345)  # type: ignore[arg-type]

    # Uppercase HTTPS:// is treated as HTTP URL and respects bounded size limit
    sample_bytes = Path(sample_pdf_path).read_bytes()
    monkeypatch.setattr(
        urllib.request.OpenerDirector,
        "open",
        lambda self, req, timeout=30: _FakeHTTPResponse(sample_bytes, req.full_url),
    )
    df_https = extract_pdl_redline("HTTPS://nebraska.fhsc.com/downloads/PDL/NE_PDL-20260803.pdf")
    assert len(df_https) == 8

    monkeypatch.setattr(extractor, "MAX_PDF_BYTES", 16)
    with pytest.raises(ValueError, match="maximum allowed size"):
        extract_pdl_redline("https://nebraska.fhsc.com/downloads/PDL/NE_PDL-20260803.pdf")

    # Temp file is cleaned up even when PDF parsing fails
    created_temps = []
    real_mkstemp = tempfile.mkstemp

    def tracking_mkstemp(*args, **kwargs):
        fd, path = real_mkstemp(*args, **kwargs)
        created_temps.append(path)
        return fd, path

    monkeypatch.setattr(tempfile, "mkstemp", tracking_mkstemp)
    with pytest.raises(Exception):
        extract_pdl_redline(b"not a valid pdf")
    assert len(created_temps) == 1
    assert not os.path.exists(created_temps[0])

    # os.PathLike returning bytes is decoded as a filesystem path, not raw PDF bytes
    class _BytesPath:
        def __init__(self, p: str):
            self._p = os.fsencode(p)

        def __fspath__(self) -> bytes:
            return self._p

    df_bytes_path = extract_pdl_redline(_BytesPath(sample_pdf_path))
    assert len(df_bytes_path) == 8


# ----------------------------------------------------------------------
# 8. CLI, Encoding & Test Runner Regression Tests
# ----------------------------------------------------------------------
def test_cli_excel_and_fail_closed_flags(sample_pdf_path, tmp_path, monkeypatch):
    script = str(REPO_ROOT / "scripts" / "extract_redline_pdl.py")

    # --excel with explicit .xlsx path writes ONLY that file (no stray output.xlsx)
    xlsx_out = tmp_path / "redline_drugs.xlsx"
    res = subprocess.run(
        [sys.executable, script, sample_pdf_path, "--excel", str(xlsx_out), "--summary"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert xlsx_out.exists()
    assert not (tmp_path / "output.xlsx").exists()

    # --excel my_input.pdf fails closed and never overwrites my_input.pdf
    sentinel_pdf = tmp_path / "my_input.pdf"
    sentinel_pdf.write_bytes(b"%PDF-1.4 sentinel")
    res_overwrite = subprocess.run(
        [sys.executable, script, "--excel", str(sentinel_pdf)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert res_overwrite.returncode != 0
    assert sentinel_pdf.read_bytes() == b"%PDF-1.4 sentinel"

    # Empty / inverted / out-of-range CLI flags fail closed
    for bad_args in [
        [sample_pdf_path, "-o", ""],
        [sample_pdf_path, "-o", "   "],
        [sample_pdf_path, "--excel", ""],
        [sample_pdf_path, "--pages", ""],
        [sample_pdf_path, "--pages", "   "],
        [sample_pdf_path, "--pages", "5-2"],
        [sample_pdf_path, "--pages", "999"],
        [""],
    ]:
        monkeypatch.setattr(sys, "argv", [script, *bad_args])
        with pytest.raises(SystemExit) as exc_info:
            extractor.main()
        assert exc_info.value.code != 0, f"Expected failure for args {bad_args}"


def test_cli_cp1252_unicode_stdio(sample_pdf_path, tmp_path):
    script = str(REPO_ROOT / "scripts" / "extract_redline_pdl.py")
    unicode_csv = tmp_path / "pdl_α.csv"
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "cp1252"
    env["PYTHONUTF8"] = "0"

    res = subprocess.run(
        [sys.executable, script, sample_pdf_path, "-o", str(unicode_csv)],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        encoding="cp1252",
        errors="replace",
    )
    assert res.returncode == 0, res.stderr
    assert unicode_csv.exists()
    assert len(pd.read_csv(unicode_csv)) == 8


def test_run_tests_from_outside_repo_root(tmp_path):
    runner = str(REPO_ROOT / "scripts" / "run_tests.py")
    res = subprocess.run(
        [sys.executable, runner, "-k", "test_is_red_color_rgb"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "1 passed" in res.stdout


def test_cli_corrupt_pdf_dir_output_atomic_write_and_symlink_guard(sample_pdf_path, tmp_path, monkeypatch):
    script = str(REPO_ROOT / "scripts" / "extract_redline_pdl.py")

    # Corrupt PDF exits cleanly with code 1 and no raw traceback
    corrupt_pdf = tmp_path / "corrupt.pdf"
    corrupt_pdf.write_bytes(b"not a pdf at all")
    res_corrupt = subprocess.run(
        [sys.executable, script, str(corrupt_pdf)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert res_corrupt.returncode == 1
    assert "Error:" in res_corrupt.stderr
    assert "Traceback" not in res_corrupt.stderr

    # Directory output target fails closed cleanly without traceback
    out_dir = tmp_path / "existing_dir"
    out_dir.mkdir()
    res_dir = subprocess.run(
        [sys.executable, script, sample_pdf_path, "-o", str(out_dir)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert res_dir.returncode == 1
    assert "Error writing output" in res_dir.stderr
    assert "Traceback" not in res_dir.stderr

    # Duplicate -o and --excel targeting the same .xlsx writes only once
    dup_xlsx = tmp_path / "same.xlsx"
    res_dup = subprocess.run(
        [sys.executable, script, sample_pdf_path, "-o", str(dup_xlsx), "--excel", str(dup_xlsx)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert res_dup.returncode == 0, res_dup.stderr
    assert res_dup.stdout.count("Successfully saved") == 1
    assert dup_xlsx.exists()

    # Atomic write preserves existing file and removes temp file on write failure
    existing_csv = tmp_path / "existing.csv"
    existing_csv.write_text("original-sentinel\n", encoding="utf-8")
    df = extract_pdl_redline(sample_pdf_path)

    def fail_to_csv(self, path, *args, **kwargs):
        Path(path).write_text("partial-corrupt", encoding="utf-8")
        raise OSError("disk full")

    monkeypatch.setattr(pd.DataFrame, "to_csv", fail_to_csv)
    with pytest.raises(OSError, match="disk full"):
        extractor._write_output(df, str(existing_csv))
    assert existing_csv.read_text(encoding="utf-8") == "original-sentinel\n"
    assert not list(tmp_path.glob(".pdl_tmp_*"))

    # Symlink pointing to input PDF is blocked by the overwrite guard
    link_out = tmp_path / "link_to_input.csv"
    try:
        os.symlink(sample_pdf_path, link_out)
    except (OSError, NotImplementedError):
        return
    res_link = subprocess.run(
        [sys.executable, script, sample_pdf_path, "-o", str(link_out)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert res_link.returncode != 0
    assert "cannot overwrite input file" in res_link.stderr

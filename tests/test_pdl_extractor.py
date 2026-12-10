"""
Unit and Integration Tests for Nebraska Medicaid PDL Redline Skill
"""

import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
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
def test_parse_line_characters_trailing_suffix():
    # Base: 'tapentadol SOLN' (size=10.0, y0=100.0)
    # Suffix: 'NR' (size=6.5, y0=103.5)
    chars = []
    x = 10.0
    for ch in "tapentadol SOLN":
        chars.append({"text": ch, "size": 10.0, "y0": 100.0, "x0": x})
        x += 6.0
    for ch in "NR":
        chars.append({"text": ch, "size": 6.5, "y0": 103.5, "x0": x})
        x += 4.0

    name, suffix = parse_line_characters(chars)
    assert name == "tapentadol SOLN"
    assert suffix == "NR"


def test_parse_line_characters_embedded_multi_suffix():
    # 'LIPFENDRA (enlicitide)' (10pt) + 'NR,QL' (6.5pt) + ' TAB' (10pt)
    chars = []
    x = 10.0
    for ch in "LIPFENDRA (enlicitide)":
        chars.append({"text": ch, "size": 10.0, "y0": 100.0, "x0": x})
        x += 6.0
    for ch in "NR,QL":
        chars.append({"text": ch, "size": 6.5, "y0": 103.5, "x0": x})
        x += 4.0
    for ch in " TAB":
        chars.append({"text": ch, "size": 10.0, "y0": 100.0, "x0": x})
        x += 6.0

    name, suffix = parse_line_characters(chars)
    assert name == "LIPFENDRA (enlicitide) TAB"
    assert suffix == "NR, QL"


def test_parse_line_characters_no_suffix():
    # 'ALBENZA (albendazole)' (all 10pt)
    chars = []
    x = 10.0
    for ch in "ALBENZA (albendazole)":
        chars.append({"text": ch, "size": 10.0, "y0": 100.0, "x0": x})
        x += 6.0

    name, suffix = parse_line_characters(chars)
    assert name == "ALBENZA (albendazole)"
    assert suffix is None


def test_parse_line_characters_space_separated_and_embedded_superscripts():
    # Space-separated superscripts: 'drugA TAB' + sup 'NR QL'
    chars = []
    x = 10.0
    for ch in "drugA TAB":
        chars.append({"text": ch, "size": 10.0, "y0": 100.0, "x0": x})
        x += 6.0
    for ch in "NR QL":
        chars.append({"text": ch, "size": 6.5, "y0": 103.5, "x0": x})
        x += 4.0

    name, suffix = parse_line_characters(chars)
    assert name == "drugA TAB"
    assert suffix == "NR, QL"

    # Embedded superscript without adjacent spaces: 'tapentadol' + sup 'NR' + 'SOLN'
    chars2 = []
    x = 10.0
    for ch in "tapentadol":
        chars2.append({"text": ch, "size": 10.0, "y0": 100.0, "x0": x})
        x += 6.0
    for ch in "NR":
        chars2.append({"text": ch, "size": 6.5, "y0": 103.5, "x0": x})
        x += 4.0
    for ch in "SOLN":
        chars2.append({"text": ch, "size": 10.0, "y0": 100.0, "x0": x})
        x += 6.0

    name2, suffix2 = parse_line_characters(chars2)
    assert name2 == "tapentadol SOLN"
    assert suffix2 == "NR"

    # Trademark superscript symbols should not be emitted as reason codes
    chars3 = []
    x = 10.0
    for ch in "BRAND":
        chars3.append({"text": ch, "size": 10.0, "y0": 100.0, "x0": x})
        x += 6.0
    chars3.append({"text": "®", "size": 6.5, "y0": 103.5, "x0": x})
    x += 4.0
    for ch in " TAB":
        chars3.append({"text": ch, "size": 10.0, "y0": 100.0, "x0": x})
        x += 6.0

    name3, suffix3 = parse_line_characters(chars3)
    assert name3 == "BRAND TAB"
    assert suffix3 is None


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
    assert pd.isna(p2.loc[3, "Reason Code / Suffix"]) or p2.loc[3, "Reason Code / Suffix"] is None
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

    with pytest.raises(ValueError):
        extract_pdl_redline(sample_pdf_path, pages=[])
    with pytest.raises(ValueError):
        extract_pdl_redline(sample_pdf_path, pages=[999])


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


def test_export_csv_and_excel(sample_pdf_path):
    df = extract_pdl_redline(sample_pdf_path)

    with tempfile.NamedTemporaryFile(suffix=".csv", delete=False) as f_csv:
        csv_path = f_csv.name
    with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as f_xlsx:
        xlsx_path = f_xlsx.name

    try:
        df.to_csv(csv_path, index=False)
        df.to_excel(xlsx_path, index=False, engine="openpyxl")

        # Verify CSV reload
        df_csv = pd.read_csv(csv_path)
        assert len(df_csv) == len(df)
        assert list(df_csv.columns) == list(df.columns)

        # Verify Excel reload
        df_xlsx = pd.read_excel(xlsx_path, engine="openpyxl")
        assert len(df_xlsx) == len(df)
        assert list(df_xlsx.columns) == list(df.columns)
    finally:
        if os.path.exists(csv_path):
            os.remove(csv_path)
        if os.path.exists(xlsx_path):
            os.remove(xlsx_path)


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
        urllib.request,
        "urlopen",
        lambda req, timeout=15: _FakeHTTPResponse(html, req.full_url),
    )

    url, date_str = resolve_latest_pdl_url()
    assert url == "https://nebraska.fhsc.com/downloads/PDL/NE_PDL-20260915.pdf"
    assert date_str == "20260915"


def test_resolve_latest_pdl_url_fallback_and_fail_closed(monkeypatch):
    def fail_urlopen(req, timeout=15):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(urllib.request, "urlopen", fail_urlopen)

    # Default portal falls back gracefully on network outage
    url, date_str = resolve_latest_pdl_url()
    assert url == FALLBACK_PDL_URL
    assert date_str is None

    # Explicit portal_url override must fail closed
    with pytest.raises(urllib.error.URLError):
        resolve_latest_pdl_url("https://nonexistent.invalid/portal")


def test_resolve_latest_pdl_url_ssrf_and_bounded_reads(monkeypatch):
    # file:// scheme rejected before urlopen is called
    def fail_if_called(req, timeout=15):
        raise AssertionError("urlopen must not be called for non-http(s) schemes")

    monkeypatch.setattr(urllib.request, "urlopen", fail_if_called)
    with pytest.raises(ValueError, match="Invalid URL scheme"):
        resolve_latest_pdl_url("file:///etc/passwd")

    # Cross-origin scraped href rejected
    evil_html = b'<a href="http://evil.example/NE_PDL-20991231.pdf">Evil</a>'
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=15: _FakeHTTPResponse(evil_html, req.full_url),
    )
    with pytest.raises(ValueError, match="Untrusted host"):
        resolve_latest_pdl_url()

    # Oversized HTML response rejected
    monkeypatch.setattr(extractor, "MAX_PORTAL_HTML_BYTES", 64)
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=15: _FakeHTTPResponse(b"x" * 100, req.full_url),
    )
    with pytest.raises(ValueError, match="maximum allowed size"):
        resolve_latest_pdl_url()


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
        urllib.request,
        "urlopen",
        lambda req, timeout=30: _FakeHTTPResponse(sample_bytes, req.full_url),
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


# ----------------------------------------------------------------------
# 8. CLI, Encoding & Test Runner Regression Tests
# ----------------------------------------------------------------------
def test_cli_excel_and_fail_closed_flags(sample_pdf_path, tmp_path):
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
        bad_res = subprocess.run(
            [sys.executable, script, *bad_args],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
        )
        assert bad_res.returncode != 0, f"Expected failure for args {bad_args}"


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

#!/usr/bin/env python3
"""
Generate a realistic sample Nebraska Medicaid PDL PDF document.
Mimics the typography, 3-column table structure, RGB red highlighting,
and superscript reason codes used by Nebraska DHHS PDL publications.
"""

import os
from typing import Optional, Tuple

from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas


LEFT_X = 40
NONPREF_X = 226
CRITERIA_X = 402
RIGHT_X = 572

BLACK = (0.0, 0.0, 0.0)
PURE_RED = (1.0, 0.0, 0.0)
DARK_BLUE = (0.02, 0.39, 0.76)


def _draw_footer(c: canvas.Canvas, page_num: int, total_pages: int = 3) -> None:
    c.setFont("Helvetica", 8)
    c.setFillColorRGB(*BLACK)
    c.drawString(LEFT_X, 40, "Unless otherwise specified, the listing of a particular brand or generic name includes all dosage forms.")
    c.drawString(LEFT_X, 28, "CL – Prior Authorization / Class Criteria apply   QL – Quantity/Duration Limit   AL – Age Limit   NR – Not Reviewed")
    c.drawRightString(RIGHT_X, 28, f"Page {page_num} of {total_pages}")


def _draw_table_header(c: canvas.Canvas, y: float) -> None:
    c.setFont("Helvetica-Bold", 9)
    c.setFillColorRGB(*BLACK)
    c.drawString(LEFT_X, y, "Preferred Agents")
    c.drawString(NONPREF_X, y, "Non-Preferred Agents")
    c.drawString(CRITERIA_X, y, "Prior Authorization/Class Criteria")
    c.setLineWidth(0.5)
    c.setStrokeColorRGB(0.7, 0.7, 0.7)
    c.line(LEFT_X, y - 6, RIGHT_X, y - 6)


def _draw_running_header(
    c: canvas.Canvas,
    section_title: str,
    *,
    red_highlights: bool = False,
) -> None:
    c.setFont("Helvetica-Bold", 10)
    c.setFillColorRGB(*BLACK)
    c.drawString(LEFT_X, 760, "Nebraska Medicaid Preferred Drug List with Prior Authorization Criteria")
    c.setFont("Helvetica", 8)
    if red_highlights:
        c.drawString(LEFT_X, 748, "PDL Update August 3, 2026, ")
        c.setFillColorRGB(*PURE_RED)
        c.drawString(150, 748, "Highlights")
        c.setFillColorRGB(*BLACK)
        c.drawString(190, 748, "indicate change from previous posting")
    else:
        c.drawString(LEFT_X, 748, "PDL Update August 3, 2026, Highlights indicate change from previous posting")

    c.setFont("Helvetica-Bold", 11)
    c.setFillColorRGB(*BLACK)
    c.drawString(LEFT_X, 715, section_title)
    _draw_table_header(c, 690)


def _draw_drug_entry(
    c: canvas.Canvas,
    x: float,
    y: float,
    prefix: str,
    *,
    suffix: Optional[str] = None,
    trailing: str = "",
    color: Tuple[float, float, float] = PURE_RED,
) -> None:
    """Draw a drug name with an optional superscript reason code and trailing text via PDFTextObject."""
    c.setFillColorRGB(*color)
    tx = c.beginText(x, y)
    tx.setFont("Helvetica", 9.5)
    tx.textOut(prefix)
    if suffix:
        tx.setFont("Helvetica", 6.5)
        tx.setRise(3.5)
        tx.textOut(suffix)
        tx.setRise(0)
        tx.setFont("Helvetica", 9.5)
    if trailing:
        tx.textOut(f" {trailing}")
    c.drawText(tx)


def _draw_cover_page(c: canvas.Canvas) -> None:
    c.setFont("Helvetica-Bold", 14)
    c.setFillColorRGB(*BLACK)
    c.drawString(LEFT_X, 740, "Nebraska Medicaid")
    c.drawString(LEFT_X, 722, "Preferred Drug List")
    c.setFont("Helvetica", 11)
    c.drawString(LEFT_X, 706, "with Prior Authorization Criteria")
    c.drawString(LEFT_X, 690, "August 2026 PDL")

    c.setFont("Helvetica", 9)
    c.drawString(LEFT_X, 660, "PDL updated August 3, 2026, ")
    c.setFillColorRGB(*PURE_RED)
    c.drawString(165, 660, "Highlights")
    c.setFillColorRGB(*BLACK)
    c.drawString(212, 660, "indicate change from previous posting")

    c.drawString(LEFT_X, 630, "For the most up to date list of covered drugs consult the Drug Lookup on the Nebraska Medicaid website at")
    c.setFillColorRGB(*DARK_BLUE)
    c.drawString(LEFT_X, 616, "https://ne.primetherapeutics.com/drug-lookup")

    c.setFillColorRGB(*BLACK)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(LEFT_X, 580, "General Information & Policies")
    c.setFont("Helvetica", 9)
    c.drawString(LEFT_X, 560, "• PDMP Check Requirements: Providers are required to check prescription history.")
    c.drawString(LEFT_X, 542, "• Opioids: Maximum dose covered is 90 MME per day.")
    c.drawString(LEFT_X, 524, "• Non-Preferred Drug Coverage requires therapeutic trial and failure of preferred agents.")

    _draw_footer(c, 1)
    c.showPage()


def _draw_analgesics_page(c: canvas.Canvas) -> None:
    _draw_running_header(c, "ANALGESICS, OPIOID SHORT-ACTING", red_highlights=True)

    # Row 1: Black Preferred / Black Non-Preferred / Criteria
    y = 668
    _draw_drug_entry(c, LEFT_X, y, "amoxicillin CAP", color=BLACK)
    _draw_drug_entry(c, NONPREF_X, y, "tramadol ER TAB", suffix="CL", color=BLACK)
    c.setFont("Helvetica", 8)
    c.setFillColorRGB(*BLACK)
    c.drawString(CRITERIA_X, y, "Trial of 2 preferred agents")

    # Row 2: RED Preferred Agent with single Suffix (buprenorphine PATCH^QL)
    y = 648
    _draw_drug_entry(c, LEFT_X, y, "buprenorphine PATCH", suffix="QL")
    _draw_drug_entry(c, NONPREF_X, y, "oxycodone CR TAB", color=BLACK)
    c.setFont("Helvetica", 8)
    c.setFillColorRGB(*BLACK)
    c.drawString(CRITERIA_X, y, "Max 30 days initial supply")

    # Row 3: Black Preferred / RED Non-Preferred with Suffix (tapentadol SOLN^NR)
    y = 628
    _draw_drug_entry(c, LEFT_X, y, "cephalexin SUSP", color=BLACK)
    _draw_drug_entry(c, NONPREF_X, y, "tapentadol SOLN", suffix="NR")

    # Row 4: Black Preferred / RED Non-Preferred with Embedded Multi-Suffix (LIPFENDRA (enlicitide)^NR,QL TAB)
    y = 608
    _draw_drug_entry(c, LEFT_X, y, "ibuprofen 800MG TAB", color=BLACK)
    _draw_drug_entry(c, NONPREF_X, y, "LIPFENDRA (enlicitide)", suffix="NR,QL", trailing="TAB")

    c.setFont("Helvetica-Bold", 11)
    c.setFillColorRGB(*BLACK)
    c.drawString(LEFT_X, 570, "ANTHELMINTICS")
    _draw_table_header(c, 550)

    # Row 5: Black Preferred / RED Non-Preferred without Suffix (ALBENZA (albendazole))
    y = 528
    _draw_drug_entry(c, LEFT_X, y, "ivermectin TAB", color=BLACK)
    _draw_drug_entry(c, NONPREF_X, y, "ALBENZA (albendazole)")
    c.setFont("Helvetica", 8)
    c.setFillColorRGB(*BLACK)
    c.drawString(CRITERIA_X, y, "Requires medical justification")

    _draw_footer(c, 2)
    c.showPage()


def _draw_advanced_cases_page(c: canvas.Canvas) -> None:
    _draw_running_header(c, "ANTIDIABETICS & DERMATOLOGY", red_highlights=False)

    # Row 1-2: Multi-line Red Drug: AWIQLI (insulin icodec-abae) \n FLEXTOUCH PEN^NR
    _draw_drug_entry(c, LEFT_X, 668, "metformin TAB", color=BLACK)
    _draw_drug_entry(c, NONPREF_X, 668, "AWIQLI (insulin icodec-abae)")
    _draw_drug_entry(c, 244, 656, "FLEXTOUCH PEN", suffix="NR")

    # Row 3-4: Consecutive Independent Red Lines (LASOLEX and MICOCLEAR)
    _draw_drug_entry(c, LEFT_X, 626, "clotrimazole CREAM (OTC)", color=BLACK)
    _draw_drug_entry(c, NONPREF_X, 626, "LASOLEX (clotrimazole)", suffix="NR", trailing="SOLN (OTC)")
    _draw_drug_entry(c, NONPREF_X, 606, "MICOCLEAR (clotrimazole)", suffix="NR", trailing="CREAM")

    # Row 5: Multi-line multi-code Suffix: methylphenidate ER ODT (generic \n COTEMPLA XR)^AL,NR,QL
    _draw_drug_entry(c, LEFT_X, 566, "QUILLIVANT XR SUSP", color=BLACK)
    _draw_drug_entry(c, NONPREF_X, 566, "methylphenidate ER ODT (generic")
    _draw_drug_entry(c, 238, 554, "COTEMPLA XR)", suffix="AL,NR,QL")

    # Row 6: Non-drug Red Note to test exclusion
    c.setFont("Helvetica-Oblique", 9)
    c.setFillColorRGB(*PURE_RED)
    c.drawString(LEFT_X, 510, "Only those products for review are listed.")

    _draw_footer(c, 3)
    c.showPage()


def create_sample_pdl(output_path: str = "examples/sample_pdl.pdf"):
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    c = canvas.Canvas(output_path, pagesize=letter)
    _draw_cover_page(c)
    _draw_analgesics_page(c)
    _draw_advanced_cases_page(c)
    c.save()
    print(f"Sample PDL PDF generated at: {output_path}")


if __name__ == "__main__":
    create_sample_pdl()

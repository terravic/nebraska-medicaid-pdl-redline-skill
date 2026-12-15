#!/usr/bin/env python3
"""
Generate a realistic sample Nebraska Medicaid PDL PDF document.
Mimics the typography, 3-column table structure, RGB red highlighting,
and superscript reason codes used by Nebraska DHHS PDL publications.
"""

import os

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


def create_sample_pdl(output_path: str = "examples/sample_pdl.pdf"):
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    c = canvas.Canvas(output_path, pagesize=letter)

    # PAGE 1: COVER PAGE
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

    # PAGE 2: ANALGESICS & ANTHELMINTICS TABLE
    c.setFont("Helvetica-Bold", 10)
    c.setFillColorRGB(*BLACK)
    c.drawString(LEFT_X, 760, "Nebraska Medicaid Preferred Drug List with Prior Authorization Criteria")
    c.setFont("Helvetica", 8)
    c.drawString(LEFT_X, 748, "PDL Update August 3, 2026, ")
    c.setFillColorRGB(*PURE_RED)
    c.drawString(150, 748, "Highlights")
    c.setFillColorRGB(*BLACK)
    c.drawString(190, 748, "indicate change from previous posting")

    c.setFont("Helvetica-Bold", 11)
    c.setFillColorRGB(*BLACK)
    c.drawString(LEFT_X, 715, "ANALGESICS, OPIOID SHORT-ACTING")
    _draw_table_header(c, 690)

    # Row 1: Black Preferred / Black Non-Preferred / Criteria
    y = 668
    c.setFont("Helvetica", 9.5)
    c.setFillColorRGB(*BLACK)
    c.drawString(LEFT_X, y, "amoxicillin CAP")
    c.drawString(NONPREF_X, y, "tramadol ER TAB")
    c.setFont("Helvetica", 6.5)
    c.drawString(306, y + 3.5, "CL")
    c.setFont("Helvetica", 8)
    c.drawString(CRITERIA_X, y, "Trial of 2 preferred agents")

    # Row 2: RED Preferred Agent with single Suffix (buprenorphine PATCH^QL)
    y = 648
    c.setFont("Helvetica", 9.5)
    c.setFillColorRGB(*PURE_RED)
    c.drawString(LEFT_X, y, "buprenorphine PATCH")
    c.setFont("Helvetica", 6.5)
    c.drawString(145, y + 3.5, "QL")

    c.setFont("Helvetica", 9.5)
    c.setFillColorRGB(*BLACK)
    c.drawString(NONPREF_X, y, "oxycodone CR TAB")
    c.setFont("Helvetica", 8)
    c.drawString(CRITERIA_X, y, "Max 30 days initial supply")

    # Row 3: Black Preferred / RED Non-Preferred with Suffix (tapentadol SOLN^NR)
    y = 628
    c.setFont("Helvetica", 9.5)
    c.setFillColorRGB(*BLACK)
    c.drawString(LEFT_X, y, "cephalexin SUSP")

    c.setFillColorRGB(*PURE_RED)
    c.drawString(NONPREF_X, y, "tapentadol SOLN")
    c.setFont("Helvetica", 6.5)
    c.drawString(306, y + 3.5, "NR")

    # Row 4: Black Preferred / RED Non-Preferred with Embedded Multi-Suffix (LIPFENDRA (enlicitide)^NR,QL TAB)
    y = 608
    c.setFont("Helvetica", 9.5)
    c.setFillColorRGB(*BLACK)
    c.drawString(LEFT_X, y, "ibuprofen 800MG TAB")

    c.setFillColorRGB(*PURE_RED)
    c.drawString(NONPREF_X, y, "LIPFENDRA (enlicitide)")
    c.setFont("Helvetica", 6.5)
    c.drawString(331, y + 3.5, "NR,QL")
    c.setFont("Helvetica", 9.5)
    c.drawString(356, y, "TAB")

    c.setFont("Helvetica-Bold", 11)
    c.setFillColorRGB(*BLACK)
    c.drawString(LEFT_X, 570, "ANTHELMINTICS")
    _draw_table_header(c, 550)

    # Row 5: Black Preferred / RED Non-Preferred without Suffix (ALBENZA (albendazole))
    y = 528
    c.setFont("Helvetica", 9.5)
    c.setFillColorRGB(*BLACK)
    c.drawString(LEFT_X, y, "ivermectin TAB")

    c.setFillColorRGB(*PURE_RED)
    c.drawString(NONPREF_X, y, "ALBENZA (albendazole)")

    c.setFont("Helvetica", 8)
    c.setFillColorRGB(*BLACK)
    c.drawString(CRITERIA_X, y, "Requires medical justification")

    _draw_footer(c, 2)
    c.showPage()

    # PAGE 3: ADVANCED CASES (MULTI-LINE, CONSECUTIVE RED, NOTES)
    c.setFont("Helvetica-Bold", 10)
    c.setFillColorRGB(*BLACK)
    c.drawString(LEFT_X, 760, "Nebraska Medicaid Preferred Drug List with Prior Authorization Criteria")
    c.setFont("Helvetica", 8)
    c.drawString(LEFT_X, 748, "PDL Update August 3, 2026, Highlights indicate change from previous posting")

    c.setFont("Helvetica-Bold", 11)
    c.drawString(LEFT_X, 715, "ANTIDIABETICS & DERMATOLOGY")
    _draw_table_header(c, 690)

    # Row 1-2: Multi-line Red Drug: AWIQLI (insulin icodec-abae) \n FLEXTOUCH PEN^NR
    c.setFont("Helvetica", 9.5)
    c.setFillColorRGB(*BLACK)
    c.drawString(LEFT_X, 668, "metformin TAB")

    c.setFillColorRGB(*PURE_RED)
    c.drawString(NONPREF_X, 668, "AWIQLI (insulin icodec-abae)")
    c.drawString(244, 656, "FLEXTOUCH PEN")
    c.setFont("Helvetica", 6.5)
    c.drawString(330, 659.5, "NR")

    # Row 3-4: Consecutive Independent Red Lines (LASOLEX and MICOCLEAR)
    y1 = 626
    c.setFont("Helvetica", 9.5)
    c.setFillColorRGB(*BLACK)
    c.drawString(LEFT_X, y1, "clotrimazole CREAM (OTC)")

    c.setFillColorRGB(*PURE_RED)
    c.drawString(NONPREF_X, y1, "LASOLEX (clotrimazole)")
    c.setFont("Helvetica", 6.5)
    c.drawString(334, y1 + 3.5, "NR")
    c.setFont("Helvetica", 9.5)
    c.drawString(352, y1, "SOLN (OTC)")

    y2 = 606
    c.drawString(NONPREF_X, y2, "MICOCLEAR (clotrimazole)")
    c.setFont("Helvetica", 6.5)
    c.drawString(346, y2 + 3.5, "NR")
    c.setFont("Helvetica", 9.5)
    c.drawString(364, y2, "CREAM")

    # Row 5: Multi-line multi-code Suffix: methylphenidate ER ODT (generic \n COTEMPLA XR)^AL,NR,QL
    y3 = 566
    c.setFont("Helvetica", 9.5)
    c.setFillColorRGB(*BLACK)
    c.drawString(LEFT_X, y3, "QUILLIVANT XR SUSP")

    c.setFillColorRGB(*PURE_RED)
    c.drawString(NONPREF_X, y3, "methylphenidate ER ODT (generic")
    c.drawString(238, 554, "COTEMPLA XR)")
    c.setFont("Helvetica", 6.5)
    c.drawString(316, 557.5, "AL,NR,QL")

    # Row 6: Non-drug Red Note to test exclusion
    y4 = 510
    c.setFont("Helvetica-Oblique", 9)
    c.setFillColorRGB(*PURE_RED)
    c.drawString(LEFT_X, y4, "Only those products for review are listed.")

    _draw_footer(c, 3)
    c.showPage()

    c.save()
    print(f"Sample PDL PDF generated at: {output_path}")


if __name__ == "__main__":
    create_sample_pdl()

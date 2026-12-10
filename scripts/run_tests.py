#!/usr/bin/env python3
"""
Test runner script for Nebraska Medicaid PDL Redline Skill.
Executes pytest test suite and reports test results.
"""

import os
import sys
from pathlib import Path
import pytest

if __name__ == "__main__":
    # Prevent bytecode compilation from writing .pyc files
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

    repo_root = Path(__file__).resolve().parent.parent
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    # Ensure sample PDF exists before testing
    sample_pdf = repo_root / "examples" / "sample_pdl.pdf"
    if not sample_pdf.exists():
        print(f"Generating {sample_pdf} ...")
        from scripts.generate_sample_pdf import create_sample_pdl
        create_sample_pdl(str(sample_pdf))

    # Run pytest with cache disabled
    print("Running PDL Extractor Test Suite...\n" + "=" * 50)
    args = [
        "-v",
        "-p",
        "no:cacheprovider",
        str(repo_root / "tests" / "test_pdl_extractor.py"),
    ] + sys.argv[1:]
    exit_code = pytest.main(args)
    sys.exit(exit_code)

#!/usr/bin/env python3
"""
Test runner script for Nebraska Medicaid PDL Redline Skill.
Executes pytest test suite and reports test results.
"""

import os
import sys
from pathlib import Path

# Keep the workspace free of generated .pyc files (current process and subprocesses)
sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import pytest

if __name__ == "__main__":
    repo_root = Path(__file__).resolve().parent.parent
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    print("Running PDL Extractor Test Suite...\n" + "=" * 50)
    args = [
        "-v",
        "-p",
        "no:cacheprovider",
        str(repo_root / "tests" / "test_pdl_extractor.py"),
    ] + sys.argv[1:]
    sys.exit(pytest.main(args))

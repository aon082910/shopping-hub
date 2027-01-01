"""Run the vendored aon_signin module's own tests, including every shared conformance case.

The module (shoppinghub/aon_signin/, from aon-signin v2.2.0) ships pytest tests that read
testdata/cases.json. CI runs each tests/test_*.py as a plain script, so this file hands the
vendored package to pytest. It fails (never skips) when pytest or cases.json is missing.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "shoppinghub" / "aon_signin"


def run() -> int:
    try:
        import pytest
    except ImportError:
        print("FAIL  pytest is not installed (pip install pytest); the conformance cases did not run")
        return 1
    if not (PKG / "testdata" / "cases.json").is_file():
        print(f"FAIL  {PKG / 'testdata' / 'cases.json'} is missing")
        return 1
    # rootdir=ROOT so the tests import as shoppinghub.aon_signin.test_* (relative imports work).
    return int(pytest.main(["-q", "-p", "no:cacheprovider", "--rootdir", str(ROOT), str(PKG)]))


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    raise SystemExit(run())

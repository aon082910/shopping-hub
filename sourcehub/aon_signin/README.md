# aon_signin (vendored)

Copy of the Python module from the private repo `aon082910/aon-signin`, tag **`v2.0.1`** (merge commit `9910205`), AoN Sign-In Spec 2.0.1.

- `*.py` are byte-identical to `python/aon_signin/` at that tag, plus a one-line header.
- `testdata/cases.json` is `conformance/cases.json` from the same tag. Always copy the module and `cases.json` together: the tests fail on a mismatched pair.
- Do not edit these files here. Fix the module in `aon-signin`, tag it, and copy both again.
- The module's own tests (`test_conformance.py`, `test_conformance2.py`, `test_unit.py`) run in CI through `tests/test_aon_signin.py`, which calls pytest on this folder.
- Runtime dependencies: `argon2-cffi` and `bcrypt` (both in `requirements.txt`).

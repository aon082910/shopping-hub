# aon_signin (vendored)

Copy of the Python module from the private repo `AllorNothingHQ/aon-signin`, tag **`v2.1.0`** (merge commit `b038548`), AoN Sign-In Spec 2.1.0.

- `*.py` are byte-identical to `python/aon_signin/` at that tag.
- `testdata/cases.json` is `conformance/cases.json` from the same tag. Always copy the module and `cases.json` together: the tests fail on a mismatched pair.
- Do not edit these files here. Fix the module in `aon-signin`, tag it, and copy both again.
- The module's own tests (`test_conformance*.py`, `test_unit.py`, `test_seal.py`, `test_one_account.py`) run in CI through `tests/test_aon_signin.py`, which calls pytest on this folder.
- Runtime dependencies: `argon2-cffi` and `bcrypt` (both in `requirements.txt`). The optional parts `one_account.py`, `seal.py` and `sso.py` (not imported by the package; the app imports them by name) also need `cryptography` and, for the QR code, `segno` (both in `requirements.txt`).

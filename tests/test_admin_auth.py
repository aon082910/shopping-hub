"""Admin access control.

The admin routes mutate the catalog permanently (merging products, recording
rejections). Since the move to the AoN Sign-In Spec they need a signed-in session,
from loopback and from anywhere else alike. The old shared SHOPPINGHUB_ADMIN_TOKEN no
longer opens anything. Cross-site form posts are refused.
"""

from __future__ import annotations

import base64
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_auth_"))
os.environ.setdefault("SHOPPINGHUB_DB_URL", f"sqlite:///{(_TMP / 't.db').as_posix()}")
os.environ.setdefault("SHOPPINGHUB_MEDIA_DIR", str(_TMP / "media"))
os.environ["SHOPPINGHUB_ADMIN_TOKEN"] = "s3cret-token"

from shoppinghub.api.main import app  # noqa: E402
from signin_helpers import browser, signed_in  # noqa: E402

FAILS: list[str] = []


def check(label, got, want):
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


def basic(token: str) -> dict:
    raw = base64.b64encode(f"admin:{token}".encode()).decode()
    return {"Authorization": f"Basic {raw}"}


def run() -> int:
    with browser(app, raise_server_exceptions=False) as anon:
        print()
        print("no session, loopback client")
        r = anon.get("/admin", follow_redirects=False)
        check("admin sends to sign-in", (r.status_code, r.headers.get("location")),
              (303, "/login?next=%2Fadmin"))
        check("public pages need a session too",
              anon.get("/", follow_redirects=False).status_code, 303)
        check("old admin token no longer opens admin",
              anon.get("/admin", headers=basic("s3cret-token"), follow_redirects=False).status_code, 303)

        print()
        print("no session, remote client")
        with browser(app, raise_server_exceptions=False, client=("203.0.113.9", 51000)) as remote:
            check("admin refused from a remote address",
                  remote.get("/admin", follow_redirects=False).status_code, 303)
            check("API refused from a remote address", remote.get("/api/stats").status_code, 401)

        print()
        print("mutating routes are gated too")
        check("review POST without a session -> 401",
              anon.post("/admin/review/1/reject", follow_redirects=False).status_code, 401)
        check("unblock POST without a session -> 401",
              anon.post("/admin/unblock/1/1", follow_redirects=False).status_code, 401)

    with signed_in(app, raise_server_exceptions=False) as c:
        print()
        print("signed in")
        check("admin -> 200", c.get("/admin").status_code, 200)
        check("reviews -> 200", c.get("/admin/reviews").status_code, 200)

        print()
        print("cross-origin form posts refused")
        r = c.post("/admin/review/1/reject",
                   headers={"origin": "https://evil.example", "sec-fetch-site": "cross-site"},
                   follow_redirects=False)
        check("foreign site -> 403", r.status_code, 403)
        r = c.post("/admin/review/1/reject", headers={"origin": "https://evil.example"},
                   follow_redirects=False)
        check("foreign Origin -> 403", r.status_code, 403)
        r = c.post("/admin/unblock/999999/999999", headers={"origin": "http://testserver"},
                   follow_redirects=False)
        check("same Origin allowed through", r.status_code in (303, 404), True)

    print()
    print("=" * 62)
    if FAILS:
        print(f"{len(FAILS)} FAILURES")
        for f in FAILS:
            print("  - " + f)
        return 1
    print("admin access control OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())

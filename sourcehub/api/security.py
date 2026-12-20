"""Sign-in for the web app (AoN Sign-In Spec 2.0.1, without its optional second step and single sign-on).

Every page, the JSON API, the CSV exports and ``/media`` need a signed-in session. Open
without one: ``/login``, ``/setup``, ``/logout``, ``/healthz`` and ``/static/``.

* Not signed in: an HTML GET is sent to ``/login?next=...``; ``/api/*``, ``/export/*`` and
  every write get ``401``.
* Writes that carry the session cookie, and the sign-in forms, pass ``check_write``
  (S-CSRF-4, 1, 6, 2): same-origin forms pass, other sites get ``403``.
* Client address and "local" come from the socket peer and ``TRUSTED_PROXIES`` only (S-NET-*).
  uvicorn runs with ``proxy_headers=False`` (cli.py), so the peer is the real one. A forwarding
  header from an untrusted peer (cloudflared on the same host) means "not local".

The account logic is in ``sourcehub/auth.py``.
"""

from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from ..aon_signin import SESSION_MAX_AGE, Proxies, session_cookie
from ..auth import BLOCKED, OK, Auth
from ..config import get_settings

log = logging.getLogger("sourcehub.auth")

COOKIE = "shub_session"
OPEN_PATHS = frozenset({"/login", "/setup", "/logout", "/healthz"})
OPEN_PREFIXES = ("/static/",)
API_PREFIXES = ("/api/", "/export/")
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

auth = Auth()
router = APIRouter()
_templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "web" / "templates"))
_proxies: Proxies | None = None


def proxies() -> Proxies:
    """TRUSTED_PROXIES, parsed once (S-NET-1). Bad entries are logged and ignored."""
    global _proxies
    if _proxies is None:
        p, bad = Proxies.parse(get_settings().trusted_proxies)
        for entry in bad:
            log.warning("TRUSTED_PROXIES: ignoring %r (not an IP or CIDR)", entry)
        if get_settings().sourcehub_trust_proxy:
            log.warning("SOURCEHUB_TRUST_PROXY is no longer used; list your reverse proxy "
                        "in TRUSTED_PROXIES")
        _proxies = p
    return _proxies


def cors_origins() -> list[str]:
    return [o.strip() for o in get_settings().cors_origins.split(",") if o.strip()]


def _peer(request: Request) -> str:
    return (request.client.host if request.client else "") or ""


def client_of(request: Request) -> tuple[str, bool]:
    """(client address, is local) per S-NET-3 and S-NET-4."""
    return proxies().client(_peer(request), request.headers)


def _is_https(request: Request) -> bool:
    return proxies().is_https(_peer(request), request.headers, tls=request.url.scheme == "https")


def _write_ok(request: Request) -> bool:
    return proxies().check_write(request.method, request.headers.get("host", ""), _peer(request),
                                 request.headers, cors_origins())


def safe_next(raw: str | None) -> str:
    """Only same-site relative paths as the after-sign-in target; anything else goes home."""
    raw = (raw or "").strip()
    if not raw.startswith("/") or raw.startswith("//") or "\\" in raw:
        return "/"
    if raw.startswith(("/login", "/setup", "/logout")):
        return "/"
    return raw


def set_session(response, request: Request, token: str) -> None:
    response.set_cookie(**session_cookie(COOKIE, token, _is_https(request), SESSION_MAX_AGE))


def clear_session(response, request: Request) -> None:
    response.set_cookie(**session_cookie(COOKIE, "", _is_https(request), 0))


# ------------------------------------------------------------------ middleware


async def signin_middleware(request: Request, call_next):
    response = await _signin(request, call_next)
    # S-CSRF-6 (2.0.1): a plain-HTTP LAN browser sends no Sec-Fetch-Site, so the app's own forms must keep
    # a real Origin. "no-referrer" would turn it into "null"; same-origin keeps it and hides it from others.
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


async def _signin(request: Request, call_next):
    path = request.url.path
    if path.startswith(OPEN_PREFIXES):
        return await call_next(request)

    token = request.cookies.get(COOKIE)
    user = await run_in_threadpool(auth.session_user, token) if token else None
    request.state.user = user
    request.state.session_token = token if user else None

    # Cross-site writes: every write that carries the cookie, plus the sign-in forms.
    if request.method.upper() not in SAFE_METHODS and (token or path in OPEN_PATHS):
        if not _write_ok(request):
            log.warning("Cross-site write refused: %s %s client=%s origin=%r sec-fetch-site=%r",
                        request.method, path, client_of(request)[0],
                        request.headers.get("origin"), request.headers.get("sec-fetch-site"))
            return PlainTextResponse("Cross-site request refused.", status_code=403)

    if user is not None or path in OPEN_PATHS:
        return await call_next(request)

    # Not signed in. Notice a reset-password from another process (S-SETUP-7).
    await run_in_threadpool(auth.ensure_setup)
    if path.startswith(API_PREFIXES) or request.method.upper() not in ("GET", "HEAD"):
        return JSONResponse({"detail": "Sign in required."}, status_code=401)
    target = path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse("/login?next=" + quote(target, safe=""), status_code=303)


# ------------------------------------------------------------------ dependencies


def require_admin(request: Request) -> None:
    """Gate a route to signed-in admins. The middleware already sent everyone else to /login."""
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Sign in required.")
    if user.get("role") != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admins only.")


def require_same_origin(request: Request) -> None:
    """Refuse cross-site writes (S-CSRF-4, 1, 6, 2). The middleware checks this too."""
    if not _write_ok(request):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Cross-site request refused.")


# ------------------------------------------------------------------ pages


def _page(request: Request, mode: str, title: str, code: int = 200, **ctx) -> HTMLResponse:
    ctx.setdefault("error", None)
    ctx.setdefault("username", "")
    ctx.setdefault("next", "/")
    resp = _templates.TemplateResponse(request, "signin.html", {"mode": mode, "title": title, **ctx},
                                       status_code=code)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    if auth.ensure_setup():
        return RedirectResponse("/setup", status_code=303)
    if getattr(request.state, "user", None):
        return RedirectResponse(safe_next(next), status_code=303)
    return _page(request, "login", "Sign in", next=safe_next(next))


@router.post("/login", response_class=HTMLResponse)
def login(request: Request, username: str = Form(""), password: str = Form(""),
          next: str = Form("/")):
    if auth.ensure_setup():
        return RedirectResponse("/setup", status_code=303)
    client, _ = client_of(request)
    result, user_id = auth.check_login(client, username, password)
    if result != OK:
        # S-RATE-3: the same answer whether or not the username exists.
        if result == BLOCKED:
            return _page(request, "login", "Sign in", 429, next=safe_next(next), username=username,
                         error="Too many tries. Wait 15 minutes.")
        return _page(request, "login", "Sign in", 401, next=safe_next(next), username=username,
                     error="Wrong username or password.")
    auth.end_session(request.cookies.get(COOKIE))  # S-SESS-5: never keep an old token
    resp = RedirectResponse(safe_next(next), status_code=303)
    set_session(resp, request, auth.start_session(user_id))
    return resp


@router.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request):
    if not auth.ensure_setup():
        return RedirectResponse("/login", status_code=303)
    _, local = client_of(request)
    if not local:  # S-SETUP-6
        return _page(request, "not_local", "First login", 403)
    return _page(request, "setup", "First login", username=auth.account_name())


@router.post("/setup", response_class=HTMLResponse)
def setup(request: Request, code: str = Form(""), password: str = Form(""), confirm: str = Form("")):
    if not auth.ensure_setup():
        return RedirectResponse("/login", status_code=303)
    client, local = client_of(request)
    if not local:
        log.warning("First login refused: client=%s reason=not local", client)
        return _page(request, "not_local", "First login", 403)
    code_status, err, user_id = auth.claim(client, code, password, confirm)
    if code_status != 200 or user_id is None:
        return _page(request, "setup", "First login", code_status if code_status != 200 else 400,
                     username=auth.account_name(), error=err or "Setup failed.")
    auth.end_session(request.cookies.get(COOKIE))
    resp = RedirectResponse("/", status_code=303)
    set_session(resp, request, auth.start_session(user_id))
    return resp


@router.post("/logout")
def logout(request: Request):
    user = getattr(request.state, "user", None)
    auth.end_session(request.cookies.get(COOKIE))
    if user:
        log.info("Sign-out: user=%r client=%s", user["username"], client_of(request)[0])
    resp = RedirectResponse("/login", status_code=303)
    clear_session(resp, request)
    return resp

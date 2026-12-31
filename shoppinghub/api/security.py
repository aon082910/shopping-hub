"""Sign-in for the web app (AoN Sign-In Spec 2.0.1).

Every page, the JSON API, the CSV exports and ``/media`` need a signed-in session. Open
without one: ``/login``, ``/login/code``, ``/setup``, ``/logout``, ``/healthz``, the single sign-on
start and callback, and ``/static/``.

* Optional second step (S-2FA-5): when it is on, a right password makes no session; it starts a
  5-minute pending step (cookie ``shub_step``) and ``/login/code`` asks for the code.
* Single sign-on (S-OIDC-*) is off until OIDC_ISSUER, OIDC_CLIENT_ID and OIDC_REDIRECT_URL are set;
  while off its routes answer 404. Only the admin's hand bind (``/account/security``) links it.

* Not signed in: an HTML GET is sent to ``/login?next=...``; ``/api/*``, ``/export/*`` and
  every write get ``401``.
* Writes that carry the session cookie, and the sign-in forms, pass ``check_write``
  (S-CSRF-4, 1, 6, 2): same-origin forms pass, other sites get ``403``.
* Client address and "local" come from the socket peer and ``TRUSTED_PROXIES`` only (S-NET-*).
  uvicorn runs with ``proxy_headers=False`` (cli.py), so the peer is the real one. A forwarding
  header from an untrusted peer (cloudflared on the same host) means "not local".

The account logic is in ``shoppinghub/auth.py``.
"""

from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from ..aon_signin import OIDC_STATE_TTL, SECOND_STEP_TTL, SESSION_MAX_AGE, Proxies, hash_token, session_cookie
from ..auth import BLOCKED, OK, STEP, Auth
from ..config import get_settings
from ..aon_signin.one_account import BLOCKED as S_BLOCKED, BUSY, DONE, ENDED, LINKED, STEP as S_STEP

log = logging.getLogger("shoppinghub.auth")

COOKIE = "shub_session"
STEP_COOKIE = "shub_step"    # pending second step (S-2FA-5), 5 minutes
OIDC_COOKIE = "shub_oidc"    # single sign-on browser binding (S-OIDC-3), 10 minutes
SECURITY_PAGE = "/account/security"
OPEN_PATHS = frozenset({"/login", "/login/code", "/setup", "/logout", "/healthz",
                        "/auth/oidc/start", "/auth/oidc/callback"})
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
        if get_settings().shoppinghub_trust_proxy:
            log.warning("SHOPPINGHUB_TRUST_PROXY is no longer used; list your reverse proxy "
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


def start_session(request: Request, user_id: int, target: str, method: str = "password"):
    """End any old session (S-SESS-5), make a new one and redirect. With the second step on and no
    backup codes left, send the user to make a new set (S-2FA-4)."""
    auth.end_session(request.cookies.get(COOKIE))
    if auth.security.is_on() and auth.security.backup_left() == 0:
        target = SECURITY_PAGE + "?msg=" + quote("You have no backup codes left. Make a new set below.")
    resp = RedirectResponse(target, status_code=303)
    set_session(resp, request, auth.start_session(user_id, method))
    return resp


def password_session(request: Request) -> bool:
    """True when this browser session was made by a password sign-in (only that may link SSO, S-OIDC-8)."""
    user = getattr(request.state, "user", None)
    return bool(user) and user.get("method", "password") == "password"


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
    ctx.setdefault("sso", auth.sso.enabled)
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
    return _page(request, "login", "Sign in", next=safe_next(next), error=_msg(request))


@router.post("/login", response_class=HTMLResponse)
def login(request: Request, username: str = Form(""), password: str = Form(""),
          next: str = Form("/")):
    if auth.ensure_setup():
        return RedirectResponse("/setup", status_code=303)
    client, _ = client_of(request)
    result, user_id, attempt = auth.check_login(client, username, password)
    if result == STEP:  # S-2FA-5: no session until the code is right
        auth.end_session(request.cookies.get(COOKIE))
        begun = auth.two.begin_step(client, counted=True)
        if begun.result == BUSY:  # too many second steps are waiting: no session, no token
            attempt.give_back()
            return _page(request, "login", "Sign in", 503, next=safe_next(next), username=username,
                         error=begun.message)
        return _step_redirect(request, begun.token, safe_next(next))
    if result != OK:
        # S-RATE-3: the same answer whether or not the username exists.
        if result == BLOCKED:
            return _page(request, "login", "Sign in", 429, next=safe_next(next), username=username,
                         error="Too many tries. Wait 15 minutes.")
        return _page(request, "login", "Sign in", 401, next=safe_next(next), username=username,
                     error="Wrong username or password.")
    return start_session(request, user_id, safe_next(next))


def _msg(request: Request) -> str | None:
    return (request.query_params.get("msg") or "")[:200] or None


def _clear(request: Request, resp, name: str):
    resp.set_cookie(**session_cookie(name, "", _is_https(request), 0))
    return resp


def _step_redirect(request: Request, token: str, target: str = "/"):
    resp = RedirectResponse("/login/code?next=" + quote(target, safe=""), status_code=303)
    resp.set_cookie(**session_cookie(STEP_COOKIE, token, _is_https(request), SECOND_STEP_TTL))
    return resp


def _first_id() -> int:
    from ..auth import ensure_first_account
    from ..db.session import session_scope

    with session_scope() as s:
        return ensure_first_account(s).id


# ------------------------------------------------------------------ second step (S-2FA-5)


@router.get("/login/code", response_class=HTMLResponse)
def code_page(request: Request, next: str = "/"):
    if not auth.two.steps.peek(request.cookies.get(STEP_COOKIE) or ""):
        return _clear(request, RedirectResponse("/login", status_code=303), STEP_COOKIE)
    return _page(request, "code", "Second step", next=safe_next(next))


@router.post("/login/code", response_class=HTMLResponse)
def code_submit(request: Request, code: str = Form(""), cancel: str = Form(""), next: str = Form("/")):
    token = request.cookies.get(STEP_COOKIE) or ""
    if cancel:
        auth.two.cancel_step(token)
        return _clear(request, RedirectResponse("/login", status_code=303), STEP_COOKIE)
    out = auth.two.finish_step(client_of(request)[0], token, code)
    if out.result == DONE:
        return _clear(request, start_session(request, _first_id(), safe_next(next), out.via), STEP_COOKIE)
    if out.result == ENDED:
        return _clear(request, RedirectResponse("/login?msg=" + quote(out.message), status_code=303),
                      STEP_COOKIE)
    return _page(request, "code", "Second step", 429 if out.result == S_BLOCKED else 401,
                 next=safe_next(next), error=out.message)


# ------------------------------------------------------------------ single sign-on (S-OIDC-*)


def sso_on() -> None:
    """Every SSO route answers 404 while single sign-on is off."""
    if not auth.sso.enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND)


def _sso_redirect(request: Request, start):
    resp = RedirectResponse(start.url, status_code=302)
    resp.set_cookie(**session_cookie(OIDC_COOKIE, start.binding, _is_https(request), OIDC_STATE_TTL))
    return resp


@router.get("/auth/oidc/start")
def oidc_start(request: Request):
    sso_on()
    out, start = auth.two.sso_start(client_of(request)[0])
    if start is None:
        return RedirectResponse("/login?msg=" + quote(out.message), status_code=303)
    return _sso_redirect(request, start)


@router.get("/auth/oidc/link")
def oidc_link(request: Request):
    sso_on()
    if not password_session(request):
        return RedirectResponse(SECURITY_PAGE + "?msg=" + quote("Sign in with your password to link single sign-on."),
                                status_code=303)
    out, start = auth.two.link_start(client_of(request)[0], hash_token(request.cookies.get(COOKIE) or ""))
    if start is None:
        return RedirectResponse(SECURITY_PAGE + "?msg=" + quote(out.message), status_code=303)
    return _sso_redirect(request, start)


@router.get("/auth/oidc/callback")
def oidc_callback(request: Request):
    sso_on()
    user = getattr(request.state, "user", None)
    out = auth.two.sso_finish(client_of(request)[0], dict(request.query_params),
                              request.cookies.get(OIDC_COOKIE) or "",
                              user["username"] if user else None, password_session(request))
    if out.result == LINKED:
        resp = RedirectResponse(SECURITY_PAGE + "?msg=" + quote("Single sign-on is linked to this account."),
                                status_code=303)
    elif out.result == DONE:
        resp = start_session(request, _first_id(), "/", "sso")
    elif out.result == S_STEP:
        auth.end_session(request.cookies.get(COOKIE))
        resp = _step_redirect(request, out.token)
        resp.set_cookie(**session_cookie(COOKIE, "", _is_https(request), 0))
    else:
        where = SECURITY_PAGE if user else "/login"
        resp = RedirectResponse(where + "?msg=" + quote(out.message), status_code=303)
    return _clear(request, resp, OIDC_COOKIE)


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
    return start_session(request, user_id, "/")


@router.post("/logout")
def logout(request: Request):
    user = getattr(request.state, "user", None)
    auth.end_session(request.cookies.get(COOKIE))
    if user:
        log.info("Sign-out: user=%r client=%s", user["username"], client_of(request)[0])
    resp = RedirectResponse("/login", status_code=303)
    clear_session(resp, request)
    return resp

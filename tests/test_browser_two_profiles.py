"""Two browsers in one thread: a shop's own, and that of a forwarding agent.

Found in a night's crawl: Taobao, Tmall and 1688 fell back to their own browser for one product, and from then on
every call to the agent failed with "using Playwright Sync API inside the asyncio loop". Playwright runs once per
thread, so both browsers have to share it.

The fake below refuses a second start like Playwright does. Set REAL_BROWSER=1 to use the real one.
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from shoppinghub.util.browser import BrowserSession, BrowserUnavailable  # noqa: E402

FAILS: list[str] = []


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


class Context:
    def add_init_script(self, script): pass
    def route(self, pattern, handler): pass
    def close(self): pass


class Playwright:
    running: set[int] = set()
    error: str | None = None

    def start(self):
        self.thread = threading.get_ident()
        if self.thread in self.running:
            raise RuntimeError("It looks like you are using Playwright Sync API inside the asyncio loop.")
        self.running.add(self.thread)
        self.chromium = self
        return self

    def launch_persistent_context(self, **kwargs):
        if Playwright.error:
            raise RuntimeError(Playwright.error)
        return Context()

    def stop(self):
        self.running.discard(self.thread)


def session(name: str) -> BrowserSession:
    return BrowserSession(headless=True, profile_dir=str(Path(tempfile.mkdtemp(prefix="shoppinghub_bt_")) / name))


def outcome(fn) -> str:
    try:
        fn()
        return "ok"
    except Exception as e:
        return f"{type(e).__name__}: {str(e).strip()[:80]}"


def open_and_close(name: str = "x") -> None:
    with session(name):
        pass


def test_two_at_once() -> None:
    print("\nan agent's browser while the shop's is open")
    shop = session("shop").start()
    check("it opens", outcome(lambda: open_and_close("agent")), "ok")
    check("and again", outcome(lambda: open_and_close("agent")), "ok")
    check("the shop's still works", outcome(lambda: _use(shop)), "ok")
    other = []
    t = threading.Thread(target=lambda: other.append(outcome(open_and_close)))
    t.start(), t.join()
    check("another thread has its own", other, ["ok"])
    shop.close()
    shop.close()
    check("closing twice does no harm", outcome(open_and_close), "ok")


def _use(s: BrowserSession) -> None:
    if os.environ.get("REAL_BROWSER"):
        with s.page() as pg:
            pg.goto("data:text/html,<h1>here</h1>")
            assert pg.inner_text("h1") == "here"


def test_failed_start() -> None:
    print("\na browser that does not start")
    for error, kind in (("Executable doesn't exist at /x", "BrowserUnavailable"), ("profile is in use", "RuntimeError")):
        Playwright.error = error
        check(f"{error}: it is reported", outcome(open_and_close).split(":")[0], kind)
        Playwright.error = None
        check("the next one in this thread starts", outcome(open_and_close), "ok")
    check("nothing is left running", Playwright.running, set())


def main() -> int:
    if os.environ.get("REAL_BROWSER"):
        test_two_at_once()
    else:
        import playwright.sync_api as api

        real, api.sync_playwright = api.sync_playwright, Playwright
        try:
            for test in (test_two_at_once, test_failed_start):
                Playwright.running.clear()
                test()
        finally:
            api.sync_playwright = real
    print("\n" + "=" * 62)
    print(f"{len(FAILS)} FAILURES" if FAILS else "two browser profiles OK")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())

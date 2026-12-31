"""Alibaba: a script-rendered search page is reported as blocked, not as a parser failure."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_alibaba_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

from shoppinghub.scrapers.alibaba import AlibabaAdapter  # noqa: E402
from shoppinghub.util.http import Response  # noqa: E402

# What the site served on 2026-12-21: no result cards, only the script that fills them in.
SHELL = ('<!doctype html><script>window.__icbu_search_intention_id = "abc";</script>'
         "<html><head><script>window.__proSearchAllSse = '';</script></head></html>")


class FakeFetcher:
    def __init__(self, text):
        self.text = text

    def get(self, url, **kwargs):
        return Response(url=url, status=200, text=self.text)

    def close(self):
        pass


def test_shell_page_is_blocked_not_a_parser_failure():
    adapter = AlibabaAdapter()
    adapter._fetcher = FakeFetcher(SHELL)
    assert list(adapter.search("usb hub", max_pages=1)) == []
    assert adapter.problem is not None and adapter.problem[0] == "blocked"


def test_plain_empty_page_stays_a_plain_failure():
    adapter = AlibabaAdapter()
    adapter._fetcher = FakeFetcher("<html><body>nothing</body></html>")
    assert list(adapter.search("usb hub", max_pages=1)) == []
    assert adapter.problem is None

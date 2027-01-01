"""One watch can have several reasons to alert, and each one is looked at every time.

A restock or a new site used to end the check of that watch there and then, with the
price noted as seen. When the same check also brought the price under the target, the
target alert never came.
"""

from __future__ import annotations

from watch_helpers import (
    Webhook, add_offer, add_product, add_watch, check, finish, set_offer, site_id,
)

from shoppinghub.db.session import init_db, session_scope
from shoppinghub.pipeline.watch import check_watches


def run_check() -> int:
    with session_scope() as s:
        return len(check_watches(s))


def main() -> int:
    init_db()
    hook = Webhook()

    print("back in stock and under the target in one check")
    pid = add_product("restock", 20.0, in_stock=False)
    add_watch(pid, target_usd=15.0, on_restock=True, last_in_stock=False, last_price_usd=20.0)
    set_offer(pid, price_usd=12.0, in_stock=True)
    check("two alerts", run_check(), 2)
    texts = hook.texts()
    check("one for the stock", sum("back in stock" in t for t in texts), 1)
    check("one for the target", sum("(target $15.00)" in t for t in texts), 1)
    check("nothing the next time", (run_check(), hook.texts()), (0, []))

    print("\na target hit on a watch that also looks at the stock")
    set_offer(pid, price_usd=30.0)
    run_check()
    set_offer(pid, price_usd=11.0)
    run_check()
    texts = hook.texts()
    check("is told as a price, not as a restock",
          [("back in stock" in t, "(target $15.00)" in t) for t in texts], [(False, True)])

    print("\na new site that is under the target")
    pid = add_product("newsite", 20.0)
    add_watch(pid, target_usd=15.0, on_new_site=True, last_price_usd=20.0,
              known_site_ids=[site_id("aliexpress")])
    add_offer(pid, 9.0, "dhgate")
    check("two alerts", run_check(), 2)
    texts = hook.texts()
    check("one for the site", sum("now available on DHgate" in t for t in texts), 1)
    check("one for the target", sum("(target $15.00)" in t for t in texts), 1)
    check("nothing the next time", (run_check(), hook.texts()), (0, []))

    print("\na new site and a restock")
    pid = add_product("both", 20.0, in_stock=False)
    add_watch(pid, on_restock=True, last_in_stock=False, on_new_site=True,
              last_price_usd=20.0, known_site_ids=[site_id("aliexpress")])
    add_offer(pid, 19.0, "dhgate")
    check("two alerts", run_check(), 2)
    check("nothing the next time", run_check(), 0)
    return finish("watch reasons")


if __name__ == "__main__":
    raise SystemExit(main())

"""A price drop found by the scheduled price refresh alerts at once.

Only the full crawl checked the watches, so a drop found by the refresh, which runs
every 6 hours, was reported after the next crawl: up to a day later.
"""

from __future__ import annotations

from watch_helpers import Webhook, add_product, add_watch, check, finish, set_offer

from shoppinghub import scheduler
from shoppinghub.db.session import init_db


def main() -> int:
    init_db()
    hook = Webhook()
    pid = add_product("refreshed", 20.0)
    add_watch(pid, target_usd=15.0, last_price_usd=20.0)

    def refresh(**_):
        set_offer(pid, price_usd=12.0)
        return "1 updated"

    scheduler.refresh_prices = refresh
    scheduler.job_refresh_prices()
    texts = hook.texts()
    check("a drop found by the refresh alerts in the same job", len(texts), 1)
    check("with the new price", bool(texts) and "$12.00" in texts[0])
    scheduler.job_refresh_prices()
    check("and only once", hook.texts(), [])
    return finish("refresh and watches")


if __name__ == "__main__":
    raise SystemExit(main())

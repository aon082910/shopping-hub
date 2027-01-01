"""An alert whose webhook fails is kept and sent again until it arrives.

The price was noted as seen before the webhook was called, so one failed call lost the
alert for good: the next check saw a price that was already under the target.
"""

from __future__ import annotations

import sqlite3
import threading

from watch_helpers import (
    _TMP, Webhook, add_offer, add_product, add_watch, check, finish, set_offer, site_id,
)

from shoppinghub.db.models import Watch
from shoppinghub.db.session import init_db, session_scope
from shoppinghub.pipeline.watch import check_watches


def run_check(notify: bool = True) -> int:
    with session_scope() as s:
        return len(check_watches(s, notify=notify))


def count(wid: int) -> int:
    with session_scope() as s:
        return s.get(Watch, wid).trigger_count


def delete(wid: int) -> None:
    with session_scope() as s:
        s.delete(s.get(Watch, wid))


def main() -> int:
    init_db()
    hook = Webhook()

    print("a price alert while the webhook is down")
    pid = add_product("target", 12.0)
    wid = add_watch(pid, target_usd=15.0, last_price_usd=20.0)
    hook.up = False
    run_check()
    run_check()
    check("is tried at every check", hook.tries, 2)
    hook.up = True
    check("a retry is not a new hit", run_check(), 0)
    texts = hook.texts()
    check("arrives when the webhook is back", len(texts), 1)
    check("says that it is late", bool(texts) and "$12.00" in texts[0] and "delayed" in texts[0])
    run_check()
    check("and arrives once", hook.texts(), [])
    check("counts as one alert", count(wid), 1)

    print("\nthe price went up again before the webhook came back")
    set_offer(pid, price_usd=30.0)
    run_check()
    hook.up = False
    set_offer(pid, price_usd=11.0)
    run_check()
    set_offer(pid, price_usd=30.0)
    run_check()
    hook.up = True
    run_check()
    texts = hook.texts()
    check("the missed drop is still told", ["$11.00" in t and "delayed" in t for t in texts], [True])

    print("\na newer drop takes the place of the one that waits")
    hook.up = False
    for price in (10.0, 30.0, 9.0):
        set_offer(pid, price_usd=price)
        run_check()
    hook.up = True
    run_check()
    check("one message, the newest", ["$9.00" in t for t in hook.texts()], [True])

    print("\na listing that is gone")
    hook.up = False
    set_offer(pid, price_usd=30.0)
    run_check()
    set_offer(pid, price_usd=8.0)
    run_check()
    set_offer(pid, is_active=False)
    hook.up = True
    run_check()
    check("the alert that waits still goes out", len(hook.texts()), 1)
    delete(wid)

    print("\nrestock and new site")
    pid = add_product("reasons", 20.0, in_stock=False)
    wid = add_watch(pid, on_restock=True, last_in_stock=False, on_new_site=True,
                    last_price_usd=20.0, known_site_ids=[site_id("aliexpress")])
    hook.up = False
    add_offer(pid, 19.0, "dhgate")
    run_check()
    add_offer(pid, 18.0, "banggood")
    run_check()
    hook.up = True
    run_check()
    texts = hook.texts()
    check("the restock arrives", sum("back in stock" in t for t in texts), 1)
    new = [t for t in texts if "now available on" in t]
    check("the sites that came meanwhile are in one message",
          ["DHgate" in t and "Banggood" in t for t in new], [True])
    delete(wid)

    print("\nwatches that do not send")
    pid = add_product("quiet", 12.0)
    wid = add_watch(pid, target_usd=15.0, last_price_usd=20.0, notify_url=None)
    hook.tries = 0
    run_check()
    run_check()
    with session_scope() as s:
        w = s.get(Watch, wid)
        check("without an address nothing waits", not w.pending_alerts)
        w.notify_url = "https://hook.example.test/quiet"
        w.last_price_usd = 20.0
    run_check(notify=False)
    run_check()
    check("nothing is sent or kept with notify off", hook.tries, 0)
    delete(wid)

    print("\nwhile the webhook is called")
    pid = add_product("locks", 12.0)
    wid = add_watch(pid, target_usd=15.0, last_price_usd=20.0)
    seen = []

    def other_writer():
        con = sqlite3.connect(str(_TMP / "t.db"), timeout=0.2)
        try:
            seen.append(con.execute("SELECT last_price_usd FROM watches WHERE id = ?", (wid,)).fetchone()[0])
            con.execute("UPDATE watches SET label = 'x' WHERE id = ?", (wid,))
            con.commit()
            seen.append("wrote")
        except sqlite3.OperationalError as e:
            seen.append(str(e))
        finally:
            con.close()

    hook.during = other_writer
    run_check()
    check("the check is saved and the database is free", seen, [12.0, "wrote"])
    hook.during = lambda: None
    hook.texts()

    print("\ndeleted while the webhook is called")
    set_offer(pid, price_usd=30.0)
    run_check()
    set_offer(pid, price_usd=12.0)

    def remove():
        hook.during = lambda: None
        delete(wid)

    hook.during = remove
    run_check()
    check("the check goes on", len(hook.texts()), 1)

    print("\ntwo checks at once")
    pid = add_product("twice", 12.0)
    wid = add_watch(pid, target_usd=15.0, last_price_usd=20.0)
    other = threading.Thread(target=run_check)

    def start_other():
        hook.during = lambda: None
        other.start()
        other.join(1.0)

    hook.during = start_other
    run_check()
    other.join()
    check("one message", len(hook.texts()), 1)
    return finish("watch retry")


if __name__ == "__main__":
    raise SystemExit(main())

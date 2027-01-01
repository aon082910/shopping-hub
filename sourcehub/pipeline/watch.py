"""Price watches and notification delivery.

Checking is cheap (the price rollups are already denormalized on the product), so
this runs after every crawl rather than on its own schedule -- a watch that fires
six hours late on a listing that sold out is worthless.

Two deliberate choices:

* **Watches target products, not offers.** Sellers delist and relist constantly;
  a watch pinned to an offer id would silently stop firing.
* **Re-arming.** A watch that stays triggered would notify on every single crawl
  for as long as the price stayed low. It only fires again after the price has
  risen back above the target, so you get one alert per genuine drop.

An alert for a webhook is saved with the watch before it is sent, and stays there until
the webhook accepts it: every check tries again. One alert per reason waits, the newest.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
from dataclasses import dataclass, field, replace
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..db.models import CanonicalProduct, Offer, Site, Watch

log = logging.getLogger(__name__)

# One check at a time: a crawl, a price refresh and a feed import can end together, and
# two checks would both send the same alert.
_checking = threading.Lock()


@dataclass
class Trigger:
    watch: Watch
    product: CanonicalProduct
    price: float
    previous: Optional[float]
    site: str
    # Populated only for an on_new_site trigger: the site(s) that were not
    # selling this product as of the watch's last check.
    new_sites: list[str] = field(default_factory=list)
    # "new_site", "restock" or "target". Empty for a test notification, which has no
    # reason of its own and is worded by what the watch is set to.
    reason: str = ""

    @property
    def drop(self) -> Optional[float]:
        if self.previous is None:
            return None
        return round(self.previous - self.price, 2)


def current_price(session: Session, watch: Watch) -> tuple[Optional[float], str]:
    """Best price for a watch, honouring its direct-only and landed settings."""
    stmt = (
        select(Offer, Site.name)
        .join(Site, Site.id == Offer.site_id)
        .where(Offer.canonical_id == watch.canonical_id, Offer.is_active.is_(True))
    )
    if watch.direct_only:
        stmt = stmt.where(Site.needs_agent.is_(False))

    best_price, best_site = None, ""
    for offer, site_name in session.execute(stmt).all():
        value = offer.landed_cost_usd if watch.use_landed else offer.price_usd
        if value is None or value <= 0:
            continue
        if best_price is None or value < best_price:
            best_price, best_site = value, site_name
    return best_price, best_site


def check_watches(session: Session, notify: bool = True) -> list[Trigger]:
    """Evaluate every enabled watch. Returns the ones that fired.

    Commits ``session`` before it calls a webhook, so no write lock is held meanwhile.
    With ``notify`` off nothing is sent, and what fires is not kept for later either.
    """
    with _checking:
        now = dt.datetime.now(dt.timezone.utc)
        triggers = _evaluate(session, now, notify)
        if notify:
            session.commit()
            for trigger in triggers:
                if not trigger.watch.notify_url:
                    deliver(trigger)
            _send_pending(session, now)
    return triggers


def _evaluate(session: Session, now: dt.datetime, keep: bool) -> list[Trigger]:
    """The watches that fire now. ``keep`` saves their alerts for the webhook."""
    triggers: list[Trigger] = []

    for watch in session.scalars(select(Watch).where(Watch.enabled.is_(True))).all():
        price, site = current_price(session, watch)
        if price is None:
            continue

        product = session.get(CanonicalProduct, watch.canonical_id)
        if product is None:
            continue

        previous = watch.last_price_usd
        if watch.baseline_usd is None:
            watch.baseline_usd = price

        target = watch.target_usd
        below = target is not None and price <= target
        # Re-arm rule: only fire on a fresh crossing, not on every crawl while the
        # price happens to sit below the target.
        was_below = previous is not None and target is not None and previous <= target

        # Every reason is looked at every time: the price counts as seen below, so a
        # target that is not looked at now would never be reported.
        fired: list[Trigger] = []

        # --- new-site watch -------------------------------------------------
        # The cross-marketplace thesis this app exists for, as an alert: fire
        # when a site that was NOT already selling this product starts to.
        if watch.on_new_site:
            current_site_ids = set(
                session.scalars(
                    select(Offer.site_id).where(
                        Offer.canonical_id == watch.canonical_id,
                        Offer.is_active.is_(True),
                    )
                ).all()
            )
            known = set(watch.known_site_ids or [])
            new_ids = current_site_ids - known
            # `known` empty means this watch has never actually checked before --
            # every current site would look "new" and the very first check would
            # spuriously fire for a product that has looked exactly like this
            # since the watch was created. Just seed the baseline instead.
            if known and new_ids:
                new_site_names = [
                    s.name for s in session.scalars(
                        select(Site).where(Site.id.in_(new_ids))
                    ).all()
                ]
                fired.append(Trigger(watch, product, price, previous, site,
                                     new_sites=new_site_names, reason="new_site"))
            watch.known_site_ids = sorted(current_site_ids)

        # --- restock watch -------------------------------------------------
        if watch.on_restock:
            in_stock = any(
                o.in_stock for o in session.scalars(
                    select(Offer).where(
                        Offer.canonical_id == watch.canonical_id,
                        Offer.is_active.is_(True),
                    )
                ).all()
            )
            came_back = in_stock and watch.last_in_stock is False
            watch.last_in_stock = in_stock
            if came_back:
                fired.append(Trigger(watch, product, price, previous, site, reason="restock"))

        # --- price target ----------------------------------------------------
        if below and not was_below:
            fired.append(Trigger(watch, product, price, previous, site, reason="target"))

        watch.last_price_usd = price
        if fired:
            watch.last_triggered_at = now
            watch.trigger_count += len(fired)
            triggers.extend(fired)
        if keep and fired and watch.notify_url:
            waiting = dict(watch.pending_alerts or {})
            for trigger in fired:
                _keep(waiting, trigger, now)
            watch.pending_alerts = waiting

    return triggers


def _keep(waiting: dict, trigger: Trigger, now: dt.datetime) -> None:
    """Add a trigger to the alerts that wait, in place of an older one for that reason."""
    older = waiting.get(trigger.reason)
    if older and trigger.new_sites:
        # The sites of the older message are not news to the next check any more.
        names = older["body"]["new_sites"]
        trigger = replace(
            trigger, new_sites=names + [n for n in trigger.new_sites if n not in names]
        )
    waiting[trigger.reason] = {"since": now.isoformat(), "body": _body(trigger)}


def _send_pending(session: Session, now: dt.datetime) -> None:
    """Send the alerts that wait, those of earlier checks too, and drop what arrived."""
    rows = session.execute(
        select(Watch.id, Watch.notify_url, Watch.pending_alerts)
        .where(Watch.enabled.is_(True), Watch.notify_url.is_not(None))
    ).all()
    session.commit()
    for watch_id, url, waiting in rows:
        left = dict(waiting or {})
        for reason, alert in (waiting or {}).items():
            body = alert["body"]
            if alert["since"] != now.isoformat():
                since = f"{dt.datetime.fromisoformat(alert['since']):%Y-%m-%d %H:%M} UTC"
                body = {**body, "text": f"{body['text']} (delayed, this was at {since})"}
            if not _post(url, body):
                continue
            del left[reason]
            # Not through the object: the watch can be deleted while the webhook answers.
            session.execute(
                update(Watch).where(Watch.id == watch_id).values(pending_alerts=dict(left))
            )
            session.commit()


def _trigger_text(trigger: Trigger) -> str:
    """Human summary of what fired. target_usd is None for a restock or
    new-site watch, so the price-target phrasing can't be used unconditionally --
    that used to format ``None`` straight into the message and crash the delivery.
    """
    title = trigger.product.title_en[:90]
    if trigger.new_sites:
        return (
            f"{title} is now available on {', '.join(trigger.new_sites)} as well "
            f"-- best price ${trigger.price:.2f} on {trigger.site}"
        )
    if trigger.reason == "restock" or (not trigger.reason and trigger.watch.on_restock):
        return f"{title} is back in stock, ${trigger.price:.2f} on {trigger.site}"
    target = trigger.watch.target_usd
    target_note = f" (target ${target:.2f})" if target is not None else ""
    return f"{title} is ${trigger.price:.2f} on {trigger.site}{target_note}"


def deliver(trigger: Trigger) -> bool:
    """POST a webhook, if the watch has one. Slack/Discord/Teams all accept this."""
    url = trigger.watch.notify_url
    if not url:
        log.info("watch hit: %s at $%.2f on %s (no webhook configured)",
                 trigger.product.title_en[:60], trigger.price, trigger.site)
        return False
    return _post(url, _body(trigger))


def _body(trigger: Trigger) -> dict:
    return {
        "text": _trigger_text(trigger),
        "product": trigger.product.title_en,
        "slug": trigger.product.slug,
        "price_usd": trigger.price,
        "previous_usd": trigger.previous,
        "site": trigger.site,
        "target_usd": trigger.watch.target_usd,
        "new_sites": trigger.new_sites,
    }


def _post(url: str, body: dict) -> bool:
    try:
        import httpx

        httpx.post(url, json=body, timeout=15).raise_for_status()
        return True
    except Exception as e:
        # A dead webhook must not take the crawl down with it.
        log.warning("watch webhook failed (%s): %s", url[:60], e)
        return False

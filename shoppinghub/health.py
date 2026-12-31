"""Adapter health: notice when a site quietly stops returning listings.

A rotted selector does not raise. The crawl completes, reports success, and finds
nothing -- which is indistinguishable from "no results for that keyword" unless you
compare against what the site used to yield. That is the gap this closes: it reads
the ``crawl_runs`` ledger and compares each site's recent yield to its own history.

Statuses:

    ok        recent runs are finding listings
    degraded  yield has collapsed against this site's own baseline
    broken    recent runs found nothing at all, but this site used to work
    blocked   recent runs raised (anti-bot, login wall, network)
    idle      never crawled, or not crawled recently enough to judge
    new       has history but too little to compare against
    disabled  turned off in config.yaml -- old run history is not evidence of
              anything current, and is never going to be superseded by a
              fresh run to prove otherwise

A site that comes from Spider-Hub's feed never crawls, so its history here says nothing.
It has its own statuses: ``ok``, ``waiting`` (Spider-Hub has no saved run yet), ``failed``
(the feed could not be read, or not all of it saved) and ``not in feed`` (its tick for this
app is gone).

"broken" is deliberately distinguished from "idle": a site that has *never* worked
is a setup problem, while one that worked last week and yields zero today is a
regression, and they need different responses. "disabled" is deliberately
distinguished from both: a site turned off on purpose (see e.g. tomtop in
config.yaml) would otherwise show whatever its last run happened to record --
usually "blocked", forever, since a disabled site never gets a new run to
clear it -- which reads as an open problem needing attention when there is
none.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import load_crawl_config
from .db.models import CrawlRun, FeedSource, Offer, Site

RECENT_RUNS = 5
BASELINE_RUNS = 20
DEGRADED_RATIO = 0.35     # recent yield below this fraction of baseline = degraded
STALE_AFTER_DAYS = 3


@dataclass
class SiteHealth:
    site_key: str
    site_name: str
    status: str
    recent_runs: int
    recent_avg: float
    baseline_avg: float
    failures: int
    last_run: Optional[dt.datetime]
    active_offers: int
    detail: str = ""
    recipe_version: Optional[int] = None
    tier: str = ""
    healed: bool = False
    from_feed: bool = False
    also_crawled: str = ""    # the site here that is the same shop

    @property
    def needs_attention(self) -> bool:
        return self.status in ("broken", "drifted", "degraded", "blocked", "failed")


def _feed_health(session: Session, source: FeedSource, active: int) -> SiteHealth:
    from .pipeline.spider_feed import also_crawled

    if source.error:
        status, detail = "failed", source.error
    elif source.failed:
        status, detail = "failed", f"{source.failed} products could not be saved"
    elif not source.listed:
        status, detail = "not in feed", "the key may not read this site any more"
    elif source.saved is None:
        status, detail = "waiting", "no saved run in Spider-Hub yet"
    else:
        status = "ok"
        detail = f"from Spider-Hub, collected {dt.datetime.fromtimestamp(source.saved, dt.timezone.utc):%Y-%m-%d %H:%M}"
        if source.no_price:
            detail += f", {source.no_price} without a price"
        if source.waiting:
            detail += f", {source.waiting} wait"
    return SiteHealth(source.site_key, source.name, status, 0, 0.0, 0.0, 0, None, active, detail,
                      from_feed=True, also_crawled=also_crawled(session, source.url) or "")


def _avg(values: list[int]) -> float:
    return sum(values) / len(values) if values else 0.0


def adapter_health(session: Session) -> list[SiteHealth]:
    offer_counts = dict(
        session.execute(
            select(Offer.site_id, func.count(Offer.id))
            .where(Offer.is_active.is_(True))
            .group_by(Offer.site_id)
        ).all()
    )
    cfg = load_crawl_config()
    now = dt.datetime.now(dt.timezone.utc)
    out: list[SiteHealth] = []

    sites = session.scalars(select(Site).order_by(Site.name)).all()
    ids = {site.key: site.id for site in sites}
    feeds = session.scalars(select(FeedSource).order_by(FeedSource.name)).all()
    for source in feeds:
        out.append(_feed_health(session, source, int(offer_counts.get(ids.get(source.site_key), 0) or 0)))
    from_feed = {source.site_key for source in feeds}

    for site in sites:
        if site.key in from_feed:
            continue
        active = int(offer_counts.get(site.id, 0) or 0)
        if not cfg.site(site.key).get("enabled", True):
            out.append(SiteHealth(site.key, site.name, "disabled", 0, 0.0, 0.0, 0,
                                  None, active, "turned off in settings"))
            continue

        runs = session.scalars(
            select(CrawlRun)
            .where(CrawlRun.site_key == site.key, CrawlRun.finished_at.is_not(None))
            # id breaks ties: runs started in the same second would otherwise
            # come back in arbitrary order, making 'recent' nondeterministic.
            .order_by(CrawlRun.started_at.desc(), CrawlRun.id.desc())
            .limit(BASELINE_RUNS)
        ).all()

        if not runs:
            out.append(SiteHealth(site.key, site.name, "idle", 0, 0.0, 0.0, 0,
                                  None, active, "never crawled"))
            continue

        recent = runs[:RECENT_RUNS]
        baseline = runs[RECENT_RUNS:] or recent
        recent_avg = _avg([r.offers_seen or 0 for r in recent])
        baseline_avg = _avg([r.offers_seen or 0 for r in baseline])
        failures = sum(1 for r in recent if r.ok is False)
        last = runs[0]
        last_run = last.started_at

        age_days = (now - last_run).days if last_run else 999

        if failures >= max(2, len(recent) // 2):
            status = "blocked"
            detail = f"{failures}/{len(recent)} recent runs errored"
        elif recent_avg == 0 and baseline_avg > 0:
            # A zero yield with a recipe tier recorded is the rules not fitting any
            # more, not the site refusing us. Different fix, different status.
            status = "drifted" if last.tier else "broken"
            detail = (f"0 listings across {len(recent)} runs; "
                      f"used to average {baseline_avg:.0f}")
        elif recent_avg == 0:
            status = "idle" if active == 0 else "broken"
            detail = "no listings found, and no history to compare against"
        elif len(runs) <= RECENT_RUNS:
            status = "new"
            detail = (f"{len(runs)} run{'' if len(runs) == 1 else 's'} so far, "
                      f"about {recent_avg:.0f} listings each")
        elif baseline_avg > 0 and recent_avg < baseline_avg * DEGRADED_RATIO:
            status = "degraded"
            detail = (f"averaging {recent_avg:.0f} vs a baseline of "
                      f"{baseline_avg:.0f} ({recent_avg / baseline_avg:.0%})")
        elif age_days > STALE_AFTER_DAYS:
            status = "ok"
            detail = f"last crawled {age_days} days ago"
        else:
            status = "ok"
            detail = f"averaging {recent_avg:.0f} listings per run"

        if last.healed and recent_avg > 0 and status == "ok":
            status = "healed"
            detail = f"rules repaired to v{last.recipe_version or '?'}; {detail}"

        out.append(SiteHealth(site.key, site.name, status, len(recent), recent_avg,
                              baseline_avg, failures, last_run, active, detail,
                              last.recipe_version, last.tier or "", bool(last.healed)))
    return sorted(out, key=lambda r: r.site_name)


def health_summary(session: Session) -> dict:
    rows = adapter_health(session)
    return {
        "sites": rows,
        "attention": [r for r in rows if r.needs_attention],
        "counts": {
            s: sum(1 for r in rows if r.status == s)
            for s in ("ok", "healed", "degraded", "broken", "drifted", "blocked",
                      "idle", "new", "disabled", "waiting", "failed", "not in feed")
        },
    }

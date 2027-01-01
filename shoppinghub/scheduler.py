"""Background scheduler — this is what makes the catalog update itself.

Seven jobs, all cron expressions from ``config.yaml``:

    full_crawl      sweep every enabled site for every seed keyword; new listings
                    are ingested with images and translated automatically
    refresh_prices  re-price known listings without re-running discovery (cheap)
    spider_feed     read new runs from Spider-Hub, when its address and key are set
    fx_rates        refresh currency conversion
    rematch         retry matching on listings that never found a sibling, since a
                    product crawled today may be the missing match for one from
                    last week
    health_check    log loudly when an adapter stops yielding
    retention       back up the database, then reclaim what nothing references

Run in the foreground with ``python -m shoppinghub.cli schedule``. On Windows, wrap
that in Task Scheduler (or NSSM) to survive reboots; on Linux use a systemd unit.
"""

from __future__ import annotations

import logging
import signal
import time

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from .config import load_crawl_config
from .db.session import session_scope
from .pipeline.ingest import crawl_all, deactivate_stale, refresh_prices
from .util.money import refresh_fx_rates

log = logging.getLogger(__name__)


def _retire_after_days() -> int:
    """crawl.retire_after_days, where 0 is never. What is not a number of days is never too:
    an offer kept too long can still be retired tomorrow."""
    value = load_crawl_config().crawl("retire_after_days", 30)
    if value is True:  # "on" in YAML, which would count as 1 day
        return 30
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _check_watches() -> int:
    """Check the price watches right after prices changed, and say how many fired.

    Not on its own schedule: an alert that fires six hours late on a listing that has
    since sold out is worthless.
    """
    from .pipeline.watch import check_watches

    with session_scope() as session:
        triggers = check_watches(session)
    for t in triggers:
        log.info("WATCH HIT: %s at $%.2f on %s", t.product.title_en[:60], t.price, t.site)
    return len(triggers)


def job_full_crawl() -> None:
    log.info("scheduled: full crawl starting")
    results = crawl_all()
    for key, stats in results.items():
        log.info("  %s: %s", key, stats)
    # Read after the crawl, which takes hours: a change made meanwhile counts.
    days = _retire_after_days()
    removed = deactivate_stale(days=days, crawled=load_crawl_config()) if days else 0
    if not days:
        log.info("retiring is off (crawl.retire_after_days): old listings stay")

    fired = _check_watches()
    log.info("scheduled: full crawl done, %s stale listings retired, %s watches fired",
             removed, fired)


def job_refresh_prices() -> None:
    log.info("scheduled: price refresh starting")
    stats = refresh_prices(older_than_hours=6, limit=800)
    log.info("scheduled: price refresh done, %s", stats)
    log.info("scheduled: %s watches fired after the price refresh", _check_watches())


def job_spider_feed() -> None:
    from .pipeline.spider_feed import configured, import_feed

    if not configured():
        return
    result = import_feed()
    if result.error:
        log.error("scheduled: Spider-Hub: %s", result.error)
    if result.imported:
        log.info("scheduled: read from Spider-Hub: %s", ", ".join(result.imported))


def job_fx() -> None:
    with session_scope() as session:
        n = refresh_fx_rates(session)
    log.info("scheduled: %s FX rates refreshed", n)


def job_rematch() -> None:
    from .cli import cmd_rematch, cmd_split_models, cmd_split_placeholders

    class _Args:
        # More than comes in during a week, or the older listings never get their turn.
        limit = 15000
        dry_run = False

    log.info("scheduled: rematch starting")
    # First, or listings that were wrongly joined are not up for matching.
    cmd_split_placeholders(_Args())
    cmd_split_models(_Args())
    cmd_rematch(_Args())


def job_retention() -> None:
    """Back up, then reclaim what nothing references any more.

    Scheduled rather than left to the CLI on purpose: on Unraid nobody opens a
    shell in the container, so a retention pass that has to be run by hand is a
    retention pass that never runs, and the array fills up quietly instead.
    """
    from .pipeline.retention import RetentionPolicy, human_bytes, run_retention

    pol = RetentionPolicy.from_config()
    report = run_retention(pol)
    log.info(
        "scheduled: retention done -- %s price points, %s image records, "
        "%s files (%s), VACUUM reclaimed %s%s",
        report.history_rows, report.media_rows, report.media_files,
        human_bytes(report.media_bytes), human_bytes(report.vacuum_bytes),
        f", backup {report.backup}" if report.backup else "",
    )
    for err in report.errors:
        log.error("retention: %s", err)


def job_health_check() -> None:
    """Log loudly when a site stops yielding, so a rotted selector is noticed."""
    from .health import health_summary

    with session_scope() as session:
        summary = health_summary(session)
    for row in summary["attention"]:
        log.error("ADAPTER %s: %s -- %s", row.status.upper(), row.site_name, row.detail)
    if not summary["attention"]:
        log.info("adapter health: all %s sites ok", len(summary["sites"]))


def build_scheduler() -> BackgroundScheduler:
    cfg = load_crawl_config().schedule
    sched = BackgroundScheduler(
        job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 3600}
    )

    jobs = [
        ("full_crawl", cfg.get("full_crawl", "0 3 * * *"), job_full_crawl),
        ("refresh_prices", cfg.get("refresh_prices", "0 */6 * * *"), job_refresh_prices),
        ("spider_feed", cfg.get("spider_feed", "20 * * * *"), job_spider_feed),
        ("fx_rates", cfg.get("fx_rates", "30 2 * * *"), job_fx),
        ("rematch", cfg.get("rematch", "0 5 * * 0"), job_rematch),
        ("health_check", cfg.get("health_check", "0 7 * * *"), job_health_check),
        ("retention", cfg.get("retention", "0 4 * * 0"), job_retention),
    ]
    for name, expr, fn in jobs:
        try:
            sched.add_job(fn, CronTrigger.from_crontab(expr), id=name, name=name)
            log.info("scheduled %-16s %s", name, expr)
        except Exception as e:
            log.error("bad cron expression for %s (%r): %s", name, expr, e)
    return sched


def run_scheduler() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)-28s %(message)s",
    )
    sched = build_scheduler()
    sched.start()

    stopping = {"flag": False}

    def _stop(signum, frame):
        stopping["flag"] = True

    signal.signal(signal.SIGINT, _stop)
    try:
        signal.signal(signal.SIGTERM, _stop)
    except (AttributeError, ValueError):
        pass  # not available on all Windows configurations

    print("Scheduler running. Ctrl-C to stop.")
    for job in sched.get_jobs():
        print(f"  {job.name:<16} next run: {job.next_run_time}")

    try:
        while not stopping["flag"]:
            time.sleep(1)
    finally:
        sched.shutdown(wait=False)
        print("Scheduler stopped.")


if __name__ == "__main__":
    run_scheduler()

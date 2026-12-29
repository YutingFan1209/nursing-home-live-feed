"""
pipeline/source_health.py

Flags sources that have gone quiet. Every past outage in this pipeline was
silent -- RSS feeds failing SSL and returning "0 entries" for months, CHOW's
90-day filter matching nothing for the pipeline's whole life, UCC dedup
dropping filings as "duplicates" -- so the run logged success each time.
This compares each active source's last stored article against how often it
normally produces one and logs a warning at the end of every run.

CHOW (quarterly file) and UCC (run by hand, per state) aren't checked: long
gaps are normal for both.

    venv/bin/python3 -m pipeline.source_health
"""
import logging
from datetime import datetime, timezone

from scraper.sources import get_active_sources
from pipeline.run_health import health

logger = logging.getLogger(__name__)

# Days without a new stored article before a source counts as quiet. Only
# acquisition-related items are stored, so keep this loose for trade press.
MAX_QUIET_DAYS = {"rss": 14, "edgar": 30}
# Real-estate-wide sites where few items are about care homes: 19 quiet days
# on a working REBusinessOnline feed was normal (2026-12-29)
QUIET_DAYS_BY_SITE = {"rebusinessonline.com": 45}


def _quiet_limit(url: str, source_type: str) -> int:
    return next((d for site, d in QUIET_DAYS_BY_SITE.items() if site in url), MAX_QUIET_DAYS[source_type])


def check_source_health(conn, now: datetime = None) -> list[str]:
    now = now or datetime.now(timezone.utc)
    active = {s.url for s in get_active_sources() if s.source_type in MAX_QUIET_DAYS}
    with conn.cursor() as cur:
        cur.execute("""
            SELECT s.name, s.url, s.source_type, MAX(a.created_at)
            FROM sources s LEFT JOIN articles a ON a.source_id = s.id
            WHERE s.source_type = ANY(%s)
            GROUP BY s.id
        """, (list(MAX_QUIET_DAYS),))
        rows = cur.fetchall()

    warnings = []
    for name, url, source_type, last_article in rows:
        # Gmail alerts are stored as an rss source but aren't in ALL_SOURCES
        if url not in active and not url.startswith("gmail://"):
            continue
        if last_article is None:
            warnings.append(f"{name}: has never stored an article")
            continue
        quiet_days = (now - last_article).days
        if quiet_days > _quiet_limit(url, source_type):
            warnings.append(f"{name}: no new article in {quiet_days} days (last {last_article:%Y-%m-%d})")
    return warnings


def check_bankruptcy_capture(path=None, now: datetime = None) -> list[str]:
    """The daily court RSS job (launchd com.nursinghome.bankruptcy). Each feed
    shows one day, so a missed day is lost: warn after 2 days."""
    import json
    from pathlib import Path
    now = now or datetime.now(timezone.utc)
    path = Path(path or Path(__file__).resolve().parent.parent / "data" / "bankruptcy" / "last_capture.json")
    if not path.exists():
        return ["Bankruptcy court RSS: never captured (is the launchd job loaded?)"]
    last = json.loads(path.read_text())
    days = (now - datetime.fromisoformat(last["at"])).days
    out = []
    if days >= 2:
        out.append(f"Bankruptcy court RSS: last capture {days} days ago, entries from the missed days are lost")
    if len(last.get("courts_failed") or {}) > 10:
        out.append(f"Bankruptcy court RSS: {len(last['courts_failed'])} courts failed in the last capture")
    return out


def check_nppes_weeks() -> list[str]:
    """CMS's page has only the current week's NPI file: a week no run read is lost."""
    from scraper.nppes_npi import missed_weeks
    gaps = missed_weeks()
    return [f"NPPES weekly NPI file: weeks never read ({', '.join(gaps)}); new operator NPIs from them are missed"] if gaps else []


def log_source_health(conn) -> None:
    try:
        warnings = check_source_health(conn) + check_bankruptcy_capture() + check_nppes_weeks()
    except Exception as e:
        logger.warning(f"Source health check failed: {e}")
        return
    for w in warnings:
        logger.warning(f"SOURCE HEALTH: {w}")
        # A source that has never stored anything may just never match the
        # acquisition keywords (McKnight's); one that stopped is broken.
        if "has never stored" in w:
            health.note(w)
        else:
            health.source_failed("Source went quiet", w)
    if not warnings:
        logger.info("Source health: all checked sources producing articles")


if __name__ == "__main__":
    import psycopg2
    from config import get_config

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    log_source_health(psycopg2.connect(get_config().database_url))

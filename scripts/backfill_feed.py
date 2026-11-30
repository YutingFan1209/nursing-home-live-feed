"""
Backfill a news source from its WordPress feed's older pages.

The daily run only sees a feed's latest items (and drops anything older than
max_article_age_days). This pages back through `<feed>?paged=N` to a cutoff
date and sends each article not yet stored through the normal pipeline
(fetch, Claude extraction, grounding, same-sale check). News cards still wait
for the person's approval at deploy.

    # list what would be read, spend nothing
    venv/bin/python3 scripts/backfill_feed.py "Hospice News" https://hospicenews.com/category/ma/feed/ --since 2025-11-30
    venv/bin/python3 scripts/backfill_feed.py "Hospice News" https://hospicenews.com/category/ma/feed/ --since 2025-11-30 --yes

First used 2026-11-30: Hospice News M&A section, 12 months (60 items).
"""
import argparse
import html
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import feedparser
import psycopg2

import main
from config import get_config
from pipeline.same_sale import resolve_new_deals
from scraper.rss import _http_get, _is_acquisition_related, _parse_date, _strip_tags

COST_PER_ARTICLE = 0.03   # rough estimate: extraction + second read per article (judge at deploy is extra)


def feed_items(feed_url: str, since: datetime, max_pages: int = 40) -> list[dict]:
    items = []
    for page in range(1, max_pages + 1):
        resp = _http_get(f"{feed_url}?paged={page}", timeout=30)
        if resp.status_code != 200:
            break
        entries = feedparser.parse(resp.content).entries
        if not entries:
            break
        for e in entries:
            when = _parse_date(e)
            if when and when < since:
                return items
            # the daily run's deal-word filter (scraper.rss.fetch_feed)
            if not _is_acquisition_related(_strip_tags(e.get("title", "")) + " " + _strip_tags(e.get("summary", ""))):
                continue
            items.append({"url": e.get("link", "").strip(), "title": html.unescape(e.get("title", "")).strip(),
                          "published_at": when, "raw_text": None})
        time.sleep(2)   # polite: one page every 2 s
    return items


def main_() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("source_name")
    p.add_argument("feed_url")
    p.add_argument("--since", required=True, help="YYYY-MM-DD")
    p.add_argument("--yes", action="store_true")
    a = p.parse_args()
    since = datetime.fromisoformat(a.since).replace(tzinfo=timezone.utc)
    conn = psycopg2.connect(get_config().database_url)
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM sources WHERE name = %s", (a.source_name,))
        row = cur.fetchone()
    if not row:
        sys.exit(f"no source named {a.source_name!r}")
    items = [i for i in feed_items(a.feed_url, since) if i["url"] and not main._article_exists(i["url"], conn)]
    print(f"{len(items)} articles not yet stored since {a.since}; about ${len(items) * COST_PER_ARTICLE:.2f}")
    for i in items:
        print(f"  {i['published_at']:%Y-%m-%d}  {i['title'][:100]}")
    if not a.yes:
        print("Not run. Add --yes to spend it.")
        return
    with conn.cursor() as cur:
        cur.execute("SELECT now()")
        started = cur.fetchone()[0]
    stored = 0
    for i in items:
        i["source_id"] = row[0]
        try:
            stored += main.process_article(i, conn)
            conn.commit()
        except Exception as e:
            conn.rollback()
            print(f"  failed: {i['url']}: {e}")
        time.sleep(2)
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM deals WHERE created_at >= %s", (started,))
        merged, review = resolve_new_deals(conn, [r[0] for r in cur.fetchall()])
    conn.commit()
    print(f"stored {stored} deals; same-sale check: {merged} merged, {review} pairs to review")


if __name__ == "__main__":
    main_()

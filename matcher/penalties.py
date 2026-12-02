"""CMS nursing home penalties: fines (civil money penalties) and Medicare
payment denials from the last three years, one row per penalty
(Provider Data Catalog dataset g6vv-u9sr, monthly). Loaded whole into
cms_penalties and shown on the site's facility pages, so a reader can see a
home's enforcement record next to its ownership changes.

    venv/bin/python3 -m matcher.penalties            # reload now
    venv/bin/python3 -m matcher.penalties FILE.csv   # load a downloaded copy
"""
import csv
import io
import logging
import sys
from datetime import datetime, timedelta, timezone

import requests

logger = logging.getLogger(__name__)

METASTORE_URL = "https://data.cms.gov/provider-data/api/1/metastore/schemas/dataset/items/g6vv-u9sr"
REFRESH_MAX_AGE_DAYS = 25


def _rows(text: str) -> list[tuple]:
    out = []
    for r in csv.DictReader(io.StringIO(text)):
        ccn = (r.get("CMS Certification Number (CCN)") or "").strip()
        when = (r.get("Penalty Date") or "").strip()
        if not ccn or not when:
            continue
        amount = (r.get("Fine Amount") or "").strip()
        days = (r.get("Payment Denial Length in Days") or "").strip()
        out.append((ccn, when, (r.get("Penalty Type") or "").strip(),
                    float(amount) if amount else None,
                    (r.get("Payment Denial Start Date") or "").strip() or None,
                    int(float(days)) if days else None,
                    (r.get("Processing Date") or "").strip() or None))
    return out


def download() -> str:
    meta = requests.get(METASTORE_URL, timeout=30)
    meta.raise_for_status()
    url = meta.json()["distribution"][0]["downloadURL"]
    resp = requests.get(url, timeout=120)
    resp.raise_for_status()
    logger.info(f"Downloaded CMS penalties file {url}")
    return resp.content.decode("latin-1")


def load_penalties(conn, text: str = None) -> int:
    rows = _rows(text if text is not None else download())
    if not rows:
        raise RuntimeError("CMS penalties file had no rows; stored copy kept")
    with conn.cursor() as cur:
        cur.execute("DELETE FROM cms_penalties")
        cur.executemany("""INSERT INTO cms_penalties (ccn, penalty_date, penalty_type, fine_amount,
                                                      denial_start_date, denial_days, processing_date)
                           VALUES (%s, %s, %s, %s, %s, %s, %s)""", rows)
    conn.commit()
    logger.info(f"Loaded {len(rows)} CMS penalties")
    return len(rows)


def refresh_penalties_if_stale(conn) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT MAX(cms_refreshed_at) FROM cms_penalties")
        last = cur.fetchone()[0]
    if last and datetime.now(timezone.utc) - last < timedelta(days=REFRESH_MAX_AGE_DAYS):
        return False
    load_penalties(conn)
    return True


if __name__ == "__main__":
    sys.path.insert(0, ".")
    import psycopg2
    from config import get_config
    logging.basicConfig(level=logging.INFO)
    c = psycopg2.connect(get_config().database_url)
    text = open(sys.argv[1], encoding="latin-1").read() if len(sys.argv) > 1 else None
    print(load_penalties(c, text), "penalties loaded")

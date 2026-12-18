"""
Chain changes: a home that moves from one CMS chain to another (2026-12-18,
watch list first, like WARN, until the yield is measured).

CMS's monthly Provider Information file gives each home's chain ("Chain ID",
"Chain Name": the group behind the operator). cms_facilities keeps only the
latest, so record() saves each (ccn, chain) the first time it is seen in
cms_chain_history. A home whose newest chain was first seen after an
earlier, different chain changed groups: a portfolio sale or a management
takeover. Those are logged as CHAIN WATCH lines for a person to check; they
don't make cards.

CMS's archive refuses scripts (403, 2026-12-18), so history starts with the
first record() call: the first change can show up at the next monthly load.
"""
from __future__ import annotations

import logging
from datetime import date, timedelta

logger = logging.getLogger(__name__)

LOOKBACK_DAYS = 120


def record(cur) -> int:
    """Save the current chain of every home not yet recorded with it."""
    cur.execute("""
        INSERT INTO cms_chain_history (ccn, chain_id, chain_name)
        SELECT ccn, coalesce(chain_id, ''), chain_name FROM cms_facilities
        ON CONFLICT (ccn, chain_id) DO NOTHING
    """)
    return cur.rowcount


def changes(cur, today: date | None = None) -> list[dict]:
    """Homes whose current chain was first seen recently, after another one."""
    since = (today or date.today()) - timedelta(days=LOOKBACK_DAYS)
    cur.execute("""
        SELECT f.ccn, f.provider_name, f.provider_state, n.chain_name, n.first_seen::date,
               (SELECT o.chain_name FROM cms_chain_history o
                 WHERE o.ccn = n.ccn AND o.chain_id <> n.chain_id AND o.first_seen < n.first_seen
                 ORDER BY o.first_seen DESC LIMIT 1) AS before
        FROM cms_facilities f
        JOIN cms_chain_history n ON n.ccn = f.ccn AND n.chain_id = coalesce(f.chain_id, '')
        WHERE n.first_seen >= %s
          AND EXISTS (SELECT 1 FROM cms_chain_history o
                      WHERE o.ccn = n.ccn AND o.chain_id <> n.chain_id AND o.first_seen < n.first_seen)
        ORDER BY f.provider_state, f.provider_name
    """, (since,))
    cols = ["ccn", "home", "state", "chain", "seen", "before"]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def run(conn) -> list[dict]:
    with conn.cursor() as cur:
        added = record(cur)
        found = changes(cur)
    conn.commit()
    if added:
        logger.info(f"CMS chains: {added} new (home, chain) pairs recorded; {len(found)} homes changed chain in {LOOKBACK_DAYS} days")
    for c in found[:30]:
        logger.info(f"CHAIN WATCH: {c['home']} ({c['state']}, CCN {c['ccn']}): "
                    f"{c['before'] or 'no chain'} -> {c['chain'] or 'no chain'} (seen {c['seen']})")
    return found


if __name__ == "__main__":
    import psycopg2
    from config import get_config
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    print(len(run(psycopg2.connect(get_config().database_url))), "chain changes")

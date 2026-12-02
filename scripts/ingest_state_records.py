"""
Ingest ownership changes a state sent us (records request, emailed list)
after the buyers have been traced by hand.

    venv/bin/python3 scripts/ingest_state_records.py data/state_records/IA_26-5151.json [--dry-run]

The JSON file:
    {"state": "IA", "request": "26-5151", "source_name": "...", "label": "Iowa's ...",
     "rows": [{"ccn", "facility", "new_name", "date": "YYYY-MM-DD", "buyer", "group",
               "seller", "npi", "trace"}]}

Each row becomes one pre-extracted CON card. Its link is the buyer's NPI
record (a public page that shows the new operator at the home's address),
since a records-request reply has no public URL. `trace` is a sentence on how
the buyer was found; it goes in the summary. Name groups and LLCs there,
not people (individual names stay off the site).
These cards are not auto-approved: the deploy-time judge checks them.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import psycopg2  # noqa: E402

import main  # noqa: E402
from config import get_config  # noqa: E402
from pipeline.same_sale import resolve_new_deals  # noqa: E402


def to_deal(data: dict, row: dict) -> dict:
    when = date.fromisoformat(row["date"])
    buyer = f"{row['group']} ({row['buyer']})" if row.get("group") else row["buyer"]
    renamed = row.get("new_name") and row["new_name"].lower() != row["facility"].lower()
    summary = (
        f"{data['label']} lists a change of ownership at {row['facility']} (CCN {row['ccn']}) effective "
        f"{when:%m/%d/%Y}" + (f", renamed {row['new_name']}" if renamed else "")
        + ". The state's list names no buyer. " + row["trace"]
        + (f" The previous operator was {row['seller']}." if row.get("seller") else "")
        + " No price is given."
    )
    url = f"https://npiregistry.cms.hhs.gov/provider-view/{row['npi']}"
    return {
        "url": url,
        "title": f"[{data['state']} records request {data['request']}] {row['facility']}: new operator {buyer}",
        "published_at": datetime.combine(when, datetime.min.time()).replace(tzinfo=timezone.utc),
        "raw_text": summary,
        "source_type": "con",
        "pre_extracted": True,
        "extraction_model": "con_direct",
        "_con_id": f"{data['state']}-{data['request']}-{row['ccn']}-{when:%Y%m%d}",
        "acquiring_entity": buyer,
        "seller_entity": row.get("seller"),
        "operator_names": [row["buyer"]],
        # old name first: it's the one the headline uses ("X acquires <old name>")
        "facility_names": [row["facility"]] + ([row["new_name"]] if renamed else []),
        "ccns": [row["ccn"]],
        "states": [data["state"]],
        "facility_count": 1,
        "deal_value_m": None,
        "acquisition_date": when.isoformat(),
        "financing_amount_m": None,
        "lender": None,
        "rationale": summary,
    }


def run(path: str, dry_run: bool) -> None:
    data = json.loads(Path(path).read_text())
    conn = psycopg2.connect(get_config().database_url)
    deals = [to_deal(data, r) for r in data["rows"]]
    fresh = [d for d in deals if not main._article_exists(d["url"], conn)]
    for d in deals:
        print(("  new  " if d in fresh else "  have ") + d["title"])
    if dry_run:
        print(f"dry run: {len(fresh)} of {len(deals)} would be stored")
        return
    source_id = main._ensure_source(
        type("S", (), {"name": data["source_name"], "url": data.get("source_url", ""), "source_type": "con"})(), conn)
    with conn.cursor() as cur:
        cur.execute("SELECT now()")
        started = cur.fetchone()[0]
    stored = 0
    for d in fresh:
        d["source_id"] = source_id
        stored += main.process_article(d, conn)
        conn.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM deals WHERE created_at >= %s", (started,))
        merged, to_review = resolve_new_deals(conn, [r[0] for r in cur.fetchall()])
    conn.commit()
    print(f"stored {stored} deals; same-sale check: {merged} merged, {to_review} pairs to review")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("path")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    run(a.path, a.dry_run)

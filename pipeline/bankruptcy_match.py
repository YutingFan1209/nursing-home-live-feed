"""
Which saved bankruptcy court entries (data/bankruptcy/, scraper/bankruptcy_rss.py)
concern a company in scope: a nursing home, hospice, home health or assisted
living operator or owner. A Chapter 11 debtor is in scope when its name
(exact, entity suffixes aside) is
  - a CMS legal business name of a nursing home (-> those CCNs),
  - a CMS owner of nursing homes (organization),
  - a buyer or seller on a card already on the site, or
  - a name with a care word (nursing, rehab, hospice, home health, senior
    living, assisted living, care center, post-acute).
"Health" or "medical" alone isn't enough: those are mostly physician practices.

    venv/bin/python3 -m pipeline.bankruptcy_match            # watch list, last 30 days
"""
from __future__ import annotations

import glob
import json
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pipeline.cms_confirm import entity_key
from scraper.bankruptcy_rss import OUT_DIR, is_sale_signal

CARE_WORDS = re.compile(
    r"\b(nursing|rehab\w*|hospice|home health|home care|senior (living|care)|assisted living|memory care|"
    r"care cent(er|re)|convalescent|skilled|post[- ]acute|healthcare (center|centre)|health care center|"
    r"retirement (community|center|home)|life ?care|ccrc)\b", re.I)
PETITION = re.compile(r"voluntary petition|chapter 11 petition", re.I)


def load_entries(days: int = 30, out_dir: Path = OUT_DIR) -> list[dict]:
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    rows = []
    for f in sorted(glob.glob(str(out_dir / "*.jsonl")))[-2:]:
        for line in open(f):
            r = json.loads(line)
            if (r.get("published") or r.get("captured") or "") >= since:
                rows.append(r)
    return rows


def known_names(cur) -> dict[str, dict]:
    """entity_key -> what we know about that company."""
    names: dict[str, dict] = defaultdict(lambda: {"ccns": set(), "why": set()})
    cur.execute("select ccn, legal_business_name from cms_facilities where legal_business_name is not null")
    for ccn, ln in cur.fetchall():
        k = entity_key(ln)
        if len(k) >= 6:
            names[k]["ccns"].add(ccn)
            names[k]["why"].add("CMS legal name of a nursing home")
    cur.execute("""select owner_name, array_agg(distinct ccn) from cms_ownership_records
                   where owner_type ilike 'org%' group by owner_name""")
    for owner, ccns in cur.fetchall():
        k = entity_key(owner)
        if len(k) >= 6:
            names[k]["ccns"].update(ccns)
            names[k]["why"].add(f"CMS owner of {len(ccns)} nursing home(s)")
    cur.execute("""select acquiring_entity, seller_entity from deals
                   where coalesce(stage, '') <> 'dismissed' and (acquiring_entity is not null or seller_entity is not null)""")
    for buyer, seller in cur.fetchall():
        for n, role in ((buyer, "buyer"), (seller, "seller")):
            k = entity_key(n or "")
            if len(k) >= 6:
                names[k]["why"].add(f"{role} on a card")
    return names


def in_scope(debtor: str, names: dict) -> dict | None:
    k = entity_key(debtor or "")
    hit = names.get(k)
    if hit:
        return {"ccns": sorted(hit["ccns"]), "why": sorted(hit["why"])}
    if CARE_WORDS.search(debtor or ""):
        return {"ccns": [], "why": ["care word in name"]}
    return None


def watch_list(entries: list[dict], names: dict) -> list[dict]:
    """One row per in-scope case: its entries, whether it has a petition and
    a sale signal."""
    cases: dict[tuple, dict] = {}
    for e in entries:
        scope = in_scope(e["debtor"], names)
        if not scope:
            continue
        c = cases.setdefault((e["court"], e["case"]), {
            "court": e["court"], "case": e["case"], "debtor": e["debtor"], "link": e["link"],
            "scope": scope, "events": [], "petition": False, "sale": False})
        c["events"].append((e.get("published") or "")[:10] + " " + e["event"])
        c["petition"] |= bool(PETITION.search(e["event"]))
        c["sale"] |= is_sale_signal(e["event"]) and not PETITION.search(e["event"])
    return sorted(cases.values(), key=lambda c: (not c["sale"], not c["petition"], c["debtor"]))


if __name__ == "__main__":
    import psycopg2
    from config import get_config
    cur = psycopg2.connect(get_config().database_url).cursor()
    rows = watch_list(load_entries(), known_names(cur))
    print(f"{len(rows)} in-scope Chapter 11 cases in the last 30 days of saved court entries")
    for c in rows:
        flag = "SALE" if c["sale"] else "PETITION" if c["petition"] else "case"
        print(f"\n[{flag}] {c['debtor']} ({c['court']} {c['case']}) — {'; '.join(c['scope']['why'])}"
              + (f" — CCNs {', '.join(c['scope']['ccns'][:8])}" if c["scope"]["ccns"] else ""))
        for ev in c["events"][-5:]:
            print("    ", ev)


# ── Cards ────────────────────────────────────────────────────────────────
# A card only for a sale signal (sale motion, auction or bidding notice, sale
# order) on an in-scope debtor, shown as expected and held for the person's
# approval (evals/holds.APPROVE_SOURCES). A bare petition stays on the watch
# list. Person's choices 2026-12-17: own "Bankruptcy court" source label; the
# source link is the court's PACER docket, marked as needing a login.

SOURCE_NAME = "Federal bankruptcy courts (court RSS feeds)"
SOURCE_URL = "https://pacer.uscourts.gov/"
COURT_STATE = {"dcb": "DC", "gub": "GU", "nmib": "MP", "prb": "PR"}
# A debtor operating one or a few homes is the seller of those homes; a big
# owner's case (Genesis, 180 homes) sells some of them, which the feed can't tell
MAX_LINKED_HOMES = 5


def court_state(court: str) -> str:
    return COURT_STATE.get(court, court[:2].upper())


def sale_cards(cases: list[dict], cur, is_known) -> list[dict]:
    """Pre-extracted articles for in-scope cases with a sale signal not yet
    stored. is_known(url) -> bool. One card per case (its docket URL)."""
    out = []
    for c in cases:
        if not c["sale"] or is_known(c["link"]):
            continue
        ccns = c["scope"]["ccns"] if len(c["scope"]["ccns"]) <= MAX_LINKED_HOMES else []
        states = []
        if ccns:
            cur.execute("select distinct provider_state from cms_facilities where ccn = any(%s)", (ccns,))
            states = sorted(r[0] for r in cur.fetchall() if r[0])
        states = states or [court_state(c["court"])]
        sale_events = [e for e in c["events"] if is_sale_signal(e) and not PETITION.search(e)]
        summary = (
            f"Chapter 11 case {c['case']} of {c['debtor']} in the U.S. Bankruptcy Court ({c['court'].upper()}). "
            f"Sale filing(s) on the docket: {'; '.join(sale_events[-3:])}. "
            f"In scope because: {'; '.join(c['scope']['why'])}. "
            "The court's free feed gives the filing type only; the buyer, price and homes are in the filing itself "
            "(PACER, login required) or in news coverage. A sale in bankruptcy needs the court's approval, "
            "often after an auction."
        )
        out.append({
            "url": c["link"],
            "title": f"[Bankruptcy] {c['debtor']}: {sale_events[-1].split(' ', 1)[-1] if sale_events else 'sale filing'}",
            "published_at": datetime.fromisoformat((sale_events[-1][:10] if sale_events else c["events"][-1][:10]))
                                    .replace(tzinfo=timezone.utc),
            "raw_text": summary,
            "source_type": "court",
            "pre_extracted": True,
            "extraction_model": "court_rss",
            "_con_id": f"bk-{c['court']}-{c['case']}",
            "acquiring_entity": None,
            "seller_entity": c["debtor"],
            "operator_names": [c["debtor"]],
            "facility_names": [],
            "ccns": ccns,
            "states": states,
            "facility_count": len(ccns) or None,
            "deal_value_m": None,
            "acquisition_date": None,
            "financing_amount_m": None,
            "lender": None,
            "rationale": summary,
        })
    return out

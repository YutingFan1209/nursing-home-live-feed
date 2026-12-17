"""
Suggest CMS homes (CCNs) for nursing home cards that have none, from free
data already in the DB. A person checks each suggestion and applies it with
scripts/approve_link.py; nothing is written to the DB or the site here.

Three checks, the ones used by hand on 2026-12-17 (35 links, 0 wrong):
  name    a home name on the card matches a CMS home in the card's state, AND
          the CMS city, street number or bed count appears in the source text
  legal   the source text names a CMS legal business name (an operating LLC)
          that only one home in the state has
  owner   the buyer became a CMS owner of homes in the card's state within
          45 days of the deal date (120 when only the article date is known),
          and no more homes than the card counts

Replayed on the site as it stood before the 12-17 links: 19 of the 22 links
accepted by hand were suggested, next to 8 wrong suggestions. Suggestions are
leads, not links.

What the checks got wrong on 12-17, so check these by hand:
  - name: a same-name home in another town ("Madison Court" in Canton, not
    Madison); hospitals with a nursing unit
  - legal: generic legal names ("LIVING CENTER LLC") once a home's name
    contains them; the operator's legal name is right but the deal may be a
    real estate sale only (still the right home)
  - owner: a group buying several homes that month (Ensign, TX): only the
    homes the article names, or all of them when the counts match

    venv/bin/python3 scripts/suggest_ccn_links.py                 # 2026 cards, live site
    venv/bin/python3 scripts/suggest_ccn_links.py --years 2025 2026 --deals path/deals.json
Writes data/ccn_link_suggestions.csv (deal, ccn, check, evidence).
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

import psycopg2
from rapidfuzz import fuzz

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from config import get_config  # noqa: E402

OUT = ROOT / "data" / "ccn_link_suggestions.csv"
NOISE = re.compile(r"\b(LLC|INC|THE|OF|AND|CENTER|CTR|NURSING|REHABILITATION|REHAB|HEALTHCARE|HEALTH|CARE|FOR|AT|HOME|&)\b")
GENERIC_LEGAL = {"LIVING CENTER LLC", "NURSING HOME INC", "HEALTH CARE CENTER INC", "CARE CENTER LLC"}


def norm(s: str | None) -> str:
    return " ".join(re.sub(r"[^A-Z0-9 ]", " ", (s or "").upper()).split())


def name_key(s: str | None) -> str:
    return " ".join(NOISE.sub(" ", re.sub(r"[^A-Z0-9& ]", " ", (s or "").upper())).split())


def card_year(x: dict) -> str:
    return str(x.get("acquisition_date") or x.get("found_date") or "")[:4]


def unlinked_cards(deals: list[dict], years: set[str]) -> list[dict]:
    return [x for x in deals if not x.get("grouped_into") and not x.get("ccns")
            and x.get("facility_type") == "skilled_nursing"
            and x.get("source_type") in ("rss", "edgar", "con") and card_year(x) in years]


def name_check(card: dict, text: str, homes: list[tuple]) -> list[tuple[str, str]]:
    """(ccn, evidence) for home names on the card backed by the source text."""
    out = []
    utext = f" {text.upper()} "
    for name in card.get("facility_names") or []:
        k = name_key(name)
        if not k:
            continue
        best = []
        for ccn, pn, ln, addr, city, st, beds, _chain in homes:
            if st not in (card.get("states") or []):
                continue
            # token_set on purpose: stricter rules (token_sort; subset only for
            # 2+ word CMS names) found 11 or 15 of 22, not 19 (12-17 replay)
            score = max(fuzz.token_set_ratio(k, name_key(pn)), fuzz.token_set_ratio(k, name_key(ln)))
            if score < 85:
                continue
            # leading digits, 3+ ("157-15 19th Ave" -> 157; "1 Main St" is too common)
            m = re.match(r"\d{3,}", addr or "")
            num = m.group(0) if m else ""
            ev = [e for e, ok in (("city", bool(city) and f" {city.upper()}" in utext),
                                  ("street number", bool(num) and re.search(rf"(?<!\d){num}(?!\d)", utext) is not None),
                                  ("beds", bool(beds) and re.search(rf"\b{beds}[- ]?BED", utext) is not None)) if ok]
            if ev:
                best.append((score + 5 * len(ev), ccn, f"name {name!r} ~ CMS {pn!r} ({city}); text has {', '.join(ev)}"))
        best.sort(reverse=True)
        if best and (len(best) == 1 or best[0][0] > best[1][0]):
            out.append((best[0][1], best[0][2]))
    return out


def legal_check(card: dict, text: str, legal_index: dict) -> list[tuple[str, str]]:
    t = f" {norm(text)} "
    out = []
    for st in card.get("states") or []:
        for n, (ccn, pn, city) in legal_index.get(st, {}).items():
            if f" {n} " in t:
                where = "city named too" if city and f" {norm(city)} " in t else "city not in text"
                out.append((ccn, f"text names CMS legal name {n!r} = {pn!r} ({city}); {where}"))
    return out


def owner_check(card: dict, owner_rows: list[tuple]) -> list[tuple[str, str]]:
    if not card.get("buyer") or card.get("deal_type") not in ("ownership_change", "lease", "operations_transfer"):
        return []
    exact = bool(card.get("acquisition_date"))
    when = card.get("acquisition_date") or card.get("published_at") or card.get("found_date")
    try:
        w = date.fromisoformat(str(when)[:10])
    except ValueError:
        return []
    window = 45 if exact else 120
    buyer = re.sub(r"\bTHE\b", "", card["buyer"].upper())
    hits = {}
    for ccn, owner, start, pn, city, st in owner_rows:
        if st in (card.get("states") or []) and abs((start - w).days) <= window and len(owner) > 6 \
                and fuzz.token_set_ratio(buyer, re.sub(r"\bTHE\b", "", owner.upper())) >= 92:
            hits[ccn] = f"CMS lists {owner!r} as new owner of {pn!r} ({city}) from {start}; card date {when}"
    n = card.get("facility_count")
    if not hits or (n is not None and len(hits) > n):
        return []
    return list(hits.items())


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--years", nargs="+", default=[str(date.today().year)])
    ap.add_argument("--deals", help="deals.json to read (default: gh-pages)")
    args = ap.parse_args()
    raw = Path(args.deals).read_text() if args.deals else subprocess.run(
        ["git", "show", "gh-pages:deals.json"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    cards = unlinked_cards(json.loads(raw)["deals"], set(args.years))

    cur = psycopg2.connect(get_config().database_url).cursor()
    cur.execute("select ccn, provider_name, legal_business_name, provider_address, provider_city, provider_state, "
                "bed_count, chain_name from cms_facilities")
    homes = cur.fetchall()
    legal_index: dict[str, dict] = {}
    seen: dict[tuple, int] = {}
    for ccn, pn, ln, _a, city, st, _b, _c in homes:
        n = norm(ln)
        if len(n.split()) >= 3 and len(n) >= 16 and n not in GENERIC_LEGAL:
            seen[(st, n)] = seen.get((st, n), 0) + 1
            legal_index.setdefault(st, {})[n] = (ccn, pn, city)
    for (st, n), c in seen.items():
        if c > 1:
            legal_index[st].pop(n, None)
    cur.execute("""select o.ccn, o.owner_name, o.ownership_start_date, f.provider_name, f.provider_city, f.provider_state
                   from cms_ownership_records o join cms_facilities f on f.ccn = o.ccn
                   where o.ownership_start_date >= %s""", (f"{min(args.years)}-01-01",))
    owner_rows = [r for r in cur.fetchall() if r[2]]

    rows = []
    for card in cards:
        cur.execute("select coalesce(a.raw_text, '') from deals d join articles a on a.id = d.article_id where d.id = %s",
                    (card["id"],))
        r = cur.fetchone()
        text = re.sub(r"\s+", " ", r[0] if r else "")
        found: dict[str, list[str]] = {}
        for check, hits in (("name", name_check(card, text, homes)), ("legal", legal_check(card, text, legal_index)),
                            ("owner", owner_check(card, owner_rows))):
            for ccn, ev in hits:
                found.setdefault(ccn, []).append(f"{check}: {ev}")
        for ccn, evs in found.items():
            rows.append({"deal": card["id"], "ccn": ccn, "checks": "+".join(e.split(":")[0] for e in evs),
                         "headline": "".join(t for t, _ in card.get("headline") or [])[:100], "evidence": " | ".join(evs)})

    OUT.parent.mkdir(exist_ok=True)
    with OUT.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["deal", "ccn", "checks", "headline", "evidence"])
        w.writeheader()
        w.writerows(rows)
    print(f"{len(cards)} unlinked nursing home cards ({', '.join(args.years)}); "
          f"{len(rows)} suggestions on {len({r['deal'] for r in rows})} cards")
    print(f"Wrote {OUT.relative_to(ROOT)}. Check each, then: venv/bin/python3 scripts/approve_link.py <deal> <ccn> \"why\"")


if __name__ == "__main__":
    main()

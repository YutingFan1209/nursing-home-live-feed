"""
HUD Section 232 insured loans (person's choice 2026-12-18: add to sale cards,
review list for the rest). See docs/new-sources-feasibility.md.

HUD's monthly "Insured Multifamily Mortgages" file lists every active
FHA-insured multifamily loan with the property name, city, state, initial
endorsement date, amount and lender. Section 232 rows are nursing homes,
assisted living and board and care. A HUD loan usually refinances a recent
purchase, so on the site it confirms a sale and adds the lender and amount
(scripts/export_deals.py attaches it to the home's sale card). A loan on a
CMS home with no sale card in the three years before is a lead: a plain
refinancing, or a sale we missed. Those are logged as HUD WATCH lines and
written to data/hud_loan_leads.csv for a person to check; they never make
cards on their own.

Matching: a 232 row is tied to a CMS nursing home only when the names
agree (token_set_ratio >= MATCH_MIN after dropping filler words), the city
and state agree, and no other home in that city scores within MARGIN.
Assisted living rows have no CCN and stay unmatched.
"""
from __future__ import annotations

import csv
import io
import logging
import re
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

from rapidfuzz import fuzz

logger = logging.getLogger(__name__)

SOURCE_URL = "https://www.hud.gov/hud-partners/multifamily-fhasl-active"
FILE_URL = "https://www.hud.gov/sites/default/files/Housing/documents/FHA-BF90-RM-A.xlsx"
USER_AGENT = "Mozilla/5.0 (compatible; nursing-home-live-feed research; +https://yutingfan1209.github.io/nursing-home-live-feed/)"
REFRESH_MAX_AGE_DAYS = 25
MATCH_MIN = 90
MARGIN = 4
LEAD_DAYS = 120          # leads: loans endorsed this recently
SALE_LOOKBACK_DAYS = 1095  # a sale card this long before the loan explains it (HUD refis come 2-3 years after a purchase: Civita CT, sold Oct 2024, HUD Nov 2026)
REPO = Path(__file__).resolve().parent.parent
LEADS_CSV = REPO / "data" / "hud_loan_leads.csv"

_FILLER = re.compile(r"\b(the|of|at|and|llc|inc|center|centre|centers|nursing|rehabilitation|rehabilitaion|rehab|"
                     r"health|healthcare|care|home|facility|skilled|post acute|postacute|living|community|"
                     r"campus|operations|operating|snf)\b", re.I)


def is_232(category: str | None, code: str | None = None) -> bool:
    c = (category or "").upper()
    return "232" in c or "NURSING" in c or "ASSISTED" in c or "BOARD" in c


_PORTFOLIO = re.compile(r"^[A-Za-z ]+\d+\s*-\s*")   # "EXTENDICARE16-ARBORS WEST", "LIFECARE22-..."


def name_key(name: str | None) -> str:
    s = _PORTFOLIO.sub("", name or "")
    s = re.sub(r"[^A-Za-z0-9 ]+", " ", s.replace("&", " and "))
    s = _FILLER.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip().upper()


def score(a: str, b: str) -> float:
    """Name similarity after filler words are dropped. A subset counts as a
    match only when the shorter name keeps 2+ words: "HOWELL" (from Howell
    Care Center) is not "MEDILODGE HOWELL"."""
    if not a or not b:
        return 0
    shorter = min(len(a.split()), len(b.split()))
    return fuzz.token_set_ratio(a, b) if shorter >= 2 else fuzz.token_sort_ratio(a, b)


def best_match(name: str, homes: list[tuple[str, str]], city: str = "") -> tuple[str | None, int]:
    """homes = [(ccn, provider_name)] in the loan's city. Returns (ccn, score)
    or (None, score) when the best is weak or not clearly ahead. The city's
    words are dropped from both names first: "Beverly Hills Rehabilitation
    Centre" is no match for "Beverly Hills Carmel Retirement Hotel"."""
    town = set(name_key(city).split())
    strip = lambda k: " ".join(w for w in k.split() if w not in town)
    key = strip(name_key(name))
    if not key:
        return None, 0
    scored = sorted(((score(key, strip(name_key(n))), c) for c, n in homes), reverse=True)
    if not scored or scored[0][0] < MATCH_MIN:
        return None, scored[0][0] if scored else 0
    if len(scored) > 1 and scored[1][1] != scored[0][1] and scored[1][0] >= scored[0][0] - MARGIN:
        return None, scored[0][0]
    return scored[0][1], int(scored[0][0])


def _date(v) -> date | None:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(str(v)[:10], fmt).date()
        except (TypeError, ValueError):
            pass
    return None


def parse_rows(rows: list[tuple]) -> list[dict]:
    """Rows of the HUD sheet (a title row, then the header). Keeps Section 232."""
    hdr_i = next(i for i, r in enumerate(rows) if r and r[0] == "HUD PROJECT NUMBER")
    hdr = rows[hdr_i]
    out = []
    for r in rows[hdr_i + 1:]:
        d = dict(zip(hdr, r))
        if not d.get("HUD PROJECT NUMBER") or not is_232(d.get("SOA CATEGORY/SUB CATEGORY")):
            continue
        out.append({
            "project_number": str(d["HUD PROJECT NUMBER"]).strip(),
            "property_name": (d.get("PROPERTY NAME") or "").strip(),
            "city": (d.get("PROPERTY CITY") or "").strip(),
            "state": (d.get("PROPERTY STATE") or "").strip(),
            "zip": str(d.get("PROPERTY ZIP") or "").strip()[:10],
            "units": int(d["UNITS"]) if str(d.get("UNITS") or "").strip().isdigit() else None,
            "initial_endorsement": _date(d.get("INITIAL ENDORSEMENT DATE")),
            "final_endorsement": _date(d.get("FINAL ENDORSEMENT DATE")),
            "amount": float(d["ORIGINAL MORTGAGE AMOUNT"]) if d.get("ORIGINAL MORTGAGE AMOUNT") not in (None, "") else None,
            "holder": (d.get("HOLDER NAME") or "").strip() or None,
            "servicer": (d.get("SERVICER NAME") or "").strip() or None,
            "soa_code": (d.get("SECTION OF ACT CODE") or "").strip() or None,
            "soa_category": (d.get("SOA CATEGORY/SUB CATEGORY") or "").strip() or None,
        })
    return out


def fetch_rows(url: str = FILE_URL) -> list[tuple]:
    import openpyxl
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=180) as r:
        data = r.read()
    ws = openpyxl.load_workbook(io.BytesIO(data)).active   # not read_only: the sheet's size tag is wrong
    return list(ws.iter_rows(values_only=True))


def due(cur, today: date | None = None) -> bool:
    cur.execute("SELECT max(last_seen) FROM hud_loans")
    last = cur.fetchone()[0]
    return last is None or (today or date.today()) - last.date() > timedelta(days=REFRESH_MAX_AGE_DAYS)


def store(cur, loans: list[dict]) -> tuple[int, int]:
    """Upsert loans, matching new ones to CMS homes. Returns (new, matched_new)."""
    cur.execute("SELECT project_number FROM hud_loans")
    known = {r[0] for r in cur.fetchall()}
    new = matched = 0
    homes_by_city: dict[tuple[str, str], list] = {}
    for ln in loans:
        if ln["project_number"] in known:
            cur.execute("UPDATE hud_loans SET last_seen = NOW() WHERE project_number = %s", (ln["project_number"],))
            continue
        k = (ln["state"], ln["city"].upper())
        if k not in homes_by_city:
            cur.execute("SELECT ccn, provider_name FROM cms_facilities WHERE provider_state = %s AND upper(provider_city) = %s", k)
            homes_by_city[k] = cur.fetchall()
        ccn, sc = best_match(ln["property_name"], homes_by_city[k], ln["city"])
        cur.execute("""
            INSERT INTO hud_loans (project_number, property_name, city, state, zip, units, initial_endorsement,
                final_endorsement, amount, holder, servicer, soa_code, soa_category, ccn, match_score)
            VALUES (%(project_number)s, %(property_name)s, %(city)s, %(state)s, %(zip)s, %(units)s,
                %(initial_endorsement)s, %(final_endorsement)s, %(amount)s, %(holder)s, %(servicer)s,
                %(soa_code)s, %(soa_category)s, %(ccn)s, %(score)s)
        """, {**ln, "ccn": ccn, "score": sc})
        new += 1
        matched += bool(ccn)
    return new, matched


def leads(cur, today: date | None = None) -> list[dict]:
    """Recent loans on CMS homes with no live sale card in the three years before."""
    today = today or date.today()
    cur.execute("""
        SELECT l.project_number, l.property_name, l.city, l.state, l.ccn, l.initial_endorsement, l.amount, l.holder
        FROM hud_loans l
        WHERE l.ccn IS NOT NULL AND l.initial_endorsement >= %s
          AND NOT EXISTS (
            SELECT 1 FROM cms_matches m JOIN deals d ON d.id = m.deal_id
            WHERE m.ccn = l.ccn AND d.stage <> 'dismissed' AND d.merged_into IS NULL
              AND coalesce(d.acquisition_date, d.created_at::date)
                  BETWEEN l.initial_endorsement - %s AND l.initial_endorsement + 30)
        ORDER BY l.initial_endorsement DESC
    """, (today - timedelta(days=LEAD_DAYS), SALE_LOOKBACK_DAYS))
    cols = ["project_number", "property_name", "city", "state", "ccn", "endorsed", "amount", "lender"]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def write_leads(rows: list[dict], path: Path = LEADS_CSV) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["project_number", "property_name", "city", "state", "ccn", "endorsed", "amount", "lender"])
        w.writeheader()
        w.writerows(rows)


def run(conn, force: bool = False) -> dict:
    """Monthly: reload the HUD file, store new 232 loans, log leads."""
    with conn.cursor() as cur:
        if not force and not due(cur):
            return {"skipped": True}
        loans = parse_rows(fetch_rows())
        new, matched = store(cur, loans)
        found = leads(cur)
    conn.commit()
    write_leads(found)
    logger.info(f"HUD 232 loans: {len(loans)} in file, {new} new ({matched} matched to a CMS home), "
                f"{len(found)} recent loans with no sale card (data/hud_loan_leads.csv)")
    for ld in found[:15]:
        logger.info(f"HUD WATCH: {ld['property_name']}, {ld['city']} {ld['state']} (CCN {ld['ccn']}): "
                    f"${float(ld['amount'] or 0) / 1e6:.1f}M from {ld['lender']} on {ld['endorsed']}; no sale card in the 3 years before")
    return {"in_file": len(loans), "new": new, "matched": matched, "leads": len(found)}


CARD_TYPES = {"ownership_change", "control_change", "lease"}
CARD_BEFORE_DAYS = 90     # a loan endorsed this long before the sale date can be its financing
CARD_AFTER_DAYS = 1095    # ... or this long after (HUD takeouts of a bridge loan, often 2-3 years on)


def attach_loans(deals: list[dict], cur) -> int:
    """Sets deal["hud_loan"] on sale cards whose home got a HUD 232 loan near
    the sale: the first loan endorsed from 90 days before to 3 years after
    the sale date. Returns how many cards got one."""
    cur.execute("""SELECT ccn, project_number, initial_endorsement, amount, holder, property_name
                   FROM hud_loans WHERE ccn IS NOT NULL AND initial_endorsement IS NOT NULL""")
    by_ccn: dict[str, list] = {}
    for ccn, pn, endorsed, amount, holder, name in cur.fetchall():
        by_ccn.setdefault(ccn, []).append((endorsed, pn, amount, holder, name))
    n = 0
    for d in deals:
        if d.get("deal_type") not in CARD_TYPES or not d.get("ccns"):
            continue
        when = _date(d.get("acquisition_date")) or _date(d.get("created_at"))
        if not when:
            continue
        near = sorted(l for c in d["ccns"] for l in by_ccn.get(c, [])
                      if when - timedelta(days=CARD_BEFORE_DAYS) <= l[0] <= when + timedelta(days=CARD_AFTER_DAYS))
        if near:
            endorsed, pn, amount, holder, name = near[0]
            d["hud_loan"] = {"endorsed": endorsed.isoformat(), "amount_m": round(float(amount) / 1e6, 2) if amount else None,
                             "lender": holder, "project_number": pn, "home": name, "count": len(near)}
            n += 1
    return n


if __name__ == "__main__":
    import sys
    import psycopg2
    from config import get_config
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    print(run(psycopg2.connect(get_config().database_url), force="--force" in sys.argv))

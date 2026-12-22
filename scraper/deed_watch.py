"""
County deed records at nursing homes: a monthly watch list, never cards
(person's choice 2026-12-22, option A in docs/county-deeds-feasibility.md).

A deed records a sale of the building, which operator-side sources (CHOW
file, licence lists) miss when the operator stays: Pennypack and Fairview in
Philadelphia went to "Garden Realty" companies in Jan-Feb 2026 with nothing
on our site. Mortgages are recorded at the same place, often the same day.

Three places publish their deed records as open data, so nothing is scraped:
  - Philadelphia: OpenDataPhilly Real Estate Transfers (rtt_summary, carto
    SQL API), by street address; grantors and grantees named.
  - New York City: ACRIS on NYC Open Data. Each home's borough/block/lot from
    PLUTO by address, then the lot's documents (legals 8h5j-fqxa -> master
    bnx9-e6tj -> parties 636b-3b5g).
  - Cook County, IL: the Assessor's parcel sales (wvhk-k5uv), buyer and seller
    named, by PIN; each home's PIN from the Assessor's parcel addresses
    (3723-97qp). Only homes in Chicago-area ZIPs are looked up.

Each month: documents recorded since the last run (FIRST_RUN_DAYS on the
first) that are deeds, mortgages or leases and weren't seen before go to
DEED WATCH log lines and data/deed_watch.csv for a person to check. Parcel
lookups are cached in data/deeds/parcels.json (a home not found is retried
after 90 days).
"""
from __future__ import annotations

import csv
import json
import logging
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

EVERY_DAYS = 28
FIRST_RUN_DAYS = 180
OVERLAP_DAYS = 45          # open data lags a few weeks: look back past the last run
REPO = Path(__file__).resolve().parent.parent
DIR = REPO / "data" / "deeds"
WATCH_CSV = REPO / "data" / "deed_watch.csv"
UA = {"User-Agent": "nursing-home-live-feed (deed watch)"}

PHL_TYPES = ("DEED", "DEED SHERIFF", "DEED MISCELLANEOUS", "DEED OF CONDEMNATION", "MORTGAGE",
             "LEASE", "MEMORANDUM OF LEASE", "ASSIGNMENT OF LEASE")
NYC_TYPES = {"DEED": "deed", "DEEDO": "deed", "DEED, TS": "deed", "MTGE": "mortgage", "AGMT": "mortgage agreement",
             "MLEA": "memo of lease", "LEAS": "lease", "ASST": "assignment of leases"}
_SUFFIX = {"STREET": "ST", "AVENUE": "AVE", "ROAD": "RD", "LANE": "LN", "BOULEVARD": "BLVD", "DRIVE": "DR",
           "PLACE": "PL", "PARKWAY": "PKWY", "COURT": "CT", "TERRACE": "TER", "HIGHWAY": "HWY", "PIKE": "PIKE"}
_DIRS = {"NORTH": "N", "SOUTH": "S", "EAST": "E", "WEST": "W"}


def _get(url: str, params: dict) -> list | dict:
    req = urllib.request.Request(url + "?" + urllib.parse.urlencode(params), headers=UA)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def _q(s: str) -> str:
    return s.replace("'", "''")


def split_address(addr: str | None) -> tuple[str, list[str]] | None:
    """'125 W Schoolhouse Lane' -> ('125', ['W', 'SCHOOLHOUSE', 'LN']): house
    number and the street's words, abbreviated the way the county files are."""
    m = re.match(r"\s*(\d+)[A-Z]?\s+(.+)", (addr or "").upper())
    if not m:
        return None
    words = [_DIRS.get(w, _SUFFIX.get(w, w)) for w in re.sub(r"[.,#].*$|[^A-Z0-9 ]", " ", m.group(2)).split()]
    return m.group(1), words


def _street_key(words: list[str]) -> str:
    """The first word that names the street (after a direction)."""
    rest = [w for w in words if w not in ("N", "S", "E", "W")]
    return rest[0] if rest else words[0]


# ── Philadelphia ─────────────────────────────────────────────────────────

def philadelphia(homes: list[tuple], since: date) -> list[dict]:
    out = []
    types = ",".join(f"'{t}'" for t in PHL_TYPES)
    for ccn, name, addr in homes:
        parts = split_address(addr)
        if not parts:
            continue
        num, words = parts
        q = (f"SELECT objectid, document_type, recording_date::date d, grantors, grantees, total_consideration c, "
             f"street_address FROM rtt_summary WHERE street_address ILIKE '{_q(num)} %{_q(_street_key(words))}%' "
             f"AND recording_date >= '{since.isoformat()}' AND document_type IN ({types}) ORDER BY recording_date")
        try:
            rows = _get("https://phl.carto.com/api/v2/sql", {"q": q}).get("rows", [])
        except Exception as e:
            logger.warning(f"Deed watch: Philadelphia query failed for {name}: {e}")
            continue
        for r in rows:
            out.append({"place": "Philadelphia", "ccn": ccn, "home": name, "doc_id": f"PHL-{r['objectid']}",
                        "doc_type": r["document_type"].lower(), "recorded": str(r["d"])[:10],
                        "amount": r["c"] or "", "from": r["grantors"] or "", "to": r["grantees"] or "",
                        "address": r["street_address"]})
        time.sleep(0.5)
    return out


# ── New York City ────────────────────────────────────────────────────────

NYC = "https://data.cityofnewyork.us/resource/"
_BORO = {"MN": "1", "BX": "2", "BK": "3", "QN": "4", "SI": "5"}


def _nyc_borough(zip_code: str | None) -> str | None:
    z = (zip_code or "")[:5]
    if not z.isdigit():
        return None
    n = int(z)
    if 10000 <= n <= 10299:
        return "MN"
    if 10300 <= n <= 10399:
        return "SI"
    if 10400 <= n <= 10499:
        return "BX"
    if 11200 <= n <= 11299:
        return "BK"
    if 11000 <= n <= 11199 or 11300 <= n <= 11699:
        return "QN"
    return None


def _nyc_lot(addr: str, boro: str, zip_code: str) -> dict | None:
    parts = split_address(addr)
    if not parts:
        return None
    num, words = parts
    rows = _get(NYC + "64uk-42ks.json", {"$where": f"borough='{boro}' AND zipcode='{zip_code[:5]}' AND address like '{_q(num)} %{_q(_street_key(words))}%'",
                                         "$select": "block,lot,address", "$limit": 5})
    return {"borough": _BORO[boro], "block": str(int(rows[0]["block"])), "lot": str(int(rows[0]["lot"]))} if rows else None


def new_york_city(homes: list[tuple], since: date, parcels: dict) -> list[dict]:
    out = []
    for ccn, name, addr, zip_code in homes:
        boro = _nyc_borough(zip_code)
        if not boro:
            continue
        lot = _cached(parcels, f"NYC-{ccn}", lambda: _nyc_lot(addr, boro, zip_code))
        if not lot:
            continue
        try:
            ids = [r["document_id"] for r in _get(NYC + "8h5j-fqxa.json", {
                "$where": f"borough='{lot['borough']}' AND block='{lot['block']}' AND lot='{lot['lot']}'",
                "$select": "document_id", "$limit": 5000})]
            docs = []
            for i in range(0, len(ids), 100):
                docs += _get(NYC + "bnx9-e6tj.json", {
                    "$where": f"document_id in ({','.join(repr(x) for x in ids[i:i + 100])}) "
                              f"AND recorded_datetime >= '{since.isoformat()}'",
                    "$select": "document_id,doc_type,recorded_datetime,document_amt"})
            docs = [d for d in docs if d["doc_type"] in NYC_TYPES]
            for d in docs:
                parties = _get(NYC + "636b-3b5g.json", {"document_id": d["document_id"], "$select": "party_type,name"})
                side = lambda t: "; ".join(p["name"] for p in parties if p.get("party_type") == t)
                out.append({"place": "New York City", "ccn": ccn, "home": name, "doc_id": f"NYC-{d['document_id']}",
                            "doc_type": NYC_TYPES[d["doc_type"]], "recorded": d["recorded_datetime"][:10],
                            "amount": d.get("document_amt") or "", "from": side("1"), "to": side("2"), "address": addr})
                time.sleep(0.3)
        except Exception as e:
            logger.warning(f"Deed watch: NYC query failed for {name}: {e}")
        time.sleep(0.3)
    return out


# ── Cook County ──────────────────────────────────────────────────────────

COOK = "https://datacatalog.cookcountyil.gov/resource/"


def _cook_pin(addr: str, zip_code: str) -> dict | None:
    """The home's parcel(s) in the Assessor's address file: same house number,
    street and ZIP, one year (a whole-file LIKE takes ~20 s and matches the
    same address in other towns)."""
    parts = split_address(addr)
    if not parts or not (zip_code or "")[:5].isdigit():
        return None
    num, words = parts
    year = str(date.today().year - 1)
    rows = _get(COOK + "3723-97qp.json", {"$where": f"year='{year}' AND prop_address_zipcode_1='{zip_code[:5]}' "
                                                    f"AND prop_address_full like '{_q(num)} %{_q(_street_key(words))}%'",
                                          "$select": "pin,prop_address_full", "$limit": 20})
    pins = sorted({r["pin"] for r in rows})
    return {"pins": pins} if pins else None


def cook_county(homes: list[tuple], since: date, parcels: dict) -> list[dict]:
    out = []
    for ccn, name, addr, zip_code in homes:
        if not (zip_code or "")[:3] in ("600", "601", "604", "606", "607", "608"):
            continue
        found = _cached(parcels, f"COOK-{ccn}", lambda: _cook_pin(addr, zip_code))
        if not found:
            continue
        pins = ",".join(f"'{p}'" for p in found["pins"])
        try:
            rows = _get(COOK + "wvhk-k5uv.json", {"$where": f"pin in ({pins}) AND sale_date >= '{since.isoformat()}'",
                                                  "$select": "pin,sale_date,sale_price,doc_no,deed_type,seller_name,buyer_name"})
        except Exception as e:
            logger.warning(f"Deed watch: Cook County query failed for {name}: {e}")
            continue
        for r in rows:
            out.append({"place": "Cook County", "ccn": ccn, "home": name, "doc_id": f"COOK-{r.get('doc_no') or ccn + '-' + r['sale_date'][:10] + '-' + str(r.get('sale_price') or '')}",
                        "doc_type": f"sale ({(r.get('deed_type') or '').lower()})".replace(" ()", ""),
                        "recorded": r["sale_date"][:10], "amount": r.get("sale_price") or "",
                        "from": r.get("seller_name") or "", "to": r.get("buyer_name") or "", "address": addr})
        time.sleep(0.3)
    return out


# ── Run ──────────────────────────────────────────────────────────────────

def _cached(parcels: dict, key: str, look):
    hit = parcels.get(key)
    if hit and (hit.get("found") or date.fromisoformat(hit["checked"]) > date.today() - timedelta(days=90)):
        return hit.get("found")
    try:
        found = look()
    except Exception as e:
        logger.warning(f"Deed watch: parcel lookup failed for {key}: {e}")
        return None
    parcels[key] = {"found": found, "checked": date.today().isoformat()}
    time.sleep(0.3)
    return found


def due(today: date | None = None) -> bool:
    p = DIR / "last_run.json"
    if not p.exists():
        return True
    last = date.fromisoformat(json.loads(p.read_text())["date"])
    return (today or date.today()) - last >= timedelta(days=EVERY_DAYS)


def run(conn, force: bool = False, places: list[str] | None = None) -> dict:
    if not force and not due():
        return {"skipped": True}
    DIR.mkdir(parents=True, exist_ok=True)
    seen_p, parcels_p, last_p = DIR / "seen.json", DIR / "parcels.json", DIR / "last_run.json"
    seen = set(json.loads(seen_p.read_text())) if seen_p.exists() else set()
    parcels = json.loads(parcels_p.read_text()) if parcels_p.exists() else {}
    since = (date.fromisoformat(json.loads(last_p.read_text())["date"]) - timedelta(days=OVERLAP_DAYS)
             if last_p.exists() else date.today() - timedelta(days=FIRST_RUN_DAYS))
    places = places or ["PHL", "NYC", "COOK"]
    with conn.cursor() as cur:
        cur.execute("SELECT ccn, provider_name, provider_address, provider_zip, provider_state, upper(provider_city) "
                    "FROM cms_facilities WHERE provider_state IN ('PA','NY','IL')")
        homes = cur.fetchall()
    found = []
    try:
        if "PHL" in places:
            found += philadelphia([(c, n, a) for c, n, a, z, s, city in homes if s == "PA" and city == "PHILADELPHIA"], since)
        if "NYC" in places:
            found += new_york_city([(c, n, a, z) for c, n, a, z, s, city in homes if s == "NY"], since, parcels)
        if "COOK" in places:
            found += cook_county([(c, n, a, z) for c, n, a, z, s, city in homes if s == "IL"], since, parcels)
    finally:
        parcels_p.write_text(json.dumps(parcels, indent=0))
    new = list({r["doc_id"]: r for r in found if r["doc_id"] not in seen}.values())   # one line per sale, not per parcel
    seen |= {r["doc_id"] for r in new}
    seen_p.write_text(json.dumps(sorted(seen)))
    last_p.write_text(json.dumps({"date": date.today().isoformat(), "since": since.isoformat()}))
    new_file = not WATCH_CSV.exists()
    fields = ["found", "place", "ccn", "home", "doc_type", "recorded", "amount", "from", "to", "address", "doc_id"]
    with open(WATCH_CSV, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        if new_file:
            w.writeheader()
        for r in sorted(new, key=lambda r: (r["place"], r["recorded"])):
            w.writerow({"found": date.today().isoformat(), **r})
    logger.info(f"Deed watch: {len(new)} new deeds/mortgages at nursing homes since {since} -> data/deed_watch.csv")
    for r in new:
        amt = f", ${float(r['amount']):,.0f}" if str(r["amount"]).replace(".", "").isdigit() and float(r["amount"]) > 100 else ""
        logger.info(f"DEED WATCH: {r['home']} ({r['place']}, CMS {r['ccn']}): {r['doc_type']} recorded {r['recorded']}"
                    f"{amt}, {r['from'][:60]} -> {r['to'][:60]}")
    return {"new": len(new), "since": since.isoformat()}


if __name__ == "__main__":
    import psycopg2
    from config import get_config
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    only = [a.upper() for a in sys.argv[1:] if not a.startswith("--")]
    print(run(psycopg2.connect(get_config().database_url), force="--force" in sys.argv, places=only or None))

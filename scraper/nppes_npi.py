"""
New operator NPIs at existing nursing homes (person's choice 2026-12-18:
held cards). See docs/new-sources-feasibility.md, round 2.

A new operator gets its own NPI (National Provider Identifier) as a nursing
facility at the home's address, usually around closing and well before CMS's
CHOW file or owner file shows the sale. CMS publishes every NPI added or
changed each week (download.cms.gov/nppes, "Weekly Incremental"). In the
week of 2026-12-07 there were 73 new nursing facility / assisted living
NPIs, 15 at an existing CMS home's street address, 8 of them new "OPCO,
LLC" companies at Pennsylvania homes we had no card for.

Each run: read the current weekly file if not yet read; keep organization
NPIs enumerated that week with a skilled nursing or nursing facility
taxonomy; tie each to a CMS home by state + city + street (house number and
first street word, directions skipped); skip it when the NPI's name is the
home's CMS licensee (the same operator re-registering), or
when the home has a card from the last 180 days. The rest become pre-
extracted cards, source_type 'npi', held for a person (evals/holds.py).

CMS keeps only the current week's file on its page, so a week with no run is
lost: data/nppes/processed.json lists the weeks read, and
pipeline/source_health.py warns about a gap.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import re
import urllib.request
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from rapidfuzz import fuzz

logger = logging.getLogger(__name__)

PAGE = "https://download.cms.gov/nppes/NPI_Files.html"
BASE = "https://download.cms.gov/nppes/"
SOURCE_NAME = "NPPES weekly NPI registrations (CMS)"
SOURCE_URL = PAGE
USER_AGENT = "Mozilla/5.0 (compatible; nursing-home-live-feed research; +https://yutingfan1209.github.io/nursing-home-live-feed/)"
REPO = Path(__file__).resolve().parent.parent
DIR = REPO / "data" / "nppes"
NURSING_TAXONOMIES = {"314000000X", "313M00000X"}   # skilled nursing facility; nursing facility / intermediate care
RECENT_CARD_DAYS = 180
SAME_NAME = 90
_WEEKLY = re.compile(r"NPPES_Data_Dissemination_(\d{6})_(\d{6})_Weekly(?:_V2)?\.zip", re.I)
_DIR_WORDS = r"(?:N|S|E|W|NE|NW|SE|SW|NORTH|SOUTH|EAST|WEST)\.?"
_FILLER = re.compile(r"\b(LLC|L L C|INC|CORP|CORPORATION|CO|LP|LTD|PLLC|THE|OF|AND|AT|DBA|OPCO|OPERATING|"
                     r"OPERATIONS|OPERATOR|NURSING|REHABILITATION|REHAB|HEALTHCARE|HEALTH|CARE|CENTER|CENTRE|HOME|"
                     r"SNF|FACILITY|SKILLED|LIVING|COMMUNITY|POST|ACUTE)\b")


_ORDINALS = {w: f"{i}{'ST' if i == 1 else 'ND' if i == 2 else 'RD' if i == 3 else 'TH'}" for i, w in enumerate(
    "FIRST SECOND THIRD FOURTH FIFTH SIXTH SEVENTH EIGHTH NINTH TENTH ELEVENTH TWELFTH".split(), 1)}


def street_key(addr: str | None) -> str | None:
    """House number + the street word's first 5 letters, directions skipped,
    ordinals as numbers: "245 East Eighth Street" = "245 8th St",
    "125 W Schoolhouse Lane" = "125 School House Ln" (2026-12-21)."""
    m = re.match(rf"\s*(\d{{1,6}})\s+(?:{_DIR_WORDS}\s+)?([A-Z0-9]{{2,}})", (addr or "").upper())
    return f"{m.group(1)} {_ORDINALS.get(m.group(2), m.group(2))[:5]}" if m else None


def name_core(name: str | None) -> str:
    s = re.sub(r"[^A-Z0-9 ]+", " ", (name or "").upper().replace("&", " AND "))
    return re.sub(r"\s+", " ", _FILLER.sub(" ", s)).strip()


def same_operator(npi_name: str, licensee: str | None) -> bool:
    """The NPI's name is the licensee CMS lists now: a re-registration. Only
    the licensee counts: a new operator often names its company after the
    home ("CLIVEDEN OPCO, LLC" at Cliveden Nursing, licensee CL Operating)."""
    a, b = name_core(npi_name), name_core(licensee)
    return bool(a and b) and (a == b or fuzz.token_sort_ratio(a, b) >= SAME_NAME)


def weekly_links(html: str) -> list[str]:
    return sorted({m.group(0) for m in _WEEKLY.finditer(html)})


def week_of(fname: str) -> tuple[date, date]:
    m = _WEEKLY.search(fname)
    return (datetime.strptime(m.group(1), "%m%d%y").date(), datetime.strptime(m.group(2), "%m%d%y").date())


def _get(url: str, timeout: int = 300) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def new_nursing_npis(rows, start: date) -> list[dict]:
    """Organization NPIs enumerated on/after start with a nursing taxonomy."""
    out = []
    tax_cols = [f"Healthcare Provider Taxonomy Code_{i}" for i in range(1, 16)]
    for r in rows:
        if r.get("Entity Type Code") != "2":
            continue
        if not ({r.get(c) for c in tax_cols} & NURSING_TAXONOMIES):
            continue
        try:
            enum = datetime.strptime(r["Provider Enumeration Date"], "%m/%d/%Y").date()
        except (KeyError, ValueError):
            continue
        if enum < start:
            continue
        out.append({
            "npi": r["NPI"], "name": r["Provider Organization Name (Legal Business Name)"].strip(),
            "other_name": (r.get("Provider Other Organization Name") or "").strip(),
            "address": r["Provider First Line Business Practice Location Address"].strip(),
            "city": r["Provider Business Practice Location Address City Name"].strip(),
            "state": r["Provider Business Practice Location Address State Name"].strip(),
            "enumerated": enum,
        })
    return out


def match_homes(npis: list[dict], homes: list[tuple]) -> list[tuple[dict, tuple]]:
    """homes = (ccn, provider_name, state, city, address, legal_name). One
    home per street key, else no match (two homes on one campus)."""
    idx: dict[tuple, list] = {}
    for h in homes:
        k = street_key(h[4])
        if k:
            idx.setdefault((h[2], (h[3] or "").upper(), k), []).append(h)
    out = []
    for n in npis:
        cand = idx.get((n["state"], n["city"].upper(), street_key(n["address"])), [])
        if len(cand) == 1:
            out.append((n, cand[0]))
    return out


def card(n: dict, home: tuple, week: tuple[date, date]) -> dict:
    ccn, pname, state, city, _, legal = home
    url = f"https://npiregistry.cms.hhs.gov/provider-view/{n['npi']}"
    text = (f"{n['name']} registered a new nursing facility NPI ({n['npi']}) on {n['enumerated']:%b %d, %Y} at "
            f"{n['address'].title()}, {city.title()}, {state}, the address of {pname} (CCN {ccn}), whose licensee in "
            f"CMS's records is {legal or 'not listed'}. A new operator usually gets its own NPI around closing, before "
            f"CMS records the change of ownership; it can also be the same owner re-registering, so this is a "
            f"possible operator change, not a confirmed sale.")
    return {
        "url": url, "title": f"[NPI] {n['name']} at {pname}",
        "published_at": datetime.combine(n["enumerated"], datetime.min.time(), tzinfo=timezone.utc),
        "raw_text": text, "source_type": "npi", "pre_extracted": True, "extraction_model": "nppes_npi",
        "_con_id": f"npi-{n['npi']}",
        "acquiring_entity": n["name"], "seller_entity": None,
        "operator_names": [n["name"]], "facility_names": [pname], "ccns": [ccn], "ccn": ccn,
        "states": [state], "facility_count": 1, "deal_value_m": None, "acquisition_date": None,
        "financing_amount_m": None, "lender": None, "rationale": text,
    }


def _processed() -> dict:
    p = DIR / "processed.json"
    return json.loads(p.read_text()) if p.exists() else {}


def fetch_npi_cards(conn, is_known) -> list[dict]:
    """Cards from the current weekly file, if it wasn't read yet."""
    DIR.mkdir(parents=True, exist_ok=True)
    done = _processed()
    links = weekly_links(_get(PAGE, 60).decode("utf-8", "replace"))
    cards = []
    for fname in links:
        if fname in done:
            continue
        week = week_of(fname)
        data = _get(BASE + fname)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            member = next(m for m in z.namelist() if m.startswith("npidata_pfile") and "fileheader" not in m)
            with z.open(member) as f:
                npis = new_nursing_npis(csv.DictReader(io.TextIOWrapper(f, encoding="utf-8", errors="replace")), week[0])
        with conn.cursor() as cur:
            cur.execute("SELECT ccn, provider_name, provider_state, provider_city, provider_address, legal_business_name FROM cms_facilities")
            pairs = match_homes(npis, cur.fetchall())
            kept = skipped_same = skipped_recent = 0
            for n, home in pairs:
                if same_operator(n["name"], home[5]):
                    skipped_same += 1
                    continue
                cur.execute("""SELECT 1 FROM cms_matches m JOIN deals d ON d.id = m.deal_id
                               WHERE m.ccn = %s AND d.merged_into IS NULL AND d.stage <> 'dismissed'
                                 AND coalesce(d.acquisition_date, d.created_at::date) >= %s LIMIT 1""",
                            (home[0], date.today() - timedelta(days=RECENT_CARD_DAYS)))
                if cur.fetchone():
                    skipped_recent += 1
                    continue
                c = card(n, home, week)
                if not is_known(c["url"]):
                    cards.append(c)
                    kept += 1
        done[fname] = {"read": date.today().isoformat(), "new_nursing_npis": len(npis), "at_cms_homes": len(pairs),
                       "cards": kept, "same_operator": skipped_same, "recent_card": skipped_recent}
        logger.info(f"NPI week {week[0]}..{week[1]}: {len(npis)} new nursing facility NPIs, {len(pairs)} at a CMS home, "
                    f"{kept} possible operator changes ({skipped_same} same operator, {skipped_recent} home has a recent card)")
    (DIR / "processed.json").write_text(json.dumps(done, indent=1))
    return cards


def missed_weeks(done: dict | None = None) -> list[str]:
    """Gaps between the weeks read (each file covers 7 days)."""
    weeks = sorted(week_of(f) for f in (done if done is not None else _processed()))
    return [f"{a[1] + timedelta(days=1)}..{b[0] - timedelta(days=1)}" for a, b in zip(weeks, weeks[1:])
            if (b[0] - a[1]).days > 1]

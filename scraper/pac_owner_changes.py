"""
Hospice and inpatient rehab ownership changes from CMS's owner files
(first version, person's decision 2026-11-23: rehab = inpatient rehab
hospitals; sources = CMS files + news; same feed with a facility-type filter).

CMS publishes no change-of-ownership file for hospices, and its hospital CHOW
file had no rehab hospital sale in the last 12 months (checked 2026-11-23),
so both come from the All Owners files, the same way the nursing home
Ownership file does (scraper/cms_owner_changes.py):

  - Hospice All Owners (quarterly) + Hospice Enrollments (CCN, address)
  - Hospital All Owners (monthly) + Hospital Enrollments, kept to enrollments
    flagged SUBGROUP - REHABILITATION with a rehab hospital CCN (xx3025-3099:
    freestanding rehab hospitals; rehab
    units inside general hospitals are left out, a question for Tyler)

A new 5%+ company owner (direct or indirect) whose association date is in
the last RECENCY_DAYS, with no older 5%+ owner still listed on that provider,
is a sale, unless the provider wasn't in CMS's release before that date
(a new hospice or hospital opening, not a sale) or the only prior owner was
a family trust (estate planning). Banks and fund managers holding 5% of a listed parent's shares
(Truist, T. Rowe Price, Vanguard...) are passive stakes, not buyers, and are
ignored on both sides. The seller is a company direct owner listed in the
release before the change but not the latest. Same-day changes sharing an owner are
one portfolio deal. Every candidate is recorded in cms_owner_change_seen
(hospice and hospital CCNs don't overlap nursing home ones), so each change
becomes a deal once.

Files are cached in data/cms_pac/; the release list is re-read from CMS's
catalog at most every REFRESH_MAX_AGE_DAYS. Sellers come from the release
dated just before each change, downloaded on demand.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import re
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

from pipeline.run_health import health
from scraper.cms_owner_changes import (
    DIRECT_ROLES, INDIRECT_ROLES, PRIOR_OWNER_GRACE_DAYS, _NOT_A_BUYER, _family,
    _group_facility_changes, _pick_buyer, _portfolios,
)

logger = logging.getLogger(__name__)

DATA_JSON = "https://data.cms.gov/data.json"
CACHE = Path(__file__).resolve().parent.parent / "data" / "cms_pac"
REFRESH_MAX_AGE_DAYS = 25
RECENCY_DAYS = 365

KINDS = {
    "hospice": {
        "owners": "Hospice All Owners", "enrollments": "Hospice Enrollments",
        "source_name": "CMS Hospice Ownership Changes",
        "source_url": "https://data.cms.gov/provider-characteristics/hospitals-and-other-facilities/hospice-all-owners",
        "model": "cms_hospice_owner_change", "noun": ("hospice", "hospices"), "label": "Hospice All Owners file",
    },
    "rehab": {
        "owners": "Hospital All Owners", "enrollments": "Hospital Enrollments",
        "source_name": "CMS Inpatient Rehab Ownership Changes",
        "source_url": "https://data.cms.gov/provider-characteristics/hospitals-and-other-facilities/hospital-all-owners",
        "model": "cms_rehab_owner_change", "noun": ("rehab hospital", "rehab hospitals"), "label": "Hospital All Owners file",
    },
}
MODEL_FACILITY_TYPE = {"cms_hospice_owner_change": "hospice", "cms_rehab_owner_change": "rehab"}

# 5% holders of a listed parent's shares: not buyers or sellers
_PASSIVE = re.compile(
    r"\b(VANGUARD|BLACKROCK|T\.? ?ROWE PRICE|STATE STREET|FIDELITY|FMR\b|WELLINGTON MANAGEMENT|"
    r"DIMENSIONAL FUND|CAPITAL RESEARCH|INVESCO|GEODE CAPITAL|NORTHERN TRUST|JPMORGAN CHASE BANK|"
    r"TRUIST BANK|WELLS FARGO BANK|BANK OF AMERICA|MORGAN STANLEY|GOLDMAN SACHS|CHARLES SCHWAB|"
    r"JANUS HENDERSON|PRICE T ROWE|AMERIPRISE|BAILLIE GIFFORD|ALLIANCEBERNSTEIN|NUVEEN)\b", re.I)


# ── CMS files ────────────────────────────────────────────────────────────

def _releases(title: str, catalog: list[dict]) -> list[tuple[str, str]]:
    """(release title, csv url) for one dataset, newest first."""
    out = []
    for x in catalog:
        if x.get("title", "").startswith(title + " :"):
            url = next((z.get("downloadURL") for z in x.get("distribution", [])
                        if (z.get("downloadURL") or "").endswith(".csv")), None)
            if url:
                out.append((x["title"], url))
    return sorted(out, key=lambda t: t[0].split(" : ")[-1], reverse=True)


def _get(url: str) -> Path:
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / url.rsplit("/", 1)[-1]
    if not path.exists():
        r = requests.get(url, timeout=300)
        r.raise_for_status()
        path.write_bytes(r.content)
        time.sleep(1)
    return path


def files(kind: str, catalog: list[dict] | None = None) -> dict:
    """{"latest": path, "enrollments": path, "release": fn(day) -> (owners path,
    enrollments path) of the last release dated before that day, or None}.
    Files are downloaded only when needed; the catalog is re-read when the
    cached release list is older than REFRESH_MAX_AGE_DAYS."""
    k = KINDS[kind]
    state = CACHE / f"{kind}.json"
    known = json.loads(state.read_text()) if state.exists() else {}
    stale = (not known or "enrollment_releases" not in known
             or (datetime.now(timezone.utc) - datetime.fromisoformat(known["checked"])).days >= REFRESH_MAX_AGE_DAYS)
    if stale:
        if catalog is None:
            catalog = requests.get(DATA_JSON, timeout=120).json()["dataset"]
        known = {"checked": datetime.now(timezone.utc).isoformat(),
                 "owners": [(t.split(" : ")[-1], u) for t, u in _releases(k["owners"], catalog)],
                 "enrollment_releases": [(t.split(" : ")[-1], u) for t, u in _releases(k["enrollments"], catalog)]}
        CACHE.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps(known, indent=1))
    owners, enrolls = known["owners"], known["enrollment_releases"]

    def release(day: date):
        o = next(((d, u) for d, u in owners[1:] if date.fromisoformat(d) < day), None)
        if not o:
            return None
        # the enrollment file published with it (dates differ by a day or two)
        e = min(enrolls, key=lambda x: abs((date.fromisoformat(x[0]) - date.fromisoformat(o[0])).days))
        return _get(o[1]), _get(e[1])
    return {"latest": _get(owners[0][1]), "enrollments": _get(enrolls[0][1]), "release": release,
            "owner_releases": owners, "enrollment_releases": enrolls}


def _rows(path: Path) -> list[dict]:
    with open(path, encoding="latin-1", newline="") as f:
        return list(csv.DictReader(f))


def _day(s: str) -> date | None:
    try:
        return datetime.strptime(s.strip(), "%m/%d/%Y").date()
    except (ValueError, AttributeError):
        return None


def is_rehab_hospital_ccn(ccn: str) -> bool:
    """Freestanding inpatient rehab hospitals are numbered xx3025-xx3099.
    CMS's SUBGROUP - REHABILITATION flag also marks general hospitals that
    only have a rehab unit (CCN xxT...) or are listed under their main
    number (Medical City Decatur 450271): those are left out, Tyler's open
    question 4 (2026-11-30 backfill: 6 of 15 flagged hospitals)."""
    tail = (ccn or "").strip()[2:]
    return len(tail) == 4 and tail.isdigit() and 3025 <= int(tail) <= 3099


def _providers(kind: str, path: Path) -> dict[str, dict]:
    """enrollment id -> {ccn, name, state, city} for the providers in scope."""
    out = {}
    for r in _rows(path):
        if kind == "rehab" and (r.get("SUBGROUP - REHABILITATION") != "Y" or not is_rehab_hospital_ccn(r.get("CCN"))):
            continue
        if not r.get("CCN"):
            continue
        out[r["ENROLLMENT ID"]] = {"ccn": r["CCN"], "name": (r.get("DOING BUSINESS AS NAME") or r["ORGANIZATION NAME"]).strip(),
                                   "legal": r["ORGANIZATION NAME"].strip(), "state": r.get("STATE"), "city": r.get("CITY")}
    return out


def _owner(r: dict) -> str:
    return (r.get("ORGANIZATION NAME - OWNER") or " ".join(
        x for x in (r.get("FIRST NAME - OWNER"), r.get("LAST NAME - OWNER")) if x)).strip()


def _passive(r: dict) -> bool:
    return r.get("FINANCIAL INSTITUTION - OWNER") == "Y" or bool(_PASSIVE.search(_owner(r)))


# ── changes ──────────────────────────────────────────────────────────────

def candidates(kind: str, fs: dict[str, Path], seen: set | None = None, today: date | None = None):
    """(rows, by_facility changes, sellers) for one kind, from the files alone."""
    providers = _providers(kind, fs["enrollments"])
    latest = [r for r in _rows(fs["latest"]) if r["ENROLLMENT ID"] in providers]
    roles = DIRECT_ROLES + INDIRECT_ROLES
    since = (today or date.today()) - timedelta(days=RECENCY_DAYS)
    seen = seen or set()

    stakes = defaultdict(list)          # enrollment -> (owner, start) of non-passive 5%+ owners
    for r in latest:
        if r["ROLE TEXT - OWNER"] in roles and not _passive(r) and _day(r["ASSOCIATION DATE - OWNER"]):
            stakes[r["ENROLLMENT ID"]].append((_owner(r).upper(), _day(r["ASSOCIATION DATE - OWNER"])))

    rows = []
    for r in latest:
        start = _day(r["ASSOCIATION DATE - OWNER"])
        name = _owner(r)
        if (r["TYPE - OWNER"] != "O" or r["ROLE TEXT - OWNER"] not in roles or not start or start < since
                or _passive(r) or _NOT_A_BUYER.search(name)):
            continue
        p = providers[r["ENROLLMENT ID"]]
        if (p["ccn"], name, start) in seen:
            continue
        pct = r.get("PERCENTAGE OWNERSHIP")
        rows.append({"ccn": p["ccn"], "enrollment": r["ENROLLMENT ID"], "owner_name": name,
                     "owner_role": r["ROLE TEXT - OWNER"], "ownership_start_date": start,
                     "ownership_percentage": float(pct) if pct not in (None, "") else None,
                     "provider_name": p["name"], "provider_legal": p["legal"], "provider_state": p["state"],
                     "provider_city": p["city"]})

    by_facility = _group_facility_changes(rows)
    enroll_of = {r["ccn"]: r["enrollment"] for r in rows}
    # an older 5%+ owner still listed: a restructure or a new parent above the old owners
    restructures = {k for k in by_facility
                    if any(s < k[1] - timedelta(days=PRIOR_OWNER_GRACE_DAYS) for _, s in stakes[enroll_of[k[0]]])}
    changes = {k: v for k, v in by_facility.items() if k not in restructures}

    # The release before each change: a CCN it doesn't list is a new provider,
    # not a sale. The seller is a company direct owner it lists that the latest
    # release doesn't (matched by CCN: a sale often brings a new enrollment ID).
    # A family trust handing a provider to a company is estate planning.
    sellers, new_providers, family = {}, set(), set()
    now_direct = {(providers[r["ENROLLMENT ID"]]["ccn"], _owner(r).upper())
                  for r in latest if r["ROLE TEXT - OWNER"] in DIRECT_ROLES}
    by_release = defaultdict(list)
    for key in changes:
        rel = fs["release"](key[1]) if fs.get("release") else None
        if rel:
            by_release[rel].append(key)
    for (owners_path, enroll_path), keys in by_release.items():
        ccn_of = {r["ENROLLMENT ID"]: r["CCN"] for r in _rows(enroll_path) if r.get("CCN")}
        wanted = {c for c, _ in keys}
        listed, before = set(), defaultdict(list)
        for r in _rows(owners_path):
            c = ccn_of.get(r["ENROLLMENT ID"])
            if c in wanted:
                listed.add(c)
                if (r["TYPE - OWNER"] == "O" and r["ROLE TEXT - OWNER"] in DIRECT_ROLES and not _passive(r)
                        and (c, _owner(r).upper()) not in now_direct):
                    before[c].append(_owner(r))
        for key in keys:
            c = key[0]
            if c not in listed:
                new_providers.add(key)
            elif before[c]:
                sellers[c] = before[c][0]
                if all(_NOT_A_BUYER.search(n) and re.search(r"\bTRUST\b", n, re.I) for n in before[c]):
                    family.add(key)
    changes = {k: v for k, v in changes.items() if k not in new_providers | family}
    logger.info(f"CMS {kind}: {len(new_providers)} new providers and {len(family)} family-trust transfers left out")
    return rows, changes, sellers, len(restructures)


def build(kind: str, rows: list[dict], changes: dict, sellers: dict) -> tuple[list[dict], int]:
    articles, internal = [], 0
    for group in sorted(_portfolios(changes), key=lambda g: g[0][1]):
        members = [(ccn, _pick_buyer(changes[(ccn, start)]), changes[(ccn, start)]) for ccn, start in group]
        counts = defaultdict(int)
        for _, b, _ in members:
            counts[b["owner_name"].upper()] += 1
        lead = max(counts, key=lambda n: (counts[n], -len(n)))
        members.sort(key=lambda m: m[1]["owner_name"].upper() != lead)
        if _family(lead) and _family(lead) in {_family(sellers[c]) for c, _, _ in members if c in sellers}:
            internal += len(members)
            continue
        articles.append(_article(kind, group[0][1], members, sellers))
    return articles, internal


def _article(kind: str, start: date, members: list, sellers: dict) -> dict:
    k = KINDS[kind]
    buyer = members[0][1]["owner_name"]
    ccns = [c for c, _, _ in members]
    names = [b["provider_name"] for _, b, _ in members]
    states = sorted({b["provider_state"] for _, b, _ in members if b["provider_state"]})
    others = sorted({r["owner_name"] for _, _, rs in members for r in rs} - {buyer})
    seller_names = [sellers[c] for c in ccns if c in sellers]
    seller = max(set(seller_names), key=seller_names.count) if seller_names else None
    one, many = k["noun"]
    noun = one if len(ccns) == 1 else many
    s = start.isoformat()
    slug = re.sub(r"[^a-z0-9]+", "-", buyer.lower()).strip("-")
    lines = [f"CMS {k['label']}: new owner", "",
             f"New owner: {buyer} ({'; '.join(sorted({b['owner_role'].lower() for _, b, _ in members}))}), associated since {s}",
             f"Prior owner no longer listed: {seller or 'not found in the earlier CMS release'}",
             f"{noun.capitalize()} ({len(ccns)}):",
             *[f"  - {b['provider_name']}, {b['provider_city']}, {b['provider_state']} (CCN {c})" for c, b, _ in members]]
    if others:
        lines.append(f"Other new owners on the same date: {'; '.join(others)}")
    return {
        "url": f"{k['source_url']}#owner-{slug}-{s}",
        "title": f"[CMS {kind.capitalize()} Ownership] {buyer} became owner of {len(ccns)} {noun} ({', '.join(states)})",
        "published_at": datetime.combine(start, datetime.min.time()).replace(tzinfo=timezone.utc),
        "raw_text": "\n".join(lines), "source_name": k["source_name"], "source_url": k["source_url"],
        "source_type": "chow", "pre_extracted": True, "extraction_model": k["model"],
        "acquiring_entity": buyer, "seller_entity": seller, "operator_names": [buyer] + others,
        "facility_names": names, "states": states, "facility_count": len(ccns), "deal_value_m": None,
        "acquisition_date": s, "financing_amount_m": None, "lender": None,
        "rationale": f"CMS {k['label']} lists {buyer} as a new owner of {len(ccns)} {noun} since {s}"
                     + (f"; prior owner {seller} no longer listed." if seller else "."),
        "ccns": ccns, "_ccn_names": {c: (b["provider_name"], b["provider_state"]) for c, b, _ in members},
        "_cms_change_id": f"{kind}|{buyer.upper()}|{s}",
    }


# ── person-to-person sales (2026-11-30) ─────────────────────────────────
# The owner diff above only reads company owners, so a hospice sold by one
# set of individuals to another never made a card: ~70 a year (39 CA, 22 TX,
# 10/2025 vs 10/2026 files), which left CA and TX at 3-4 cards per 100
# hospices against 6-13 elsewhere. A provider whose direct 5%+ owners are all
# individuals, all associated within the window and within INDIVIDUAL_GROUP_DAYS
# of each other, none listed in the release before (which did list the
# provider and its owners), is a sale. A shared surname across old and new
# owners is a family handover and left out. People's names are never stored:
# the card says "an individual owner" (person's decision 2026-11-30; the
# repo and site are public).
INDIVIDUAL_GROUP_DAYS = 90
INDIVIDUAL_LATE_DAYS = 400
INDIVIDUAL_SEEN_NAME = "INDIVIDUAL OWNERS"


def _surname(r: dict) -> str:
    return (r.get("LAST NAME - OWNER") or "").strip().upper()


def individual_sales(kind: str, fs: dict, seen: set, today: date | None = None,
                     skip_ccns=frozenset()) -> tuple[list[dict], list[dict]]:
    """-> (articles, seen rows)."""
    since = (today or date.today()) - timedelta(days=RECENCY_DAYS)
    providers = _providers(kind, fs["enrollments"])
    direct = defaultdict(list)
    for r in _rows(fs["latest"]):
        if r["ENROLLMENT ID"] in providers and r["ROLE TEXT - OWNER"] in DIRECT_ROLES and not _passive(r):
            direct[r["ENROLLMENT ID"]].append(r)
    cands = {}
    for eid, rs in direct.items():
        p = providers[eid]
        days = [_day(r["ASSOCIATION DATE - OWNER"]) for r in rs]
        if p["ccn"] in skip_ccns or any(r["TYPE - OWNER"] != "I" for r in rs) or None in days:
            continue
        start = min(days)
        if (max(days) - start).days > INDIVIDUAL_GROUP_DAYS or (p["ccn"], INDIVIDUAL_SEEN_NAME, start) in seen:
            continue
        cands[(p["ccn"], start)] = (p, rs)
    # Compared with the release before the owners' date; owners CMS dates
    # earlier than the window are compared with the release before the
    # latest (a sale CMS was told about late: 46 of ~70 in 10/2025-10/2026)
    latest_day = date.fromisoformat(fs["owner_releases"][0][0]) if fs.get("owner_releases") else None
    by_release = defaultdict(list)
    for key in cands:
        when = key[1] if key[1] >= since or not latest_day else latest_day
        if (when - key[1]).days > INDIVIDUAL_LATE_DAYS:
            continue  # owners dated years back: CMS filling in its data (2023 files), not a sale
        rel = fs["release"](when) if fs.get("release") else None
        if rel:
            by_release[rel].append(key)
    articles, seen_rows = [], []
    for (owners_path, enroll_path), keys in by_release.items():
        ccn_of = {r["ENROLLMENT ID"]: r["CCN"] for r in _rows(enroll_path) if r.get("CCN")}
        wanted = {c for c, _ in keys}
        before = defaultdict(list)
        for r in _rows(owners_path):
            c = ccn_of.get(r["ENROLLMENT ID"])
            if c in wanted and r["ROLE TEXT - OWNER"] in DIRECT_ROLES and not _passive(r):
                before[c].append(r)
        for ccn, start in keys:
            p, now = cands[(ccn, start)]
            old = before.get(ccn)
            if not old:
                continue  # not in the release before (an opening), or no owners listed then
            if {_owner(r).upper() for r in old} & {_owner(r).upper() for r in now}:
                continue
            old_days = [d for d in (_day(r["ASSOCIATION DATE - OWNER"]) for r in old) if d]
            if old_days and start <= max(old_days):
                continue  # same date as the owners it replaces: a name correction, not a sale
            if {_surname(r) for r in old if r["TYPE - OWNER"] == "I"} & {_surname(r) for r in now} - {""}:
                continue  # family handover
            companies = sorted({_owner(r) for r in old if r["TYPE - OWNER"] == "O"})
            late = latest_day if start < since else None
            articles.append(_individual_article(kind, p, start, len(now), companies, len(old) - len(companies),
                                                late.isoformat() if late else None))
            seen_rows.append({"ccn": ccn, "owner_name": INDIVIDUAL_SEEN_NAME, "ownership_start_date": start})
    return articles, seen_rows


def _individual_article(kind: str, p: dict, start: date, n_new: int, old_companies: list, n_old_people: int,
                        listed: str | None = None) -> dict:
    k = KINDS[kind]
    one, _ = k["noun"]
    s = start.isoformat()
    buyer = "an individual owner" if n_new == 1 else f"{n_new} individual owners"
    seller = "; ".join(old_companies) or None
    prior = ("; ".join(old_companies) + (f" and {n_old_people} individual owner(s)" if n_old_people else "")
             if old_companies else f"{n_old_people} individual owner{'s' if n_old_people != 1 else ''}")
    lines = [f"CMS {k['label']}: new owners", "",
             f"New direct owners: {buyer} (5% or greater), associated since {s}",
             f"Prior direct owners no longer listed: {prior}",
             f"{one.capitalize()}: {p['name']}, {p['city']}, {p['state']} (CCN {p['ccn']})",
             *([f"CMS first listed the new owners in its {listed} file"] if listed else []),
             "CMS lists the owners by name; this card doesn't name private individuals."]
    return {
        "url": f"{k['source_url']}#individuals-{p['ccn']}-{s}",
        "title": f"[CMS {kind.capitalize()} Ownership] {p['name']} ({p['state']}): all owners replaced by {buyer}",
        "published_at": datetime.combine(start, datetime.min.time()).replace(tzinfo=timezone.utc),
        "raw_text": "\n".join(lines), "source_name": k["source_name"], "source_url": k["source_url"],
        "source_type": "chow", "pre_extracted": True, "extraction_model": k["model"],
        # no buyer name: it isn't one, and the deals table's semantic unique
        # index (buyer, states, date, count) would fold two same-day CA cards
        # into one (38 of 238 on the first store); the site reads the
        # description from the rationale (deal_labels.buyer_fields)
        "acquiring_entity": None, "seller_entity": seller, "operator_names": [],
        "facility_names": [p["name"]], "states": [p["state"]], "facility_count": 1, "deal_value_m": None,
        "acquisition_date": s, "financing_amount_m": None, "lender": None,
        "rationale": f"CMS {k['label']}: all direct 5%+ owners of {p['name']} were replaced by {buyer} "
                     f"from {s}; the previous owners ({prior}) are no longer listed"
                     + (f" (CMS first listed the new owners in its {listed} file)." if listed else "."),
        "ccns": [p["ccn"]], "_ccn_names": {p["ccn"]: (p["name"], p["state"])},
        "_cms_change_id": f"{kind}|individuals|{p['ccn']}|{s}",
    }


# ── re-enrollment: same CCN, new enrollment ID (2026-11-24) ─────────────
# A provider sold without the buyer taking over the seller's enrollment
# (for a hospice, any sale within 36 months of enrolling) keeps its CCN but
# gets a new enrollment ID under the buyer's legal name. The owner diff above
# misses these when the new enrollment's owners carry old association dates
# (7/2026 -> 9/2026 hospice files: 10 such CCNs, none in the 43 owner-diff
# cards). Old and new enrollments sharing a company owner (or the same legal
# name) are a company moving its own provider, not a sale.

def _enrollment_index(kind: str, path: Path) -> dict[str, dict]:
    """ccn -> {ids, legal, name, state, city} for providers in scope."""
    out: dict[str, dict] = {}
    for r in _rows(path):
        if kind == "rehab" and (r.get("SUBGROUP - REHABILITATION") != "Y" or not is_rehab_hospital_ccn(r.get("CCN"))):
            continue
        c = (r.get("CCN") or "").strip()
        if not c:
            continue
        p = out.setdefault(c, {"ids": set(), "legal": r["ORGANIZATION NAME"].strip(),
                               "name": (r.get("DOING BUSINESS AS NAME") or r["ORGANIZATION NAME"]).strip(),
                               "state": r.get("STATE"), "city": r.get("CITY")})
        p["ids"].add(r["ENROLLMENT ID"])
    return out


def _company_owners(path: Path, ids: set) -> dict[str, list[str]]:
    """enrollment id -> 5%+ company owners (direct first), passive holders left out."""
    out: dict[str, list[str]] = defaultdict(list)
    roles = DIRECT_ROLES + INDIRECT_ROLES
    for r in sorted(_rows(path), key=lambda r: r["ROLE TEXT - OWNER"] not in DIRECT_ROLES):
        if (r["ENROLLMENT ID"] in ids and r["TYPE - OWNER"] == "O" and r["ROLE TEXT - OWNER"] in roles
                and not _passive(r)):
            name = _owner(r).upper()
            if name not in out[r["ENROLLMENT ID"]]:
                out[r["ENROLLMENT ID"]].append(name)
    return out


def _legal_key(name: str) -> str:
    return " ".join(re.sub(r"\b(INC|LLC|L L C|CORP|CORPORATION|LP|LTD|CO|COMPANY|THE|PLLC|PC)\b|[^A-Z0-9 ]", " ",
                           name.upper()).split())


# Words too common to tie two organizations together
_GENERIC = set("""HOSPICE HOME HOMES HEALTH HEALTHCARE CARE COMMUNITY COMMUNITIES CENTER CENTERS SERVICES SERVICE
MEDICAL REGIONAL MEMORIAL HOSPITAL HOSPITALS SYSTEM SYSTEMS ASSOCIATION PARTNERS GROUP HOLDINGS LIFE FAMILY
PALLIATIVE NURSING REHABILITATION REHAB SAINT COUNTY DISTRICT NORTH SOUTH EAST WEST CENTRAL NORTHWEST NORTHEAST
SOUTHWEST SOUTHEAST GREATER AMERICA AMERICAN UNITED NATIONAL TEXAS FLORIDA GEORGIA MICHIGAN OHIO CALIFORNIA
CAROLINA VIRGINIA TENNESSEE WISCONSIN ISLAND VALLEY AGENCY HOLDING CAPITAL FUND SERIES""".split())


POS_LAG_DAYS = 270


def _related_names(a: str, b: str) -> bool:
    """Share a distinctive word (PRISMA HEALTH TUOMEY / PRISMA HEALTH-MIDLANDS):
    a nonprofit system moving its own provider, which lists no company owner
    to compare. Errs towards leaving a sale out."""
    def words(s):
        return {w for w in _legal_key(s).split() if len(w) >= 4 and w not in _GENERIC}
    return bool(words(a) & words(b))


def reenrollments(kind: str, fs: dict, seen: set, pos_dates: dict | None = None,
                  skip_ccns: set | None = None, today: date | None = None) -> tuple[list[dict], int]:
    """(events, internal moves) between consecutive enrollment releases of the
    last RECENCY_DAYS. Each event: ccn, old/new legal names, the new
    enrollment's company owners, window (old release, new release) and the
    POS change-of-ownership date when it falls in that window."""
    since = (today or date.today()) - timedelta(days=RECENCY_DAYS)
    pos_dates, skip_ccns = pos_dates or {}, skip_ccns or set()
    enrolls = [(date.fromisoformat(d), u) for d, u in fs["enrollment_releases"]]
    owners = [(date.fromisoformat(d), u) for d, u in fs["owner_releases"]]
    seen_ccn_days = defaultdict(list)
    for c, _, d in seen:
        seen_ccn_days[c].append(d)

    def owner_file(day):
        return _get(min(owners, key=lambda o: abs((o[0] - day).days))[1])

    events, internal = [], 0
    for (new_day, new_url), (old_day, old_url) in zip(enrolls, enrolls[1:]):
        if new_day < since:
            break
        new, old = _enrollment_index(kind, _get(new_url)), _enrollment_index(kind, _get(old_url))
        moved = [c for c in new if c in old and not (new[c]["ids"] & old[c]["ids"]) and c not in skip_ccns]
        if not moved:
            continue
        new_own = _company_owners(owner_file(new_day), set().union(*(new[c]["ids"] for c in moved)))
        old_own = _company_owners(owner_file(old_day), set().union(*(old[c]["ids"] for c in moved)))
        for c in moved:
            n_owners = [o for i in sorted(new[c]["ids"]) for o in new_own.get(i, [])]
            o_owners = {o for i in old[c]["ids"] for o in old_own.get(i, [])}
            # name overlap counts only when no unrelated company owner is
            # listed: a buyer often keeps the name in a new LLC (Hospice of
            # Lubbock -> CP TX Holdings)
            related = (any(_related_names(old[c]["legal"], o) for o in n_owners) if n_owners
                       else _related_names(old[c]["legal"], new[c]["legal"]))
            if _legal_key(new[c]["legal"]) == _legal_key(old[c]["legal"]) or (set(n_owners) & o_owners) or related:
                internal += 1
                continue
            # enrollment files lag the sale by up to ~9 months (Linkenz -> CHS
            # of Michigan: POS 2025-10-01, enrollment change in the 7/2026 file)
            pos = pos_dates.get(c)
            when = pos if pos and old_day - timedelta(days=POS_LAG_DAYS) <= pos <= new_day + timedelta(days=30) else None
            key_day = when or new_day
            if (c, new[c]["legal"].upper(), key_day) in seen or any(
                    isinstance(d, date) and abs((d - key_day).days) <= 120 for d in seen_ccn_days[c]):
                continue
            events.append({"ccn": c, "old_legal": old[c]["legal"], "new_legal": new[c]["legal"],
                           "name": new[c]["name"], "state": new[c]["state"], "city": new[c]["city"],
                           "owners": n_owners, "window": (old_day, new_day), "date": when, "key_day": key_day})
    return events, internal


def _reenrollment_articles(kind: str, events: list[dict]) -> list[dict]:
    """Same buyer (5%+ company owner if listed, else the new legal name) in
    the same release window -> one card."""
    k = KINDS[kind]
    groups = defaultdict(list)
    for e in events:
        buyer = e["owners"][0] if e["owners"] else e["new_legal"].upper()
        groups[(buyer, e["window"])].append(e)
    out = []
    for (buyer, (old_day, new_day)), es in sorted(groups.items(), key=lambda g: g[0][1][1]):
        es.sort(key=lambda e: e["ccn"])
        one, many = k["noun"]
        noun = one if len(es) == 1 else many
        dates = sorted({e["date"] for e in es if e["date"]})
        when = dates[0] if dates else None
        sellers = sorted({e["old_legal"] for e in es})
        states = sorted({e["state"] for e in es if e["state"]})
        timing = (f"CMS change-of-ownership date {when.isoformat()} (Provider of Services file)" if when
                  else f"between CMS's {old_day.isoformat()} and {new_day.isoformat()} enrollment files")
        lines = [f"CMS {kind} enrollment file: same CCN, new enrollment", "",
                 f"New enrolled organization: {', '.join(sorted({e['new_legal'] for e in es}))}"
                 + (f" (5%+ owner: {buyer})" if es[0]["owners"] else ""),
                 f"Previous enrolled organization: {'; '.join(sellers)}",
                 f"When: {timing}",
                 f"{noun.capitalize()} ({len(es)}):",
                 *[f"  - {e['name']}, {e['city']}, {e['state']} (CCN {e['ccn']})" for e in es]]
        slug = re.sub(r"[^a-z0-9]+", "-", buyer.lower()).strip("-")
        day = when or new_day
        out.append({
            "url": f"{k['source_url']}#enrollment-{slug}-{day.isoformat()}",
            "title": f"[CMS {kind.capitalize()} Enrollment] {buyer} took over {len(es)} {noun} ({', '.join(states)})",
            "published_at": datetime.combine(new_day, datetime.min.time()).replace(tzinfo=timezone.utc),
            "raw_text": "\n".join(lines), "source_name": k["source_name"], "source_url": k["source_url"],
            "source_type": "chow", "pre_extracted": True, "extraction_model": k["model"],
            "acquiring_entity": buyer, "seller_entity": "; ".join(sellers),
            "operator_names": sorted({e["new_legal"] for e in es}),
            "facility_names": [e["name"] for e in es], "states": states, "facility_count": len(es),
            "deal_value_m": None, "acquisition_date": when.isoformat() if when else None,
            "financing_amount_m": None, "lender": None,
            "rationale": (f"The same Medicare CCN{'s' if len(es) > 1 else ''} moved from {'; '.join(sellers)} to a new "
                          f"enrollment under {buyer}, {timing}; a new enrollment on an existing CCN is how CMS "
                          "records a sale where the buyer doesn't take over the seller's enrollment."),
            "ccns": [e["ccn"] for e in es], "_ccn_names": {e["ccn"]: (e["name"], e["state"]) for e in es},
            "_cms_change_id": f"{kind}-enrollment|{buyer}|{day.isoformat()}",
        })
    return out


# ── POS (iQIES) change-of-ownership dates for hospices ───────────────────
POS_TITLE = "Provider of Services File - Internet Quality Improvement and Evaluation System"
POS_HOSPICE_TYPE = "12"


def pos_hospice_dates(catalog: list[dict] | None = None) -> dict[str, date]:
    """ccn -> CHOW_DT of the most recent change of ownership, from the latest
    quarterly iQIES POS file (~230 MB, cached; release list re-read every
    REFRESH_MAX_AGE_DAYS)."""
    state = CACHE / "pos.json"
    known = json.loads(state.read_text()) if state.exists() else {}
    if not known or (datetime.now(timezone.utc) - datetime.fromisoformat(known["checked"])).days >= REFRESH_MAX_AGE_DAYS:
        if catalog is None:
            catalog = requests.get(DATA_JSON, timeout=120).json()["dataset"]
        rel = _releases(POS_TITLE, catalog)
        known = {"checked": datetime.now(timezone.utc).isoformat(), "latest": rel[0][1] if rel else None}
        CACHE.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps(known))
    if not known.get("latest"):
        return {}
    out = {}
    with open(_get(known["latest"]), encoding="latin-1", newline="") as f:
        for r in csv.DictReader(f):
            if r.get("prvdr_type_id") == POS_HOSPICE_TYPE and _day(r.get("chow_dt") or ""):
                out[r["prvdr_num"].strip()] = _day(r["chow_dt"])
    return out


def _seen(conn) -> set:
    with conn.cursor() as cur:
        cur.execute("SELECT ccn, owner_name, start_date FROM cms_owner_change_seen")
        return set(cur.fetchall())


def _mark_seen(conn, rows: list[dict]) -> None:
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO cms_owner_change_seen (ccn, owner_name, start_date) VALUES (%s, %s, %s) "
                        "ON CONFLICT DO NOTHING", [(r["ccn"], r["owner_name"], r["ownership_start_date"]) for r in rows])


def ensure_source(conn, kind: str) -> str:
    k = KINDS[kind]
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO sources (name, url, source_type, last_fetched_at) VALUES (%s, %s, 'chow', NOW())
                       ON CONFLICT (url) DO UPDATE SET last_fetched_at = NOW() RETURNING id""",
                    (k["source_name"], k["source_url"]))
        return cur.fetchone()[0]


def fetch_pac_owner_change_deals(conn, kinds=("hospice", "rehab"), mark_seen: bool = True) -> list[dict]:
    """New hospice and rehab hospital owner changes as pre-extracted articles
    (source_id set) ready for process_article."""
    out, catalog = [], None
    for kind in kinds:
        try:
            fs = files(kind, catalog)
            seen = _seen(conn)
            rows, changes, sellers, restructures = candidates(kind, fs, seen)
            articles, internal = build(kind, rows, changes, sellers)
            pos = {}
            if kind == "hospice":
                try:
                    pos = pos_hospice_dates(catalog)
                except Exception as e:
                    logger.warning(f"POS hospice CHOW dates skipped: {e}")
            events, moved_internal = reenrollments(kind, fs, seen, pos, skip_ccns={c for c, _ in changes})
            articles += _reenrollment_articles(kind, events)
            people, people_rows = individual_sales(kind, fs, seen, skip_ccns={c for c, _ in changes} | {e["ccn"] for e in events})
            articles += people
            sid = ensure_source(conn, kind)
            for a in articles:
                a["source_id"] = sid
            if mark_seen:
                _mark_seen(conn, rows + people_rows + [{"ccn": e["ccn"], "owner_name": e["new_legal"].upper(),
                                                        "ownership_start_date": e["key_day"]} for e in events])
            if pos:
                since = date.today() - timedelta(days=RECENCY_DAYS)
                covered = {c for c, _ in changes} | {e["ccn"] for e in events} | {a["ccns"][0] for a in people} | {c for c, _, _ in seen}
                missed = sorted(c for c, d in pos.items() if d >= since and c not in covered)
                if missed:
                    logger.info(f"POS: {len(missed)} hospice CHOWs dated in the last year with no card "
                                f"(owners and enrollment unchanged in CMS files): {', '.join(missed)}")
            logger.info(f"CMS {kind} ownership: {len(rows)} new owner rows -> {len(changes) + restructures} provider "
                        f"changes, {restructures + internal} restructures; {len(events)} re-enrollments "
                        f"({moved_internal} internal moves left out) -> {len(articles)} deals")
            health.attempted(f"CMS {kind} ownership changes", len(articles))
            out += articles
        except Exception as e:
            logger.warning(f"CMS {kind} ownership changes skipped: {e}")
            health.source_failed(f"CMS {kind} ownership changes", e)
    return out

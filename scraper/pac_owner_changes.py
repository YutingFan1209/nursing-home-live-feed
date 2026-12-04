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
    units inside general hospitals are left out, a question for the reviewer)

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
    # general hospitals with an inpatient rehab unit (reviewer Q4, 2026-12-01):
    # the hospital's sale carries the unit, kept apart from rehab hospitals
    "rehab_unit": {
        "owners": "Hospital All Owners", "enrollments": "Hospital Enrollments",
        "source_name": "CMS Hospital Rehab Unit Ownership Changes",
        "source_url": "https://data.cms.gov/provider-characteristics/hospitals-and-other-facilities/hospital-all-owners",
        "model": "cms_rehab_unit_owner_change",
        "noun": ("hospital with a rehab unit", "hospitals with a rehab unit"), "label": "Hospital All Owners file",
        "prefix": "Hospital Rehab Unit",
    },
    # home health joins hospice "under the same umbrella" (reviewer, 2026-12-03).
    # Same owner-file format; the enrollment file also lists each branch office
    # under its own CCN, and only main agencies are kept (person's call
    # 2026-12-03): an agency's sale carries its branches
    "home_health": {
        "owners": "Home Health Agency All Owners", "enrollments": "Home Health Agency Enrollments",
        "source_name": "CMS Home Health Ownership Changes",
        "source_url": "https://data.cms.gov/provider-characteristics/hospitals-and-other-facilities/home-health-agency-all-owners",
        "model": "cms_home_health_owner_change", "noun": ("home health agency", "home health agencies"),
        "label": "Home Health Agency All Owners file", "prefix": "Home Health",
    },
}
MODEL_FACILITY_TYPE = {"cms_hospice_owner_change": "hospice", "cms_rehab_owner_change": "rehab",
                       "cms_rehab_unit_owner_change": "rehab", "cms_home_health_owner_change": "home_health"}


def _prefix(kind: str) -> str:
    return KINDS[kind].get("prefix") or kind.capitalize()


def _in_scope(kind: str, r: dict) -> bool:
    """An enrollment row belongs to this kind (hospital files hold both rehab kinds)."""
    if kind == "rehab":
        return r.get("SUBGROUP - REHABILITATION") == "Y" and is_rehab_hospital_ccn(r.get("CCN"))
    if kind == "rehab_unit":
        return r.get("SUBGROUP - REHABILITATION") == "Y" and not is_rehab_hospital_ccn(r.get("CCN"))
    if kind == "home_health":
        return (r.get("PRACTICE LOCATION TYPE") or "").strip().upper() != "HHA BRANCH"
    return True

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


def enrolled_ccns(kind: str) -> set[str] | None:
    """CCNs in CMS's latest enrollment file for this kind; a sold hospice
    missing from it has since left Medicare (closed, or its enrollment ended).
    None when the file can't be read: no flag rather than a wrong one."""
    try:
        return {r["CCN"].strip() for r in _rows(files(kind)["enrollments"]) if (r.get("CCN") or "").strip()}
    except Exception as e:  # noqa: BLE001 — the export must not fail on this
        logger.warning(f"{kind} enrollment file unreadable, no left-Medicare flags: {e}")
        return None


def _day(s: str) -> date | None:
    try:
        return datetime.strptime(s.strip(), "%m/%d/%Y").date()
    except (ValueError, AttributeError):
        return None


def is_rehab_hospital_ccn(ccn: str) -> bool:
    """Freestanding inpatient rehab hospitals are numbered xx3025-xx3099.
    CMS's SUBGROUP - REHABILITATION flag also marks general hospitals that
    only have a rehab unit (CCN xxT...) or are listed under their main
    number (Medical City Decatur 450271): those are left out, the reviewer's open
    question 4 (2026-11-30 backfill: 6 of 15 flagged hospitals)."""
    tail = (ccn or "").strip()[2:]
    return len(tail) == 4 and tail.isdigit() and 3025 <= int(tail) <= 3099


def _providers(kind: str, path: Path) -> dict[str, dict]:
    """enrollment id -> {ccn, name, state, city} for the providers in scope."""
    out = {}
    for r in _rows(path):
        if not _in_scope(kind, r):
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
        "title": f"[CMS {_prefix(kind)} Ownership] {buyer} became owner of {len(ccns)} {noun} ({', '.join(states)})",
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
        "title": f"[CMS {_prefix(kind)} Ownership] {p['name']} ({p['state']}): all owners replaced by {buyer}",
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


# ── new parent above an unchanged holding company (2026-12-01) ───────────
# candidates() drops a change when an older 5%+ owner is still listed (a
# restructure). That also drops private-equity buyouts: the chain's holding
# company stays the direct owner and only the owners above it change (Court
# Square / Suncrest-Brighton 4/27/2026, 37 hospices; Kinderhook 41; Ares 18;
# ~140 hospices with no card in 12 months, found via Oregon's HCMO list).
# Told apart by the release before: a buyout drops some old owner (Deerfield,
# Blue Wolf, the founders); a reshuffle only adds layers and drops nobody.
# Also: a new organization with operational/managerial control and no
# ownership change (Chapters over Willamette Valley Hospice 5/2025, ~9 a
# year) -> a control change card ("took operational control").
PARENT_SEEN_NAME = "PARENT CHANGE"
CONTROL_SEEN_NAME = "CONTROL CHANGE"
CONTROL_ROLES = ("OPERATIONAL/MANAGERIAL CONTROL",)
PARENT_GROUP_DAYS = 45
_FUNDISH = re.compile(r"\b(FUND|CAPITAL|PARTNERS|EQUITY|INVESTORS?|VENTURES?)\b")
_VEHICLE = re.compile(r"\b(BLOCKER|PARALLEL|CO-?INVEST|FEEDER|SPLITTER|AGGREGATOR|OFFSHORE|\(TE\)|AIV)\b")


def _key(name: str) -> str:
    """'EDGEWOOD OP CO LLC' = 'EDGEWOOD OPCO LLC'; 'FUND II, L.P.' = 'FUND II LP'."""
    k = re.sub(r"[^A-Z0-9]", "", (name or "").upper())
    return re.sub(r"(LLC|INC|LP|LLP|LTD|CORP|CORPORATION|COMPANY|PLLC)$", "", k)


def _pick_parent(names: list[str]) -> str:
    """The fund at the top when CMS lists one (KINDERHOOK CAPITAL FUND 8,
    L.P.), not its blockers and parallel vehicles; else the name most
    providers share, shortest first."""
    counts = defaultdict(int)
    for n in names:
        counts[n] += 1
    def rank(n):
        u = n.upper()
        return (not _FUNDISH.search(u), bool(_VEHICLE.search(u)), -counts[n], len(n), n)
    return min(counts, key=rank)


def parent_changes(kind: str, fs: dict, seen: set, today: date | None = None,
                   skip_ccns=frozenset(), skip=None) -> tuple[list[dict], list[dict], int]:
    """-> (articles, seen rows, reshuffles left out). skip(ccn, day) -> True
    leaves a provider out (the backfill: a card already near that date)."""
    since = (today or date.today()) - timedelta(days=RECENCY_DAYS)
    providers = _providers(kind, fs["enrollments"])
    roles = DIRECT_ROLES + INDIRECT_ROLES
    by_eid = defaultdict(list)
    for r in _rows(fs["latest"]):
        if r["ENROLLMENT ID"] in providers:
            by_eid[r["ENROLLMENT ID"]].append(r)

    cands = {}   # (ccn, start, kind) -> dict
    for eid, rs in by_eid.items():
        p = providers[eid]
        if p["ccn"] in skip_ccns:
            continue
        owners = [r for r in rs if r["ROLE TEXT - OWNER"] in roles and not _passive(r) and _day(r["ASSOCIATION DATE - OWNER"])]
        new = [r for r in owners if r["TYPE - OWNER"] == "O" and _day(r["ASSOCIATION DATE - OWNER"]) >= since
               and not _NOT_A_BUYER.search(_owner(r))]
        if new:
            start = min(_day(r["ASSOCIATION DATE - OWNER"]) for r in new)
            old = [r for r in owners if _day(r["ASSOCIATION DATE - OWNER"]) < start - timedelta(days=PRIOR_OWNER_GRACE_DAYS)]
            if old and (p["ccn"], PARENT_SEEN_NAME, start) not in seen:
                cands[(p["ccn"], start, "parent")] = {"p": p, "new": new, "now": owners}
            continue
        ctl = [r for r in rs if r["ROLE TEXT - OWNER"] in CONTROL_ROLES and r["TYPE - OWNER"] == "O"
               and (_day(r["ASSOCIATION DATE - OWNER"]) or date.min) >= since and not _passive(r)
               and not _NOT_A_BUYER.search(_owner(r))
               and _key(_owner(r)) not in {_key(_owner(o)) for o in owners}]
        if ctl:
            start = min(_day(r["ASSOCIATION DATE - OWNER"]) for r in ctl)
            if (p["ccn"], CONTROL_SEEN_NAME, start) not in seen:
                cands[(p["ccn"], start, "control")] = {"p": p, "new": ctl,
                                                        "now": [r for r in rs if r["ROLE TEXT - OWNER"] in CONTROL_ROLES]}

    by_release = defaultdict(list)
    for key in cands:
        rel = fs["release"](key[1]) if fs.get("release") else None
        if rel:
            by_release[rel].append(key)
    found, reshuffles = [], 0
    for (owners_path, enroll_path), keys in by_release.items():
        ccn_of = {r["ENROLLMENT ID"]: r["CCN"] for r in _rows(enroll_path) if r.get("CCN")}
        wanted = {c for c, _, _ in keys}
        before = defaultdict(list)
        for r in _rows(owners_path):
            c = ccn_of.get(r["ENROLLMENT ID"])
            if c in wanted:
                before[c].append(r)
        for key in keys:
            ccn, start, what = key
            c = cands[key]
            prior = before.get(ccn)
            if not prior:
                continue  # not listed before: a new provider
            look = roles if what == "parent" else CONTROL_ROLES
            now_keys = {_key(_owner(r)) for r in c["now"]}
            gone = [r for r in prior if r["ROLE TEXT - OWNER"] in look and not _passive(r)
                    and _key(_owner(r)) not in now_keys]
            if what == "parent" and not gone:
                reshuffles += 1
                continue
            new_names = sorted({_owner(r) for r in c["new"]})
            gone_orgs = sorted({_owner(r) for r in gone if r["TYPE - OWNER"] == "O"})
            gone_people = {_owner(r) for r in gone if r["TYPE - OWNER"] == "I"}
            # CMS's private equity flag (from the 2025.04 files on): a flagged
            # newcomer from a fund family no prior owner belongs to is a buyout,
            # never a re-layer, however its deal vehicles are named (BCDI LEGACY
            # INVESTOR under Bain Capital Double Impact, Legacy Hospice 2025-11-10)
            prior_fams = {_family(_owner(r)) for r in prior}
            pe = sorted({_owner(r) for r in c["new"] if r.get("PRIVATE EQUITY COMPANY - OWNER") == "Y"
                         and _family(_owner(r)) not in prior_fams})
            if gone_orgs and not gone_people and not pe and all(
                    any(_family(g) == _family(n) or _related_names(g, n) for n in new_names) for g in gone_orgs):
                reshuffles += 1
                continue  # every departed owner is the same group under a new name (Wellspring TE -> offshore)
            direct = sorted({_owner(r) for r in c["now"] if r["ROLE TEXT - OWNER"] in DIRECT_ROLES})
            prior_keys = {_key(_owner(r)) for r in prior}
            stay = sorted({_owner(r) for r in c["now"] if r["TYPE - OWNER"] == "O" and _key(_owner(r)) in prior_keys})
            found.append({"ccn": ccn, "start": start, "what": what, "p": c["p"], "new": new_names,
                          "gone_orgs": gone_orgs,
                          "gone_people": len(gone_people),
                          "direct": direct, "stay": stay, "pe": pe, "pick": _pick_parent(pe or new_names)})

    # one card per deal: providers sharing a new owner (or the same fund
    # family: KINDERHOOK CAPITAL FUND 8 / 8-B) within PARENT_GROUP_DAYS
    if skip:
        found = [f for f in found if not skip(f["ccn"], f["start"])]
    # grouped on each provider's lead name only: a fund-of-funds LP sits in
    # several unrelated buyouts (StepStone in both Kinderhook and Court Square)
    def fam(n):
        return _family(re.sub(r"\b\d+(-[A-Z])?\b|\(.*?\)", " ", n.upper()))
    groups = []
    for f in sorted(found, key=lambda f: f["start"]):
        for g in groups:
            if g[0]["what"] == f["what"] and (f["start"] - g[0]["start"]).days <= PARENT_GROUP_DAYS \
                    and any(fam(f["pick"]) == fam(x["pick"]) or f["pick"] in x["new"] or x["pick"] in f["new"] for x in g):
                g.append(f)
                break
        else:
            groups.append([f])
    kept = []
    for g in groups:
        picks = [f["pick"] for f in g]
        buyer = max(set(picks), key=lambda n: (picks.count(n), -len(n)))
        # the new parent shares a name with an owner that stayed: the same
        # group re-layered (Encompass Health Owned Hospitals Holdings under
        # Encompass Health Corp, 2026-01-01)
        g = [f for f in g if f["pe"] or not any(_related_names(buyer, o) or fam(buyer) == fam(o) for o in f["stay"])]
        reshuffles += len(picks) - len(g)
        for f in g:
            f["buyer"] = buyer
            f["gone_orgs"] = [n for n in f["gone_orgs"] if not (_related_names(buyer, n) or fam(buyer) == fam(n))]
        if g:
            kept.append(g)
    groups = kept
    found = [f for g in groups for f in g]
    articles = [_parent_article(kind, g) for g in groups]
    seen_rows = [{"ccn": f["ccn"], "owner_name": PARENT_SEEN_NAME if f["what"] == "parent" else CONTROL_SEEN_NAME,
                  "ownership_start_date": f["start"]} for f in found]
    return articles, seen_rows, reshuffles


def _parent_article(kind: str, g: list[dict]) -> dict:
    k = KINDS[kind]
    one, many = k["noun"]
    noun = one if len(g) == 1 else many
    buyer, what, start = g[0]["buyer"], g[0]["what"], g[0]["start"]
    s = start.isoformat()
    gone_orgs = sorted({n for f in g for n in f["gone_orgs"]})
    seller = _pick_parent([n for f in g for n in f["gone_orgs"]]) if gone_orgs else None
    people = max(f["gone_people"] for f in g)
    prior = "; ".join(gone_orgs[:6]) + (f" and {people} individual owner(s)" if people and gone_orgs else "") \
        if gone_orgs else (f"{people} individual owner{'s' if people != 1 else ''}" if people else "none listed")
    others = sorted({n for f in g for n in f["new"]} - {buyer})
    direct = sorted({n for f in g for n in f["direct"]})
    states = sorted({f["p"]["state"] for f in g if f["p"]["state"]})
    slug = re.sub(r"[^a-z0-9]+", "-", buyer.lower()).strip("-")
    if what == "parent":
        head = f"{buyer} became the parent owner of {len(g)} {noun}"
        lines = [f"CMS {k['label']}: new owners above the {noun}' holding company" if len(g) > 1 else
                 f"CMS {k['label']}: new owners above the {one}'s holding company", "",
                 f"New owner: {buyer} (5% or greater indirect ownership), associated since {s}",
                 *([f"Other new indirect owners: {'; '.join(others[:12])}"] if others else []),
                 f"Direct owner, still listed: {'; '.join(direct[:4]) or 'not listed'}",
                 f"Previous owners no longer listed: {prior}"]
        rationale = (f"CMS {k['label']}: {buyer} became an indirect owner of {len(g)} {noun} from {s} while the "
                     f"direct owner stayed; previous owners ({prior}) are no longer listed (a sale of the parent).")
    else:
        head = f"{buyer} took operational control of {len(g)} {noun}"
        lines = [f"CMS {k['label']}: new organization with operational/managerial control", "",
                 f"{buyer} took operational control, associated since {s}; owners unchanged",
                 f"Previous organization with control, no longer listed: {'; '.join(gone_orgs) or 'none listed'}"]
        rationale = (f"CMS {k['label']}: {buyer} took operational control of {len(g)} {noun} from {s}; "
                     f"the listed owners did not change.")
    lines += [f"{noun.capitalize()} ({len(g)}):",
              *[f"  - {f['p']['name']}, {f['p']['city']}, {f['p']['state']} (CCN {f['ccn']})" for f in g]]
    ccns = [f["ccn"] for f in g]
    return {
        "url": f"{k['source_url']}#{what}-{slug}-{s}",
        "title": f"[CMS {_prefix(kind)} Ownership] {head} ({', '.join(states)})",
        "published_at": datetime.combine(start, datetime.min.time()).replace(tzinfo=timezone.utc),
        "raw_text": "\n".join(lines), "source_name": k["source_name"], "source_url": k["source_url"],
        "source_type": "chow", "pre_extracted": True, "extraction_model": k["model"],
        "acquiring_entity": buyer, "seller_entity": seller, "operator_names": direct[:3] or [buyer],
        "facility_names": [f["p"]["name"] for f in g], "states": states, "facility_count": len(g),
        "deal_value_m": None, "acquisition_date": s, "financing_amount_m": None, "lender": None,
        "rationale": rationale, "ccns": ccns,
        "_ccn_names": {f["ccn"]: (f["p"]["name"], f["p"]["state"]) for f in g},
        "_cms_change_id": f"{kind}|{what}|{buyer.upper()}|{s}",
        "_parent_group": g,
    }


def merge_parent_articles(kind: str, articles: list[dict]) -> list[dict]:
    """One card per deal when its providers showed up in different releases
    (the backfill replays one release at a time: Martis Partners 10/2024 came
    out as three cards)."""
    out, groups = [], []
    for a in sorted(articles, key=lambda a: a["acquisition_date"]):
        g = a.get("_parent_group")
        if not g:
            out.append(a)
            continue
        for h in groups:
            if h[0]["what"] == g[0]["what"] and _key(h[0]["buyer"]) == _key(g[0]["buyer"]) \
                    and abs((g[0]["start"] - h[0]["start"]).days) <= PARENT_GROUP_DAYS:
                h += [f for f in g if f["ccn"] not in {x["ccn"] for x in h}]
                break
        else:
            groups.append(list(g))
    return out + [_parent_article(kind, sorted(h, key=lambda f: f["start"])) for h in groups]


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
        if not _in_scope(kind, r):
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
            "title": f"[CMS {_prefix(kind)} Enrollment] {buyer} took over {len(es)} {noun} ({', '.join(states)})",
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


# ── Hospital CHOW: rehab hospital and rehab-unit sales back to 2016 (2026-12-01)
# CMS's Hospital Change of Ownership file (effective dates from 2016) names
# buyer and seller. The owner files above start 2022-11, so this is the only
# CMS record of older IRF sales (24 IRF rows, 18 CCNs with no card; 53 unit
# rows). There's no Hospice CHOW file. CH = the buyer takes the provider
# over (its CCN is the facility); AM = the seller's provider is merged into
# the buyer's (the seller's CCN is the facility bought) -- a system merging
# its own units (NewYork-Presbyterian / Brooklyn Methodist) is an AM too, so
# AM rows whose buyer and seller share a distinctive name word are left out.
HOSPITAL_CHOW_TITLE = "Hospital Change of Ownership"
HOSPITAL_CHOW_URL = "https://data.cms.gov/provider-characteristics/hospitals-and-other-facilities/hospital-change-of-ownership"
CHOW_SEEN_NAME = "HOSPITAL CHOW"
CHOW_NEAR_DAYS = 300


def chow_kind(ccn: str) -> str | None:
    """rehab (freestanding IRF), rehab_unit (a hospital's IRF unit, xxT/xxR) or None."""
    ccn = (ccn or "").strip()
    if is_rehab_hospital_ccn(ccn):
        return "rehab"
    if len(ccn) == 6 and ccn[2] in "TR" and ccn[3:].isdigit():
        return "rehab_unit"
    return None


def hospital_chow_file(catalog: list[dict] | None = None) -> Path:
    state = CACHE / "hospital_chow.json"
    known = json.loads(state.read_text()) if state.exists() else {}
    if not known or (datetime.now(timezone.utc) - datetime.fromisoformat(known["checked"])).days >= REFRESH_MAX_AGE_DAYS:
        if catalog is None:
            catalog = requests.get(DATA_JSON, timeout=120).json()["dataset"]
        rel = _releases(HOSPITAL_CHOW_TITLE, catalog)
        known = {"checked": datetime.now(timezone.utc).isoformat(), "release": rel[0][0], "url": rel[0][1]}
        CACHE.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps(known))
    return _get(known["url"])


def _lead_word(name: str) -> str:
    w = [x for x in _legal_key(name).split() if len(x) >= 4 and x not in _GENERIC]
    return w[0] if w and _legal_key(name).split()[0] == w[0] else ""


def _chow_internal(r: dict) -> bool:
    b, sl = r["ORGANIZATION NAME - BUYER"], r["ORGANIZATION NAME - SELLER"]
    # the same system renaming or re-enrolling its own hospital (Encompass ->
    # Encompass PAHS, Dignity Health -> Dignity Community Care, Sutter East
    # Bay -> Sutter Bay)
    if _legal_key(b) == _legal_key(sl) or (_lead_word(b) and _lead_word(b) == _lead_word(sl)):
        return True
    if r["CHOW TYPE CODE"] != "AM":
        return False
    buyer = [r["ORGANIZATION NAME - BUYER"], r.get("DOING BUSINESS AS NAME - BUYER") or ""]
    seller = [r["ORGANIZATION NAME - SELLER"], r.get("DOING BUSINESS AS NAME - SELLER") or ""]
    return any(a and b and _related_names(a, b) for a in buyer for b in seller)


def hospital_chow_changes(path: Path, seen: set, since: date | None = None,
                          skip=None) -> tuple[list[dict], list[dict], int]:
    """-> (articles, seen rows, internal merges left out). skip(ccn, day) ->
    True leaves a facility out (a card already near that date)."""
    groups: dict = {}
    internal = 0
    for r in _rows(path):
        kind_of = "CCN - SELLER" if r["CHOW TYPE CODE"] == "AM" else "CCN - BUYER"
        ccn = (r.get(kind_of) or "").strip()
        kind = chow_kind(ccn)
        day = _day(r.get("EFFECTIVE DATE") or "")
        if not kind or not day or (since and day < since):
            continue
        if (ccn, CHOW_SEEN_NAME, day) in seen or (skip and skip(ccn, day)):
            continue
        if _chow_internal(r):
            internal += 1
            continue
        g = groups.setdefault((kind, r["ORGANIZATION NAME - BUYER"].strip().upper(), day), {})
        side = "SELLER" if r["CHOW TYPE CODE"] == "AM" else "BUYER"
        g[ccn] = {"ccn": ccn, "type": r["CHOW TYPE TEXT"].title(),
                  "name": (r.get(f"DOING BUSINESS AS NAME - {side}") or r[f"ORGANIZATION NAME - {side}"]).strip(),
                  "state": r.get(f"ENROLLMENT STATE - {side}") or r.get("ENROLLMENT STATE - BUYER"),
                  "seller": r["ORGANIZATION NAME - SELLER"].strip(),
                  "buyer_dba": (r.get("DOING BUSINESS AS NAME - BUYER") or "").strip()}
    articles, rows = [], []
    for (kind, buyer, day), fac in sorted(groups.items(), key=lambda x: x[0][2]):
        fac = list(fac.values())
        articles.append(_chow_article(kind, buyer, day, fac))
        rows += [{"ccn": f["ccn"], "owner_name": CHOW_SEEN_NAME, "ownership_start_date": day} for f in fac]
    return articles, rows, internal


def _chow_article(kind: str, buyer: str, day: date, fac: list[dict]) -> dict:
    k = KINDS[kind]
    one, many = k["noun"]
    s = day.isoformat()
    states = sorted({f["state"] for f in fac if f["state"]})
    sellers = sorted({f["seller"] for f in fac})
    noun = one if len(fac) == 1 else many
    dba = next((f["buyer_dba"] for f in fac if f["buyer_dba"]), "")
    lines = [f"CMS Hospital Change of Ownership file", "",
             f"Buyer: {buyer}" + (f" (doing business as {dba})" if dba else ""),
             f"Seller: {'; '.join(sellers)}", f"Effective date: {s}",
             *[f"{one.capitalize()}: {f['name']}, {f['state']} (CCN {f['ccn']}), {f['type'].lower()}" for f in fac]]
    return {
        "url": f"{HOSPITAL_CHOW_URL}#{kind}-{fac[0]['ccn']}-{s}",
        "title": f"[CMS {_prefix(kind)} CHOW] {buyer} acquired {len(fac)} {noun} ({', '.join(states)})",
        "published_at": datetime.combine(day, datetime.min.time()).replace(tzinfo=timezone.utc),
        "raw_text": "\n".join(lines), "source_name": k["source_name"], "source_url": k["source_url"],
        "source_type": "chow", "pre_extracted": True, "extraction_model": k["model"],
        "acquiring_entity": buyer, "seller_entity": "; ".join(sellers), "operator_names": [buyer],
        "facility_names": [f["name"] for f in fac], "states": states, "facility_count": len(fac),
        "deal_value_m": None, "acquisition_date": s, "financing_amount_m": None, "lender": None,
        "rationale": f"CMS Hospital Change of Ownership file: {buyer} took over "
                     + "; ".join(f"{f['name']} (CCN {f['ccn']}, {f['type'].lower()})" for f in fac)
                     + f" from {'; '.join(sellers)}, effective {s}.",
        "ccns": [f["ccn"] for f in fac], "_ccn_names": {f["ccn"]: (f["name"], f["state"]) for f in fac},
        "_cms_change_id": f"{kind}|chow|{buyer}|{s}",
    }


# ── Hospice sales 2016-2022 from the old QIES Provider of Services file (2026-12-01)
# There's no Hospice CHOW file and the owner files start 2023-04. Hospices
# were in the QIES POS file (category 16) until their 2022 move to iQIES;
# each release keeps a hospice's latest and prior change-of-ownership dates
# (CHOW_DT, CHOW_PRIOR_DT), so the December release of each year misses only
# a hospice sold three times in one year. No buyer or seller names: the
# buyer is the company owner in the earliest owner file (2023-04) associated
# within POS_BUYER_DAYS of the sale (202 of 386 sales, 2026-12-01 probe).
QIES_POS_TITLE = "Provider of Services File - Quality Improvement and Evaluation System"
QIES_POS_YEARS = range(2015, 2023)
QIES_HOSPICE_CATEGORY = "16"
POS_SALES_FROM, POS_SALES_TO = date(2016, 1, 1), date(2023, 3, 31)
POS_BUYER_DAYS = 90
POS_CORRECTION_DAYS = 120
POS_SEEN_NAME = "POS CHOW"
QIES_POS_URL = "https://data.cms.gov/provider-characteristics/hospitals-and-other-facilities/provider-of-services-file-quality-improvement-and-evaluation-system"


def qies_pos_files(catalog: list[dict] | None = None) -> list[tuple[str, Path]]:
    """(release, path) of each year's last QIES POS release, oldest first."""
    if catalog is None:
        catalog = requests.get(DATA_JSON, timeout=120).json()["dataset"]
    rel = _releases(QIES_POS_TITLE, catalog)
    out = []
    for y in QIES_POS_YEARS:
        last = max(((t.split(" : ")[-1], u) for t, u in rel if t.split(" : ")[-1].startswith(str(y))), default=None)
        if last:
            out.append((last[0], _get(last[1])))
    return out


def _pos_day(s: str) -> date | None:
    try:
        return datetime.strptime((s or "").strip(), "%Y%m%d").date()
    except ValueError:
        return None


def pos_hospice_sales(pos_files: list[tuple[str, Path]]) -> dict:
    """(ccn, sale date) -> {name, city, state, release first showing it}."""
    out: dict = {}
    for release, path in pos_files:
        with open(path, encoding="latin-1", newline="") as f:
            for r in csv.DictReader(f):
                if r.get("PRVDR_CTGRY_CD") != QIES_HOSPICE_CATEGORY:
                    continue
                for col in ("CHOW_DT", "CHOW_PRIOR_DT"):
                    day = _pos_day(r.get(col))
                    if day and POS_SALES_FROM <= day <= POS_SALES_TO:
                        out.setdefault((r["PRVDR_NUM"].strip(), day), {
                            "name": r["FAC_NAME"].strip().title(), "city": r["CITY_NAME"].strip().title(),
                            "state": r["STATE_CD"].strip(), "release": release, "seen": release})
                        out[(r["PRVDR_NUM"].strip(), day)]["seen"] = release
    # CMS correcting a date between releases (Hallmark Hospice 2017-05-12 ->
    # 06-12): two dates for one hospice within POS_CORRECTION_DAYS are one
    # sale; keep the date the newest release still shows, else the later one
    by_ccn = defaultdict(list)
    for ccn, day in out:
        by_ccn[ccn].append(day)
    for ccn, days in by_ccn.items():
        days.sort()
        for a, b in zip(days, days[1:]):
            if (b - a).days <= POS_CORRECTION_DAYS and (ccn, a) in out and (ccn, b) in out:
                drop = a if out[(ccn, b)]["seen"] >= out[(ccn, a)]["seen"] else b
                out.pop((ccn, drop))
    return out


def _owners_2023(fs: dict) -> dict:
    """ccn -> [(owner, type O/I, direct?, association date)] from the earliest owner release."""
    ccn_of = {r["ENROLLMENT ID"]: r["CCN"] for r in _rows(_get(fs["enrollment_releases"][-1][1])) if r.get("CCN")}
    out = defaultdict(list)
    for r in _rows(_get(fs["owner_releases"][-1][1])):
        c = ccn_of.get(r["ENROLLMENT ID"])
        if c and r["ROLE TEXT - OWNER"] in DIRECT_ROLES + INDIRECT_ROLES and not _passive(r):
            out[c].append((_owner(r).upper(), r["TYPE - OWNER"], r["ROLE TEXT - OWNER"] in DIRECT_ROLES,
                           _day(r["ASSOCIATION DATE - OWNER"])))
    return out


def _pos_buyer(orgs: list[tuple], day: date) -> str | None:
    """Only the company owners dated closest to the sale (a fund that came in
    with a later deal isn't this buyer). A parent above the hospice wins;
    several direct co-owners with no parent are all named."""
    if not orgs:
        return None
    gap = min(abs((o[3] - day).days) for o in orgs)
    orgs = [o for o in orgs if abs((o[3] - day).days) == gap]
    indirect = sorted({o[0] for o in orgs if not o[2]})
    if indirect:
        return _pick_parent(indirect)
    direct = sorted({o[0] for o in orgs})
    return direct[0] if len(direct) == 1 else " / ".join(direct[:3]) + (" and others" if len(direct) > 3 else "")


def pos_sale_articles(sales: dict, owners: dict, seen: set, skip=None) -> tuple[list[dict], list[dict]]:
    """One card per buyer and date (named buyer), else one per hospice."""
    groups: dict = {}
    for (ccn, day), p in sorted(sales.items(), key=lambda x: x[0][1]):
        if (ccn, POS_SEEN_NAME, day) in seen or (skip and skip(ccn, day)):
            continue
        near = [o for o in owners.get(ccn, ()) if o[3] and abs((o[3] - day).days) <= POS_BUYER_DAYS]
        orgs = [o for o in near if o[1] == "O" and not _NOT_A_BUYER.search(o[0])]
        buyer = _pos_buyer(orgs, day)
        people = len({o[0] for o in near if o[1] == "I"}) if not orgs else 0
        key = ("buyer", buyer, day) if buyer else ("one", ccn, day)
        g = groups.setdefault(key, {"buyer": buyer, "people": people, "day": day, "fac": []})
        g["fac"].append({"ccn": ccn, **p})
    articles, rows = [], []
    for g in groups.values():
        articles.append(_pos_article(g))
        rows += [{"ccn": f["ccn"], "owner_name": POS_SEEN_NAME, "ownership_start_date": g["day"]} for f in g["fac"]]
    return articles, rows


def _pos_article(g: dict) -> dict:
    k = KINDS["hospice"]
    fac, day, s = g["fac"], g["day"], g["day"].isoformat()
    states = sorted({f["state"] for f in fac})
    noun = "hospice" if len(fac) == 1 else "hospices"
    if g["buyer"]:
        who = g["buyer"]
        title = f"[CMS Hospice POS] {who} acquired {len(fac)} {noun} ({', '.join(states)})"
        how = (f"{who} is listed as an owner in CMS's April 2023 Hospice All Owners file, "
               f"associated within {POS_BUYER_DAYS} days of the sale")
    elif g["people"]:
        who = "an individual owner" if g["people"] == 1 else f"{g['people']} individual owners"
        title = f"[CMS Hospice POS] {fac[0]['name']} ({fac[0]['state']}): sold to {who}"
        how = (f"CMS's April 2023 Hospice All Owners file lists {who} and no company associated "
               f"within {POS_BUYER_DAYS} days of the sale")
    else:
        who = None
        title = f"[CMS Hospice POS] {fac[0]['name']} ({fac[0]['state']}): sold, buyer not in CMS records"
        how = "CMS's owner files start in 2023 and list no owner associated at the time of this sale"
    lines = ["CMS Provider of Services file (QIES), hospices", "",
             *[f"Hospice: {f['name']}, {f['city']}, {f['state']} (CCN {f['ccn']}); change of ownership {s} "
               f"(first shown in the {f['release']} release)" for f in fac],
             "The Provider of Services file records the date of a change of ownership but not the buyer or seller.",
             how + "."]
    return {
        "url": f"{QIES_POS_URL}#hospice-{fac[0]['ccn']}-{s}",
        "title": title,
        "published_at": datetime.combine(day, datetime.min.time()).replace(tzinfo=timezone.utc),
        "raw_text": "\n".join(lines), "source_name": k["source_name"], "source_url": k["source_url"],
        "source_type": "chow", "pre_extracted": True, "extraction_model": k["model"],
        # no buyer name stored for unnamed / individual buyers: the semantic
        # unique index (buyer, states, date, count) would fold same-day cards
        "acquiring_entity": g["buyer"], "seller_entity": None, "operator_names": [g["buyer"]] if g["buyer"] else [],
        "facility_names": [f["name"] for f in fac], "states": states, "facility_count": len(fac),
        "deal_value_m": None, "acquisition_date": s, "financing_amount_m": None, "lender": None,
        "rationale": f"CMS Provider of Services file: change of ownership of "
                     + "; ".join(f"{f['name']} (CCN {f['ccn']})" for f in fac) + f" on {s}. "
                     + ("Buyer: " + g["buyer"] + f" ({how})." if g["buyer"] else
                        f"The previous owners were replaced by {who} ({how})." if who else how + "."),
        "ccns": [f["ccn"] for f in fac], "_ccn_names": {f["ccn"]: (f["name"], f["state"]) for f in fac},
        "_cms_change_id": f"hospice|pos|{g['buyer'] or fac[0]['ccn']}|{s}",
    }


def pac_card_days(conn, models: tuple) -> dict:
    """ccn -> dates of hospice / rehab cards already in the database."""
    out: dict = {}
    with conn.cursor() as cur:
        cur.execute("""SELECT m.ccn, COALESCE(d.acquisition_date::date, a.published_at::date)
                       FROM deals d JOIN articles a ON a.id = d.article_id JOIN cms_matches m ON m.deal_id = d.id
                       WHERE d.extraction_model = ANY(%s) AND d.merged_into IS NULL""", (list(models),))
        for ccn, day in cur.fetchall():
            out.setdefault(ccn, []).append(day)
    return out


def _near_card(cards: dict, ccn: str, day: date) -> bool:
    return any(d and abs((d - day).days) <= CHOW_NEAR_DAYS for d in cards.get(ccn, ()))


_COUNT_RE = re.compile(r"(became (?:the parent )?owner of |took operational control of )\d+ (.+?)( \([^)]*\))?$")


def _retitle(title: str, model: str, n: int, states: list) -> str:
    """A card title with a new provider count and state list."""
    one, many = next(k["noun"] for k in KINDS.values() if k["model"] == model)
    return _COUNT_RE.sub(lambda m: f"{m[1]}{n} {one if n == 1 else many} ({', '.join(states)})", title)


def extend_stored(conn, articles: list[dict], store: bool = True) -> tuple[list[dict], list[tuple]]:
    """Articles sharing a URL become one (CCNs unioned); an article whose URL
    is already stored adds its new providers to that card instead of being
    dropped. Two runs can build one sale from different releases (PERA HCA
    2025-12-31: the card had CO/KS, a later release added MO): the URL
    matched, the article was skipped, and the MO hospice was marked seen with
    no card (2026-12-03 check: 30 hospices on 14 cards). A provider already
    on another card near the same date is left there.
    -> (articles still to store, [(url, deal id, added ccns)])"""
    by_url: dict = {}
    for a in articles:
        b = by_url.get(a["url"])
        if not b:
            by_url[a["url"]] = a
            continue
        extra = [c for c in a["ccns"] if c not in b["ccns"]]
        b["ccns"] = b["ccns"] + extra
        b["_ccn_names"] = {**a.get("_ccn_names", {}), **b.get("_ccn_names", {})}
        b["states"] = sorted(set(b.get("states") or []) | set(a.get("states") or []))
        b["facility_names"] = list(dict.fromkeys((b.get("facility_names") or []) + (a.get("facility_names") or [])))
        b["facility_count"] = len(b["ccns"])
        b["title"] = _retitle(b["title"], b["extraction_model"], len(b["ccns"]), b["states"])
    merged = list(by_url.values())
    with conn.cursor() as cur:
        cur.execute("""SELECT a.url, COALESCE(d.merged_into, d.id), a.id FROM articles a JOIN deals d ON d.article_id = a.id
                       WHERE a.url = ANY(%s)""", ([a["url"] for a in merged],))
        stored = {u: (did, aid) for u, did, aid in cur.fetchall()}
    if not stored:
        return merged, []
    cards = pac_card_days(conn, tuple({a["extraction_model"] for a in merged}))
    import psycopg2.extras
    import main as M   # late: main imports this module
    added = []
    for a in merged:
        if a["url"] not in stored:
            continue
        did, aid = stored[a["url"]]
        with conn.cursor() as cur:
            cur.execute("SELECT ccn FROM cms_matches WHERE deal_id = %s", (did,))
            have = {c for (c,) in cur.fetchall()}
        day = date.fromisoformat(str(a["acquisition_date"] or a["published_at"])[:10])
        extra = [c for c in a["ccns"] if c not in have and not _near_card(cards, c, day)]
        if not extra:
            continue
        added.append((a["url"], did, extra))
        if not store:
            continue
        rows = M._build_known_ccn_match({**a, "ccns": extra}, conn)
        with conn.cursor() as cur:
            psycopg2.extras.execute_values(cur, """
                INSERT INTO cms_matches (deal_id, ccn, provider_name, owner_name, owner_type, provider_state,
                                         ownership_start_date, match_score, match_method, matched_on_field) VALUES %s""",
                [(did, m["ccn"], m["provider_name"], m["owner_name"], m["owner_type"], m["provider_state"],
                  m["ownership_start_date"], m["match_score"], m["match_method"], m["matched_on_field"]) for m in rows])
            cur.execute("SELECT DISTINCT ccn, provider_name, provider_state FROM cms_matches WHERE deal_id = %s", (did,))
            allm = cur.fetchall()
            states = sorted({s for _, _, s in allm if s})
            names = list(dict.fromkeys(n for _, n, _ in allm if n))
            cur.execute("""UPDATE deals SET facility_count = %s, states = %s,
                           facility_names = (SELECT array_agg(DISTINCT x) FROM unnest(facility_names || %s::text[]) x)
                           WHERE id = %s""", (len({c for c, _, _ in allm}), states, names, did))
            cur.execute("SELECT title FROM articles WHERE id = %s", (aid,))
            (title,) = cur.fetchone()
            n = len({c for c, _, _ in allm})
            cur.execute("UPDATE articles SET title = %s WHERE id = %s", (_retitle(title, a["extraction_model"], n, states), aid))
    return [a for a in merged if a["url"] not in stored], added


def ensure_source(conn, kind: str) -> str:
    k = KINDS[kind]
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO sources (name, url, source_type, last_fetched_at) VALUES (%s, %s, 'chow', NOW())
                       ON CONFLICT (url) DO UPDATE SET last_fetched_at = NOW() RETURNING id""",
                    (k["source_name"], k["source_url"]))
        return cur.fetchone()[0]


# Hospice and home health cards of one sale: same buyer, dates this close
# (Kinderhook's two CMS releases were 14 days apart, TCF's 22; 2026-12-03)
PAIR_DAYS = 45
PAIR_KINDS = ("hospice", "home_health")


def link_care_pairs(conn) -> int:
    """Link each stored home health card to the hospice card of the same sale
    (same buyer, dates within PAIR_DAYS) by giving both the hospice deal's id
    as deal_group_id. They stay two cards, one per care type (the reviewer's
    two-card rule, 2026-12-03). Returns the number of pairs newly linked."""
    from pipeline.dedup import normalize_acquirer
    models = {KINDS[k]["model"]: k for k in PAIR_KINDS}
    with conn.cursor() as cur:
        cur.execute("""SELECT d.id, d.extraction_model, d.acquiring_entity,
                              COALESCE(d.acquisition_date::date, a.published_at::date), d.deal_group_id
                       FROM deals d JOIN articles a ON a.id = d.article_id
                       WHERE d.extraction_model = ANY(%s) AND d.stage <> 'dismissed' AND d.merged_into IS NULL""",
                    (list(models),))
        rows = cur.fetchall()
        hospice: dict = {}
        for did, model, buyer, day, _ in rows:
            if models[model] == "hospice" and buyer and day:
                hospice.setdefault(normalize_acquirer(buyer), []).append((day, did))
        n = 0
        for did, model, buyer, day, group in rows:
            if models[model] != "home_health" or group or not buyer or not day:
                continue
            near = [(abs((d - day).days), h) for d, h in hospice.get(normalize_acquirer(buyer), ()) if abs((d - day).days) <= PAIR_DAYS]
            if not near:
                continue
            _, h = min(near)
            cur.execute("UPDATE deals SET deal_group_id = %s WHERE id = ANY(%s::uuid[])", (h, [str(did), str(h)]))
            n += 1
    return n


def fetch_pac_owner_change_deals(conn, kinds=("hospice", "home_health", "rehab", "rehab_unit"), mark_seen: bool = True) -> list[dict]:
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
            parents, parent_rows, reshuffles = parent_changes(
                kind, fs, seen, skip_ccns={c for c, _ in changes} | {e["ccn"] for e in events} | {a["ccns"][0] for a in people})
            articles += parents
            sid = ensure_source(conn, kind)
            for a in articles:
                a["source_id"] = sid
            if mark_seen:
                _mark_seen(conn, rows + people_rows + parent_rows + [{"ccn": e["ccn"], "owner_name": e["new_legal"].upper(),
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
    if {"rehab", "rehab_unit"} & set(kinds):
        try:
            cards = pac_card_days(conn, (KINDS["rehab"]["model"], KINDS["rehab_unit"]["model"]))
            arts, rows, internal = hospital_chow_changes(
                hospital_chow_file(catalog), _seen(conn), since=date.today() - timedelta(days=RECENCY_DAYS),
                skip=lambda c, d: _near_card(cards, c, d))
            arts = [a for a in arts if MODEL_FACILITY_TYPE[a["extraction_model"]] and
                    next(k for k, v in KINDS.items() if v["model"] == a["extraction_model"]) in kinds]
            for a in arts:
                a["source_id"] = ensure_source(conn, next(k for k, v in KINDS.items() if v["model"] == a["extraction_model"]))
            if mark_seen:
                _mark_seen(conn, [r for r in rows if any(r["ccn"] in a["ccns"] for a in arts)])
            logger.info(f"CMS Hospital CHOW (rehab): {len(arts)} deals, {internal} internal merges left out")
            health.attempted("CMS Hospital CHOW (rehab)", len(arts))
            out += arts
        except Exception as e:
            logger.warning(f"CMS Hospital CHOW (rehab) skipped: {e}")
            health.source_failed("CMS Hospital CHOW (rehab)", e)
    out, added = extend_stored(conn, out)
    for url, did, ccns in added:
        logger.info(f"CMS owner change: {len(ccns)} more provider(s) on stored card {did}: {', '.join(ccns)}")
    return out

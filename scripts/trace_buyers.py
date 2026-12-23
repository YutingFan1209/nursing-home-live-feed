"""
Suggest the parent group behind buyers the site can't trace yet, from free
records. Steps 1-3 of the hand-tracing routine in the SOP, scripted; a
person still checks each suggestion before it goes into TRACED_GROUPS
(pipeline/deal_labels.py). Nothing is written to the DB or the site.

  1. CMS co-owners: companies that became owners of the card's homes around
     the sale date, and the CMS chains of the other homes they own
  2. CMS by name: the buyer itself listed as an owner of other homes, and
     those homes' chains
  3. NPI: the buyer's NPI record (same name, same state) shares its
     authorized official's phone or its mailing address with buyers whose
     group is already known on the site

Groups only: the output names companies, never a person (the official's
name is used for nothing; phone and mailing address are compared as-is).

    venv/bin/python3 scripts/trace_buyers.py                  # 2026 cards, live site
    venv/bin/python3 scripts/trace_buyers.py --since 2025-07-01 --deals path/deals.json
Writes data/trace_suggestions.csv; NPI answers are cached in data/npi_cache.json.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from pipeline.cms_confirm import entity_key  # noqa: E402

CACHE = ROOT / "data" / "npi_cache.json"
OUT = ROOT / "data" / "trace_suggestions.csv"
OWNERSHIP_TYPES = {"ownership_change", "control_change", "lease", "operations_transfer"}
NPI_URL = "https://npiregistry.cms.hhs.gov/api/?"
# owners that are investors or lenders, not the group that runs the homes
NOT_GROUP = re.compile(r"\b(BANK|BANCSHARES|BANCORP|MORTGAGE|LENDING|SERVICING|FINANCIAL|LLP|POINTCLICKCARE|EIDE BAILLY|"
                       r"ECAPITAL|TRUST|FUND|CAPITAL|INVEST\w*|EQUITY|PARTNERS|REALTY|PROPERT\w*|PROPCO|REIT|REVOCABLE|"
                       r"BLACKROCK|VANGUARD|STATE STREET)\b", re.I)
# landlords own homes in many chains, so their other homes say nothing about
# the operator (Welltower OP -> "AVIR", 2026-12-15)
LANDLORD = re.compile(r"WELLTOWER|OMEGA HEALTHCARE|SABRA|CARETRUST|VENTAS|HEALTHPEAK|LTC PROPERTIES|"
                      r"NATIONAL HEALTH INVESTORS|\bNHI\b|AEDIFICA|STRAWBRIDGE|\bREIT\b", re.I)


MAX_CO_OWNER_HOMES = 400


def not_a_group(cur, group: str) -> bool:
    """CMS names some chains after a person (12-23 review: 7 of 49 suggestions,
    e.g. "DAVID JOHNSON") or after one home ("THE LOFT REHABILITATION AND
    NURSING CENTER"); the site names groups only."""
    cur.execute("SELECT 1 FROM cms_facilities WHERE upper(provider_name) = upper(%s) LIMIT 1", (group,))
    if cur.fetchone():
        return True
    words = set(re.findall(r"[A-Z]+", group.upper()))
    cur.execute("""SELECT 1 FROM cms_ownership_records WHERE owner_type = 'Individual' AND owner_name LIKE '%%, %%'
                     AND upper(split_part(owner_name, ', ', 1)) = ANY(%s)
                     AND upper(split_part(split_part(owner_name, ', ', 2), ' ', 1)) = ANY(%s) LIMIT 1""",
                (list(words), list(words)))
    return cur.fetchone() is not None


def _clear(c: Counter) -> Counter:
    """Keep the top chain only when it holds 2/3 of the homes counted; an
    owner spread over several chains is a landlord or investor."""
    if not c:
        return c
    g, n = c.most_common(1)[0]
    return Counter({g: n}) if n * 3 >= 2 * sum(c.values()) else Counter()


def _db():
    import psycopg2
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    return psycopg2.connect(os.environ["DATABASE_URL"])


# ---- NPI ----------------------------------------------------------------

class Npi:
    def __init__(self):
        self.cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
        self.calls = 0

    def org(self, name: str, state: str | None) -> dict | None:
        """The NPI-2 record whose name is the same company, or None.
        Returns only the phone and mailing address, never the official's name."""
        key = f"{entity_key(name)}|{state or ''}"
        if key not in self.cache:
            q = {"version": "2.1", "enumeration_type": "NPI-2", "limit": 50,
                 "organization_name": re.sub(r"[^\w &'-]", " ", name.split(",")[0]).strip()[:60] + "*"}
            if state:
                q["state"] = state
            try:
                res = json.load(urllib.request.urlopen(NPI_URL + urllib.parse.urlencode(q), timeout=30)).get("results", [])
            except Exception as e:  # a failed lookup is retried next run
                print(f"  NPI lookup failed for {name}: {e}", file=sys.stderr)
                return None
            self.calls += 1
            time.sleep(0.2)
            hit = None
            for r in res:
                b = r.get("basic", {})
                if entity_key(b.get("organization_name", "")) == entity_key(name):
                    mail = next((a for a in r.get("addresses", []) if a.get("address_purpose") == "MAILING"), {})
                    hit = {"npi": r["number"],
                           "phone": re.sub(r"\D", "", b.get("authorized_official_telephone_number") or "")[-10:],
                           "mail": f"{(mail.get('address_1') or '').upper().strip()}|{(mail.get('postal_code') or '')[:5]}"}
                    break
            self.cache[key] = hit
        return self.cache[key]

    def save(self):
        CACHE.write_text(json.dumps(self.cache))


# ---- CMS ----------------------------------------------------------------

def chains_of_owner(cur, owner_name: str, skip_ccns=()) -> Counter:
    cur.execute("""SELECT DISTINCT f.ccn, f.chain_name FROM cms_ownership_records r JOIN cms_facilities f USING (ccn)
                   WHERE upper(r.owner_name) = upper(%s) AND f.chain_name IS NOT NULL AND f.chain_name <> ''""",
                (owner_name,))
    return Counter(ch for ccn, ch in cur.fetchall() if ccn not in skip_ccns)


def co_owner_chains(cur, ccns: list[str], sale: str | None) -> tuple[Counter, list[str]]:
    """Chains of the other homes owned by companies that joined the card's
    homes within 120 days of the sale."""
    if not ccns or not sale:
        return Counter(), []
    d = date.fromisoformat(sale[:10])
    cur.execute("""SELECT DISTINCT owner_name FROM cms_ownership_records
                   WHERE ccn = ANY(%s) AND owner_type <> 'Individual'
                     AND ownership_start_date BETWEEN %s AND %s""",
                (ccns, d - timedelta(days=120), d + timedelta(days=120)))
    owners = [o for (o,) in cur.fetchall() if o and not NOT_GROUP.search(o) and not LANDLORD.search(o)]
    out = Counter()
    for o in owners:
        c = chains_of_owner(cur, o, set(ccns))
        if sum(c.values()) > MAX_CO_OWNER_HOMES:     # a servicer or vendor, not an operator (12-23: 1,313 homes)
            continue
        out += _clear(c)
    return _clear(out), owners


# ---- main ---------------------------------------------------------------

def _same(a: str, b: str) -> bool:
    ka, kb = entity_key(a), entity_key(b)
    return bool(ka and kb) and (ka in kb or kb in ka)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="2026-01-01", help="sale date (or found date) from")
    ap.add_argument("--deals", help="deals.json (default: the live site)")
    ap.add_argument("--no-npi", action="store_true", help="CMS steps only (no requests)")
    a = ap.parse_args()

    text = (Path(a.deals).read_text() if a.deals else
            subprocess.run(["git", "show", "gh-pages:deals.json"], cwd=ROOT, capture_output=True, text=True).stdout)
    deals = json.loads(text)["deals"]
    when = lambda d: (d.get("acquisition_date") or d.get("found_date") or d.get("created_at") or "")[:10]
    untraced = [d for d in deals if d.get("deal_type") in OWNERSHIP_TYPES and d.get("buyer")
                and not d.get("buyer_group") and not d.get("individual_filing") and when(d) >= a.since
                and not d.get("portfolio_of")]
    traced = [d for d in deals if d.get("buyer_group") and d.get("buyer")]
    print(f"{len(untraced)} untraced cards since {a.since}; index of {len({d['buyer'].upper() for d in traced})} traced buyers")

    conn = _db()
    cur = conn.cursor()
    npi = None if a.no_npi else Npi()

    # step 3 index: phone / mailing address -> groups, from buyers already traced
    by_phone, by_mail = defaultdict(Counter), defaultdict(Counter)
    if npi:
        states = {s for d in untraced for s in d.get("states") or []}
        seen = set()
        for d in traced:
            st = (d.get("states") or [None])[0]
            k = (d["buyer"].upper(), st)
            if st not in states or k in seen:
                continue
            seen.add(k)
            r = npi.org(d["buyer"], st)
            if r:
                if r["phone"]:
                    by_phone[r["phone"]][d["buyer_group"]] += 1
                if r["mail"].split("|")[0]:
                    by_mail[r["mail"]][d["buyer_group"]] += 1
            if npi.calls and npi.calls % 100 == 0:
                npi.save()
        npi.save()

    rows = []
    done = set()
    for d in sorted(untraced, key=when, reverse=True):
        buyer = d["buyer"]
        if LANDLORD.search(buyer):
            continue
        st = (d.get("states") or [None])[0]
        if (buyer.upper(), st) in done:
            continue
        done.add((buyer.upper(), st))
        found = []   # (group, step, evidence)
        ccns = d.get("ccns") or d.get("provider_ccns") or []
        c1, owners = co_owner_chains(cur, ccns, d.get("acquisition_date"))
        for g, n in c1.most_common(2):
            found.append((g, "cms_co_owner", f"{n} other homes of new owner(s) {', '.join(o[:40] for o in owners[:2])}"))
        c2 = _clear(chains_of_owner(cur, buyer, set(ccns)))
        for g, n in c2.most_common(2):
            found.append((g, "cms_by_name", f"buyer owns {n} other homes in this chain"))
        if npi:
            r = npi.org(buyer, st)
            if r:
                for kind, idx, val in (("npi_phone", by_phone, r["phone"]), ("npi_mail", by_mail, r["mail"])):
                    groups = idx.get(val) if val and val.split("|")[0] else None
                    if groups and len(groups) == 1:
                        g, n = groups.most_common(1)[0]
                        found.append((g, kind, f"NPI {r['npi']} shares {kind[4:]} with {n} traced buyer(s)"))
        found = [f for f in found if not _same(f[0], buyer) and not not_a_group(cur, f[0])]
        if not found:
            continue
        groups = Counter(f[0].upper() for f in found)
        top = groups.most_common(1)[0][0]
        agree = {f[1] for f in found if f[0].upper() == top}
        rows.append({"deal": d["id"][:8], "date": when(d), "state": st or "", "care": d.get("facility_type"),
                     "buyer": buyer, "suggested_group": next(f[0] for f in found if f[0].upper() == top),
                     "steps": "+".join(sorted(agree)),
                     "strength": "strong" if len(agree) >= 2 or "cms_co_owner" in agree else "check",
                     "conflict": "; ".join(sorted({f[0] for f in found if f[0].upper() != top})),
                     "evidence": " | ".join(f"{f[1]}: {f[2]}" for f in found)})
    if npi:
        npi.save()
    conn.close()

    OUT.parent.mkdir(exist_ok=True)
    with open(OUT, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]) if rows else ["deal"])
        w.writeheader()
        w.writerows(rows)
    by = Counter(r["strength"] for r in rows)
    print(f"{len(rows)} buyers with a suggestion ({by['strong']} strong, {by['check']} to check), "
          f"{len(done) - len(rows)} with none; NPI calls this run: {npi.calls if npi else 0}")
    print(f"Wrote {OUT.relative_to(ROOT)}. Add the approved ones to TRACED_GROUPS in pipeline/deal_labels.py.")


if __name__ == "__main__":
    main()

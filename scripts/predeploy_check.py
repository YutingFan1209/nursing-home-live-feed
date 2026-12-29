"""
scripts/predeploy_check.py

Compare a new deals.json export against what's live before deploying, and
stop when something looks off. Every bad batch caught on 2026-10-12 would
have shown here: 306 consumer loans from one Kentucky run, weak fuzzy
matches moving records to the wrong homes, status flips from a rule change.

    venv/bin/python3 scripts/predeploy_check.py /tmp/deals.json            # vs the live site
    venv/bin/python3 scripts/predeploy_check.py /tmp/deals.json --force    # report only

Exits 1 when a check fails (unless --force). Each limit is a judgment call:
raise it when a big change is expected and has been reviewed.
"""
import json
import re
import sys
import urllib.request
from collections import Counter

import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pipeline.deal_labels import CONSUMER_LENDER_RE
from pipeline.ucc_category import is_person
from scripts.consistency_check import issues, load_exceptions, load_export, unexcused

LIVE_URL = "https://yutingfan1209.github.io/nursing-home-live-feed/deals.json"

LIMITS = {
    "new_records": 150,           # new records in one deploy
    "removed_records": 25,        # records gone from the site
    "new_person_filings": 40,     # new UCC filings against a person
    "new_consumer_loans": 5,      # new filings from a consumer lender, any debtor
    "status_changes": 40,         # confirmed / expected / reported / unconfirmed flips
    "type_changes": 40,           # deal_type changes on existing records
    "facility_changes": 80,       # CCN changes on existing records (60 until 2026-11-11: 73 new links on unlinked cards, reviewed)
    "acquired_headlines": 0,      # never say "acquired" (2026-10-12 rule)
    "consistency_issues": 0,      # scripts/consistency_check.py, whole site (2026-10-21)
    # Safety rules (2026-12-22), checked on the real export every deploy:
    "held_exported": 0,           # a card the checker held (evals/holds.py) is on the site
    "hidden_exported": 0,         # a dismissed or merged-away card is on the site (dedup revived 2026-11-05)
    "person_sale_names": 0,       # a person-to-person sale card names a person (never stored, 2026-11-30)
}

# Name fields of a card; on a person-to-person sale card each is empty or
# says "individual owner(s)" (scraper/pac_owner_changes.individual_sales)
NAME_FIELDS = ("buyer", "seller", "acquiring_entity", "seller_entity", "possible_buyer", "possible_seller",
               "buyer_description", "seller_description", "current_licensee")
_INDIVIDUAL_WORDS = re.compile(r"(\b(and|an|\d+)\s+)*\bindividual owner(s\b|\(s\)|\b)|\bnone listed\b", re.I)
# Company words is_person doesn't know ("DR RICHARDS PLLC", live 2026-12-29)
_COMPANY_WORDS = re.compile(r"\b(PLLC|LLP|P\.?C|HOSPICE|HOLDING|FOUNDATION|BANK|LIVING)\b", re.I)
_AFTER_COMPANY = re.compile(r"\b(LLC|INC|CORP|LTD|LP|PLLC)\b(\.?,?)\s+and\s+", re.I)


def person_sale(d: dict) -> bool:
    return "#individuals-" in (d.get("source_url") or "")


def _names_a_person(value: str) -> bool:
    """Whether any one name in the field is a person's. A field can list
    several ("Jane Q Example; Acme Hospice LLC"), so each is tested alone,
    after the generic 'individual owner' wording is taken out. "and" only
    separates names after a company ending: "Hope and Joy Hospice" is one."""
    parts = _AFTER_COMPANY.sub(r"\1\2;", _INDIVIDUAL_WORDS.sub(";", value)).split(";")
    return any(re.search(r"[A-Za-z]", p) and is_person(p) and not _COMPANY_WORDS.search(p) for p in parts)


def names_on_person_sale(d: dict) -> list[str]:
    """Name values on a person-to-person sale card that aren't the generic
    'an individual owner' wording: a person's name would show here."""
    if not person_sale(d):
        return []
    vals = [d.get(k) for k in NAME_FIELDS] + list(d.get("operator_names") or [])
    vals.append((d.get("cms_event") or {}).get("owner"))
    return [v for v in vals if isinstance(v, str) and _names_a_person(v)]


def safety_counts(deals: list[dict], held: set[str], hidden: set[str]) -> dict:
    return {
        "held_exported": sum(1 for d in deals if d["id"] in held),
        "hidden_exported": sum(1 for d in deals if d["id"] in hidden),
        "person_sale_names": sum(1 for d in deals if names_on_person_sale(d)),
    }


def read_holds() -> set[str]:
    """Ids on the hold list, or stop. evals.holds.load() reads a missing or
    broken file as "nothing held", and the export reads it the same way, so
    held cards would ship with this check passing."""
    from evals.holds import HOLDS
    try:
        holds = json.loads(HOLDS.read_text())
        if not isinstance(holds, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError) as e:
        sys.exit(f"CHECK FAILED: can't read the hold list {HOLDS}: {e}\nHeld cards may be in this export. "
                 "Restore the file, then export again (write {} to it only if nothing is held).")
    return set(holds)


def load_held_and_hidden() -> tuple[set[str], set[str]]:
    """Held ids (evals/holds.py) and ids of dismissed or merged-away cards
    from the database. Fails loudly: a check that can't run is not a pass."""
    import psycopg2
    from config import get_config
    held = read_holds()
    with psycopg2.connect(get_config().database_url) as conn, conn.cursor() as cur:
        cur.execute("SELECT id::text FROM deals WHERE stage = 'dismissed' OR merged_into IS NOT NULL")
        hidden = {r[0] for r in cur.fetchall()}
    return held, hidden


def headline(d):
    return "".join(t for t, _ in d.get("headline") or [])


def load_live():
    with urllib.request.urlopen(f"{LIVE_URL}?t=check", timeout=60) as r:
        live = json.load(r)
    if "facilities" not in live:   # exported beside deals.json since 2026-12-02
        with urllib.request.urlopen(f"{LIVE_URL.rsplit('/', 1)[0]}/facilities.json?t=check", timeout=60) as r:
            live["facilities"] = json.load(r)["facilities"]
    return live


def check(new: dict, live: dict, held: set[str] | None = None, hidden: set[str] | None = None) -> tuple[dict, list[str]]:
    a = {d["id"]: d for d in new["deals"]}
    b = {d["id"]: d for d in live["deals"]}
    added = [a[i] for i in a.keys() - b.keys()]
    removed = [b[i] for i in b.keys() - a.keys()]
    common = a.keys() & b.keys()
    counts = {
        "new_records": len(added),
        "removed_records": len(removed),
        "new_person_filings": sum(1 for d in added if d.get("source_type") == "ucc" and is_person(d.get("ucc_debtor"))),
        "new_consumer_loans": sum(1 for d in added if CONSUMER_LENDER_RE.search(d.get("lender") or "")),
        "status_changes": sum(1 for i in common if a[i].get("status") != b[i].get("status")),
        "type_changes": sum(1 for i in common if a[i].get("deal_type") != b[i].get("deal_type")),
        "facility_changes": sum(1 for i in common if sorted(a[i].get("ccns") or []) != sorted(b[i].get("ccns") or [])),
        "acquired_headlines": sum(1 for d in a.values() if re.search(r"\bacquired\b", headline(d))),
    }
    found = unexcused(issues(new), load_exceptions())
    counts["consistency_issues"] = len(found)
    counts.update(safety_counts(new["deals"], held or set(), hidden or set()))
    lines = [f"{'check':22} {'count':>6} {'limit':>6}"]
    for k, v in counts.items():
        flag = "  <-- over" if v > LIMITS[k] else ""
        lines.append(f"{k:22} {v:6} {LIMITS[k]:6}{flag}")
    lines.append("")
    lines.append(f"new records by source/state: {dict(Counter((d.get('source_type'), (d.get('states') or ['?'])[0]) for d in added).most_common(12))}")
    lines.append(f"removed records by source: {dict(Counter(d.get('source_type') for d in removed))}")
    if added:
        lines.append("new lenders (top): " + "; ".join(f"{l} ({n})" for l, n in
                     Counter(d.get("lender") for d in added if d.get("lender")).most_common(10)))
        lines.append("sample new headlines:")
        lines += [f"  - {headline(d)[:110]}" for d in added[:12]]
    # Both kinds block: a flag already live is unfinished review, not a pass
    # (2026-11-02: one wrong link sat among 12 "expected" flags for 9 deploys)
    already = {(k, i) for k, i, _ in unexcused(issues(live), load_exceptions())}
    for label, group in (("new in this deploy", [f for f in found if f[:2] not in already]),
                         ("already live, still unreviewed", [f for f in found if f[:2] in already])):
        if group:
            lines.append(f"consistency issues {label} ({len(group)}):")
            lines += [f"  {k}: {i[:8]} {headline(a[i])[:60]} | {x}" for k, i, x in group]
    for d in a.values():
        if d["id"] in (held or set()):
            lines.append(f"  held card exported: {d['id'][:8]} {headline(d)[:80]}")
        if d["id"] in (hidden or set()):
            lines.append(f"  dismissed/merged card exported: {d['id'][:8]} {headline(d)[:80]}")
        if names_on_person_sale(d):
            lines.append(f"  name on a person-to-person sale: {d['id'][:8]} ({len(names_on_person_sale(d))} field(s))")
        if re.search(r"\bacquired\b", headline(d)):
            lines.append(f"  'acquired' headline: {d['id'][:8]} {headline(d)[:100]}")
    return counts, lines


if __name__ == "__main__":
    path = next((x for x in sys.argv[1:] if not x.startswith("--")), None)
    if not path:
        sys.exit(__doc__)
    # --allow key=N: one limit raised for this run, when the person approved
    # a known big batch (a backfill); every other limit still applies
    for x in sys.argv[1:]:
        if x.startswith("--allow="):
            k, n = x.split("=", 2)[1:]
            if k not in LIMITS:
                sys.exit(f"--allow: unknown check {k!r}")
            LIMITS[k] = max(LIMITS[k], int(n))
    held, hidden = load_held_and_hidden()
    counts, lines = check(load_export(path), load_live(), held, hidden)
    print("\n".join(lines))
    over = [k for k, v in counts.items() if v > LIMITS[k]]
    if over:
        print(f"\nCHECK FAILED: {', '.join(over)}. Review the above; rerun with --force to deploy anyway.")
        sys.exit(0 if "--force" in sys.argv else 1)
    print("\nAll checks passed.")

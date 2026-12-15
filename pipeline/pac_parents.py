"""
The parent group behind a hospice, home health or rehab buyer, from CMS's
All Owners files (person's decision 2026-12-10: nursing homes get theirs from
CMS's chain field; these provider types have none).

Each provider's rows list its direct and indirect 5%+ owners. The parent is
the owner that runs the business: not a fund, investor, trust or bank (CMS's
own flags plus names), not a shell holding company (holdco, intermediate,
purchaser, blocker...), preferring one nothing else owns, then the one owning
the most providers nationally.

The rule alone is about 75% right (2026-12-10 sample): pension funds,
family offices and fund vehicles slip through. So a parent only shows on the
site once a person approved it in pac_parent_review.json; anything new waits
in `venv/bin/python3 -m pipeline.pac_parents review`.

    venv/bin/python3 -m pipeline.pac_parents build    # re-read the owner files
    venv/bin/python3 -m pipeline.pac_parents review   # parents nobody has decided on
"""
from __future__ import annotations

import csv
import glob
import json
import re
import sys
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAC = ROOT / "data" / "cms_pac"
INDEX = PAC / "parents.json"
REVIEW = Path(__file__).resolve().parent / "pac_parent_review.json"

OWNERS = {"hospice": "Hospice_All_Owners_*.csv", "home_health": "HHA_All_Owners_*.csv",
          "rehab": "Hospital_All_Owners_*.csv"}
ENROLLMENTS = {"hospice": "Hospice_Enrollments_*.csv", "home_health": "HHA_Enrollments_*.csv",
               "rehab": "Hospital_Enrollments_*.csv"}
OWN_ROLES = ("5% OR GREATER DIRECT OWNERSHIP INTEREST", "5% OR GREATER INDIRECT OWNERSHIP INTEREST")

PASSIVE = re.compile(r"VANGUARD|BLACKROCK|T\. ?ROWE|TRUIST|STATE STREET|\bFMR\b|FIDELITY", re.I)
# an investor, not the group that runs the business
NOT_GROUP = re.compile(r"\bFUNDS?\b|\bFONDS\b|\bL\.?P\.?$|\bLP\b|TRUST|STATE OF|PUBLIC SECTOR|RETIREMENT|PENSION|"
                       r"INSURANCE COMPANY|\bPARTNERS\b|CAPITAL\b|INVESTORS?\b|INVESTMENTS?\b|COLLECTIONS\b|EQUITY|"
                       r"VENTURES?\b|BOARD OF|\bSUPER\b|\bPTY\b|FOUNDERS\b|\bS\.E\.C\b", re.I)
# a holding company between the provider and its group
SHELL = re.compile(r"HOLDCO|HOLDINGS?\b|INTERMEDIA|MIDCO|TOPCO|PURCHASER|GUARANTOR|BLOCKER|\bBUYER\b|ACQUI|"
                   r"\bSUB\b|\bTR\b|PARENT|\bMGT\b|ENTERPRISES|NEWCO|AGGREGATOR", re.I)


def _latest(pattern: str) -> Path | None:
    files = sorted(glob.glob(str(PAC / pattern)))
    return Path(files[-1]) if files else None


def _key(name: str) -> str:
    from pipeline.cms_confirm import entity_key
    return entity_key(name)


def _majority(r: dict) -> bool:
    """A minority owner isn't the group: CMS still listed Humana's 40% of
    Gentiva's hospices in 2026 after it sold the stake (2026-12-10)."""
    try:
        return float(r.get("PERCENTAGE OWNERSHIP") or 100) >= 50
    except ValueError:
        return True


def _operating(r: dict) -> bool:
    name = r["ORGANIZATION NAME - OWNER"]
    return (r["TYPE - OWNER"] == "O" and r["ROLE TEXT - OWNER"] in OWN_ROLES and _majority(r)
            and "Y" not in (r.get("PRIVATE EQUITY COMPANY - OWNER"), r.get("INVESTMENT FIRM - OWNER"),
                            r.get("FINANCIAL INSTITUTION - OWNER"))
            and not NOT_GROUP.search(name) and not PASSIVE.search(name) and not SHELL.search(name))


def build() -> dict:
    """{"by_ccn": {ccn: {buyer key: parent}}, "by_name": {buyer key: parent}} from the latest files."""
    rows_of: dict[str, list[dict]] = defaultdict(list)
    ccns_of: dict[str, set] = defaultdict(set)
    sources = []
    for kind in OWNERS:
        own, enr = _latest(OWNERS[kind]), _latest(ENROLLMENTS[kind])
        if not own or not enr:
            continue
        sources.append(own.name)
        for r in csv.DictReader(open(enr, encoding="latin-1")):
            if (r.get("CCN") or "").strip():
                ccns_of[r["ENROLLMENT ID"]].add(r["CCN"].strip())
        for r in csv.DictReader(open(own, encoding="latin-1")):
            rows_of[r["ENROLLMENT ID"]].append(r)
    reach = Counter()
    for rs in rows_of.values():
        for o in {r["ORGANIZATION NAME - OWNER"].upper() for r in rs
                  if r["TYPE - OWNER"] == "O" and r["ROLE TEXT - OWNER"] in OWN_ROLES}:
            reach[o] += 1

    by_ccn: dict[str, dict] = defaultdict(dict)
    votes: dict[str, Counter] = defaultdict(Counter)
    for e, rs in rows_of.items():
        cands = [r for r in rs if _operating(r)]
        if not cands:
            continue
        top = max(cands, key=lambda r: (r.get("OWNED BY ANOTHER ORG OR IND - OWNER") == "N",
                                        reach[r["ORGANIZATION NAME - OWNER"].upper()]))
        parent = top["ORGANIZATION NAME - OWNER"].strip().upper()
        # the provider itself and the companies between it and the parent lead
        # to the parent; never a company above it or beside it (a card whose
        # buyer is "The Pennant Group" mapped down to its Cornerstone
        # subsidiary, 2026-12-10), nor an investor
        names = {rs[0]["ORGANIZATION NAME"]} | {
            r["ORGANIZATION NAME - OWNER"] for r in rs
            if r["TYPE - OWNER"] == "O" and r["ROLE TEXT - OWNER"] in OWN_ROLES
            and r.get("OWNED BY ANOTHER ORG OR IND - OWNER") == "Y"
            and "Y" not in (r.get("PRIVATE EQUITY COMPANY - OWNER"), r.get("INVESTMENT FIRM - OWNER"))
            and not NOT_GROUP.search(r["ORGANIZATION NAME - OWNER"])
            and reach[r["ORGANIZATION NAME - OWNER"].upper()] <= reach[parent]}
        for n in names:
            k = _key(n)
            if not k or k == _key(parent):
                continue
            votes[k][parent] += 1
            for c in ccns_of.get(e, ()):
                by_ccn[c][k] = parent
    out = {"sources": sources, "by_ccn": by_ccn,
           "by_name": {k: v.most_common(1)[0][0] for k, v in votes.items()},
           # how many providers list the name under that parent (candidate()
           # weighs it against the name's own reach)
           "by_name_votes": {k: v.most_common(1)[0][1] for k, v in votes.items()},
           "reach": {p: reach[p] for p in {p for v in votes.values() for p in v}}}
    out["parents_keys"] = sorted({_key(p) for p in out["reach"]})
    INDEX.write_text(json.dumps(out))
    return out


@lru_cache(maxsize=1)
def _index() -> dict:
    newest = [p.name for p in filter(None, (_latest(g) for g in OWNERS.values()))]
    if INDEX.exists():
        idx = json.loads(INDEX.read_text())
        if sorted(idx.get("sources", [])) == sorted(newest):
            return idx
    return build() if newest else {"by_ccn": {}, "by_name": {}, "reach": {}}


@lru_cache(maxsize=1)
def _review() -> dict:
    return json.loads(REVIEW.read_text()) if REVIEW.exists() else {"approved": {}, "rejected": {}}


def candidate(name: str | None, ccns=()) -> str | None:
    """The rule's parent for this company (approved or not)."""
    if not name or NOT_GROUP.search(name):
        return None
    k, idx = _key(name), _index()
    if k in idx.get("parents_keys", ()):
        # The name is the top owner of some providers. It is still a
        # subsidiary when other files list a bigger owner above it (LHC Group
        # under UnitedHealth, Cornerstone under Pennant: 26 cards showed no
        # parent until 2026-12-15); else it is the group itself.
        up = idx["by_name"].get(k)
        reach = idx.get("reach", {})
        mine = max((n for p, n in reach.items() if _key(p) == k), default=0)
        # CMS can't tell a true subsidiary (LHC under UnitedHealth in only 15
        # of its 420 agencies) from a joint-venture partner (Providence under
        # Compassus in 13 of 35): each such pair waits for a person
        # (review["subsidiaries"]), see parent_of / undecided
        return up if up and _key(up) != k and reach.get(up, 0) >= mine else None
    for c in ccns or ():
        p = idx["by_ccn"].get(c, {}).get(k)
        if p:
            return p
    return idx["by_name"].get(k)


def _is_subsidiary_pair(name: str) -> bool:
    """The name is itself a top owner somewhere, so its parent came from the
    subsidiary rule and needs its own approval."""
    return _key(name) in _index().get("parents_keys", ())


def parent_of(name: str | None, ccns=()) -> str | None:
    """The approved parent group to show, or None."""
    p = candidate(name, ccns)
    if not p:
        return None
    rv = _review()
    if _key(name) in rv.get("subsidiaries", {}).get("rejected", {}):
        return None     # this company's CMS parent was checked and is wrong for it (any company, 2026-12-15)
    if _is_subsidiary_pair(name) and rv.get("subsidiaries", {}).get("approved", {}).get(_key(name)) != p:
        return None
    return rv["approved"].get(p)


def undecided(deals: list[dict]) -> dict[str, set]:
    """Parents the rule finds for cards' buyers / sellers that nobody approved or rejected yet."""
    from pipeline.deal_labels import PAC_TYPES, same_party
    rv, seen = _review(), defaultdict(set)
    for d in deals:
        if d.get("facility_type") not in PAC_TYPES:
            continue
        for side in ("buyer", "seller"):
            p = candidate(d.get(side), d.get("provider_ccns") or d.get("ccns") or ())
            if not p or same_party(d[side], p):
                continue
            if _key(d[side]) in rv.get("subsidiaries", {}).get("rejected", {}):
                continue
            if p not in rv["approved"] and p not in rv["rejected"]:
                seen[p].add(d[side])
            elif p in rv["approved"] and _is_subsidiary_pair(d[side]):
                sub = rv.get("subsidiaries", {})
                k = _key(d[side])
                if sub.get("approved", {}).get(k) != p and k not in sub.get("rejected", {}):
                    seen[f"{p} (as parent of {d[side].upper()}: add to subsidiaries)"].add(d[side])
    return seen


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "review"
    if cmd == "build":
        idx = build()
        print(f"{len(idx['by_name'])} company names lead to {len(idx['reach'])} parents ({', '.join(idx['sources'])})")
        return
    text = (Path(sys.argv[2]).read_text() if len(sys.argv) > 2 else
            __import__("subprocess").run(["git", "show", "gh-pages:deals.json"], cwd=ROOT,
                                         capture_output=True, text=True).stdout)
    seen = undecided(json.loads(text)["deals"])
    print(f"{len(seen)} parents on cards that nobody has decided on (add each to {REVIEW.name}: approved or rejected)")
    for p, names in sorted(seen.items(), key=lambda x: -len(x[1])):
        print(f"  {p}  <- {', '.join(sorted(names)[:3])}")


if __name__ == "__main__":
    main()

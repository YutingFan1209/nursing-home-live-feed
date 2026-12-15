"""
Tie hospice / home health cards from news, state notices and UCC filings to
the CMS provider (CCN) they're about, so confirm_pac can confirm them.

Two rules, both strict (2026-12-14: written from the 17 links made by hand
that day; a looser party match would have tied Pennant's Georgia story to
UnitedHealth's earlier purchase of the same hospices):

  name   a facility name on the card equals the legal or d/b/a name of
         exactly one provider of that kind in the card's state, in CMS's
         latest enrollment file
  party  exactly one CMS sale card of that kind in the card's state, within
         PAC_CONFIRM_DAYS, has the card's buyer as its buyer (or buyer group)
         and, when the card names a seller, its seller too

Cards a person already linked (provider_ccns set) are left alone. Each
link made here is marked deal["pac_link"] = "name" | "party".
"""
from __future__ import annotations

import logging
import re

from pipeline.deal_labels import PAC_CONFIRM_DAYS, _day, same_party

logger = logging.getLogger(__name__)

KINDS = ("hospice", "home_health")
_SUFFIX = re.compile(r"\b(llc|l\.l\.c|inc|incorporated|corp|corporation|co|company|ltd|lp|pllc|pc)\b\.?", re.I)


def norm_name(s: str) -> str:
    s = _SUFFIX.sub(" ", (s or "").lower().replace("&", " and "))
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", s).split())


def provider_index(kind: str) -> dict[tuple[str, str], set[str]]:
    """(state, normalized name) -> CCNs, from CMS's latest enrollment file."""
    from scraper.pac_owner_changes import _rows, files
    idx: dict[tuple[str, str], set[str]] = {}
    for r in _rows(files(kind)["enrollments"]):
        ccn, st = (r.get("CCN") or "").strip(), (r.get("STATE") or "").strip()
        if not (ccn and st):
            continue
        for n in {r.get("ORGANIZATION NAME"), r.get("DOING BUSINESS AS NAME")}:
            if n and norm_name(n):
                idx.setdefault((st, norm_name(n)), set()).add(ccn)
    return idx


def _by_name(d: dict, idx: dict) -> list[str]:
    out = []
    for name in d.get("facility_names") or []:
        hits = set().union(*[idx.get((st, norm_name(name)), set()) for st in d.get("states") or []] or [set()])
        if len(hits) != 1:
            return []          # one name ambiguous or unknown: no partial links
        out += hits
    return sorted(set(out))


def _by_party(d: dict, cms: list[dict]) -> list[str]:
    buyer, seller, states = d.get("buyer"), d.get("seller"), set(d.get("states") or [])
    when = _day(d.get("acquisition_date")) or _day(d.get("published_at"))
    if not (buyer and states and when):
        return []
    hits = []
    for c in cms:
        if c.get("facility_type") != d.get("facility_type") or not states & set(c.get("states") or []):
            continue
        w = _day(c.get("acquisition_date")) or _day(c.get("published_at"))
        if not w or abs((w - when).days) > PAC_CONFIRM_DAYS:
            continue
        if not (same_party(buyer, c.get("buyer")) or same_party(buyer, c.get("buyer_group"))):
            continue
        if seller and not (same_party(seller, c.get("seller")) or same_party(seller, c.get("seller_group"))):
            continue
        hits.append(c)
    if len(hits) != 1:
        return []
    return list(hits[0].get("provider_ccns") or [])


def link(deals: list[dict], indexes: dict | None = None) -> dict[str, int]:
    """Fill provider_ccns on unlinked hospice / home health cards. indexes:
    {kind: provider_index(kind)}, read from CMS's files when not given."""
    if indexes is None:
        indexes = {}
        for k in KINDS:
            try:
                indexes[k] = provider_index(k)
            except Exception as e:  # noqa: BLE001 — the export must not fail on this
                logger.warning(f"{k} enrollment file unreadable, no name links: {e}")
    cms = [d for d in deals if d.get("source_type") == "chow" and d.get("provider_ccns")]
    n = {"name": 0, "party": 0}
    for d in deals:
        if (d.get("source_type") == "chow" or d.get("facility_type") not in KINDS
                or d.get("provider_ccns") or d.get("grouped_into")):
            continue
        ccns = _by_name(d, indexes.get(d["facility_type"], {}))
        how = "name"
        if not ccns and d.get("deal_type") in ("ownership_change", "control_change"):
            ccns, how = _by_party(d, cms), "party"
        if ccns:
            d["provider_ccns"], d["pac_link"] = ccns, how
            d["match_type"] = "provider_ccn"
            n[how] += 1
    return n

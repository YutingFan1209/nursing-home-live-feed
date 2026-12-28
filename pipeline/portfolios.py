"""
Portfolio cards: one buyer group taking over several homes, filed as one
record per home (person's decision 2026-12-15: the 6 PA Edenbrook licence
applications, all Prestige, showed as 6 cards).

Display only, written into deals.json: every home keeps its own card,
permalink and search hit; the feed lists the portfolio's lead card, which
carries the list of homes. This is not deal_groups.group(): that folds
records of the *same* transaction (grouped_into); a portfolio is several
transactions by one buyer, so each home still counts as its own deal.

Rule (person 2026-12-15): same buyer group (else the same buyer name), same
source, same care type (so a care-type tab never hides a home inside
another type's card), each record filed within PORTFOLIO_DAYS of the
previous one. This
replaces the 11-17 "licence batches stay separate cards" display decision
for homes with one buyer group; homes bought by different new LLCs with no
known group still stay apart (their buyers differ).
"""
from __future__ import annotations

from datetime import date

from pipeline.deal_groups import GROUPED_TYPES, STATUS_RANK, name_key

PORTFOLIO_DAYS = 30

# One price paid for a whole group of homes, read by a person from the sale
# papers. Shown on the group's card only, never as any one home's price.
# `homes` is how many homes the price covers, which can be more than the
# group's card lists. Applies when every home on the card is in `ccns` and
# the card's dates fall in the window (the same homes can be sold again).
GROUP_PRICES = [
    {   # Bankr. W.D. Pa. 24-70418, sale order dkt 557 (2025-01-15): $63,000,000
        # plus assumed liabilities and cure costs, incl. a $10M two-year note
        "ccns": {"395249", "395397", "395374", "395344", "395364", "395396"},
        "from": "2025-01-15", "to": "2025-06-30",
        "price_m": 63.0, "homes": 6, "source": "Bankruptcy court sale order, Jan 15, 2025",
        "url": "https://cases.stretto.com/pottsville/court-docket/",
    },
]


def _group_price(run: list[dict]) -> dict | None:
    ccns = [set(filter(None, d.get("ccns") or [])) for d in run]
    days = [_day(d).isoformat() for d in run]
    for g in GROUP_PRICES:
        if all(c and c <= g["ccns"] for c in ccns) and g["from"] <= min(days) and max(days) <= g["to"]:
            return {k: g[k] for k in ("price_m", "homes", "source", "url")}
    return None


def _day(d: dict) -> date | None:
    s = d.get("acquisition_date") or (d.get("created_at") or "")[:10]
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def _source(d: dict) -> str:
    # state filings: each state's notice list is its own source
    return f"{d.get('source_type')}|{d.get('source_name') or ''}" if d.get("source_type") == "con" else d.get("source_type") or ""


def _entry(d: dict) -> dict:
    return {"id": d["id"], "facility": (d.get("facility_names") or [None])[0], "states": d.get("states") or [],
            "date": d.get("acquisition_date"), "status": d.get("status"),
            "homes": d.get("facility_count") or 1}


def portfolios(deals: list[dict]) -> dict:
    """Set `portfolio` (homes list, buyer, date range) on each portfolio's
    lead card and `portfolio_of` on the others. Returns counts."""
    runs: dict[tuple, list[dict]] = {}
    for d in deals:
        if (d.get("grouped_into") or d.get("deal_type") not in GROUPED_TYPES or d.get("source_type") == "ucc"
                or not d.get("buyer") or not _day(d)):
            continue
        who = name_key(d.get("buyer_group") or d["buyer"])
        if who:
            runs.setdefault((_source(d), d.get("facility_type"), who), []).append(d)
    n_port = n_cards = 0
    for rows in runs.values():
        rows.sort(key=_day)
        run = [rows[0]]
        for d in rows[1:] + [None]:
            if d is not None and (_day(d) - _day(run[-1])).days <= PORTFOLIO_DAYS:
                run.append(d)
                continue
            if len(run) >= 2:
                lead = max(run, key=lambda x: (STATUS_RANK.get(x.get("status"), 0), x.get("facility_count") or 1,
                                               -_day(x).toordinal()))
                homes = sorted((_entry(x) for x in run), key=lambda e: (e["facility"] or "").upper())
                days = [_day(x) for x in run]
                lead["portfolio"] = {
                    "buyer": lead.get("buyer_group") or lead["buyer"], "homes": homes,
                    "home_count": sum(e["homes"] for e in homes),
                    "states": sorted({s for e in homes for s in e["states"]}),
                    "first": min(days).isoformat(), "last": max(days).isoformat(),
                }
                price = _group_price(run)
                if price:
                    lead["portfolio"]["price"] = price
                for x in run:
                    if x is not lead:
                        x["portfolio_of"] = lead["id"]
                n_port += 1
                n_cards += len(run)
            run = [d] if d is not None else []
    return {"portfolios": n_port, "cards": n_cards}

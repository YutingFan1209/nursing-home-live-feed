"""
The weekly digest: what the tracker found Monday-Sunday, the same numbers as
the site's "This week" page (dashboard/frontend/src/App.jsx WeekPage), for
readers who don't visit (person's decision 2026-12-15):

  - weekly.xml: an Atom feed with one entry per finished week, written by
    scripts/export_deals.py next to feed.xml
  - scripts/weekly_digest.py: the same week as plain text, ready to paste
    into an email or message

Keep the counting rules in step with WeekPage; tests/test_regressions.py
checks the Python side.
"""
from __future__ import annotations

from datetime import date, timedelta
from xml.sax.saxutils import escape

OWNERSHIP_TYPES = {"ownership_change", "control_change", "lease", "operations_transfer"}
EARLY_SOURCES = {"ucc", "con"}
PAC_TYPES = {"hospice", "home_health", "rehab", "outpatient_rehab"}
CARE_LABELS = [("nh", "Nursing homes & assisted living"), ("hospice", "Hospice"), ("home_health", "Home health"),
               ("rehab", "Inpatient rehab"), ("outpatient_rehab", "Outpatient rehab")]
WEEKS_IN_FEED = 8


def week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _care(d: dict) -> str:
    return d.get("facility_type") if d.get("facility_type") in PAC_TYPES else "nh"


def tidy(text: str) -> str:
    """State records arrive in capitals ("WINKLER COURT"); the site shows them
    in title case. Short words (LLC, HC, TX) stay as they are."""
    if not (text or "").isupper():
        return text or ""
    words = text.split(" ")
    return " ".join(w.lower() if i and w in SMALL else w.title() if len(w) > 3 and w.strip(",.") not in ACRONYMS else w
                    for i, w in enumerate(words))


SMALL = {"AND", "OF", "AT", "THE", "ON", "IN", "BY"}


ACRONYMS = {"PACS", "REIT", "ACSK"}


def _headline(d: dict) -> str:
    # each name is its own headline segment: only all-capital names change
    return "".join(tidy(t) for t, _ in d.get("headline") or []) or tidy(d.get("buyer") or "Record")


def _size(d: dict) -> float:
    try:   # deal_value_m is a string in deals.json ("12.5")
        value = float(d.get("deal_value_m") or 0)
    except ValueError:
        value = 0
    return (d.get("facility_count") or 1) * 1000 + value


def _by_buyer_group(deals: list[dict]) -> list[list[dict]]:
    groups: dict[str, list[dict]] = {}
    for d in deals:
        groups.setdefault((d.get("buyer_group") or d.get("buyer") or d["id"]).upper(), []).append(d)
    return sorted(groups.values(), key=lambda g: -sum(_size(d) for d in g))


def summary(deals: list[dict], notes: list[dict], start: date) -> dict:
    end = start + timedelta(days=6)
    found = [d for d in deals if not d.get("grouped_into") and d.get("deal_type") != "non_deal_lien"
             and start.isoformat() <= (d.get("created_at") or "")[:10] <= end.isoformat()]
    owner = [d for d in found if d.get("deal_type") in OWNERSHIP_TYPES]
    states: dict[str, int] = {}
    for d in owner:
        for s in d.get("states") or []:
            states[s] = states.get(s, 0) + 1
    biggest = _by_buyer_group(owner)[:8]
    shown = {d["id"] for g in biggest for d in g}
    early_all = [d for d in found if d.get("source_type") in EARLY_SOURCES and d.get("status") != "confirmed"
                 and (d.get("deal_type") in OWNERSHIP_TYPES or d.get("deal_type") == "acquisition_financing")]
    return {
        "start": start, "end": end, "found": len(found), "owner": len(owner), "financing": len(found) - len(owner),
        "care": [(label, n) for key, label in CARE_LABELS if (n := sum(1 for d in owner if _care(d) == key))],
        "states": sorted(states.items(), key=lambda kv: -kv[1])[:8],
        "biggest": biggest, "early_total": len(early_all),
        "early": _by_buyer_group([d for d in early_all if d["id"] not in shown])[:8],
        "notes": [n["text"] for n in notes if start.isoformat() <= n["date"] <= end.isoformat()],
    }


def _line(g: list[dict]) -> tuple[str, str]:
    """(text, link id) for one buyer group's line"""
    d = g[0]
    where = ", ".join(dict.fromkeys(s for x in g for s in x.get("states") or [])) or "US"
    if len(g) == 1:
        return f"{_headline(d)} ({where})", d["id"]
    noun = "homes" if _care(d) == "nh" else "providers"
    return f"{tidy(d.get('buyer_group') or d.get('buyer'))}: {len(g)} {noun} ({where})", d.get("portfolio_of") or d["id"]


def _fmt(day: date) -> str:
    return f"{day:%b} {day.day}"


def as_text(s: dict, site_url: str) -> str:
    out = [f"This week in nursing home ownership: {_fmt(s['start'])} – {_fmt(s['end'])}, {s['end'].year}", ""]
    if not s["found"]:
        return "\n".join(out + ["Nothing new was found this week."])
    out.append(f"{s['owner']} ownership changes and {s['financing']} financing records found.")
    if s["care"]:
        out.append("By care type: " + " · ".join(f"{l} {n}" for l, n in s["care"]))
    if s["states"]:
        out.append("Most active states: " + " · ".join(f"{st} {n}" for st, n in s["states"]))
    if s["biggest"]:
        out += ["", "Biggest ownership changes:"] + [f"- {_line(g)[0]}" for g in s["biggest"]]
    if s["early"]:
        out += ["", f"Early signals (state filings and UCC-1 loans, {s['early_total']} in all):"]
        out += [f"- {_line(g)[0]}" for g in s["early"]]
    if s["notes"]:
        out += ["", "What changed in the tracker:"] + [f"- {n}" for n in s["notes"]]
    out += ["", f"Full week: {site_url}?view=week&w={s['start'].isoformat()}"]
    return "\n".join(out)


def _html(s: dict, site_url: str) -> str:
    def items(groups):
        return "".join(f'<li><a href="{site_url}?id={i}">{escape(t)}</a></li>' for t, i in map(_line, groups))
    parts = [f"<p>{s['owner']} ownership changes and {s['financing']} financing records found.</p>"]
    if s["care"]:
        parts.append("<p>By care type: " + escape(" · ".join(f"{l} {n}" for l, n in s["care"])) + "</p>")
    if s["states"]:
        parts.append("<p>Most active states: " + " · ".join(f"{st} {n}" for st, n in s["states"]) + "</p>")
    if s["biggest"]:
        parts.append(f"<h3>Biggest ownership changes</h3><ul>{items(s['biggest'])}</ul>")
    if s["early"]:
        parts.append(f"<h3>Early signals ({s['early_total']} in all)</h3><ul>{items(s['early'])}</ul>")
    if s["notes"]:
        parts.append("<h3>What changed in the tracker</h3><ul>" + "".join(f"<li>{escape(n)}</li>" for n in s["notes"]) + "</ul>")
    return "".join(parts) if s["found"] else "<p>Nothing new was found this week.</p>"


def write_weekly_feed(deals: list[dict], notes: list[dict], path: str, updated: str, site_url: str,
                      today: date | None = None) -> int:
    """weekly.xml: the last WEEKS_IN_FEED finished weeks, newest first."""
    last = week_start(today or date.today()) - timedelta(days=7)
    entries = []
    for k in range(WEEKS_IN_FEED):
        s = summary(deals, notes, last - timedelta(days=7 * k))
        if not s["found"]:
            continue
        link = f"{site_url}?view=week&amp;w={s['start'].isoformat()}"
        entries.append(f"""  <entry>
    <id>{site_url}weekly/{s['start'].isoformat()}</id>
    <title>Week of {_fmt(s['start'])}, {s['start'].year}: {s['owner']} ownership changes, {s['financing']} financing records</title>
    <link href="{link}"/>
    <updated>{(s['end'] + timedelta(days=1)).isoformat()}T12:00:00Z</updated>
    <content type="html">{escape(_html(s, site_url))}</content>
  </entry>""")
    with open(path, "w") as f:
        f.write(f"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Nursing Home Ownership Feed: weekly digest</title>
  <link href="{site_url}?view=week"/>
  <link rel="self" href="{site_url}weekly.xml"/>
  <id>{site_url}weekly</id>
  <updated>{updated}</updated>
{chr(10).join(entries)}
</feed>
""")
    return len(entries)

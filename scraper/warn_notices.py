"""
State WARN layoff notices: a weekly watch list, never cards (person's choice
2026-12-18; see docs/new-sources-feasibility.md).

A nursing home that changes operator or manager, or closes, often files a
WARN notice 60 days ahead (Optalis / Pickaway Manor OH, 2026-04-29: "has
hired a new management company"). Notices are read with Stanford Big Local
News' warn-scraper (Apache 2.0), which fetches each state's own list.

Each week: run warn-scraper for STATES, keep notices with care words in the
employer name that weren't seen before, try to tie each to a CMS home in
that state (scraper/hud_loans.best_match: a clear name win only), and log
them as WARN WATCH lines plus rows in data/warn_watch.csv for a person to
check. Nothing becomes a card automatically.

States left out: VA (its scraper uses a stealth browser: no bot-wall
bypass), LA (robots.txt disallows the whole site), FL (the site refuses
scripts, even for robots.txt). Robots checked 2026-12-18 for every host.
"""
from __future__ import annotations

import csv
import hashlib
import json
import logging
import re
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

STATES = ["AK", "AL", "AZ", "CA", "CO", "CT", "DC", "DE", "GA", "HI", "IA", "ID", "IL", "IN", "KS", "KY",
          "MD", "ME", "MI", "MO", "MS", "MT", "ND", "NE", "NJ", "NM", "NY", "OH", "OK", "OR", "PA", "RI",
          "SC", "SD", "TN", "TX", "UT", "VT", "WA", "WI"]
EVERY_DAYS = 6
FIRST_RUN_DAYS = 90       # first read: notices from the last 90 days
STATE_TIMEOUT = 300
REPO = Path(__file__).resolve().parent.parent
DIR = REPO / "data" / "warn"
WATCH_CSV = REPO / "data" / "warn_watch.csv"

CARE = re.compile(r"nursing|skilled|rehabilitat|convalesc|post[- ]?acute|assisted living|memory care|"
                  r"care cent|health ?care cent|healthcare|health care|senior living|retirement|hospice|"
                  r"home health|manor|living cent|care home|extended care", re.I)
NOT_CARE = re.compile(r"hospital|medical center|pharma|veterinar|petvet|insurance|health system(?! senior)|"
                      r"crothall|aramark|sodexo|morrison|staffing", re.I)
_DATE_COL = re.compile(r"date|received|posted|notice", re.I)
_NAME_COL = re.compile(r"company|employer|business|name|job_site", re.I)
_CITY_COL = re.compile(r"city|location|address", re.I)


def parse_date(v) -> date | None:
    s = str(v or "").strip()[:19]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(s if " " in fmt or len(s) <= 10 else s[:10], fmt).date()
        except ValueError:
            continue
    return None


def normalize(row: dict) -> dict:
    """One state's CSV row -> {company, city, notice_date, text}."""
    keys = [k for k in row if k]
    name_k = next((k for k in keys if _NAME_COL.search(k) and "doing" not in k.lower()), keys[0] if keys else None)
    dba_k = next((k for k in keys if "doing business" in k.lower() or k.lower() == "dba"), None)
    city_k = next((k for k in keys if _CITY_COL.search(k)), None)
    dates = [d for k in keys if _DATE_COL.search(k) for d in [parse_date(row.get(k))] if d]
    company = (row.get(name_k) or "").strip() if name_k else ""
    if dba_k and row.get(dba_k):
        company = f"{company} dba {row[dba_k].strip()}"
    return {"company": company, "city": (row.get(city_k) or "").strip() if city_k else "",
            "notice_date": min(dates) if dates else None,
            "text": " | ".join(f"{k}: {str(row.get(k) or '').strip()[:120]}" for k in keys if row.get(k))}


def is_care(company: str) -> bool:
    return bool(CARE.search(company or "")) and not NOT_CARE.search(company or "")


def key(state: str, n: dict) -> str:
    return hashlib.sha1(f"{state}|{n['company'].upper()}|{n['notice_date']}|{n['city'].upper()}".encode()).hexdigest()[:16]


MI_URL = ("https://www.michigan.gov/leo/sxa/search/results/?s={8E97AB1D-D2D4-47F8-8CC4-3F1039C8854F}"
          "&itemid={BE81F7C2-36A8-4FDE-853C-B05B6E090055}&sig=&autoFireSearch=true"
          "&v={1FFFCC21-5151-4A2B-ABFC-F7FE4E5C9783}&p=54321&o=Created%20Date%20sort%2CDescending")


def mi_rows(results: list[dict]) -> list[dict]:
    """Michigan's search results -> rows. warn-scraper stops on any field label
    it doesn't know ("First layoff date", 2026-12-30), losing the whole state;
    here every label is kept as text. The date is the day the notice was
    posted, from its path (.../SearchData/2026/12/16/21/46/HealthEdge)."""
    from bs4 import BeautifulSoup
    out = []
    for e in results:
        body = BeautifulSoup(e.get("Html") or "", "html.parser").select_one("div.search-results__section-content")
        lines = [t for t in (re.sub(r"\s+", " ", x).strip() for x in body.get_text("\n").split("\n")) if t] if body else []
        if not lines:
            continue
        text = " ".join(lines[1:])
        posted = re.search(r"/(\d{4})/(\d{2})/(\d{2})/", e.get("Path") or "")
        out.append({"company": lines[0], "city": text, "notice_date": "-".join(posted.groups()) if posted else ""})
    return out


def scrape_mi(out_dir: Path) -> Path | None:
    import requests
    try:
        # the default python-requests name gets a 403; a named client doesn't
        r = requests.get(MI_URL, timeout=60,
                         headers={"User-Agent": "NursingHomeAcquisitionTracker/1.0 (health policy research)"})
        r.raise_for_status()
        rows = mi_rows(r.json()["Results"])
    except (requests.RequestException, ValueError, KeyError) as e:
        logger.warning(f"WARN MI: read failed ({e})")
        return None
    if not rows:
        logger.warning("WARN MI: no notices on the page")
        return None
    path = out_dir / "mi.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["company", "city", "notice_date"])
        w.writeheader()
        w.writerows(rows)
    return path


def scrape(state: str, out_dir: Path) -> Path | None:
    if state == "MI":
        return scrape_mi(out_dir)
    exe = Path(sys.executable).with_name("warn-scraper")
    try:
        r = subprocess.run([str(exe), state, "--data-dir", str(out_dir), "--cache-dir", str(out_dir / "cache"),
                            "-l", "ERROR"], capture_output=True, text=True, timeout=STATE_TIMEOUT)
    except subprocess.TimeoutExpired:
        logger.warning(f"WARN {state}: timed out")
        return None
    path = out_dir / f"{state.lower()}.csv"
    if r.returncode != 0 or not path.exists():
        logger.warning(f"WARN {state}: scraper failed ({(r.stderr or '').strip().splitlines()[-1:] or ['no output']})")
        return None
    return path


def _street(addr: str | None) -> str | None:
    """'900 INTERVALE AVENUE' -> '900 INTERVALE': house number + first street word."""
    m = re.match(r"\s*(\d{2,6})\s+(?:(?:N|S|E|W|NE|NW|SE|SW|NORTH|SOUTH|EAST|WEST)\.?\s+)?([A-Za-z]{3,})", addr or "", re.I)
    return f"{m.group(1)} {m.group(2)}".upper() if m else None


def match_home(n: dict, homes: list[tuple]) -> str | None:
    """CMS home for a notice: among homes whose city appears in the notice's
    city / address text, a clear name win; with no city, the names must agree
    as a whole (no subset match: "Newport Healthcare - Valley Vista", a
    behavioral health site, is not the nursing home "Valley Vista")."""
    from scraper.hud_loans import best_match, name_key
    from rapidfuzz import fuzz
    company = re.sub(r"(?i)\b(llc|inc|dba|d/b/a)\b", " ", n["company"])
    where = (n.get("city") or "").upper()
    text = re.sub(r"\s+", " ", f"{where} {n.get('text') or ''}".upper())
    by_addr = {h[0] for h in homes if len(h) > 3 and h[2] and _street(h[3])
               and re.search(rf"\b{_street(h[3])}\b", text) and re.search(rf"\b{re.escape(h[2].upper())}\b", text)}
    if len(by_addr) == 1:
        return by_addr.pop()
    local = [(c, name, city) for c, name, city, *_ in homes if city and re.search(rf"\b{re.escape(city.upper())}\b", where)]
    if local:
        return best_match(company, [(c, name) for c, name, _ in local], local[0][2])[0]
    key = name_key(company)
    hits = [c for c, name, *_ in homes if key and fuzz.token_sort_ratio(key, name_key(name)) >= 95]
    return hits[0] if len(hits) == 1 else None


def watch_rows(state: str, path: Path, seen: set[str], since: date, homes: list[tuple[str, str]]) -> list[dict]:
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for row in csv.DictReader(f):
            n = normalize(row)
            if (not n["company"] or not is_care(n["company"]) or not n["notice_date"] or n["notice_date"] < since
                    or n["notice_date"] > date.today() + timedelta(days=400)):   # typo years (NJ "3030")
                continue
            k = key(state, n)
            if k in seen:
                continue
            seen.add(k)
            ccn = match_home(n, homes)
            out.append({"state": state, "notice_date": n["notice_date"].isoformat(), "company": n["company"],
                        "city": n["city"], "ccn": ccn or "", "details": n["text"][:400]})
    return out


def due(today: date | None = None) -> bool:
    p = DIR / "last_run.json"
    if not p.exists():
        return True
    last = date.fromisoformat(json.loads(p.read_text())["date"])
    return (today or date.today()) - last >= timedelta(days=EVERY_DAYS)


def run(conn, force: bool = False, states: list[str] | None = None) -> dict:
    if not force and not due():
        return {"skipped": True}
    DIR.mkdir(parents=True, exist_ok=True)
    seen_p = DIR / "seen.json"
    first = not seen_p.exists()
    seen = set(json.loads(seen_p.read_text())) if not first else set()
    since = date.today() - timedelta(days=FIRST_RUN_DAYS if first else 30)
    found, failed = [], []
    with conn.cursor() as cur:
        for st in states or STATES:
            path = scrape(st, DIR)
            if not path:
                failed.append(st)
                continue
            cur.execute("SELECT ccn, provider_name, provider_city, provider_address FROM cms_facilities WHERE provider_state = %s", (st,))
            found += watch_rows(st, path, seen, since, cur.fetchall())
    seen_p.write_text(json.dumps(sorted(seen)))
    (DIR / "last_run.json").write_text(json.dumps({"date": date.today().isoformat(), "failed": failed}))
    new_file = not WATCH_CSV.exists()
    with open(WATCH_CSV, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["found", "state", "notice_date", "company", "city", "ccn", "details"])
        if new_file:
            w.writeheader()
        for r in found:
            w.writerow({"found": date.today().isoformat(), **r})
    logger.info(f"WARN notices: {len(found)} new care notices from {len(states or STATES) - len(failed)} states"
                + (f" ({len(failed)} failed: {', '.join(failed)})" if failed else "") + " -> data/warn_watch.csv")
    for r in found:
        logger.info(f"WARN WATCH: {r['company']} ({r['city']}, {r['state']}) filed {r['notice_date']}"
                    + (f", CMS home {r['ccn']}" if r["ccn"] else ", no CMS home matched"))
    return {"new": len(found), "failed": failed}


if __name__ == "__main__":
    import psycopg2
    from config import get_config
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    only = [a.upper() for a in sys.argv[1:] if not a.startswith("--")]
    print(run(psycopg2.connect(get_config().database_url), force="--force" in sys.argv, states=only or None))

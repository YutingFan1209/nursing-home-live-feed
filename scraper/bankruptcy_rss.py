"""
Bankruptcy court RSS feeds: daily capture of Chapter 11 docket entries.

Each federal bankruptcy court that offers one publishes every docket entry of
the last 24 hours at https://ecf.<court>.uscourts.gov/cgi-bin/rss_outside.pl
(free, no login, no robots.txt). 71 courts had a usable feed on 2026-12-17, 14 more on 2026-12-24;
see docs/bankruptcy-feasibility.md. Because the window is one day, a small
daily job (scripts/bankruptcy_capture.py, launchd) saves the Chapter 11
entries to data/bankruptcy/<YYYY-MM>.jsonl; the pipeline reads them later.
No Claude, no DB, one request per court, 1 s apart.
"""
from __future__ import annotations

import html
import json
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "data" / "bankruptcy"
FEED_URL = "https://ecf.{court}.uscourts.gov/cgi-bin/rss_outside.pl"
USER_AGENT = "Mozilla/5.0 (compatible; nursing-home-live-feed research; daily court RSS read)"

# Courts with entries on 2026-12-17 (txnb timed out but answers). Courts with
# no feed or an empty one are listed in docs/bankruptcy-feasibility.md.
COURTS = (
    "almb alsb akb azb areb arwb cacb caeb canb casb cob ctb deb dcb flmb flnb flsb gamb gasb hib idb "
    "ilcb innb ianb iasb ksb kyeb kywb laeb lamb meb mdb mieb msnb mssb moeb mowb mtb neb nhb njb nmb "
    "nynb nysb nywb ncmb ncwb ndb ohsb okeb oknb okwb orb paeb pamb rib scb sdb tneb tnmb txeb txnb "
    "txwb vtb vawb waeb wawb wvnb wvsb wieb wiwb wyb "
    # added 2026-12-24, when a recheck found their feeds working
    "alnb ganb ilnb ilsb insb lawb mab mnb nvb ohnb pawb tnwb utb vaeb"
).split()

HEALTH_WORDS = re.compile(
    r"\b(nursing|rehab\w*|health ?care|healthcare|senior|hospice|home health|care cent(er|re)|"
    r"assisted living|memory care|convalescent|skilled|post[- ]acute|manor|retirement|life ?care|ccrc|"
    r"medical|hospital|health)\b", re.I)
SALE_EVENTS = re.compile(
    r"\b(sale|sell|auction|bid(ding)?|stalking|363|asset purchase|purchaser|buyer|"
    r"voluntary petition|chapter 11 petition|operations transfer|designation rights|receiver)\b", re.I)

_DESC = re.compile(r"Type:\s*(?P<type>\w*)\s+Office:\s*(?P<office>\w*)\s+Chapter:\s*(?P<chapter>\w*)"
                   r"(?:\s+Trustee:[^\[]*)?\s*\[(?P<event>[^\]]*)\]")


def parse_feed(xml_text: str, court: str) -> list[dict]:
    """Docket entries of one court's feed, Chapter 11 bankruptcy cases only."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    out = []
    for item in root.iter("item"):
        title = " ".join((item.findtext("title") or "").split())
        desc = html.unescape(item.findtext("description") or "")
        m = _DESC.search(desc)
        if not m or m.group("type") != "bk" or m.group("chapter") != "11":
            continue
        # "26-11603- Debtor LLC" (Delaware) or "8:26-bk-13858-MH Debtor LLC" (C.D. Cal.)
        case_no, _, debtor = title.partition(" ")
        case_no = case_no.rstrip("-")
        try:
            published = parsedate_to_datetime(item.findtext("pubDate") or "").astimezone(timezone.utc).isoformat()
        except (TypeError, ValueError):
            published = None
        out.append({
            "court": court,
            "case": case_no.strip(),
            "debtor": debtor.strip(),
            "event": m.group("event").strip(),
            "link": (item.findtext("link") or "").strip(),
            "guid": (item.findtext("guid") or "").strip(),
            "published": published,
        })
    return out


def worth_keeping(entry: dict) -> bool:
    """Saved: every entry of a health care-named debtor, and petitions and sale
    events of any Chapter 11 case (so a nursing home opco without a health word
    in its name is still caught when its petition or sale is filed). All
    Chapter 11 entries would be about 1 MB a day."""
    return is_health_debtor(entry["debtor"]) or is_sale_signal(entry["event"])


def is_health_debtor(name: str) -> bool:
    return bool(HEALTH_WORDS.search(name or ""))


def is_sale_signal(event: str) -> bool:
    return bool(SALE_EVENTS.search(event or ""))


def _fetch(court: str, timeout: int = 30) -> str:
    req = urllib.request.Request(FEED_URL.format(court=court), headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _seen_guids(out_dir: Path) -> set[str]:
    """guids already saved, from this month's and last month's files (the
    feed window is one day, so older files can't repeat)."""
    files = sorted(out_dir.glob("*.jsonl"))[-2:]
    seen = set()
    for f in files:
        for line in f.read_text().splitlines():
            try:
                seen.add(json.loads(line)["guid"])
            except (ValueError, KeyError):
                pass
    return seen


def capture(out_dir: Path = OUT_DIR, courts=COURTS, fetch=_fetch, pause: float = 1.0) -> dict:
    """Save new Chapter 11 entries of every court's feed. Returns a summary;
    also written to out_dir/last_capture.json for the pipeline's health check."""
    out_dir.mkdir(parents=True, exist_ok=True)
    seen = _seen_guids(out_dir)
    now = datetime.now(timezone.utc)
    new, failed, read = [], {}, 0
    for i, court in enumerate(courts):
        if i and pause:
            time.sleep(pause)
        try:
            entries = parse_feed(fetch(court), court)
        except Exception as e:  # one court down must not stop the others
            failed[court] = str(e)[:120]
            continue
        read += 1
        for e in entries:
            if e["guid"] and e["guid"] not in seen and worth_keeping(e):
                seen.add(e["guid"])
                e["captured"] = now.isoformat()
                new.append(e)
    if new:
        with (out_dir / f"{now:%Y-%m}.jsonl").open("a") as f:
            for e in new:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
    summary = {
        "at": now.isoformat(), "courts_read": read, "courts_failed": failed, "new_entries": len(new),
        "health_debtor_entries": sum(is_health_debtor(e["debtor"]) for e in new),
    }
    (out_dir / "last_capture.json").write_text(json.dumps(summary, indent=1))
    return summary

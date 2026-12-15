"""
The weekly digest as plain text, ready to paste into an email or message:
the same numbers as the site's "This week" page and weekly.xml.

    venv/bin/python3 scripts/weekly_digest.py                  # last finished week, live site's data
    venv/bin/python3 scripts/weekly_digest.py --week 2026-12-07
    venv/bin/python3 scripts/weekly_digest.py --deals /path/deals.json

Reads the deployed deals.json from the gh-pages branch by default (no
network, and no held cards: it's what the site shows).
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pipeline.weekly import as_text, summary, week_start  # noqa: E402

SITE_URL = "https://yutingfan1209.github.io/nursing-home-live-feed/"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--week", help="any day of the week to show (default: last finished week)")
    ap.add_argument("--deals", help="a deals.json (default: the deployed one on gh-pages)")
    a = ap.parse_args()
    if a.deals:
        data = json.loads(Path(a.deals).read_text())
    else:
        data = json.loads(subprocess.run(["git", "show", "gh-pages:deals.json"], cwd=ROOT, check=True,
                                         capture_output=True, text=True).stdout)
    start = week_start(date.fromisoformat(a.week)) if a.week else week_start(date.today()) - timedelta(days=7)
    print(as_text(summary(data["deals"], data.get("site_notes") or [], start), SITE_URL))


if __name__ == "__main__":
    main()

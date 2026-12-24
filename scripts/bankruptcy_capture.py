"""
Daily capture of bankruptcy court RSS feeds (Chapter 11 entries only) into
data/bankruptcy/. Run by launchd every day (com.nursinghome.bankruptcy), since
each feed shows only the last 24 hours. No Claude, no DB; about 86 requests.

    venv/bin/python3 scripts/bankruptcy_capture.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scraper.bankruptcy_rss import capture  # noqa: E402

if __name__ == "__main__":
    s = capture()
    print(f"{s['at']}: {s['courts_read']} courts read, {len(s['courts_failed'])} failed, "
          f"{s['new_entries']} new Chapter 11 entries ({s['health_debtor_entries']} with a health care debtor name)")
    for court, err in s["courts_failed"].items():
        print(f"  {court}: {err}")

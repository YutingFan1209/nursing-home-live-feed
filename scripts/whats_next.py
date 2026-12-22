"""
What's on the board: what waits on the person, which routines are due, and
dated reminders. Free: reads the DB, local files and git, nothing online.

    venv/bin/python3 scripts/whats_next.py
    venv/bin/python3 scripts/whats_next.py add 2026-12-18 "Judge the 4 new Google Alerts"
    venv/bin/python3 scripts/whats_next.py done 2        # drop reminder #2 (numbers as printed)

When each routine last ran comes from what the run leaves behind:
  - sources.last_fetched_at for sources that only run when due (TN agendas)
  - data/ucc_runs.json for headless/auto-launched UCC states (main.py writes it)
  - the newest file in data/ucc-downloads/<ST>/ or data/licence/ for the
    searches done in the person's own Chrome
Reminders live in data/whats_next.json (local, not committed).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REMINDERS = ROOT / "data" / "whats_next.json"
UCC_RUNS = ROOT / "data" / "ucc_runs.json"
HOLDS = ROOT / "data" / "evals" / "holds.json"
RELEASED = ROOT / "data" / "evals" / "released.jsonl"

# (name, every N days, how to tell when it last ran, how to run it)
ROUTINES = [
    ("News + state filings + Gmail", 2, ("source", "https://skillednursingnews.com/feed/"),
     "main.py --no-alerts --skip-ucc  (~$0.10-0.50)"),
    ("UCC FL", 7, ("ucc", "FL"), "main.py --no-alerts --ucc-only --ucc-states FL"),
    ("UCC KY", 7, ("ucc", "KY"), "--ucc-states KY (never twice a day)"),
    ("UCC NM", 7, ("ucc", "NM"), "--ucc-states NM (30 s apart, ~25 min)"),
    ("UCC RI", 7, ("ucc", "RI"), "--ucc-states RI"),
    ("UCC AR", 7, ("ucc", "AR"), "--ucc-states AR"),
    ("UCC ID", 7, ("ucc", "ID"), "--ucc-states ID"),
    ("UCC NY (opens Chrome)", 14, ("ucc", "NY"), "--ucc-states NY (visible window: biweekly)"),
    ("UCC PA (own Chrome)", 14, ("folder", "data/ucc-downloads/PA"), "scripts/pa_ucc_browser.py"),
    ("CA weekly UCC file (you download)", 7, ("folder", "data/ucc-downloads/CA"),
     "bizfile: Data Requests > UCC Bulk Order - Weekly Data, then scripts/ca_ucc_import.py"),
    ("TN agenda (opens Chrome)", 14, ("source", "https://www.tn.gov/hfc/"), "runs inside the news run when due"),
    ("OH licence list (own Chrome)", 14, ("glob", "data/licence/oh_licence_*"), "scripts/licence_browser.py; OH: scripts/oh_licence_detail_browser.js"),
    ("MI licence list (own Chrome)", 14, ("glob", "data/licence/mi_licence_*"), "scripts/licence_browser.py"),
    ("CT roster (own Chrome)", 30, ("glob", "data/licence/ct_roster_*"), "scripts/licence_browser.py; OH: scripts/oh_licence_detail_browser.js"),
    ("UCC own-Chrome round: OH MA MO WI IN", 30, ("folders", ["OH", "MA", "MO", "WI", "IN"]),
     "scripts/*_ucc_browser.py / lender searches; also glance at MA DPH pending ownership changes (mass.gov nursing home closures page)"),
    ("Accuracy audit (paid, ~$2)", 30, ("glob", "data/evals/judge_sample_*.jsonl"), "evals.judge sample"),
]


def _db():
    import psycopg2
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    return psycopg2.connect(os.environ["DATABASE_URL"])


def _mtime(paths) -> date | None:
    ts = [p.stat().st_mtime for p in paths if p.exists()]
    return datetime.fromtimestamp(max(ts)).date() if ts else None


def _newest_in(folder: Path) -> date | None:
    return _mtime(list(folder.rglob("*"))) if folder.is_dir() else None


def last_run(how, cur, ucc_runs) -> date | None:
    kind, arg = how
    if kind == "source":
        cur.execute("SELECT max(last_fetched_at) FROM sources WHERE url LIKE %s", (arg.rstrip("/") + "%",))
        row = cur.fetchone()
        return row[0].date() if row and row[0] else None
    if kind == "ucc":
        days = [ucc_runs.get(arg), ucc_runs.get("ALL")]
        days = [date.fromisoformat(d) for d in days if d]
        return max(days) if days else None
    if kind == "folder":
        return _newest_in(ROOT / arg)
    if kind == "folders":  # a round is as old as its oldest state
        days = [_newest_in(ROOT / "data" / "ucc-downloads" / st) for st in arg]
        return None if None in days else min(days)
    if kind == "glob":
        return _mtime(list(ROOT.glob(arg)))
    return None


def routines(today: date) -> list[tuple]:
    ucc_runs = json.loads(UCC_RUNS.read_text()) if UCC_RUNS.exists() else {}
    conn = _db()
    out = []
    with conn.cursor() as cur:
        for name, every, how, run in ROUTINES:
            last = last_run(how, cur, ucc_runs)
            due_in = None if last is None else every - (today - last).days
            out.append((name, last, due_in, run))
    conn.close()
    return sorted(out, key=lambda r: (r[2] is not None, r[2] if r[2] is not None else 0))


def held_cards() -> list[tuple[str, str, str]]:
    if not HOLDS.exists():
        return []
    released = {json.loads(l)["id"] for l in RELEASED.read_text().splitlines() if l.strip()} if RELEASED.exists() else set()
    out = []
    for i, h in json.loads(HOLDS.read_text()).items():
        if i in released:
            continue
        head = "".join(part[0] for part in (h.get("headline") or []))
        out.append((i[:8], h.get("verdict", "?"), head[:90]))
    return out


def git_state() -> list[str]:
    def g(*a):
        return subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True).stdout.rstrip()
    lines = []
    dirty = [l for l in g("status", "--short").splitlines() if l]
    if dirty:
        lines.append(f"{len(dirty)} uncommitted file(s): " + ", ".join(l[3:] for l in dirty[:6]))
    ahead = g("rev-list", "--count", "origin/main..main").strip()
    if ahead and ahead != "0":
        lines.append(f"{ahead} commit(s) on main not pushed")
    return lines


def load_reminders() -> list[dict]:
    return json.loads(REMINDERS.read_text()) if REMINDERS.exists() else []


def save_reminders(items: list[dict]) -> None:
    REMINDERS.parent.mkdir(parents=True, exist_ok=True)
    REMINDERS.write_text(json.dumps(sorted(items, key=lambda r: r["date"]), indent=1) + "\n")


def show(today: date) -> None:
    print(f"What's next — {today:%a %Y-%m-%d}\n")

    print("WAITING ON YOU")
    held = held_cards()
    approval = [h for h in held if h[1] == "awaiting_approval"]
    flagged = [h for h in held if h[1] != "awaiting_approval"]
    if approval:
        print(f"  {len(approval)} card(s) to approve (news/SEC):")
        for i, v, head in approval:
            print(f"    {i}  {head}")
    if flagged:
        print(f"  {len(flagged)} card(s) the checker held:")
        for i, v, head in flagged:
            print(f"    {i}  [{v}] {head}")
    for line in git_state():
        print(f"  {line}")
    if not held and not git_state():
        print("  nothing")

    print("\nROUTINES (due first)")
    for name, last, due_in, run in routines(today):
        if due_in is None:
            when = "never recorded"
        elif due_in <= 0:
            when = "DUE now" + (f" ({-due_in}d over)" if due_in < 0 else "")
        else:
            when = f"in {due_in}d"
        print(f"  {when:<18} {name:<38} last {last or '?'}   → {run}")

    print("\nREMINDERS")
    items = load_reminders()
    if not items:
        print("  none  (add: scripts/whats_next.py add YYYY-MM-DD \"text\")")
    for n, r in enumerate(items, 1):
        d = date.fromisoformat(r["date"])
        flag = "DUE" if d <= today else f"{(d - today).days}d"
        print(f"  #{n} {r['date']} {flag:<5} {r['what']}")


def main(argv: list[str]) -> None:
    today = date.today()
    if argv[:1] == ["add"] and len(argv) == 3:
        date.fromisoformat(argv[1])
        save_reminders(load_reminders() + [{"date": argv[1], "what": argv[2]}])
        print("Added.")
    elif argv[:1] == ["done"] and len(argv) == 2:
        items = load_reminders()
        gone = items.pop(int(argv[1]) - 1)
        save_reminders(items)
        print(f"Done: {gone['what']}")
    elif not argv:
        show(today)
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main(sys.argv[1:])

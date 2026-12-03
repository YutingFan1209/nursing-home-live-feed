"""
Backfill hospice and rehab hospital sales from CMS's older owner files.

The daily run (scraper/pac_owner_changes.py) reads only the latest All Owners
file, so it sees owners associated in the last RECENCY_DAYS. CMS keeps every
release (hospice quarterly from 2023-04, hospitals monthly from 2022-11), so
this replays the same diff with each older release standing in as "latest":
a hospice sold in 2023 and again in 2025 shows both sales, which the latest
file alone can't. Every change found is recorded in cms_owner_change_seen, so
the daily run and later replays skip it.

Changes older than the earliest release can't be checked against a release
before them (a new provider would look like a sale), so they're left out.
Re-enrollments (same CCN, new enrollment) are read over consecutive
enrollment files; for rehab every third monthly file is used (a new
enrollment stays in every later file, so a quarter apart misses nothing but
the exact month).

One sale often shows up twice: as an owner change, then 6-9 months later as a
re-enrollment, or under a sister company in a later release (Columbia-SDH,
then HCA, at Decatur). A change on a CCN that already has a hospice / rehab
card (live, or found earlier in the replay) within NEAR_DAYS is skipped.

    venv/bin/python3 scripts/backfill_pac.py hospice           # dry run: list the cards
    venv/bin/python3 scripts/backfill_pac.py rehab --yes       # store them
    venv/bin/python3 scripts/backfill_pac.py hospital_chow     # rehab sales from Hospital CHOW, 2016 on
    venv/bin/python3 scripts/backfill_pac.py hospice_pos       # hospice sales 2016-2022 from the old POS file
"""
import argparse
import logging
import sys
from collections import Counter
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import psycopg2

from config import get_config
from scraper import pac_owner_changes as P

logging.basicConfig(level=logging.WARNING)

NEAR_DAYS = 300


def card_days(conn, kind: str) -> dict:
    """ccn -> dates of this kind's cards already in the database."""
    out: dict = {}
    with conn.cursor() as cur:
        cur.execute("""SELECT m.ccn, COALESCE(d.acquisition_date::date, a.published_at::date)
                       FROM deals d JOIN articles a ON a.id = d.article_id JOIN cms_matches m ON m.deal_id = d.id
                       WHERE d.extraction_model = %s AND d.merged_into IS NULL""", (P.KINDS[kind]["model"],))
        for ccn, day in cur.fetchall():
            out.setdefault(ccn, []).append(day)
    return out


def _near(cards: dict, ccn: str, day) -> bool:
    return any(abs((d - day).days) <= NEAR_DAYS for d in cards.get(ccn, ()) if d)


def _add(cards: dict, article: dict) -> None:
    day = date.fromisoformat(article["acquisition_date"] or str(article["published_at"])[:10])
    for c in article["ccns"]:
        cards.setdefault(c, []).append(day)


def as_of(kind: str, base: dict, day: date) -> dict:
    """The file set as it stood on `day`: releases after it don't exist yet."""
    owners = [(d, u) for d, u in base["owner_releases"] if date.fromisoformat(d) <= day]
    enrolls = [(d, u) for d, u in base["enrollment_releases"] if date.fromisoformat(d) <= day + P.timedelta(days=3)]

    def release(when: date):
        o = next(((d, u) for d, u in owners[1:] if date.fromisoformat(d) < when), None)
        if not o:
            return None
        e = min(enrolls, key=lambda x: abs((date.fromisoformat(x[0]) - date.fromisoformat(o[0])).days))
        return P._get(o[1]), P._get(e[1])

    return {"latest": P._get(owners[0][1]), "enrollments": P._get(enrolls[0][1]), "release": release,
            "owner_releases": owners, "enrollment_releases": enrolls}


def replay(kind: str, seen: set, cards: dict) -> tuple[list[dict], list[dict], Counter]:
    base = P.files(kind)
    first = date.fromisoformat(base["owner_releases"][-1][0])
    articles, rows_all, stats = [], [], Counter()
    # oldest release first, so a later replay sees the earlier one's changes as seen
    for d, _ in reversed(base["owner_releases"][:-1]):
        day = date.fromisoformat(d)
        fs = as_of(kind, base, day)
        rows, changes, sellers, restructures = P.candidates(kind, fs, seen, today=day)
        # older than the first release: no release before it to tell a sale from an opening
        changes = {k: v for k, v in changes.items()
                   if k[1] > first and fs["release"](k[1]) and not _near(cards, k[0], k[1])}
        built, internal = P.build(kind, rows, changes, sellers)
        # person-to-person sales (individual owners replaced), same release logic
        people, people_rows = P.individual_sales(kind, fs, seen, today=day, skip_ccns={k[0] for k in changes})
        keep = {x["ccns"][0] for x in people if date.fromisoformat(x["acquisition_date"]) > first}
        people = [x for x in people if x["ccns"][0] in keep
                  and not _near(cards, x["ccns"][0], date.fromisoformat(x["acquisition_date"]))]
        people_rows = [r for r in people_rows if r["ccn"] in {x["ccns"][0] for x in people}]
        # new parent above an unchanged holding company, or operational control
        parents, parent_rows, reshuffles = P.parent_changes(
            kind, fs, seen, today=day, skip_ccns={k[0] for k in changes} | {x["ccns"][0] for x in people},
            skip=lambda c, when: when <= first or _near(cards, c, when))
        for x in built + people + parents:
            _add(cards, x)
        stats["parent changes"] += len(parents)
        stats["reshuffles"] += reshuffles
        stats["restructures"] += restructures
        stats["internal"] += internal
        stats["person-to-person"] += len(people)
        articles += built + people + parents
        rows_all += rows + people_rows + parent_rows
        seen |= {(r["ccn"], r["owner_name"], r["ownership_start_date"]) for r in rows + people_rows + parent_rows}
        print(f"  {kind} as of {d}: {len(rows)} new owner rows, {len(changes)} changes -> {len(built)} cards"
              f" + {len(people)} person-to-person + {len(parents)} parent/control")
    before = len(articles)
    articles = P.merge_parent_articles(kind, articles)
    stats["parent cards merged across releases"] = before - len(articles)
    enrolls = base["enrollment_releases"]
    if kind != "hospice":  # hospital files are monthly
        enrolls = enrolls[::3]
    pos = P.pos_hospice_dates() if kind == "hospice" else {}
    events, moved = P.reenrollments(kind, {**base, "enrollment_releases": enrolls}, seen, pos,
                                    today=date.fromisoformat(enrolls[-1][0]) + P.timedelta(days=P.RECENCY_DAYS))
    stats["internal moves"] += moved
    stats["re-enrollments near an owner change"] = sum(1 for e in events if _near(cards, e["ccn"], e["key_day"]))
    events = [e for e in events if not _near(cards, e["ccn"], e["key_day"])]
    articles += P._reenrollment_articles(kind, events)
    rows_all += [{"ccn": e["ccn"], "owner_name": e["new_legal"].upper(), "ownership_start_date": e["key_day"]}
                 for e in events]
    print(f"  {kind} re-enrollments: {len(events)} ({moved} internal moves left out)")
    return articles, rows_all, stats


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("kind", choices=sorted(P.KINDS) + ["hospital_chow", "hospice_pos"])
    ap.add_argument("--yes", action="store_true", help="store the cards (default: list them)")
    a = ap.parse_args()

    conn = psycopg2.connect(get_config().database_url)
    seen = P._seen(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT url FROM articles")
        known = {u for (u,) in cur.fetchall()}
    if a.kind == "hospice_pos":
        cards = P.pac_card_days(conn, (P.KINDS["hospice"]["model"],))
        articles, rows = P.pos_sale_articles(P.pos_hospice_sales(P.qies_pos_files()),
                                             P._owners_2023(P.files("hospice")), seen,
                                             skip=lambda c, d: P._near_card(cards, c, d))
        stats = Counter(("named buyer" if x["acquiring_entity"] else "no company buyer") for x in articles)
    elif a.kind == "hospital_chow":
        cards = P.pac_card_days(conn, (P.KINDS["rehab"]["model"], P.KINDS["rehab_unit"]["model"]))
        articles, rows, internal = P.hospital_chow_changes(P.hospital_chow_file(), seen,
                                                           skip=lambda c, d: P._near_card(cards, c, d))
        stats = Counter({"internal merges": internal})
    else:
        articles, rows, stats = replay(a.kind, seen, card_days(conn, a.kind))
    # same URL twice -> one card; a stored card's URL -> its new providers added to it
    articles, added = P.extend_stored(conn, articles, store=a.yes)
    for url, did, ccns in added:
        print(f"  {'added' if a.yes else 'would add'} {', '.join(ccns)} to stored card {url.split('#')[-1]}")
    fresh = [x for x in articles if x["url"] not in known]
    by_year = Counter((x["acquisition_date"] or str(x["published_at"])[:10])[:4] for x in fresh)
    print(f"\n{len(fresh)} new {a.kind} cards ({len(articles) - len(fresh)} already stored); by year {sorted(by_year.items())}; "
          f"{dict(stats)}")
    for x in sorted(fresh, key=lambda x: x["acquisition_date"] or "")[:400]:
        print(f"  {x['acquisition_date'] or str(x['published_at'])[:10]}  {x['title'][:110]}  | seller: {(x['seller_entity'] or '-')[:50]}")
    if not a.yes:
        print("\nDry run. Rerun with --yes to store.")
        return
    import main as M
    stored = 0
    for x in fresh:
        x["source_id"] = P.ensure_source(conn, next(k for k, v in P.KINDS.items() if v["model"] == x["extraction_model"]))
        stored += M.process_article(x, conn)
    P._mark_seen(conn, rows)
    linked = P.link_care_pairs(conn)
    conn.commit()
    print(f"stored {stored} deals; {linked} hospice + home health pair(s) linked")


if __name__ == "__main__":
    main()

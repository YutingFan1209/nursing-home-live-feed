"""
Split one card that covers several states into one card per state.

The site rule (pipeline/field_rules.py): one announcement covering several
states is one card per state, each with its own homes and count. The
December 2026 audit found cards that break it (PACS / Eduro in six states,
Mission / Traditions in CA and OR, Pennant in TN, AL and GA).

The first state listed stays on the original card, so its link keeps
working; each other state gets a new card from the same source. CMS home
links move to the card for their home's state. A price covers the whole
purchase, so it is kept on no card (it would be counted once per state);
each card's summary says what the whole purchase cost. Shows the plan and
asks before writing; the new cards are marked released (a person made the
split), so they ship without waiting for the checker.

    venv/bin/python3 scripts/split_deal.py <deal id or prefix> MT=6 TX=22 SD=3 NM=1 ND=1 UT=1 --why "..."
    venv/bin/python3 scripts/split_deal.py <deal> CA OR --why "..."     # no count per state given
"""
import argparse
import json
import re
import sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import psycopg2

from config import get_config

BACKUP = ROOT / "data" / "split_backup.jsonl"
RELEASED = ROOT / "data" / "evals" / "released.jsonl"

# copied onto each new card; the rest start empty (field_quotes and the
# second read quote the whole announcement, so they'd contradict one state)
COPY = ["article_id", "acquiring_entity", "seller_entity", "operator_names", "acquisition_date",
        "lender", "stage", "confidence", "extraction_model", "summary", "ucc_confirmed"]


def parse_part(s: str) -> tuple[str, int | None]:
    m = re.fullmatch(r"([A-Za-z]{2})(?:=(\d+))?", s)
    if not m:
        sys.exit(f"{s}: expected a state code, optionally =count (TX=22)")
    return m.group(1).upper(), int(m.group(2)) if m.group(2) else None


def money(v) -> str:
    v = float(v)
    return f"${v / 1000:g} billion" if v >= 1000 else f"${v:g} million"


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("deal")
    p.add_argument("parts", nargs="+", help="ST or ST=count, first one stays on the original card")
    p.add_argument("--why", required=True, help="where the per-state split comes from")
    args = p.parse_args()
    parts = [parse_part(s) for s in args.parts]
    states = [s for s, _ in parts]
    if len(set(states)) != len(states) or len(parts) < 2:
        sys.exit("give at least two different states")

    conn = psycopg2.connect(get_config().database_url)
    cur = conn.cursor()
    cols = ["id", "states", "facility_count", "facility_names", "deal_value_m", "dedup_hash",
            "deal_group_id", "merged_into"] + COPY
    cur.execute(f"SELECT {', '.join(c + ('::text' if c == 'id' else '') for c in cols)} FROM deals "
                "WHERE id::text LIKE %s", (args.deal + "%",))
    rows = cur.fetchall()
    if len(rows) != 1:
        sys.exit(f"{len(rows)} records start with {args.deal}")
    d = dict(zip(cols, rows[0]))
    if d["merged_into"]:
        sys.exit(f"{d['id'][:8]} was merged into {d['merged_into']}; split that card instead")
    missing = set(d["states"] or []) - set(states)
    if missing:
        print(f"Note: the card also lists {', '.join(sorted(missing))}, which no part keeps")

    cur.execute("SELECT id::text, ccn, provider_name, provider_state FROM cms_matches WHERE deal_id = %s", (d["id"],))
    matches = cur.fetchall()
    stray = [m for m in matches if m[3] not in states]
    if stray:
        sys.exit("home links in states no part keeps: " + "; ".join(f"{m[1]} {m[2]} ({m[3]})" for m in stray))

    price = d["deal_value_m"]
    tail = (f" Part of a {money(price)} purchase across {', '.join(states)}; split into one card per state."
            if price else f" Split from one announcement covering {', '.join(states)}; one card per state.")
    names = {}
    for st, _ in parts:
        homes = sorted({m[2] for m in matches if m[3] == st and m[2]})
        # one linked home of six would read as the whole deal ("Cooney ..." for PACS's 6 MT homes)
        names[st] = homes if homes and (n is None or len(homes) == n) else None

    print(f"Card {d['id'][:8]}: {d['acquiring_entity']} <- {d['seller_entity']}, "
          f"{', '.join(d['states'] or [])}, {d['facility_count']} homes, price {price}")
    for i, (st, n) in enumerate(parts):
        links = [m[1] for m in matches if m[3] == st]
        print(f"  {'keeps' if i == 0 else 'new  '} {st}: {n if n is not None else '?'} homes, "
              f"{len(links)} CMS links {links[:6]}{' ...' if len(links) > 6 else ''}")
    if price:
        print(f"  price {price} moves into each summary, kept on no card")
    if input("Write this split? [y/N] ").strip().lower() != "y":
        sys.exit("Nothing written")

    with open(BACKUP, "a") as f:
        f.write(json.dumps({"at": f"{datetime.now():%Y-%m-%d %H:%M}", "deal": d,
                            "cms_matches": matches}, default=str) + "\n")
    summary = (d["summary"] or "").rstrip() + tail
    first, first_n = parts[0]
    cur.execute("""UPDATE deals SET states = %s, facility_count = %s, facility_names = %s, deal_value_m = NULL,
                   summary = %s, updated_at = NOW() WHERE id = %s""",
                ([first], first_n, names[first] or (d["facility_names"] if first_n == 1 else None), summary, d["id"]))
    new_ids = []
    for st, n in parts[1:]:
        vals = {c: d[c] for c in COPY}
        vals.update(summary=summary, states=[st], facility_count=n, facility_names=names[st],
                    dedup_hash=f"{d['dedup_hash'] or d['id']}:{st}")
        cur.execute(f"""INSERT INTO deals (id, {', '.join(vals)}, created_at, updated_at)
                        VALUES (gen_random_uuid(), {', '.join(['%s'] * len(vals))}, NOW(), NOW())
                        RETURNING id::text""", list(vals.values()))
        nid = cur.fetchone()[0]
        new_ids.append((st, nid))
        cur.execute("UPDATE cms_matches SET deal_id = %s WHERE deal_id = %s AND provider_state = %s",
                    (nid, d["id"], st))
        cur.execute("INSERT INTO annotations (id, deal_id, note, tag, created_at) "
                    "VALUES (gen_random_uuid(), %s, %s, 'correction', NOW())",
                    (nid, f"Split {date.today()} from card {d['id'][:8]} ({', '.join(states)}): "
                          f"this card is the {st} part. {args.why}"))
    cur.execute("INSERT INTO annotations (id, deal_id, note, tag, created_at) "
                "VALUES (gen_random_uuid(), %s, %s, 'correction', NOW())",
                (d["id"], f"Split {date.today()}: this card now covers {first} only; "
                          + ", ".join(f"{st} is card {nid[:8]}" for st, nid in new_ids) + f". {args.why}"))
    conn.commit()
    RELEASED.parent.mkdir(parents=True, exist_ok=True)
    with open(RELEASED, "a") as f:
        for _, nid in new_ids:
            f.write(json.dumps({"id": nid, "at": f"{datetime.now():%Y-%m-%d %H:%M}",
                                "note": f"split from {d['id'][:8]} by a person"}) + "\n")
    print("Written: " + ", ".join(f"{st} {nid[:8]}" for st, nid in [(first, d["id"])] + new_ids))


if __name__ == "__main__":
    main()

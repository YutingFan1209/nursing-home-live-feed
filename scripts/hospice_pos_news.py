"""Apply reviewed news evidence to the CMS POS hospice sale cards (2016-2022).

The old QIES Provider of Services file dates a hospice sale but never names
the buyer. Manual/hospice_pos_news.csv holds what news confirmed, one row per
(ccn, CMS sale date):
  verdict=buyer     the card names that buyer and lists the article as a
                    second source (annotation tag 'buyer_news'); cards of one
                    deal (same buyer and day) merge into one
  verdict=internal  the system already owned the hospice (a re-registration,
                    not a sale): the card is dismissed with a correction note
Cards with no buyer also say what CMS renamed the hospice to after the sale.
A card whose matched buyer's distinctive name was already in the hospice's
name before the sale (Carter Healthcare -> Carter, McLaren Home Care ->
McLaren) is a re-registration by the owner it already had: dismissed with a
correction note (person's rule 2026-12-01; 20-card audit: all such were internal).
In place, so card ids stay; rerunning changes nothing.

    venv/bin/python3 scripts/hospice_pos_news.py          # dry run
    venv/bin/python3 scripts/hospice_pos_news.py --yes
"""
import argparse, csv, json, re, sys
from collections import defaultdict
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import psycopg2
from config import get_config
from scraper import pac_owner_changes as P

CSV = Path(__file__).resolve().parent.parent / "Manual" / "hospice_pos_news.csv"
POS = "%%quality-improvement-and-evaluation-system#hospice-%%"
TAG = "buyer_news"


def load(path=CSV) -> dict:
    return {(r["ccn"], date.fromisoformat(r["sale_date"])): r for r in csv.DictReader(open(path))}


def pos_cards(cur) -> dict:
    """(ccn, day) -> (deal id, article id) for every POS hospice card."""
    cur.execute(f"""SELECT d.id::text, a.id::text, a.raw_text, d.stage FROM deals d JOIN articles a ON a.id = d.article_id
                    WHERE a.url LIKE '{POS}'""")
    out = {}
    for did, aid, raw, stage in cur.fetchall():
        for ccn, day in re.findall(r"\(CCN (\w{6})\); change of ownership (\d{4}-\d\d-\d\d)", raw or ""):
            out[(ccn, date.fromisoformat(day))] = (did, aid, stage)
    return out


def brand_change(before: str | None, after: str | None) -> bool:
    from rapidfuzz import fuzz
    g = r"\b(hospice|llc|inc|of|the|and|care|home|health|healthcare|services?|palliative|at|a|agency|lp|ltd|corp|co)\b"
    core = lambda s: re.sub(r"\s+", " ", re.sub(g, "", re.sub(r"[^a-z0-9 ]", " ", s.lower()))).strip()
    return bool(before and after) and fuzz.token_set_ratio(core(before), core(after)) < 80


def renames(pos_files) -> dict:
    """(ccn, sale day) -> (name before, name after) when the name changed brand."""
    names = defaultdict(dict)
    for rel, path in pos_files:
        with open(path, encoding="latin-1", newline="") as f:
            for r in csv.DictReader(f):
                if r.get("PRVDR_CTGRY_CD") == P.QIES_HOSPICE_CATEGORY:
                    names[r["PRVDR_NUM"].strip()][rel] = r["FAC_NAME"].strip().title()
    out = {}
    for (ccn, day), p in P.pos_hospice_sales(pos_files).items():
        rels = sorted(names[ccn].items())
        before = [n for r, n in rels if r < p["release"]]
        if before and brand_change(before[-1], p["name"]):
            out[(ccn, day)] = (before[-1], p["name"])
    return out


_GENERIC = set("hospice health healthcare care home services service holdings holding group inc llc corp corporation "
               "company co lp the of and at palliative management partners partnership enterprises ventures midco "
               "opco capital".split())


def _words(s: str) -> set:
    return {w for w in re.findall(r"[a-z]{4,}", (s or "").lower()) if w not in _GENERIC}


def names_before(pos_files) -> dict:
    """(ccn, sale day) -> the hospice's name in the last release before the sale."""
    names = defaultdict(dict)
    for rel, path in pos_files:
        with open(path, encoding="latin-1", newline="") as f:
            for r in csv.DictReader(f):
                if r.get("PRVDR_CTGRY_CD") == P.QIES_HOSPICE_CATEGORY:
                    names[r["PRVDR_NUM"].strip()][rel] = r["FAC_NAME"].strip()
    out = {}
    for (ccn, day), p in P.pos_hospice_sales(pos_files).items():
        before = [n for r, n in sorted(names[ccn].items()) if r < p["release"]]
        if before:
            out[(ccn, day)] = before[-1]
    return out


def plan(cur, evidence, renamed, before=None) -> dict:
    cards = pos_cards(cur)
    cur.execute("SELECT id::text, acquiring_entity, summary, facility_names FROM deals WHERE id::text = ANY(%s)",
                ([v[0] for v in cards.values()],))
    deal = {r[0]: r[1:] for r in cur.fetchall()}
    cur.execute("SELECT deal_id::text FROM annotations WHERE tag = %s", (TAG,))
    done = {r[0] for r in cur.fetchall()}
    groups, internal, missing = defaultdict(list), [], []
    for key, e in evidence.items():
        if key not in cards:
            missing.append(key)
        elif e["verdict"] == "internal":
            if cards[key][2] != "dismissed":
                internal.append((cards[key][0], e))
        else:
            groups[(e["buyer"], key[1])].append((key, cards[key][0], e))
    merges = []
    for (buyer, day), rows in groups.items():
        ids = sorted({d for _, d, _ in rows})
        if ids[0] in done and len(ids) == 1:
            continue
        merges.append({"buyer": buyer, "day": day, "keep": ids[0], "drop": ids[1:], "rows": rows})
    # matched buyer already in the hospice's name before the sale
    reregistered, seen_ids = [], {d for d, _ in internal} | {m["keep"] for m in merges}
    cur.execute("SELECT deal_id::text FROM annotations WHERE tag = %s", (TAG,))
    news_ids = {r[0] for r in cur.fetchall()}
    for k, (did, _, stage) in cards.items():
        buyer = deal[did][0]
        if (stage == "dismissed" or not buyer or did in news_ids or did in seen_ids or k in evidence
                or not before or k not in before):
            continue
        common = _words(buyer) & _words(before[k])
        if common:
            seen_ids.add(did)
            reregistered.append((did, buyer, before[k]))
    notes = [(cards[k][0], b, a) for k, (b, a) in renamed.items()
             if k in cards and k not in evidence and not deal[cards[k][0]][0]
             and "Renamed after the sale" not in (deal[cards[k][0]][1] or "")]
    return {"merges": merges, "internal": internal, "reregistered": reregistered, "renames": notes, "missing": missing}


def apply(conn, p) -> None:
    cur = conn.cursor()
    for m in p["merges"]:
        e = m["rows"][0][2]
        ids = [m["keep"]] + m["drop"]
        cur.execute("SELECT ccn, provider_name, provider_state FROM cms_matches WHERE deal_id::text = ANY(%s) ORDER BY ccn", (ids,))
        fac = cur.fetchall()
        cur.execute("SELECT facility_names FROM deals WHERE id::text = ANY(%s)", (ids,))
        names = sorted({n for (fn,) in cur.fetchall() for n in fn or []})
        states = sorted({s for _, _, s in fac if s})
        cur.execute("SELECT raw_text FROM articles WHERE id IN (SELECT article_id FROM deals WHERE id::text = ANY(%s))",
                    (m["drop"],))
        moved = [ln for (raw,) in cur.fetchall() for ln in (raw or "").splitlines() if ln.startswith("Hospice: ")]
        cur.execute("UPDATE cms_matches SET deal_id = %s WHERE deal_id::text = ANY(%s)", (m["keep"], m["drop"]))
        cur.execute("DELETE FROM articles WHERE id IN (SELECT article_id FROM deals WHERE id::text = ANY(%s))", (m["drop"],))
        src = f"{e['outlet']}" + (f" ({e['published']})" if e["published"] else "")
        why = (f"CMS Provider of Services file: change of ownership of {'; '.join(names)} on {m['day']}. "
               f"Buyer {m['buyer']} from {src}: \"{e['title']}\" {e['url']}. "
               f"CMS's file gives the sale date; it does not name buyers.")
        n = len({c for c, _, _ in fac}) or len(names)   # one name can cover several CCNs
        title = f"[CMS Hospice POS] {m['buyer']} acquired {n} hospice{'s' if n > 1 else ''} ({', '.join(states)})"
        cur.execute("""UPDATE deals SET acquiring_entity = %s, operator_names = %s, facility_names = %s,
                       facility_count = %s, states = %s, summary = %s WHERE id = %s""",
                    (m["buyer"], [m["buyer"]], names, n, states, why, m["keep"]))
        cur.execute("""UPDATE articles SET title = %s, raw_text = raw_text || %s
                       WHERE id = (SELECT article_id FROM deals WHERE id = %s)""",
                    (title, "\n" + "\n".join(moved + [f"Buyer from news: {src} {e['url']}"]), m["keep"]))
        cur.execute("DELETE FROM annotations WHERE deal_id = %s AND tag = %s", (m["keep"], TAG))
        cur.execute("INSERT INTO annotations (deal_id, tag, note) VALUES (%s, %s, %s)",
                    (m["keep"], TAG, json.dumps({k: e[k] for k in ("outlet", "published", "url", "title", "buyer")})))
    for did, e in p["internal"]:
        cur.execute("UPDATE deals SET stage = 'dismissed' WHERE id = %s", (did,))
        cur.execute("INSERT INTO annotations (deal_id, tag, note) VALUES (%s, 'correction', %s)",
                    (did, f"Not a sale: {e['title']} ({e['outlet']}, {e['url']}). CMS recorded a change of "
                          f"ownership when the hospice was re-registered within {e['buyer']}."))
    for did, buyer, before in p["reregistered"]:
        cur.execute("UPDATE deals SET stage = 'dismissed' WHERE id = %s", (did,))
        cur.execute("INSERT INTO annotations (deal_id, tag, note) VALUES (%s, 'correction', %s)",
                    (did, f"Not a sale: the hospice was already named {before.title()} before CMS's change-of-ownership "
                          f"date, so {buyer} already ran it; CMS recorded a re-registration under the same owner."))
    for did, before, after in p["renames"]:
        cur.execute("UPDATE deals SET summary = summary || %s WHERE id = %s",
                    (f" Renamed after the sale: {before} became {after} (CMS Provider of Services file).", did))
    conn.commit()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--yes", action="store_true")
    a = ap.parse_args()
    conn = psycopg2.connect(get_config().database_url)
    pf = P.qies_pos_files()
    p = plan(conn.cursor(), load(), renames(pf), names_before(pf))
    for m in p["merges"]:
        print(f"buyer  {m['day']} {m['buyer']}: {len(m['rows'])} hospice(s), {len(m['drop'])} card(s) merged in")
    for did, e in p["internal"]:
        print(f"internal  {did[:8]} {e['buyer']}")
    for did, buyer, before in p["reregistered"]:
        print(f"re-registered  {did[:8]} {buyer[:45]} | before: {before[:40]}")
    print(f"{len(p['renames'])} unnamed cards get a rename note; evidence rows with no card: {p['missing']}")
    if a.yes:
        apply(conn, p)
        print("applied")
    else:
        print("Dry run. Rerun with --yes.")


if __name__ == "__main__":
    main()

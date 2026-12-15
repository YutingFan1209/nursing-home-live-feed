"""
Link a record to a CMS home after a person has checked it.

Shows the record's own text next to the home's CMS name, legal name and
address, and asks before writing. The link is stored as manual_reviewed
with an annotation saying why, so the export keeps it and
consistency_check.py doesn't flag it again: no exception to add later, no
--force at deploy time. The Atrium of Wayneview notice was approved on
2026-10-28 from a name match alone and was the wrong home; its address,
printed here, would have shown it.

    venv/bin/python3 scripts/approve_link.py <deal id or prefix> <ccn> "why"
    venv/bin/python3 scripts/approve_link.py <deal> <ccn> "why" --replace   # drop the record's other home links

A record with no stored links gets its homes from a name match at export
time (scripts/export_deals.py _add_labels), which only runs while nothing is
stored: one hand link would silently drop the rest (Ohio CommuniCare card,
2026-12-15: linking Greenbriar dropped Austintown, Canfield and Addison). So
those export-time homes are shown and stored alongside the new link
(match_method 'export_name_kept'), unless --replace.
"""
import argparse
import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import psycopg2

from config import get_config


def export_name_links(cur, conn, deal_id: str) -> list[str]:
    """The homes the export links by name to a record with no stored links,
    the same rules as export_deals._add_labels. The person sees them
    in the prompt before anything is written."""
    from pipeline.cms_confirm import CmsIndex
    from pipeline.deal_labels import WRONG_CCNS
    cur.execute("""SELECT d.facility_names, d.operator_names, d.states, s.source_type,
                          d.summary, a.title
                   FROM deals d JOIN articles a ON a.id = d.article_id
                   LEFT JOIN sources s ON s.id = a.source_id WHERE d.id = %s""", (deal_id,))
    names, ops, states, source_type, summary, title = cur.fetchone()
    # nursing home names only (CmsIndex): a hospice / rehab card's own
    # provider link isn't name-matched at export, so nothing is kept for it
    if source_type in ("ucc", "chow"):
        return []
    names = [] if names and names == (ops or []) else (names or [])
    cms = CmsIndex(conn)
    ccns = cms.ccns_by_name(names, states) or []
    if not ccns and source_type == "con":
        t = title or ""
        ccns, _ = cms.ccns_for_notice(names + ([t.split(":", 1)[1].strip()] if ":" in t else []), states,
                                      f"{t} {summary or ''}")
    return [c for c in ccns or [] if c not in WRONG_CCNS.get(deal_id, ())]


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("deal")
    p.add_argument("ccn")
    p.add_argument("why")
    p.add_argument("--replace", action="store_true", help="remove the record's other home links")
    args = p.parse_args()

    conn = psycopg2.connect(get_config().database_url)
    cur = conn.cursor()
    cur.execute("""SELECT d.id::text, a.title, a.raw_text FROM deals d JOIN articles a ON a.id = d.article_id
                   WHERE d.id::text LIKE %s""", (args.deal + "%",))
    rows = cur.fetchall()
    if len(rows) != 1:
        sys.exit(f"{len(rows)} records start with {args.deal}")
    deal_id, title, text = rows[0]
    cur.execute("""SELECT provider_name, legal_business_name, provider_address, provider_city, provider_state
                   FROM cms_facilities WHERE ccn = %s""", (args.ccn,))
    home = cur.fetchone()
    if not home:
        # Hospice / rehab hospital CCNs aren't in cms_facilities (nursing
        # homes only): take the name and state from the CMS hospice / rehab
        # card already linked to it (scraper/pac_owner_changes.py)
        cur.execute("""SELECT m.provider_name, NULL, NULL, NULL, m.provider_state FROM cms_matches m
                       JOIN deals d ON d.id = m.deal_id
                       WHERE m.ccn = %s AND d.extraction_model LIKE 'cms%%' AND m.provider_name IS NOT NULL
                       LIMIT 1""", (args.ccn,))
        home = cur.fetchone()
    if not home or not home[0]:
        # Not sold since 2023 (or its CMS card row has no name): CMS's hospice enrollment file still names it
        import csv
        from scraper import pac_owner_changes as pac
        with open(pac.files("hospice")["enrollments"], encoding="latin-1", newline="") as f:
            e = next((r for r in csv.DictReader(f) if r.get("CCN") == args.ccn), None)
        if e:
            home = (e.get("DOING BUSINESS AS NAME") or e["ORGANIZATION NAME"], e["ORGANIZATION NAME"],
                    e.get("ADDRESS LINE 1"), e.get("CITY"), e.get("STATE"))
    if not home:
        sys.exit(f"CCN {args.ccn} is not in cms_facilities, on a CMS hospice / rehab card, or in CMS's hospice list")
    name, legal, address, city, state = home
    cur.execute("SELECT ccn, provider_name, match_method FROM cms_matches WHERE deal_id = %s", (deal_id,))
    current = cur.fetchall()
    kept = [] if current or args.replace else [c for c in export_name_links(cur, conn, deal_id) if c != args.ccn]

    print(f"Record   {deal_id[:8]}  {title}")
    print(f"  text   {re.sub(r'\s+', ' ', text or '')[:600]}")
    print(f"Home     {args.ccn}  {name}")
    print(f"  legal  {legal or '-'}")
    print(f"  at     {address}, {city}, {state}")
    print("Linked now: " + ("; ".join(f"{c} {n} ({m})" for c, n, m in current) or "nothing"))
    if kept:
        print("Linked at export by name (stored now so they stay): " + ", ".join(kept))
    if args.replace:
        print("--replace: the links above will be removed")
    if input("Write this link? [y/N] ").strip().lower() != "y":
        sys.exit("Nothing written")

    if args.replace:
        cur.execute("DELETE FROM cms_matches WHERE deal_id = %s AND ccn <> %s", (deal_id, args.ccn))
    cur.execute("DELETE FROM cms_matches WHERE deal_id = %s AND ccn = %s", (deal_id, args.ccn))
    cur.execute("""INSERT INTO cms_matches (id, deal_id, ccn, provider_name, provider_state, match_score,
                                            match_method, matched_on_field, verified, created_at)
                   VALUES (gen_random_uuid(), %s, %s, %s, %s, 100, 'manual_reviewed', 'manual', true, NOW())""",
                (deal_id, args.ccn, name, state))
    for c in kept:
        cur.execute("""INSERT INTO cms_matches (id, deal_id, ccn, match_score, match_method, matched_on_field, created_at)
                       VALUES (gen_random_uuid(), %s, %s, 100, 'export_name_kept', 'facility_name', NOW())""", (deal_id, c))
    cur.execute("INSERT INTO annotations (id, deal_id, note, tag, created_at) VALUES (gen_random_uuid(), %s, %s, 'match', NOW())",
                (deal_id, f"CMS home linked by hand {date.today()}: {args.ccn} {name}, {address}, {city}. {args.why}"))
    conn.commit()
    print("Written")


if __name__ == "__main__":
    main()

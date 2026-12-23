"""
Homes with an early sign of a sale (a UCC-1 to new holding companies, say)
that CMS hasn't recorded yet. Each pipeline run checks them against the CMS
Ownership file and the CHOW records and logs a WATCH: line when one shows a
new owner, or every run when nothing has turned up yet, so the list doesn't
get forgotten. Remove an entry once its sale is confirmed and on the site.

Run on its own: venv/bin/python3 -m pipeline.ccn_watch
"""

import logging

logger = logging.getLogger(__name__)

# ccn, or name (searched in CHOW buyer and CMS provider/owner names) for a
# home CMS doesn't list under its new name yet; since = earliest date a new
# owner can start for it to count
WATCH = [
    {"ccn": "065331", "label": "Larchwood Health and Rehab, Grand Junction CO", "since": "2026-05-01",
     "why": "DMT SPE I loans 2026-06-01 to Larchwood Opco/Propco Holdings, American Fork UT "
            "(the group that took over 8 CO homes 2024-09-01); CMS owner since 2014"},
    {"ccn": "065355", "label": "High Plains Post Acute, Pueblo CO", "since": "2026-05-01",
     "why": "DMT SPE I loans 2026-06-01 to High Plains SNF/ALF/ILF Opco Holdings, American Fork UT; "
            "CMS owner since 1995"},
    {"ccn": "065213", "label": "Health Center at Franklin Park, Denver CO", "since": "2026-08-01",
     "why": "probably Franklin Park Health and Rehab LLC: DMT SPE I loans 2026-09-01, American Fork UT"},
    {"name": "GRANDVIEW HEALTH AND REHAB", "label": "Grandview Health and Rehab (CO, home unknown)", "since": "2026-08-01",
     "why": "DMT SPE I loans 2026-09-01 to Grandview SNF/ALF/ILF Opco Holdings, American Fork UT; "
            "no CMS home by that name yet"},
    # Priority Healthcare Group's other PA homes: 5 of its 9 went to Valley West Health (PA DOH
    # applications 2026-12-22); these 4 weren't in that filing
    *[{"ccn": c, "label": f"{n} (Priority Healthcare Group, PA)", "since": "2026-12-01",
       "why": "sister homes of the 5 Gardens homes sold to Valley West Health (applications 2026-12-22)"}
      for c, n in [("395729", "Gardens at Easton"), ("395872", "Gardens at Millville"),
                   ("395899", "Gardens at Orangeville"), ("395575", "Gardens at Stevens")]],
    # Philadelphia buildings sold to new "Garden Realty" owners with BLKM bridge loans (deeds
    # 2026-01-22 / 02-02); operator unchanged at CMS, "Acquisitions LLC" co-borrowers hint at an operator change
    {"ccn": "395135", "label": "Pennypack Rehab and Care Center, Philadelphia", "since": "2026-01-01",
     "why": "building deeded to Pennypack Garden Realty LLC 2026-01-22 (BLKM loan); operator unchanged"},
    {"ccn": "395782", "label": "Fairview Rehab and Care Center, Philadelphia", "since": "2026-01-01",
     "why": "building deeded to Fairview Garden Realty LLC 2026-02-02 (BLKM loan); operator unchanged"},
    # Cook County buildings sold Jul-Nov 2026 (Assessor sales data), buyer unknown; the
    # recorder forbids automated lookups (docs/county-deeds-feasibility.md)
    *[{"ccn": c, "label": f"{n}, Cook County IL", "since": "2026-07-01", "why": f"building sold {d} (Assessor sales), buyer unknown"}
      for c, n, d in [("146187", "The Pearl of Des Plaines", "2026-08-31, $30M"),
                      ("145969", "Aperion Care Forest Park", "2026-08-28, $21M"),
                      ("145834", "Austin Oasis", "2026-07-29, $19.3M"),
                      ("145419", "Nexus at Elmwood", "2026-08-12, $17M"),
                      ("146013", "Berkeley Nursing & Rehab Center", "2026-11-02, $3.45M")]],
]


def check_watch(conn) -> list[str]:
    lines = []
    with conn.cursor() as cur:
        for w in WATCH:
            if w.get("ccn"):
                cur.execute("""
                    SELECT owner_name, ownership_start_date FROM cms_ownership_records
                    WHERE ccn = %(ccn)s AND ownership_start_date >= %(since)s
                      AND owner_role ILIKE '%%DIRECT OWNERSHIP%%' AND owner_role NOT ILIKE '%%INDIRECT%%'
                    UNION
                    SELECT buyer_name, TO_DATE(effective_date, 'MM/DD/YYYY') FROM chow_seen_records
                    WHERE LEFT(ccn, 6) = %(ccn)s AND effective_date ~ '^[0-9]{2}/[0-9]{2}/[0-9]{4}$'
                      AND TO_DATE(effective_date, 'MM/DD/YYYY') >= %(since)s
                """, w)
            else:
                pattern = f"%{w['name']}%"
                cur.execute("""
                    SELECT buyer_name || ' (CHOW, CCN ' || ccn || ')', TO_DATE(effective_date, 'MM/DD/YYYY')
                    FROM chow_seen_records
                    WHERE buyer_name ILIKE %(p)s AND effective_date ~ '^[0-9]{2}/[0-9]{2}/[0-9]{4}$'
                      AND TO_DATE(effective_date, 'MM/DD/YYYY') >= %(since)s
                    UNION
                    SELECT owner_name || ' -> ' || provider_name || ' (CCN ' || ccn || ')', ownership_start_date
                    FROM cms_ownership_records
                    WHERE (provider_name ILIKE %(p)s OR owner_name ILIKE %(p)s) AND ownership_start_date >= %(since)s
                """, {"p": pattern, "since": w["since"]})   # without since, a namesake's 2012 owners showed as new (12-23)
            hits = sorted(cur.fetchall(), key=lambda r: str(r[1]))
            if hits:
                found = "; ".join(f"{name} from {start}" for name, start in hits)
                lines.append(f"{w['label']}: NEW OWNER RECORDED: {found}")
            else:
                lines.append(f"{w['label']}: nothing in CMS/CHOW yet ({w['why']})")
    return lines


def log_watch(conn) -> None:
    try:
        lines = check_watch(conn)
    except Exception as e:
        logger.warning(f"Watch list check failed: {e}")
        return
    for line in lines:
        logger.info(f"WATCH: {line}")


if __name__ == "__main__":
    import psycopg2
    from config import get_config
    conn = psycopg2.connect(get_config().database_url)
    for line in check_watch(conn):
        print(line)

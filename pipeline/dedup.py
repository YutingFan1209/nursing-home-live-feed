"""
Deal deduplication.
Generates a stable hash for each deal so the same acquisition
reported by multiple sources is stored only once.
"""

import hashlib
import logging
import re
from rapidfuzz import fuzz


def _held_ids() -> set[str]:
    """Cards held back from the site (evals.holds). Missing file = none."""
    try:
        from evals.holds import held_ids
        return {str(i) for i in held_ids()}
    except Exception:
        return set()
logger = logging.getLogger(__name__)


def make_dedup_hash(deal: dict) -> str:
    """
    Generate a stable dedup hash from deal fields.

    Key: acquirer + states + date(YYYY-MM) + facility_count + deal_value
    Operator names are intentionally excluded — they vary across sources
    (seller vs buyer framing, partial names) and caused false non-duplicates.

    UCC-sourced "new signal" deals (extraction_model == "ucc_filing") are
    created with acquiring_entity/facility_count/deal_value all still
    unknown, so the generic scheme above collapses to just state+month —
    every same-state UCC filing in the same month collided into one hash
    and every filing after the first was silently dropped as a "duplicate"
    (confirmed 2026-09-21: 81 of 124 currently-eligible OH filings would
    have been lost this way). These use the filing's own filing_number
    instead, which is already guaranteed unique per state.
    """
    if deal.get("extraction_model") == "ucc_filing" and deal.get("_ucc_filing_number"):
        state = (deal.get("states") or [""])[0].upper()
        key = f"ucc|{state}|{deal['_ucc_filing_number']}"
        return hashlib.sha256(key.encode()).hexdigest()[:16]

    # State CON records without a published buyer (OK) would collapse to
    # state+month the same way; the state's CN number is unique per record.
    if deal.get("_con_id"):
        state = (deal.get("states") or [""])[0].upper()
        key = f"con|{state}|{deal['_con_id']}"
        return hashlib.sha256(key.encode()).hexdigest()[:16]

    # CHOW rows are one facility each, and one buyer can take over several
    # homes in a month (Frio Hospital District 12/15 and 12/25): key on the
    # facility and the exact date, not the month
    if deal.get("extraction_model") == "chow_direct" and deal.get("ccn"):
        key = f"chow|{deal['ccn']}|{(deal.get('acquiring_entity') or '').upper()}|{deal.get('acquisition_date') or ''}"
        return hashlib.sha256(key.encode()).hexdigest()[:16]

    # CMS Ownership-file changes: one per buyer + start date
    if deal.get("_cms_change_id"):
        key = f"cmsown|{deal['_cms_change_id']}"
        return hashlib.sha256(key.encode()).hexdigest()[:16]

    parts = []

    # Normalize acquirer
    acquirer = (deal.get("acquiring_entity") or "").upper().strip()
    for suffix in [" LLC", " INC", " CORP", " LTD", " LP", " L.P.", " L.L.C.", " PLLC", " REIT"]:
        acquirer = acquirer.replace(suffix, "")
    acquirer = acquirer.strip()
    parts.append(acquirer)

    # Normalize states (sorted for stability)
    states = sorted([s.upper() for s in (deal.get("states") or [])])
    parts.append(",".join(states))

    # Acquisition date — year+month only
    date = deal.get("acquisition_date") or ""
    parts.append(date[:7])  # "YYYY-MM"

    # Facility count — exact
    count = deal.get("facility_count")
    parts.append(str(count) if count is not None else "")

    # Deal value — rounded to nearest $10M
    value = deal.get("deal_value_m")
    if value:
        rounded = round(value / 10) * 10
        parts.append(str(rounded))
    else:
        parts.append("")

    # A news loan has no buyer or price, so the key above is just state +
    # month + facility count: Dwight's $46.5M Ohio acquisition loan hashed
    # the same as an unrelated Dayton sale and was dropped (2026-10-26). Key
    # loans on lender and amount too. Deals with a buyer or price keep the
    # old key, so their stored hashes still match.
    amount = deal.get("financing_amount_m")
    if amount and not acquirer and not value:
        parts.append(normalize_acquirer(deal.get("lender") or ""))
        parts.append(f"{float(amount):.1f}")
    elif not acquirer:
        # A sale with no named buyer has the same problem: state + month +
        # count matched a 168-unit Indian Harbour Beach community to an
        # unrelated Daytona Beach nursing home and dropped it (2026-12-24).
        # Key on what the source does say: the homes, else the seller, else
        # the exact price, else its description. A repeat worded differently
        # is listed for review by the same-sale check (never auto-merged).
        parts.append(_sale_identity(deal))

    key = "|".join(parts)
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _sale_identity(deal: dict) -> str:
    """What tells one sale without a named buyer from another."""
    def key(text):
        return " ".join(re.sub(r"[^A-Z0-9 ]", " ", (text or "").upper()).split())

    names = sorted({key(n) for n in deal.get("facility_names") or [] if key(n)})
    if names:
        return "homes:" + ",".join(names)
    if key(deal.get("seller_entity")):
        return "seller:" + key(normalize_acquirer(deal["seller_entity"]))
    if deal.get("deal_value_m"):
        return f"price:{float(deal['deal_value_m']):.1f}"
    text = key(deal.get("summary") or deal.get("rationale"))
    return "text:" + text if text else ""


def _pre_identity_hash(deal: dict) -> str | None:
    """The key a deal with no named buyer was stored under before 2026-12-24
    (state + month + count + rounded price); None for every other deal."""
    if (deal.get("acquiring_entity") or "").strip() or deal.get("_con_id") or deal.get("_cms_change_id") \
            or deal.get("extraction_model") in ("ucc_filing", "chow_direct"):
        return None
    value = deal.get("deal_value_m")
    count = deal.get("facility_count")
    parts = ["", ",".join(sorted(s.upper() for s in deal.get("states") or [])),
             str(deal.get("acquisition_date") or "")[:7], str(count) if count is not None else "",
             str(round(value / 10) * 10) if value else ""]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


def _stored_under_old_key(deal: dict, conn):
    """Id of a stored no-buyer deal that is this sale but still carries the
    old key, dismissed ones included. The old key alone matched unrelated
    sales, so the stored row must also give the same key under today's rules."""
    old = _pre_identity_hash(deal)
    if not old:
        return None
    with conn.cursor() as cur:
        cur.execute("""SELECT id, seller_entity, facility_names, states, facility_count, deal_value_m,
                              acquisition_date, financing_amount_m, lender, summary
                       FROM deals WHERE dedup_hash = %s AND COALESCE(TRIM(acquiring_entity), '') = ''""", (old,))
        cols = [c[0] for c in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    want = make_dedup_hash(deal)
    for r in rows:
        r["acquisition_date"] = str(r["acquisition_date"] or "")
        if make_dedup_hash(r) == want:
            return r["id"]
    return None


def is_duplicate(hash_val: str, conn, deal: dict | None = None) -> bool:
    """
    Check if a deal with this hash already exists in the database.
    conn is a psycopg2 connection. Pass the deal too, so one with no named
    buyer is also compared with rows stored under the pre-2026-12-24 key.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id FROM deals WHERE dedup_hash = %s LIMIT 1",
            (hash_val,)
        )
        row = cur.fetchone()
    if not row and deal and (old_id := _stored_under_old_key(deal, conn)):
        row = (old_id,)
    if row:
        logger.info(f"Exact duplicate of deal {row[0]}, not stored again")
    return row is not None


def deduplicate_batch(deals: list[dict]) -> list[dict]:
    """
    Within a batch of deals (e.g. from one article),
    remove duplicates before hitting the database.
    """
    seen = set()
    unique = []
    for deal in deals:
        h = make_dedup_hash(deal)
        if h not in seen:
            seen.add(h)
            deal["dedup_hash"] = h
            unique.append(deal)
        else:
            logger.debug(f"Duplicate deal within batch, skipping: {deal.get('acquiring_entity')}")
    return unique


# ── Fuzzy (semantic) dedup ───────────────────────────────────────
# make_dedup_hash() requires an exact match on every field, so the same
# deal reported by two articles with different state subsets, facility
# counts, or acquirer name variants ("Ensign Group" vs "The Ensign Group")
# hashes differently and both get stored. This pass runs after insertion
# and looks for near-matches on a looser set of signals instead.

_ACQUIRER_SUFFIXES = [" LLC", " INC", " CORP", " LTD", " LP", " L.P.", " L.L.C.", " PLLC", " REIT"]


def normalize_acquirer(name: str) -> str:
    name = (name or "").upper().strip()
    if name.startswith("THE "):
        name = name[4:]
    for suffix in _ACQUIRER_SUFFIXES:
        name = name.replace(suffix, "")
    return name.strip()


def _states_overlap_ok(a: list, b: list) -> bool:
    """No states on either side is 'no info', not a mismatch — pass.
    Otherwise require >=50% overlap of the smaller set."""
    set_a, set_b = set(a or []), set(b or [])
    if not set_a or not set_b:
        return True
    return len(set_a & set_b) / min(len(set_a), len(set_b)) >= 0.5


def _date_close_ok(a, b) -> bool:
    """Missing date on either side is 'no info' — pass. Otherwise within 30 days."""
    if not a or not b:
        return True
    return abs((a - b).days) <= 30


def _facility_count_close_ok(a, b) -> bool:
    """Missing count on either side is 'no info' — pass (this is the fix
    for the 22-vs-35 case that a strict 'both null' rule would have missed).
    Otherwise within 20% of the larger value."""
    if a is None or b is None:
        return True
    if a == 0 or b == 0:
        return a == b
    return abs(a - b) / max(a, b) <= 0.20


def _price_close_ok(a, b) -> bool:
    """Prices within 5% of each other, or either one missing (deal_groups uses the same 5%)."""
    if a is None or b is None:
        return True
    a, b = float(a), float(b)
    return abs(a - b) <= 0.05 * max(a, b)


def _facility_names_overlap_ok(a: list, b: list) -> bool:
    """Both sides empty is 'no info' - pass. Otherwise require at least one
    shared facility name (case/whitespace-insensitive). A fuzzy-matched
    acquirer + overlapping states + nearby date can still be two distinct
    transactions (e.g. the same buyer closing separate deals in the same
    state the same month) - zero shared facilities is a strong signal of
    that, so don't merge on acquirer/date/state proximity alone."""
    set_a = {n.strip().upper() for n in (a or []) if n and n.strip()}
    set_b = {n.strip().upper() for n in (b or []) if n and n.strip()}
    if not set_a and not set_b:
        return True
    return bool(set_a & set_b)


def _same_shape(a: dict, b: dict) -> bool:
    """One side names its homes and the other names none: that is missing
    information, not different homes, when everything else matches exactly
    (same states, same home count). Ensign's 7 Colorado and 4 Washington
    homes each showed twice this way (news check 2026-11-17)."""
    names_a, names_b = [n for n in a.get("facility_names") or [] if n], [n for n in b.get("facility_names") or [] if n]
    if bool(names_a) == bool(names_b):
        return False
    # News only: a CHOW record and a state notice on the same home stay
    # separate records the site groups by CCN
    if not all((x.get("extraction_model") or "").startswith("claude") for x in (a, b)):
        return False
    return (bool(a.get("states")) and set(a["states"]) == set(b.get("states") or [])
            and a.get("facility_count") is not None and a.get("facility_count") == b.get("facility_count"))


def _ccns_overlap_ok(a: set, b: set) -> bool:
    """Either side with no known CCN is 'no info' - pass. Otherwise require a
    shared facility: chains name each opco after its town, and CHOW lists
    same-day takeovers of different homes that fuzzy-match on acquirer alone
    ("ACCURA HEALTHCARE OF O'NEILL" 285108 vs "... OF NELIGH" 285124,
    "BIRMINGHAM EAST SNF OPCO" 015134 vs "BIRMINGHAM SNF OPCO" 015217 -- both
    merged away on 2026-10-19)."""
    if not a or not b:
        return True
    return bool(a & b)


def _deal_ccns(deal_id, conn) -> set:
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT ccn FROM cms_matches WHERE deal_id = %s AND ccn IS NOT NULL", (deal_id,))
        return {r[0] for r in cur.fetchall()}


def _merge_array_union(a: list, b: list) -> list:
    return sorted(set(a or []) | set(b or []))


_NAME_NOISE = re.compile(r"\b(LLC|INC|THE|OF|AND|CENTER|CTR|NURSING|REHABILITATION|REHAB|HEALTHCARE|HEALTH|CARE|"
                         r"FOR|AT|SKILLED|HOME|FACILITY|[A-Z]{2}$)\b")
_STREET = {"AVENUE": "AVE", "STREET": "ST", "ROAD": "RD", "DRIVE": "DR", "BOULEVARD": "BLVD", "LANE": "LN"}


def _name_tokens(name: str) -> set[str]:
    words = re.sub(r"[^A-Z0-9 ]", " ", (name or "").upper()).split()
    return set(_NAME_NOISE.sub(" ", " ".join(_STREET.get(w, w) for w in words)).split())


def merge_facility_names(a: list, b: list, facility_count=None) -> list:
    """Union of two cards' home names without listing one home twice: the
    same street address (town or state may be missing), or the same name
    words when keeping both would list more homes than the card has ("Greenville Center" next to "Greenville Skilled Nursing and
    Rehabilitation" on a 3-home card; "1201 Wilson Avenue, Bristol" next to
    "1201 Wilson Ave, Bristol, PA", 2026-12-17). The fuller name is kept.
    "Greenville Center" and "Greenville North" on a 2-home card both stay."""
    names = _merge_array_union(a, b)
    over = facility_count is not None and len(names) > facility_count
    keep = []
    for n in sorted(names, key=lambda x: (-len(_name_tokens(x)), -len(x))):
        t = _name_tokens(n)
        # a street address may drop its town or state; a name must match word for
        # word, since one extra word ("... Center East") can be another home
        dup = any(t and ((n.strip()[:1].isdigit() and t <= _name_tokens(k)) or (over and t == _name_tokens(k)))
                  for k in keep)
        if not dup:
            keep.append(n)
    return sorted(keep)


def _merge_higher_count(a, b):
    """Take the larger facility_count; missing on either side is 'no info'."""
    if a is None:
        return b
    if b is None:
        return a
    return max(a, b)


def _merge_first_non_null(a, b):
    return a if a is not None else b


def _completeness_score(row: dict) -> int:
    """Higher = more complete. Presence of a known scalar field counts more
    than array length, since a longer states/name array is only meaningful
    once we know the deal is real (has a date, value, or facility count)."""
    score = len(row.get("states") or [])
    score += 10 if row.get("facility_count") is not None else 0
    score += 10 if row.get("deal_value_m") is not None else 0
    score += 10 if row.get("acquisition_date") is not None else 0
    score += len(row.get("operator_names") or [])
    score += len(row.get("facility_names") or [])
    return score


_DEAL_FIELDS = """
    id, acquiring_entity, states, facility_count, deal_value_m,
    acquisition_date, operator_names, facility_names, created_at
"""


def find_and_resolve_fuzzy_duplicate(deal_id, conn, ccns=None) -> str:
    """
    Post-insertion semantic dedup pass for a single just-stored deal.
    Compares it against other deals sharing a fuzzy-matched acquiring_entity
    (token_sort_ratio >= 85, normalizing "The X" vs "X" and corp suffixes),
    overlapping states, a nearby acquisition date, a similar facility count,
    and at least one shared facility name (unless both sides list none).
    ccns are the new deal's CMS-known facilities (CHOW, CMS Ownership file);
    when given, an existing deal whose cms_matches name other CCNs only is
    a different sale, not a duplicate.
    If a likely duplicate is found, the more complete row (by
    _completeness_score) survives and absorbs the best fields from both:
    states/operator_names/facility_names are unioned, facility_count takes
    the higher value, and deal_value_m takes whichever side is non-null.
    article_id is left as-is on the surviving row — since that row was
    already chosen for being the more complete one, its article_id already
    points at the more complete source. acquisition_date takes whichever
    side is non-null and created_at the earlier one (the card's "found"
    date). The other row is dismissed with merged_into pointing at the
    survivor, so its source still shows on the card; until 2026-11-09 it
    was deleted, which lost CareTrust's Southwest portfolio's Sept 1
    closing date, its Sept 15 found date and its source when a Q3 earnings
    repost of the same deal merged with it.

    Does not commit — participates in the caller's transaction.

    Returns the id that should be used for downstream processing (CMS
    matching, stage updates): deal_id unchanged if no merge happened, or
    the id of the surviving row if the just-inserted row was the one
    dropped.
    """
    with conn.cursor() as cur:
        cur.execute(f"SELECT {_DEAL_FIELDS} FROM deals WHERE id = %s", (deal_id,))
        row = cur.fetchone()
        if not row:
            return deal_id
        cols = [d[0] for d in cur.description]
        new_deal = dict(zip(cols, row))

    acquirer = (new_deal.get("acquiring_entity") or "").strip()
    if not acquirer:
        return deal_id
    normalized_new = normalize_acquirer(acquirer)
    new_ccns = {c for c in (ccns or []) if c}

    # Live rows only (2026-11-05): matching a dismissed or merged row kept it
    # (or deleted it) and the stage update after brought it back on the site;
    # Q3 earnings reposts revived 4 removed records in one run. A repeat of
    # something removed now arrives as a new record the deploy check lists.
    with conn.cursor() as cur:
        cur.execute(f"""
            SELECT {_DEAL_FIELDS} FROM deals
            WHERE id != %s AND acquiring_entity IS NOT NULL AND acquiring_entity != ''
              AND stage <> 'dismissed' AND merged_into IS NULL
        """, (deal_id,))
        cols = [d[0] for d in cur.description]
        others = [dict(zip(cols, r)) for r in cur.fetchall()]

    for other in others:
        if fuzz.token_sort_ratio(normalized_new, normalize_acquirer(other["acquiring_entity"])) < 85:
            continue
        if not _states_overlap_ok(new_deal["states"], other["states"]):
            continue
        if not _date_close_ok(new_deal["acquisition_date"], other["acquisition_date"]):
            continue
        if not _facility_count_close_ok(new_deal["facility_count"], other["facility_count"]):
            continue
        if not (_facility_names_overlap_ok(new_deal["facility_names"], other["facility_names"])
                or _same_shape(new_deal, other)):
            continue
        if new_ccns and not _ccns_overlap_ok(new_ccns, _deal_ccns(other["id"], conn)):
            continue
        # Different prices are different sales: Welltower's $35M home merged
        # into its $49M Broward purchase on 2026-11-17 (same buyer, state, count)
        if not _price_close_ok(new_deal.get("deal_value_m"), other.get("deal_value_m")):
            continue

        keep, drop = (
            (new_deal, other)
            if _completeness_score(new_deal) >= _completeness_score(other)
            else (other, new_deal)
        )
        # A card already on the site stays the card: a new record that is
        # rated more complete is held until checked, so keeping it took the
        # live card off the site (Becker's HCA -> Deaconess hospice card,
        # absorbed by a new Hospice News closing story 2026-11-30)
        if keep is new_deal and other["id"] not in _held_ids():
            keep, drop = other, new_deal
        merged_states = _merge_array_union(keep["states"], drop["states"])
        merged_facility_count = _merge_higher_count(keep["facility_count"], drop["facility_count"])
        merged_deal_value = _merge_first_non_null(keep["deal_value_m"], drop["deal_value_m"])
        merged_operator_names = _merge_array_union(keep["operator_names"], drop["operator_names"])
        merged_facility_names = merge_facility_names(keep["facility_names"], drop["facility_names"],
                                                     merged_facility_count)
        merged_date = _merge_first_non_null(keep["acquisition_date"], drop["acquisition_date"])
        merged_created = min(c for c in (keep["created_at"], drop["created_at"]) if c) \
            if (keep["created_at"] or drop["created_at"]) else None

        with conn.cursor() as cur:
            cur.execute("UPDATE deals SET stage = 'dismissed', merged_into = %s, updated_at = NOW() WHERE id = %s",
                        (keep["id"], drop["id"]))
            # Rows merged into the dropped one follow it
            cur.execute("UPDATE deals SET merged_into = %s WHERE merged_into = %s", (keep["id"], drop["id"]))
            cur.execute("""
                UPDATE deals SET
                    states = %s, facility_count = %s, deal_value_m = %s,
                    operator_names = %s, facility_names = %s,
                    acquisition_date = %s, created_at = COALESCE(%s, created_at)
                WHERE id = %s
            """, (
                merged_states, merged_facility_count, merged_deal_value,
                merged_operator_names, merged_facility_names,
                merged_date, merged_created, keep["id"],
            ))

        logger.info(
            f"Fuzzy dedup: merged {drop['acquiring_entity']!r} ({drop['id']}) "
            f"into {keep['acquiring_entity']!r} ({keep['id']}) — "
            f"states -> {merged_states}, facility_count -> {merged_facility_count}, "
            f"deal_value_m -> {merged_deal_value}"
        )
        return keep["id"]

    return deal_id

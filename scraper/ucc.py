"""
scraper/ucc.py
"""
from __future__ import annotations

from datetime import date

import json
import logging
import os
from ucc.ny_playwright import search_ny_batch_cdp
from ucc.nj_playwright import search_nj_batch
from ucc.oh_playwright import search_oh_batch
from ucc.ky_playwright import search_ky_batch
from ucc.pa_playwright import search_pa_batch
from ucc.ca_playwright import search_ca_batch
from ucc.lien_portal import search_lenders as search_portal_lenders
from ucc.ri import search_lenders as search_ri_lenders
from ucc.id import search_debtors as search_id_debtors
from ucc import pa_playwright
from ucc.lender_search import LENDER_TERMS, filter_lender_hits
from ucc.lender_classifier import (classify_secured_party, is_landlord_name, LANDLORD_LIEN_MAX_DAYS,
                                   LenderClassification, LenderCategory)
from ucc.base import UCCFiling
from pipeline.run_health import health

logger = logging.getLogger(__name__)


def _union_names(chow_names: list[str] | None, known_names: list[str]) -> list[str]:
    """Union a state's CHOW facility-name list with the live known_operator_names
    list (deals discovered since the CHOW CSV snapshot, e.g. via RSS/Gmail/EDGAR),
    deduped case-insensitively, CHOW names first. Confirmed 2026-09-21 that
    known_operator_names being used only as a fallback (never merged) left a
    real blind spot: 34 of 129 KY deal entity names had never been searched,
    and 4 real filings were found only once they were. See memory
    ucc_chow_name_blind_spot / docs/data-sources.md Known Issues."""
    chow_names = chow_names or []
    seen = {n.strip().upper() for n in chow_names}
    merged = list(chow_names)
    for n in known_names:
        key = n.strip().upper()
        if key not in seen:
            seen.add(key)
            merged.append(n)
    return merged

ENABLE_NY_PLAYWRIGHT = True
ENABLE_NJ_PLAYWRIGHT = True  # re-enabled 2026-09-22 -- disabled 2026-06-23 because the
# free non-certified search doesn't return secured-party/lender name without paying
# per filing; user decided debtor-name/date-only is still worth having as a
# confirmation/discovery signal. See ucc/nj_playwright.py -- parallel worker pool
# added 2026-09-22 (same pattern as KY), ~141 CHOW names now run in minutes
# instead of the original ~25 min sequential.
ENABLE_OH_PLAYWRIGHT = True
ENABLE_KY_PLAYWRIGHT = True
ENABLE_PA_PLAYWRIGHT = True  # confirmed 2026-09-16: auto-launch works, no longer manual-only
LAST_PA_LENDER_SEARCHED = 0  # lender terms searched in the last PA step, for main.py's resume offset
LAST_PA_DEBTOR_SEARCHED = 0  # debtor names searched in the last PA step (0 if skipped)
ENABLE_CA_PLAYWRIGHT = True  # enabled 2026-09-30: auto-launched Chrome like PA. Incapsula
# blocks sustained volume (429 after ~35 fast searches), so ucc/ca_playwright.py runs one
# throttled tab and stops the batch at the first block -- run CA on its own
# (--ucc-states CA) and not twice in one day.
# 2026-10-20: AR and NM share one lien search platform with a plain JSON API, no bot
# wall; lender search only (ucc/lien_portal.py). 2026-10-21: RI's public search
# the same way, secured party only (ucc/ri.py)
ENABLE_PORTAL_LENDER = {"AR": True, "NM": True, "RI": True}
# 2026-10-21: Idaho has no secured-party search, so its nursing home entity
# names are searched as debtors over its plain JSON API (ucc/id.py)
ENABLE_ID_DEBTOR = True


def _filing_to_article(filing: UCCFiling) -> dict:
    classification = classify_secured_party(filing.secured_party_name, state=filing.state)
    if (is_landlord_name(filing.secured_party_name) and filing.filing_date
            and (date.today() - filing.filing_date).days > LANDLORD_LIEN_MAX_DAYS):
        classification = LenderClassification(LenderCategory.UNKNOWN, 0.0,
                                              "landlord lien older than 2 years", False)
    return {
        "url": f"ucc://{filing.state}/{filing.filing_number}",
        "title": f"UCC-1 filing: {filing.debtor_name} / {filing.secured_party_name} ({filing.state})",
        "published_at": filing.filing_date,
        "ucc_filing": True,
        "pre_extracted": True,
        "_ucc_filing_obj": filing,
        "_ucc_classification": classification,
    }


def fetch_ucc_filings(
    known_operator_names: list[str],
    ky_bulk_file_path: str = None,
    ky_search_names: list[str] = None,
    ky_individual_names: list[str] = None,
    ny_search_names: list[str] = None,
    ny_individual_names: list[str] = None,
    oh_search_names: list[str] = None,
    oh_individual_names: list[str] = None,
    nj_search_names: list[str] = None,
    ca_search_names: list[str] = None,
    ca_individual_names: list[str] = None,
    fl_filings: list[UCCFiling] = None,
    pa_search_names: list[str] = None,
    pa_lender_terms: list[str] = None,
    cms_healthcare_names: set[str] = None,
    portal_lender_terms: dict[str, list[str]] = None,
    id_search_names: list[str] = None,
    id_healthcare_names: set[str] = None,
    states: list[str] = None,
) -> list[dict]:
    """states: optional list of 2-letter state codes (case-insensitive) to
    restrict this call to -- e.g. states=["NY"] runs only the NY fetcher,
    regardless of which ENABLE_*_PLAYWRIGHT flags are set. Lets a run be
    scoped to one state at a time (each state's real-portal automation has
    turned out to have very different failure modes and runtimes -- KY's
    same-day rate limit, NY's multi-hour individual-name list, OH's 429s --
    so bundling them into one all-or-nothing call, where nothing commits
    until every state finishes, has repeatedly cost hours of already-good
    work when one state hangs or gets blocked partway through). Omit (or
    pass None) to run every ENABLE_*_PLAYWRIGHT-flagged state, the
    original all-in-one-call behavior.
    """
    wanted = {s.upper() for s in states} if states else None

    def _enabled(flag: bool, code: str) -> bool:
        return flag and (wanted is None or code in wanted)

    filings: list[UCCFiling] = []

    # FL: already read from the daily data files by main.py
    # (ucc/fl_download.py); only the lender filter below applies
    if fl_filings and (wanted is None or "FL" in wanted):
        filings.extend(fl_filings)

    # AR, NM: secured-party search for nursing home lenders over the shared
    # lien portal's JSON API, 5 s apart (ucc/lien_portal.py); RI over its
    # public search (ucc/ri.py); no debtor search
    for code, on in ENABLE_PORTAL_LENDER.items():
        if not (_enabled(on, code) and cms_healthcare_names):
            continue
        health.attempted(f"UCC {code} lender searches", len((portal_lender_terms or {}).get(code) or LENDER_TERMS))
        try:
            terms = (portal_lender_terms or {}).get(code) or LENDER_TERMS
            hits = search_ri_lenders(terms) if code == "RI" else search_portal_lenders(code, terms)
            filings.extend(filter_lender_hits(hits, cms_healthcare_names))
        except Exception as e:
            logger.warning(f"{code} UCC lender search failed: {e}")
            health.source_failed(f"UCC {code} lender search", e)

    # ID: debtor search by Idaho CHOW buyers, deal names and CMS owners
    # (main.py). The search matches any order of the words, so results also
    # carry other businesses sharing a word ("CASCADIA MEDICAL BILLING"):
    # keep recent filings whose debtor looks like an Idaho nursing home
    if _enabled(ENABLE_ID_DEBTOR, "ID") and id_search_names:
        health.attempted("UCC ID debtor searches", len(id_search_names))
        try:
            filings.extend(filter_lender_hits(search_id_debtors(id_search_names), id_healthcare_names or set()))
        except Exception as e:
            logger.warning(f"ID UCC debtor search failed: {e}")
            health.source_failed("UCC ID debtor search", e)

    # KY (Playwright, no Cloudflare, headless=True)
    # Use ky_search_names (CHOW facility-level LLCs) — the KY portal only
    # supports debtor search and these LLCs are the actual UCC debtors —
    # unioned with known_operator_names (live deals discovered since the
    # CHOW CSV snapshot) so post-CHOW entities aren't silently skipped.
    # Previously ky_search_names took exclusive precedence when non-empty,
    # which left 34/129 KY deal names never searched (fixed 2026-09-22).
    if _enabled(ENABLE_KY_PLAYWRIGHT, "KY"):
        ky_terms = _union_names(ky_search_names, known_operator_names)
        # Plus CMS individual owners, searched by last and first name (the
        # NY individual-owner track, extended 2026-10-12)
        health.attempted("UCC KY searches", len(ky_terms) + len(ky_individual_names or []))
        try:
            filings.extend(search_ky_batch(ky_terms, individual_names=ky_individual_names))
        except Exception as e:
            logger.warning(f"KY UCC batch search failed: {e}")
            health.source_failed("UCC KY", e)

    # PA (Chrome CDP, auto-launched -- confirmed 2026-09-16 this no longer
    # needs a manual browser session, same fix as NY. Still using the
    # generic national operator list rather than a PA-specific facility
    # name list (no ky_search_names/ny_search_names-style fix done for PA
    # yet) -- may under-hit the same way NY did before that fix.
    #
    # Lender search runs first (ucc/lender_search.py): secured-party
    # searches for nursing home lenders find borrowers no name list
    # contains -- 103 recent PA nursing home filings on the first try, 96 of
    # them new. Each returns hundreds of rows, so Incapsula blocks sooner
    # (after 14 of 27 lenders on 2026-10-05); main.py rotates the lender
    # list so each run resumes where the last stopped, and a blocked lender
    # search skips the debtor search for that run.
    global LAST_PA_LENDER_SEARCHED, LAST_PA_DEBTOR_SEARCHED
    LAST_PA_LENDER_SEARCHED = LAST_PA_DEBTOR_SEARCHED = 0
    if _enabled(ENABLE_PA_PLAYWRIGHT, "PA"):
        pa_blocked = False
        if pa_lender_terms and cms_healthcare_names:
            health.attempted("UCC PA lender searches", len(pa_lender_terms))
            try:
                hits = search_pa_batch(pa_lender_terms, search_type="SECURED_PARTY", max_workers=1)
                LAST_PA_LENDER_SEARCHED = pa_playwright.LAST_SEARCHED
                pa_blocked = LAST_PA_LENDER_SEARCHED < len(pa_lender_terms)
                filings.extend(filter_lender_hits(hits, cms_healthcare_names))
            except Exception as e:
                logger.warning(f"PA UCC lender search failed: {e}")
                health.source_failed("UCC PA lender search", e)
        if pa_blocked:
            logger.warning("PA UCC: lender search was blocked; skipping the debtor search this run")
        else:
            # PA CHOW buyers plus PA deal names (main.py), not the national
            # list: about 420 names instead of 1,548 (2026-10-05)
            pa_terms = pa_search_names or known_operator_names
            health.attempted("UCC PA searches", len(pa_terms))
            try:
                # PA_UCC_WORKERS: drop to 1 to go easier on Incapsula
                filings.extend(search_pa_batch(
                    pa_terms, max_workers=int(os.environ.get("PA_UCC_WORKERS", 4))))
                LAST_PA_DEBTOR_SEARCHED = pa_playwright.LAST_SEARCHED
            except Exception as e:
                logger.warning(f"PA UCC batch search failed: {e}")
                health.source_failed("UCC PA", e)

    # CA (real Chrome over CDP, auto-launched, same as PA). CA's search API
    # is a single unified index over debtor + secured-party names (see
    # ucc/ca_playwright.py docstring) -- no mode split needed. main.py
    # passes CA CHOW buyers plus deal names involving CA, not the national
    # list: the portal blocks sustained volume. CMS individual owners aren't
    # passed yet -- "LAST, FIRST" returned nothing and other formats are
    # untested.
    if _enabled(ENABLE_CA_PLAYWRIGHT, "CA"):
        ca_terms = _union_names(ca_search_names, []) + (ca_individual_names or [])
        health.attempted("UCC CA searches", len(ca_terms))
        try:
            filings.extend(search_ca_batch(ca_terms))
        except Exception as e:
            logger.warning(f"CA UCC batch search failed: {e}")
            health.source_failed("UCC CA", e)

    # NY (Playwright over Chrome CDP — see ucc/ny_playwright.py module
    # docstring: the portal's Cloudflare Turnstile challenge blocks plain
    # headless Chrome entirely, confirmed 2026-09-15. search_ny_batch_cdp
    # auto-launches a real Chrome with a debug port if one isn't already
    # running, so this still runs unattended from cron.
    # Use ny_search_names (CHOW facility-level LLCs, same pattern as KY/OH)
    # unioned with known_operator_names -- known_operator_names alone is the
    # generic national parent-operator list and almost none of those are
    # NY-registered entities, so relying on it alone silently misses nearly
    # all real NY hits (confirmed 2026-09-15: 0 of the ~150 query names that
    # historically found real NY filings were even in that list). But
    # ny_search_names taking exclusive precedence over known_operator_names
    # has the opposite blind spot -- deals discovered after the CHOW CSV
    # snapshot never get searched either (confirmed for KY 2026-09-21,
    # same code path; fixed 2026-09-22).
    # ny_individual_names (CMS individual owner names, per the reviewer's
    # methodology) run through the portal's separate Individual debtor
    # search — see ucc/ny_playwright.py:_search_one for why these can't
    # share a search mode.
    if _enabled(ENABLE_NY_PLAYWRIGHT, "NY"):
        ny_terms = _union_names(ny_search_names, known_operator_names)
        # NY_ONLY_NAMES=<json file of names>: search only those, e.g. a run's
        # failed searches after its Chrome window was closed (2026-12-21)
        if os.environ.get("NY_ONLY_NAMES"):
            only = set(json.load(open(os.environ["NY_ONLY_NAMES"])))
            ny_terms = [n for n in ny_terms if n in only]
            ny_individual_names = [n for n in (ny_individual_names or []) if n in only]
            logger.info(f"NY UCC: NY_ONLY_NAMES keeps {len(ny_terms)} organization + {len(ny_individual_names)} individual names")
        health.attempted("UCC NY searches", len(ny_terms) + len(ny_individual_names or []))
        try:
            filings.extend(search_ny_batch_cdp(
                org_names=ny_terms,
                individual_names=ny_individual_names,
            ))
        except Exception as e:
            logger.warning(f"NY UCC batch search failed: {e}")
            health.source_failed("UCC NY", e)
    
    # NJ (Playwright, parallel workers -- see ucc/nj_playwright.py module
    # docstring: no Cloudflare/Incapsula-style bot detection observed as of
    # 2026-09-22, so this doesn't need NY/PA/CA's shared-CDP-Chrome
    # workaround, just a worker pool of plain headless Chromiums (same
    # pattern as KY). nj_search_names (CHOW NJ buyer names, ~141 as of
    # 2026-09-22) used alone rather than unioned with known_operator_names
    # (446, national) -- keeping the list NJ-specific rather than widening
    # it is a separate decision from adding parallelism.
    if _enabled(ENABLE_NJ_PLAYWRIGHT, "NJ"):
        nj_terms = nj_search_names if nj_search_names else known_operator_names
        logger.info(f"NJ UCC: starting parallel search of {len(nj_terms)} names")
        health.attempted("UCC NJ searches", len(nj_terms))
        try:
            nj_results = search_nj_batch(nj_terms)
            filings.extend(nj_results)
            logger.info(f"NJ UCC: {len(nj_results)} filings found across {len(nj_terms)} names")
        except Exception as e:
            logger.warning(f"NJ UCC batch search failed: {e}")
            health.source_failed("UCC NJ", e)

    # OH (Playwright, hidden window)
    # Use oh_search_names (CHOW facility-level LLCs) unioned with
    # known_operator_names — the OH portal is a debtor search and
    # known_operator_names alone is PE/lender firm names, not the
    # facility-level LLC debtors that actually appear as debtors on OH
    # filings (same bug ky_search_names fixed for KY), but oh_search_names
    # taking exclusive precedence has the opposite blind spot: deals
    # discovered after the CHOW CSV snapshot never get searched (fixed
    # 2026-09-22, same fix as KY/NY).
    # oh_individual_names routes through the portal's separate Individual
    # debtor mode (personInd1) — see ucc/oh_playwright.py:_search_one.
    if _enabled(ENABLE_OH_PLAYWRIGHT, "OH"):
        oh_org_terms = _union_names(oh_search_names, known_operator_names)
        health.attempted("UCC OH searches", len(oh_org_terms) + len(oh_individual_names or []))
        try:
            filings.extend(search_oh_batch(
                org_names=oh_org_terms,
                individual_names=oh_individual_names,
            ))
        except Exception as e:
            logger.warning(f"OH UCC batch search failed: {e}")
            health.source_failed("UCC OH", e)

    logger.info(f"UCC: fetched {len(filings)} raw filings across enabled states")
    articles = []
    excluded = 0
    for f in filings:
        art = _filing_to_article(f)
        if art["_ucc_classification"].is_acquisition_relevant:
            articles.append(art)
        else:
            excluded += 1
    if excluded:
        logger.info(f"UCC: pre-filtered {excluded} filings as non-RE/PE (equipment/vendor) before article queue")
    return articles

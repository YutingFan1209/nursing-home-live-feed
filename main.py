"""
Main pipeline orchestrator.
Runs the full discovery → extraction → matching → alert cycle.

Usage:
  python main.py                          # normal daily run
  python main.py --dry-run               # run everything, write nothing to DB
  python main.py --test-article URL      # run one article end-to-end, print results
  python main.py --max-articles 10       # cap articles processed this run
"""

import argparse
import asyncio
import json
import re
import logging
import logging.config
import signal
import sys
import psycopg2
import psycopg2.errors
import psycopg2.extras
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlparse

from config import get_config
from scraper.sources import ALL_SOURCES, get_active_sources
from scraper.rss import fetch_feed, fetch_article, fetch_article_text, looks_like_snippet
from scraper.edgar import fetch_edgar_filings, fetch_filing_text
from scraper.reit_filings import fetch_reit_reports
from scraper.chow import fetch_chow_deals, get_chow_source_id, get_chow_operator_names
from scraper.licensee_names import new_licensee_names
from scraper.cms_owner_changes import (
    fetch_cms_owner_change_deals, refresh_ownership_if_stale, refresh_provider_info_if_stale,
    ensure_source as ensure_cms_owner_change_source,
)
from scraper.pac_owner_changes import fetch_pac_owner_change_deals
from scraper.gmail_alerts import fetch_alert_articles
from scraper.con_al import fetch_con_al_notices, CON_AL_SOURCE_NAME, CON_AL_INDEX_URL
from scraper.con_ok import fetch_con_ok_deals, CON_OK_SOURCE_NAME, CON_OK_INDEX_URL
from scraper.con_pa import fetch_con_pa_deals, CON_PA_SOURCE_NAME, CON_PA_INDEX_URL, _norm as _con_pa_norm
from scraper.con_ca import fetch_con_ca_notices, CON_CA_SOURCE_NAME, CON_CA_INDEX_URL
from scraper.con_phl import fetch_con_phl_notices, CON_PHL_SOURCE_NAME, CON_PHL_INDEX_URL
from scraper.con_me import fetch_con_me_cases, CON_ME_SOURCE_NAME, CON_ME_INDEX_URL
from scraper.con_il import fetch_con_il_projects, CON_IL_SOURCE_NAME, CON_IL_INDEX_URL
from scraper.con_hi import fetch_con_hi_deals, CON_HI_SOURCE_NAME, CON_HI_INDEX_URL
from scraper.con_ri import fetch_con_ri_deals, CON_RI_SOURCE_NAME, CON_RI_INDEX_URL
from scraper.con_mt import fetch_con_mt_deals, CON_MT_SOURCE_NAME, CON_MT_INDEX_URL
from scraper.licence_lists import (LISTS as LICENCE_LISTS, licence_list_deals, ca_hospice_deals,
                                   CA_HOSPICE_SOURCE_NAME, AL_LISTS, al_licence_deals,
                                   HOSPICE_LISTS, hospice_list_deals,
                                   PAC_LISTS, pac_list_deals)
from scraper.con_tn import fetch_con_tn_deals, CON_TN_SOURCE_NAME, CON_TN_INDEX_URL
TN_EVERY_DAYS = 14
from scraper.con_mi import fetch_con_mi_deals, CON_MI_SOURCE_NAME, CON_MI_INDEX_URL
from scraper.con_ms import fetch_con_ms_deals, CON_MS_SOURCE_NAME, CON_MS_INDEX_URL
from scraper.con_nc import fetch_con_nc_deals, CON_NC_SOURCE_NAME, CON_NC_INDEX_URL
from scraper.con_wa import fetch_con_wa_deals, CON_WA_SOURCE_NAME, CON_WA_INDEX_URL
from scraper.con_md import fetch_con_md_cases, CON_MD_SOURCE_NAME, CON_MD_INDEX_URL
from scraper.con_nj import fetch_con_nj, CON_NJ_SOURCE_NAME, CON_NJ_OPERATOR_URL
from scraper.con_ny import fetch_con_ny_projects, project_number as _con_ny_project, CON_NY_SOURCE_NAME, CON_NY_INDEX_URL
from scraper.con_ny_apps import fetch_con_ny_app_deals, merge_into_phhpc, CON_NY_APPS_SOURCE_NAME, CON_NY_APPS_INDEX_URL
from pipeline.source_health import log_source_health
from pipeline.ccn_watch import log_watch
from pipeline import individual_owners
from pipeline.ucc_category import backfill_lender
from scraper.ucc import fetch_ucc_filings
from ucc.lender_search import LENDER_TERMS
from pipeline.extractor import extract_deals
from pipeline import free_copy
from pipeline.same_sale import resolve_new_deals
from pipeline.dedup import deduplicate_batch, is_duplicate, make_dedup_hash, find_and_resolve_fuzzy_duplicate
from pipeline.excluded_urls import EXCLUDED_URLS, EXCLUDED_DOMAINS, EXCLUDED_PATTERNS
from pipeline.al_mc_scope import is_out_of_scope
from matcher.ownership import match_deal, determine_stage
from matcher.carecompare import enrich_matches, flag_policy_risks
from alerts.digest import send_daily_digest
from pipeline.normalizer import normalize_deal
from ucc.integrator import route_filing, ExistingDeal, RoutingDecision
from ucc.audit_log import save_ucc_filings
from pipeline.run_health import health
config = get_config()

# NY PHHPC establishment approvals (scraper/con_ny.py): a first run reads a
# year of agenda PDFs (~200 MB, ~3 min); later runs only new ones
ENABLE_CON_NY = True
# States whose UCC search includes CMS individual owners by name
INDIVIDUAL_UCC_STATES = ("NY", "OH")


# ── Structured logging ────────────────────────────────────────
# JSON format in production (AWS CloudWatch), human-readable locally

def setup_logging():
    is_aws = bool(
        __import__("os").environ.get("AWS_LAMBDA_FUNCTION_NAME")
        or __import__("os").environ.get("AWS_EXECUTION_ENV")
    )

    if is_aws:
        # JSON structured logs for CloudWatch
        logging.basicConfig(
            level=logging.INFO,
            format='{"time":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","message":"%(message)s"}',
            datefmt="%Y-%m-%dT%H:%M:%SZ",
        )
    else:
        # Human-readable for local dev
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%H:%M:%S",
        )


setup_logging()
logger = logging.getLogger(__name__)


# ── Cost estimation ───────────────────────────────────────────
# Rough Claude Sonnet pricing as of 2026 — update if pricing changes
COST_PER_ARTICLE_USD = 0.02   # ~$0.02 per article (input + output tokens avg)


def estimate_cost(article_count: int) -> str:
    estimated = article_count * COST_PER_ARTICLE_USD
    return f"~${estimated:.2f}"


# ── Signal handling ───────────────────────────────────────────

def _handle_shutdown(signum, frame):
    logger.info(f"Received signal {signum} — shutting down gracefully")
    sys.exit(0)


# ── Argument parsing ──────────────────────────────────────────

def parse_args():
    parser = argparse.ArgumentParser(
        description="Nursing Home Acquisition Alert Pipeline"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run full pipeline but write nothing to the database",
    )
    parser.add_argument(
        "--test-article",
        metavar="URL",
        help="Run a single article URL through extraction and matching, print results",
    )
    parser.add_argument(
        "--max-articles",
        type=int,
        default=config.max_articles_per_run,
        metavar="N",
        help=f"Max articles to process this run (default: {config.max_articles_per_run})",
    )
    parser.add_argument(
        "--no-alerts",
        action="store_true",
        help="Skip sending the email digest this run",
    )
    parser.add_argument(
        "--skip-ucc",
        action="store_true",
        help="Skip UCC-1 filing scraping (RSS/EDGAR/CHOW/Gmail alerts still run) — "
             "use when UCC has already run today and you just want news/alert ingestion",
    )
    parser.add_argument(
        "--gmail-only",
        action="store_true",
        help="Only check Gmail alerts — skips RSS/EDGAR/CHOW/UCC entirely. "
             "Fastest way to check for new deals since the last run.",
    )
    parser.add_argument(
        "--ucc-only",
        action="store_true",
        help="Only scrape UCC-1 filings (pair with --ucc-states) -- skips Gmail/RSS/"
             "EDGAR/CHOW/CON. Lets several single-state UCC runs go in parallel: a "
             "full run upserts every sources row and holds those row locks until its "
             "whole UCC scrape returns, so a second concurrent full run blocks behind it.",
    )
    parser.add_argument(
        "--gmail-days-back",
        type=int,
        default=None,
        metavar="N",
        help="Override the Gmail alert lookback window (days). Normally auto-scaled "
             "from sources.last_fetched_at; use this to manually backfill after a "
             "longer gap (e.g. the tracked timestamp was reset by an intermediate run).",
    )
    parser.add_argument(
        "--ucc-states",
        type=str,
        default=None,
        metavar="NY,KY,OH",
        help="Restrict UCC-1 scraping to these comma-separated states (case-insensitive) "
             "instead of every ENABLE_*_PLAYWRIGHT-flagged state. Only scopes the UCC step "
             "-- RSS/EDGAR/CHOW/Gmail are unaffected, and this has no effect if --skip-ucc "
             "or --gmail-only is set (both skip UCC entirely, before this is even checked). "
             "Run states separately (e.g. one cron/launchd job per state) rather than "
             "bundled: each state's automation has different failure modes and runtimes "
             "(KY's same-day rate limit, NY's multi-hour individual-name list, OH's 429s), "
             "and nothing commits to the DB until the whole UCC fetch call returns -- so one "
             "state hanging or getting blocked loses every other state's already-good work "
             "for that run too.",
    )
    return parser.parse_args()


# ── Main run ──────────────────────────────────────────────────

def run(dry_run=False, max_articles=None, no_alerts=False, skip_ucc=False, gmail_days_back=None, gmail_only=False, ucc_states=None, ucc_only=False):
    mode = "DRY RUN" if dry_run else "LIVE"
    logger.info(f"=== Nursing Home Acquisition Pipeline Starting [{mode}] ===")
    health.reset()

    conn = psycopg2.connect(config.database_url)
    psycopg2.extras.register_uuid()
    with conn.cursor() as cur:
        cur.execute("SELECT now()")
        run_started = cur.fetchone()[0]
    if not dry_run:
        _sync_inactive_sources(conn)

    try:
        # Step 1 — Discover new articles
        articles = discover_articles(conn, skip_ucc=skip_ucc, gmail_days_back=gmail_days_back, gmail_only=gmail_only, ucc_states=ucc_states, ucc_only=ucc_only)
        total_found = len(articles)
        logger.info(f"Discovered {total_found} new articles")

        # UCC filings and CHOW records are both fast (no Claude call, "pre_extracted"
        # or cap-exempt UCC) — exempt from the per-run cap so they drain in a single
        # run regardless of count. The cap only limits Claude-extraction articles,
        # since it exists to bound Claude cost per run, not article volume. (Found
        # 2026-09-22: pre_extracted CHOW articles used to get sliced by this cap
        # alongside real text articles even though they don't call Claude either --
        # combined with chow_seen_records marking every found row as seen regardless
        # of whether it actually got processed, this silently and permanently
        # dropped whatever CHOW records fell past the cap on a given run.)
        ucc_articles    = [a for a in articles if a.get("ucc_filing")]
        pre_extracted   = [a for a in articles if not a.get("ucc_filing") and a.get("pre_extracted")]
        text_articles   = [a for a in articles if not a.get("ucc_filing") and not a.get("pre_extracted")]
        # Obituaries reach us through the nursing home Google Alerts (a death
        # notice names the home); never a deal, so stored as skipped without a
        # Claude call (person noticed one 2026-12-21)
        obituaries = [a for a in text_articles if is_obituary(a)]
        if obituaries and not dry_run:
            for a in obituaries:
                _mark_extraction_error(_store_article(a, conn), "obituary, not extracted", conn)
            conn.commit()
            logger.info(f"Skipped {len(obituaries)} obituar{'y' if len(obituaries) == 1 else 'ies'} without extraction")
        text_articles = one_per_url([a for a in text_articles if not is_obituary(a)])

        cap = max_articles or config.max_articles_per_run
        if len(text_articles) > cap:
            logger.warning(
                f"Text article count ({len(text_articles)}) exceeds cap ({cap}) — "
                f"processing first {cap} only. "
                f"Estimated Claude cost for full batch: {estimate_cost(len(text_articles))}"
            )
            text_articles = text_articles[:cap]
            health.note(f"text article cap hit: processed {cap} of {len(text_articles)}+")

        logger.info(
            f"Processing {len(ucc_articles)} UCC (cap-exempt) + "
            f"{len(pre_extracted)} CHOW/CON pre-extracted + "
            f"{len(text_articles)} text articles (async) — "
            f"estimated Claude cost: {estimate_cost(len(text_articles))}"
        )

        if dry_run:
            logger.info("[DRY RUN] Would process the following articles:")
            for a in ucc_articles + pre_extracted + text_articles:
                logger.info(f"  {a.get('title', a['url'])}")
            logger.info("[DRY RUN] No data written to database")
            return

        new_deals = 0

        # Step 2a — UCC filings (fast path, serial, no Claude)
        for i, article in enumerate(ucc_articles, 1):
            logger.info(f"UCC {i}/{len(ucc_articles)}: {article.get('title', article['url'])[:80]}")
            new_deals += process_article(article, conn)
            conn.commit()

        # Step 2a.5 — CMS/UCC relink: check every unconfirmed deal against
        # the ucc_filings audit table (entirely DB-side, no portal hits).
        # A standard step after any UCC-touching run, scoped to just the
        # state(s) this run covered (see scripts/relink_cms_ucc.py).
        if not skip_ucc and not gmail_only:
            try:
                from scripts.relink_cms_ucc import relink_cms_ucc
                relinked = relink_cms_ucc(conn, states=ucc_states, verbose=False)
                if relinked:
                    logger.info(f"CMS/UCC relink: {relinked} previously-unconfirmed deals now corroborated")
            except Exception as e:
                logger.warning(f"CMS/UCC relink failed: {e}")
                health.source_failed("CMS/UCC relink", e)

            # Step 2a.6 — name the facility behind each new UCC debtor
            # (CMS exact match, then CHOW buyer -> facility). Without this a
            # UCC deal's facility_names is just the debtor copied over.
            try:
                from scripts.enrich_ucc_facility_names import run as enrich_ucc_facility_names
                enriched = enrich_ucc_facility_names(conn=conn)
                if enriched:
                    logger.info(f"UCC facility-name enrichment: {enriched} deals named")
            except Exception as e:
                logger.warning(f"UCC facility-name enrichment failed: {e}")
                health.source_failed("UCC facility-name enrichment", e)

        # Step 2b — CHOW pre-extracted (fast path, serial, no Claude)
        for article in pre_extracted:
            new_deals += process_article(article, conn)
            conn.commit()

        # Step 2c — Text articles: async parallel fetch+Claude, serial DB writes
        if text_articles:
            logger.info(f"Starting async extraction for {len(text_articles)} text articles...")
            results = asyncio.run(_batch_fetch_extract(text_articles, concurrency=8))
            for article, raw_text, deals in results:
                logger.info(f"Storing: {article.get('title', article['url'])[:80]}")
                new_deals += _store_article_result(article, raw_text, deals, conn)
                conn.commit()

        logger.info(f"Extracted and stored {new_deals} new deals")

        # Step 2c.5 — NY: a CON application stored earlier whose PHHPC
        # agenda exhibit arrived now -> keep the agenda record
        if not dry_run:
            folded = merge_into_phhpc(conn)
            if folded:
                logger.info(f"NY CON applications: {folded} merged into their PHHPC agenda records")

        # Step 2d — One sale stored twice by different sources (CON filing,
        # news, CHOW): merge the clear cases among this run's new deals,
        # log the rest for review (pipeline/same_sale.py). After CMS
        # matching, since a shared facility is the main signal.
        if not dry_run:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM deals WHERE created_at >= %s", (run_started,))
                run_ids = [r[0] for r in cur.fetchall()]
            merged, to_review = resolve_new_deals(conn, run_ids)
            conn.commit()
            if merged or to_review:
                logger.info(f"Same-sale check: {merged} merged, {to_review} pairs need review")
            # A hospice and a home health card of the same sale: two cards,
            # linked by deal_group_id (the reviewer's two-card rule, 2026-12-03)
            from scraper.pac_owner_changes import link_care_pairs
            linked = link_care_pairs(conn)
            conn.commit()
            if linked:
                logger.info(f"Hospice + home health: {linked} sale(s) linked as card pairs")

        # Step 3 — Re-check pending deals
        rechecked = recheck_pending(conn)
        conn.commit()
        logger.info(f"Re-checked {rechecked} pending deals")

        # NY UCC filings against a person -> the NY homes they own in CMS
        individual_owners.refresh(conn)

        # Step 4 — Send digest
        if not no_alerts:
            send_daily_digest(conn)
            conn.commit()
        else:
            logger.info("Skipping email digest (--no-alerts)")

        log_source_health(conn)
        log_watch(conn)
        from pipeline import extractor as _ex
        if _ex.USAGE["calls"]:
            logger.info(f"API USAGE: {_ex.usage_line()}")
        logger.info("=== Pipeline complete ===")

    except Exception as e:
        conn.rollback()
        logger.error(f"Pipeline failed: {e}", exc_info=True)
        raise
    finally:
        conn.close()


# ── Test article mode ─────────────────────────────────────────

def run_test_article(url: str):
    """
    Fetch one article, run extraction and CMS matching, print results.
    Nothing is written to the database.
    Great for validating the pipeline on any article in ~30 seconds.
    """
    logger.info(f"=== TEST ARTICLE MODE: {url} ===")

    # Step 1 — Fetch article text
    logger.info("Fetching article text...")
    raw_text = fetch_article_text(url)
    if not raw_text:
        logger.error("Could not fetch article text — check URL or paywall")
        sys.exit(1)

    word_count = len(raw_text.split())
    logger.info(f"Fetched {word_count} words")

    if word_count < 300:
        logger.warning(f"Article is short ({word_count} words) — may be paywalled")

    # Step 2 — Extract deals
    logger.info("Running Claude extraction...")
    deals = extract_deals(raw_text, url)

    if not deals:
        logger.warning("No deals extracted from this article")
        print("\n=== EXTRACTION RESULT ===")
        print("No deals found")
        return

    print(f"\n=== EXTRACTION RESULT: {len(deals)} deal(s) found ===")
    for i, deal in enumerate(deals, 1):
        print(f"\n--- Deal {i} ---")
        print(json.dumps(deal, indent=2, default=str))

    # Step 3 — CMS matching (needs DB)
    logger.info("Running CMS matching...")
    try:
        conn = psycopg2.connect(config.database_url)
        psycopg2.extras.register_uuid()

        print("\n=== CMS MATCHING RESULTS ===")
        for i, deal in enumerate(deals, 1):
            matches = match_deal(deal, conn)
            matches = enrich_matches(matches, deal.get("states") or [], conn)
            matches = flag_policy_risks(matches)
            stage, confidence = determine_stage(matches)

            print(f"\nDeal {i}: {deal.get('acquiring_entity') or 'Unknown acquirer'}")
            print(f"  Stage: {stage} | Confidence: {confidence}")
            print(f"  CMS matches: {len(matches)}")

            for m in matches[:3]:
                flags = m.get("policy_flags") or []
                flag_str = f" ⚠ {', '.join(flags)}" if flags else ""
                print(
                    f"  [{m['match_score']}%] {m['provider_name']} "
                    f"(CCN: {m['ccn']}) — {m['provider_state']}{flag_str}"
                )

        conn.close()

    except Exception as e:
        logger.warning(f"CMS matching skipped — DB not available: {e}")
        print("(CMS matching skipped — DB connection failed)")

    print("\n=== END TEST ===")
    print("Nothing was written to the database.")


# ── Discovery ─────────────────────────────────────────────────

def discover_articles(conn, skip_ucc: bool = False, gmail_days_back: int = None, gmail_only: bool = False, ucc_states: list[str] = None, ucc_only: bool = False) -> list[dict]:
    if ucc_only:
        return _discover_ucc(conn, [], ucc_states, ucc_only=True)
    new_articles = []

    if not gmail_only:
        # RSS sources
        for source in get_active_sources("rss"):
            with conn.cursor() as cur:      # read before _ensure_source stamps it with now
                cur.execute("SELECT last_fetched_at FROM sources WHERE url = %s", (source.url,))
                row = cur.fetchone()
            source_id = _ensure_source(source, conn)
            for art in fetch_feed(source.url, since=row[0] if row else None):
                if not _article_exists(art["url"], conn):
                    art["source_id"] = source_id
                    new_articles.append(art)

        # EDGAR — new full-text search approach
        source_edgar = next(
            (s for s in get_active_sources("edgar")), None
        )
        if source_edgar:
            # Use one shared source record for all EDGAR filings
            edgar_source_id = _ensure_source(
                type("S", (), {"name": "SEC EDGAR Full-Text Search",
                               "url": "https://efts.sec.gov/LATEST/search-index",
                               "source_type": "edgar"})(),
                conn
            )
            for filing in fetch_edgar_filings():
                if not _article_exists(filing["url"], conn):
                    filing["source_id"] = edgar_source_id
                    new_articles.append(filing)
            # REIT / operator 10-Qs and 10-Ks: only their deal sentences,
            # each report once (scraper/reit_filings.py)
            for report in fetch_reit_reports(lambda url: _article_exists(url, conn)):
                report["source_id"] = edgar_source_id
                new_articles.append(report)

        # CHOW — quarterly CMS ownership change feed
        chow_source_id = get_chow_source_id(conn)
        chow_deals = fetch_chow_deals(conn)
        for deal in chow_deals:
            if not _article_exists(deal["url"], conn):
                deal["source_id"] = chow_source_id
                new_articles.append(deal)

        # CMS Ownership file — monthly, ~1-2 months after closing. Reloads
        # the file when the stored copy is stale, then turns new owners into
        # deals (see scraper/cms_owner_changes.py)
        try:
            refresh_ownership_if_stale(conn)
            refresh_provider_info_if_stale(conn)
            try:
                from pipeline.chain_changes import run as run_chain_changes
                run_chain_changes(conn)   # CHAIN WATCH: homes that moved to another chain
            except Exception as e:
                conn.rollback()
                logger.warning(f"Chain changes not checked: {e}")
            try:
                from matcher.penalties import refresh_penalties_if_stale
                refresh_penalties_if_stale(conn)   # fines shown on facility pages
            except Exception as e:
                conn.rollback()
                logger.warning(f"CMS penalties not refreshed: {e}")
            cms_owner_source_id = ensure_cms_owner_change_source(conn)
            for deal in fetch_cms_owner_change_deals(conn):
                if not _article_exists(deal["url"], conn):
                    deal["source_id"] = cms_owner_source_id
                    new_articles.append(deal)
        except Exception as e:
            conn.rollback()
            logger.warning(f"CMS ownership changes skipped: {e}")
            health.source_failed("CMS ownership changes", e)

        # HUD Section 232 loans — monthly file; lender + amount go on the
        # home's sale card at export, loans with no sale card are logged as
        # HUD WATCH leads (scraper/hud_loans.py, person's choice 2026-12-18)
        try:
            from scraper.hud_loans import run as run_hud_loans
            run_hud_loans(conn)
        except Exception as e:
            conn.rollback()
            logger.warning(f"HUD loans skipped: {e}")
            health.source_failed("HUD Section 232 loans", e)

        # State WARN layoff notices — weekly, watch list only (WARN WATCH
        # lines + data/warn_watch.csv), never cards (scraper/warn_notices.py)
        try:
            from scraper.warn_notices import run as run_warn_notices
            run_warn_notices(conn)
        except Exception as e:
            conn.rollback()
            logger.warning(f"WARN notices skipped: {e}")
            health.source_failed("WARN notices", e)

        # County deed records (Philadelphia, NYC, Cook County open data) —
        # monthly, watch list only (DEED WATCH lines + data/deed_watch.csv),
        # never cards (scraper/deed_watch.py, person's choice 2026-12-22)
        try:
            from scraper.deed_watch import run as run_deed_watch
            run_deed_watch(conn)
        except Exception as e:
            conn.rollback()
            logger.warning(f"Deed watch skipped: {e}")
            health.source_failed("County deed watch", e)

        # Hospice and inpatient rehab hospital owner changes from CMS's
        # hospice / hospital All Owners files (scraper/pac_owner_changes.py)
        try:
            for deal in fetch_pac_owner_change_deals(conn):
                if not _article_exists(deal["url"], conn):
                    new_articles.append(deal)
            conn.commit()
        except Exception as e:
            conn.rollback()
            logger.warning(f"CMS hospice/rehab ownership changes skipped: {e}")
            health.source_failed("CMS hospice/rehab ownership changes", e)

        # State CON / ownership-change notices — pre-closing filings. Nursing
        # home notices already carry raw_text, so they take the normal Claude
        # path; other facility types are stored now so their PDFs are never
        # downloaded again.
        con_al_source_id = _ensure_source(
            type("S", (), {"name": CON_AL_SOURCE_NAME,
                           "url": CON_AL_INDEX_URL,
                           "source_type": "con"})(),
            conn
        )
        con_notices, con_skipped = fetch_con_al_notices(lambda url: _article_exists(url, conn))
        for art in con_skipped:
            art["source_id"] = con_al_source_id
            _mark_extraction_error(_store_article(art, conn), art["skip_reason"], conn)
        conn.commit()
        for art in con_notices:
            art["source_id"] = con_al_source_id
            new_articles.append(art)

        # CA OHCA material change notices: filed 90+ days before closing.
        # Non-SNF notices are stored as skipped so their PDFs aren't refetched
        con_ca_source_id = _ensure_source(
            type("S", (), {"name": CON_CA_SOURCE_NAME,
                           "url": CON_CA_INDEX_URL,
                           "source_type": "con"})(),
            conn
        )
        ca_notices, ca_skipped = fetch_con_ca_notices(lambda url: _article_exists(url, conn))
        for art in ca_skipped:
            art["source_id"] = con_ca_source_id
            _mark_extraction_error(_store_article(art, conn), art["skip_reason"], conn)
        conn.commit()
        for art in ca_notices:
            art["source_id"] = con_ca_source_id
            new_articles.append(art)

        con_ok_source_id = _ensure_source(
            type("S", (), {"name": CON_OK_SOURCE_NAME,
                           "url": CON_OK_INDEX_URL,
                           "source_type": "con"})(),
            conn
        )
        for deal in fetch_con_ok_deals(lambda url: _article_exists(url, conn)):
            deal["source_id"] = con_ok_source_id
            new_articles.append(deal)

        # PA DOH licence applications: a rolling window, so runs shouldn't
        # lapse more than a week (scraper/con_pa.py)
        con_pa_source_id = _ensure_source(
            type("S", (), {"name": CON_PA_SOURCE_NAME,
                           "url": CON_PA_INDEX_URL,
                           "source_type": "con"})(),
            conn
        )
        with conn.cursor() as cur:
            cur.execute("""
                SELECT unnest(d.facility_names) FROM deals d JOIN articles a ON a.id = d.article_id
                WHERE a.source_id = %s
            """, (con_pa_source_id,))
            pa_known = {_con_pa_norm(r[0]) for r in cur.fetchall() if r[0]}
        for deal in fetch_con_pa_deals(lambda url: _article_exists(url, conn), pa_known):
            deal["source_id"] = con_pa_source_id
            new_articles.append(deal)

        # Bankruptcy court RSS: Chapter 11 entries saved daily by launchd
        # (scripts/bankruptcy_capture.py). A sale filing of a debtor we know
        # (CMS legal name/owner, card party, care word) becomes a held card
        # (pipeline/bankruptcy_match.py); petitions stay on the watch list.
        try:
            from pipeline import bankruptcy_match as bk
            court_source_id = _ensure_source(
                type("S", (), {"name": bk.SOURCE_NAME, "url": bk.SOURCE_URL, "source_type": "court"})(), conn)
            with conn.cursor() as cur:
                cases = bk.watch_list(bk.load_entries(), bk.known_names(cur))
                for art in bk.sale_cards(cases, cur, lambda url: _article_exists(url, conn)):
                    art["source_id"] = court_source_id
                    new_articles.append(art)
            logger.info(f"Bankruptcy courts: {len(cases)} in-scope cases, "
                        f"{sum(c['sale'] for c in cases)} with a sale filing")
        except Exception as e:
            logger.error(f"Bankruptcy court step failed: {e}")
            health.source_failed("Bankruptcy court RSS", str(e))

        # New operator NPIs at existing homes: CMS's weekly NPPES file
        # (scraper/nppes_npi.py). Held cards for a person (person's choice
        # 2026-12-18); only the current week is on CMS's page
        try:
            from scraper import nppes_npi
            npi_source_id = _ensure_source(
                type("S", (), {"name": nppes_npi.SOURCE_NAME, "url": nppes_npi.SOURCE_URL, "source_type": "npi"})(), conn)
            for art in nppes_npi.fetch_npi_cards(conn, lambda url: _article_exists(url, conn)):
                art["source_id"] = npi_source_id
                new_articles.append(art)
        except Exception as e:
            conn.rollback()
            logger.error(f"NPI registrations step failed: {e}")
            health.source_failed("NPPES weekly NPI file", str(e))

        # Philadelphia's own notices of nursing home ownership changes,
        # filed with the city before the transfer (scraper/con_phl.py)
        con_phl_source_id = _ensure_source(
            type("S", (), {"name": CON_PHL_SOURCE_NAME,
                           "url": CON_PHL_INDEX_URL,
                           "source_type": "con"})(),
            conn
        )
        for art in fetch_con_phl_notices(lambda url: _article_exists(url, conn)):
            art["source_id"] = con_phl_source_id
            new_articles.append(art)

        con_me_source_id = _ensure_source(
            type("S", (), {"name": CON_ME_SOURCE_NAME,
                           "url": CON_ME_INDEX_URL,
                           "source_type": "con"})(),
            conn
        )
        for art in fetch_con_me_cases(lambda url: _article_exists(url, conn)):
            art["source_id"] = con_me_source_id
            new_articles.append(art)

        # Illinois HFSRB: county-owned nursing home sales need a CON permit.
        # Projects that turn out not to be sales are stored as skipped so
        # their scanned applications aren't transcribed again
        con_il_source_id = _ensure_source(
            type("S", (), {"name": CON_IL_SOURCE_NAME,
                           "url": CON_IL_INDEX_URL,
                           "source_type": "con"})(),
            conn
        )
        il_projects, il_skipped = fetch_con_il_projects(lambda url: _article_exists(url, conn))
        for art in il_skipped:
            art["source_id"] = con_il_source_id
            _mark_extraction_error(_store_article(art, conn), art["skip_reason"], conn)
        conn.commit()
        for art in il_projects:
            art["source_id"] = con_il_source_id
            new_articles.append(art)

        # Hawaii SHPDA: nursing facility acquisitions need a CON (about one a year)
        con_hi_source_id = _ensure_source(
            type("S", (), {"name": CON_HI_SOURCE_NAME,
                           "url": CON_HI_INDEX_URL,
                           "source_type": "con"})(),
            conn
        )
        for deal in fetch_con_hi_deals(lambda url: _article_exists(url, conn)):
            deal["source_id"] = con_hi_source_id
            new_articles.append(deal)

        # Rhode Island OHSD: change-in-effective-control requests, buyer
        # named, months before closing (public Google Sheet)
        con_ri_source_id = _ensure_source(
            type("S", (), {"name": CON_RI_SOURCE_NAME,
                           "url": CON_RI_INDEX_URL,
                           "source_type": "con"})(),
            conn
        )
        with conn.cursor() as cur:
            cur.execute("SELECT provider_name, provider_address, ccn FROM cms_facilities WHERE provider_state = 'RI'")
            ri_homes = [row for row in cur.fetchall() if row[0]]
        for deal in fetch_con_ri_deals(lambda url: _article_exists(url, conn), ri_homes):
            deal["source_id"] = con_ri_source_id
            new_articles.append(deal)

        # Montana DPHHS: CHOW notices in the yearly CON report PDF (no buyer)
        con_mt_source_id = _ensure_source(
            type("S", (), {"name": CON_MT_SOURCE_NAME,
                           "url": CON_MT_INDEX_URL,
                           "source_type": "con"})(),
            conn
        )
        with conn.cursor() as cur:
            cur.execute("SELECT provider_name, provider_city, ccn FROM cms_facilities WHERE provider_state = 'MT'")
            mt_homes = [row for row in cur.fetchall() if row[0]]
        for deal in fetch_con_mt_deals(lambda url: _article_exists(url, conn), mt_homes):
            deal["source_id"] = con_mt_source_id
            new_articles.append(deal)

        # State licence lists: a new licensee on a CMS-listed home (MI/OH are
        # browser-only: licence_list_deals returns nothing for them here)
        for state, cfg in LICENCE_LISTS.items():
            lic_source_id = _ensure_source(
                type("S", (), {"name": cfg["source_name"],
                               "url": cfg["page_url"],
                               "source_type": "con"})(),
                conn
            )
            for deal in licence_list_deals(state, conn, lambda url: _article_exists(url, conn)):
                deal["source_id"] = lic_source_id
                new_articles.append(deal)

        # CA hospices from the same CDPH list (downloaded once above)
        ca_hosp_source_id = _ensure_source(
            type("S", (), {"name": CA_HOSPICE_SOURCE_NAME,
                           "url": LICENCE_LISTS["CA"]["page_url"] + "#hospice",
                           "source_type": "con"})(),
            conn
        )
        for deal in ca_hospice_deals(conn, lambda url: _article_exists(url, conn)):
            deal["source_id"] = ca_hosp_source_id
            new_articles.append(deal)

        # FL / NY hospices from the states' own lists (FL: AHCA locator export, NY: HFIS)
        for state, cfg in HOSPICE_LISTS.items():
            hosp_source_id = _ensure_source(
                type("S", (), {"name": cfg["source_name"], "url": cfg["page_url"], "source_type": "con"})(), conn)
            for deal in hospice_list_deals(state, conn, lambda url: _article_exists(url, conn)):
                deal["source_id"] = hosp_source_id
                new_articles.append(deal)

        # Home health, hospice and outpatient rehab licence lists: FL (AHCA
        # locator, 2026-12-10), CA / NY / WI (2026-12-11)
        for key, cfg in PAC_LISTS.items():
            pac_source_id = _ensure_source(
                type("S", (), {"name": cfg["source_name"], "url": cfg["page_url"], "source_type": "con"})(), conn)
            for deal in pac_list_deals(key, conn, lambda url: _article_exists(url, conn)):
                deal["source_id"] = pac_source_id
                new_articles.append(deal)

        # FL / MO assisted living from the same state lists (MO's CSV is
        # cached from the nursing home read above)
        for state, cfg in AL_LISTS.items():
            if cfg.get("file_only"):
                continue  # TX: ingested from the person's saved file (scripts/licence_browser.py)
            al_source_id = _ensure_source(
                type("S", (), {"name": cfg["source_name"], "url": cfg["page_url"], "source_type": "con"})(),
                conn
            )
            for deal in al_licence_deals(state, conn, lambda url: _article_exists(url, conn)):
                deal["source_id"] = al_source_id
                new_articles.append(deal)

        # Tennessee HFC: nursing home CHOWs on the monthly agenda (real Chrome:
        # tn.gov answers only a browser). The window is visible, so it opens at
        # most every TN_EVERY_DAYS (person's rule 2026-11-16: biweekly, not
        # every run); the agenda lookback covers the months in between.
        with conn.cursor() as cur:
            cur.execute("SELECT last_fetched_at FROM sources WHERE url = %s", (CON_TN_INDEX_URL,))
            row = cur.fetchone()
        tn_last = row[0] if row else None
        # calendar days: read on 11-16 -> due all day on 11-30, not from the same hour
        tn_due = tn_last is None or (datetime.now().date() - tn_last.astimezone().date()).days >= TN_EVERY_DAYS
        if not tn_due:
            logger.info(f"TN CON agendas: last read {tn_last:%Y-%m-%d}, next after {TN_EVERY_DAYS} days; skipped")
        else:
            con_tn_source_id = _ensure_source(
                type("S", (), {"name": CON_TN_SOURCE_NAME,
                               "url": CON_TN_INDEX_URL,
                               "source_type": "con"})(),
                conn
            )
            with conn.cursor() as cur:
                cur.execute("SELECT provider_name, provider_city, ccn FROM cms_facilities WHERE provider_state = 'TN'")
                tn_homes = [row for row in cur.fetchall() if row[0]]
            try:
                tn_deals = fetch_con_tn_deals(lambda url: _article_exists(url, conn), tn_homes)
            except Exception as e:
                logger.error(f"TN CON agendas failed: {e}")
                health.source_failed("TN CON agendas", str(e))
                tn_deals = []
                with conn.cursor() as cur:    # not read: try again next run, not in two weeks
                    cur.execute("UPDATE sources SET last_fetched_at = %s WHERE url = %s", (tn_last, CON_TN_INDEX_URL))
                conn.commit()
            for deal in tn_deals:
                deal["source_id"] = con_tn_source_id
                new_articles.append(deal)

        con_mi_source_id = _ensure_source(
            type("S", (), {"name": CON_MI_SOURCE_NAME,
                           "url": CON_MI_INDEX_URL,
                           "source_type": "con"})(),
            conn
        )
        with conn.cursor() as cur:
            cur.execute("SELECT DISTINCT upper(provider_city) FROM cms_facilities WHERE provider_state = 'MI'")
            mi_cities = {row[0] for row in cur.fetchall() if row[0]}
        for deal in fetch_con_mi_deals(lambda url: _article_exists(url, conn), mi_cities):
            deal["source_id"] = con_mi_source_id
            new_articles.append(deal)

        con_ms_source_id = _ensure_source(
            type("S", (), {"name": CON_MS_SOURCE_NAME,
                           "url": CON_MS_INDEX_URL,
                           "source_type": "con"})(),
            conn
        )
        # Weekly items drop off 30 days after completion: backfill the whole
        # recency window once, then only the latest weeks
        with conn.cursor() as cur:
            cur.execute("SELECT EXISTS (SELECT 1 FROM articles WHERE source_id = %s)", (con_ms_source_id,))
            ms_backfill = not cur.fetchone()[0]
        for deal in fetch_con_ms_deals(lambda url: _article_exists(url, conn), backfill=ms_backfill):
            deal["source_id"] = con_ms_source_id
            new_articles.append(deal)

        con_nc_source_id = _ensure_source(
            type("S", (), {"name": CON_NC_SOURCE_NAME,
                           "url": CON_NC_INDEX_URL,
                           "source_type": "con"})(),
            conn
        )
        with conn.cursor() as cur:
            cur.execute("SELECT provider_name FROM cms_facilities WHERE provider_state = 'NC'")
            nc_cms_names = [row[0] for row in cur.fetchall() if row[0]]
        for deal in fetch_con_nc_deals(lambda url: _article_exists(url, conn), nc_cms_names):
            deal["source_id"] = con_nc_source_id
            new_articles.append(deal)

        # WA hospice / rehab hospital sales (CN exemption requests); WA nursing
        # homes come from the licence-number diff
        con_wa_source_id = _ensure_source(
            type("S", (), {"name": CON_WA_SOURCE_NAME,
                           "url": CON_WA_INDEX_URL,
                           "source_type": "con"})(),
            conn
        )
        for deal in fetch_con_wa_deals(lambda url: _article_exists(url, conn)):
            deal["source_id"] = con_wa_source_id
            new_articles.append(deal)

        con_md_source_id = _ensure_source(
            type("S", (), {"name": CON_MD_SOURCE_NAME,
                           "url": CON_MD_INDEX_URL,
                           "source_type": "con"})(),
            conn
        )
        for art in fetch_con_md_cases(lambda url: _article_exists(url, conn)):
            art["source_id"] = con_md_source_id
            new_articles.append(art)

        con_nj_source_id = _ensure_source(
            type("S", (), {"name": CON_NJ_SOURCE_NAME,
                           "url": CON_NJ_OPERATOR_URL,
                           "source_type": "con"})(),
            conn
        )
        for art in fetch_con_nj(lambda url: _article_exists(url, conn)):
            art["source_id"] = con_nj_source_id
            new_articles.append(art)

        # NY PHHPC nursing home establishments: committee agenda exhibits,
        # 2-4 weeks before the Full Council vote. Scanned agenda PDFs are
        # stored as skipped so they aren't downloaded again
        if ENABLE_CON_NY:
            con_ny_source_id = _ensure_source(
                type("S", (), {"name": CON_NY_SOURCE_NAME,
                               "url": CON_NY_INDEX_URL,
                               "source_type": "con"})(),
                conn
            )
            with conn.cursor() as cur:
                cur.execute("SELECT url FROM articles WHERE source_id = %s", (con_ny_source_id,))
                ny_known = {n for (url,) in cur.fetchall() if (n := _con_ny_project(url))}
            ny_projects, ny_scanned = fetch_con_ny_projects(lambda url: _article_exists(url, conn), ny_known)
            for art in ny_scanned:
                art["source_id"] = con_ny_source_id
                _mark_extraction_error(_store_article(art, conn), art["skip_reason"], conn)
            conn.commit()
            for art in ny_projects:
                art["source_id"] = con_ny_source_id
                new_articles.append(art)

        # NY DOH CON applications (open data): nursing home ownership changes
        # from the day DOH receives them, months before the PHHPC agenda
        con_ny_apps_source_id = _ensure_source(
            type("S", (), {"name": CON_NY_APPS_SOURCE_NAME,
                           "url": CON_NY_APPS_INDEX_URL,
                           "source_type": "con"})(),
            conn
        )
        with conn.cursor() as cur:
            cur.execute("""SELECT a.url FROM articles a JOIN sources s ON s.id = a.source_id
                           WHERE s.name = %s""", (CON_NY_SOURCE_NAME,))
            phhpc_projects = {n for (url,) in cur.fetchall() if (n := _con_ny_project(url))}
            cur.execute("""SELECT provider_name, provider_address, provider_city, ccn
                           FROM cms_facilities WHERE provider_state = 'NY'""")
            ny_homes = cur.fetchall()
        for deal in fetch_con_ny_app_deals(lambda url: _article_exists(url, conn), phhpc_projects, ny_homes):
            deal["source_id"] = con_ny_apps_source_id
            new_articles.append(deal)

    # Gmail alerts — Google Alert emails sent to dedicated inbox
    try:
        gmail_source_url = "gmail://googlealerts-noreply@google.com"
        with conn.cursor() as cur:
            cur.execute("SELECT last_fetched_at FROM sources WHERE url = %s", (gmail_source_url,))
            row = cur.fetchone()
        # Widen the lookback to cover any gap since the last run (e.g. cron
        # missed a day) — capped so a long-dead pipeline doesn't pull an
        # unbounded backlog in one shot. Explicit --gmail-days-back always wins
        # (e.g. for manual backfill when the tracked timestamp itself is stale).
        if gmail_days_back is not None:
            effective_days_back = gmail_days_back
        else:
            effective_days_back = 2
            if row and row[0]:
                days_since_last_fetch = (datetime.now(timezone.utc) - row[0]).days + 1
                effective_days_back = max(2, min(days_since_last_fetch, 30))
        if effective_days_back > 2:
            logger.info(f"Gmail alerts: widening lookback to {effective_days_back} days")

        gmail_source_id = _ensure_source(
            type("S", (), {"name": "Google Alerts (Gmail)",
                           "url": gmail_source_url,
                           "source_type": "rss"})(),
            conn
        )
        alert_articles = fetch_alert_articles(days_back=effective_days_back)
        for art in alert_articles:
            if not _article_exists(art["url"], conn):
                art["source_id"] = gmail_source_id
                new_articles.append(art)
        logger.info(f"Gmail alerts: {len(alert_articles)} articles found")
    except Exception as e:
        logger.warning(f"Gmail alerts skipped: {e}")
        health.source_failed("Gmail alerts", e)

    if gmail_only:
        logger.info("RSS/EDGAR/CHOW/UCC skipped (--gmail-only)")
        return new_articles

    # UCC-1 financing statements — state-level early acquisition signal,
    # runs as both confirmation of existing deals and a new source (see
    # process_article's ucc_filing branch for the routing logic)
    if skip_ucc:
        logger.info("UCC filing fetch skipped (--skip-ucc)")
        return new_articles
    return _discover_ucc(conn, new_articles, ucc_states)


UCC_RUNS_FILE = Path(__file__).resolve().parent / "data" / "ucc_runs.json"


def _record_ucc_run(states: set[str] | None) -> None:
    """Last day each state's UCC search ran (scripts/whats_next.py reads it;
    the shared "State UCC-1 Filings" source row can't say which state ran).
    A run without --ucc-states is recorded as "ALL"."""
    try:
        runs = json.loads(UCC_RUNS_FILE.read_text()) if UCC_RUNS_FILE.exists() else {}
        for st in sorted(states) if states else ["ALL"]:
            runs[st] = date.today().isoformat()
        UCC_RUNS_FILE.write_text(json.dumps(runs, indent=1, sort_keys=True) + "\n")
    except Exception as e:
        logger.warning(f"Couldn't record the UCC run dates: {e}")


def _discover_ucc(conn, new_articles: list[dict], ucc_states: list[str] = None, ucc_only: bool = False) -> list[dict]:
    try:
        ucc_source_id = ensure_ucc_source(conn)
        if ucc_only:
            # Release the sources-row lock before the long scrape so a
            # parallel --ucc-only run for another state isn't blocked on it
            conn.commit()
        wanted = {s.upper() for s in ucc_states} if ucc_states else None
        known_operator_names = _get_known_operator_names(conn)
        ky_names = _buyer_names(conn, "KY") if wanted is None or "KY" in wanted else None
        oh_names = _buyer_names(conn, "OH") if wanted is None or "OH" in wanted else None
        ny_names = _buyer_names(conn, "NY") if wanted is None or "NY" in wanted else None
        nj_names = _buyer_names(conn, "NJ") if wanted is None or "NJ" in wanted else None
        pa_lenders, pa_lender_offset, cms_hc_names = None, 0, None
        pa_names, pa_offset = None, 0
        if wanted is None or "PA" in wanted:
            pa_names, pa_offset = _rotate_names(
                conn, _buyer_names(conn, "PA") + _get_known_operator_names(conn, "PA"),
                PA_OFFSET_KEY, "PA")
            pa_lenders, pa_lender_offset = _rotate_names(conn, LENDER_TERMS, PA_LENDER_OFFSET_KEY, "PA lender",
                                                         keep_order=True)
            cms_hc_names = _cms_healthcare_names(conn)
        if cms_hc_names is None and (wanted is None or wanted & {"AR", "NM", "RI"}):
            cms_hc_names = _cms_healthcare_names(conn)  # AR/NM/RI lender search filter
        # AR/NM/RI lender terms start where the last run stopped (NM refuses
        # after ~20 requests; 2026-10-20)
        portal_terms, portal_offsets = {}, {}
        for code in ("AR", "NM", "RI"):
            if wanted is None or code in wanted:
                portal_terms[code], portal_offsets[code] = _rotate_names(
                    conn, LENDER_TERMS, PORTAL_LENDER_OFFSET_KEY.format(code.lower()), f"{code} lender", keep_order=True)
        id_names, id_offset, id_hc_names = None, 0, None
        if wanted is None or "ID" in wanted:
            id_names, id_offset = _rotate_names(conn, _get_id_search_names(conn), ID_OFFSET_KEY, "ID")
            id_hc_names = _cms_healthcare_names(conn, "ID")
        ca_names, ca_offset = None, 0
        if wanted is None or "CA" in wanted:
            ca_names, ca_offset = _rotate_ca_names(
                conn, _buyer_names(conn, "CA") + _get_known_operator_names(conn, "CA"))
        ny_individual_names = _get_cms_individual_owner_names(conn, "NY") if wanted is None or "NY" in wanted else None
        oh_individual_names = _get_cms_individual_owner_names(conn, "OH") if wanted is None or "OH" in wanted else None
        # KY individual-owner search: OFF. Tried 2026-10-12: all 306 filings it
        # found were consumer loans (Republic Finance, Deere, Sheffield,
        # farm credit) to people sharing a name with a KY owner or
        # administrator -- KY's search returns everyone with that name.
        # All dismissed. ky_playwright.py keeps the individual mode.
        ky_individual_names = None
        # FL: the registry's own daily data files, not a name search
        # (ucc/fl_download.py); runs here because it saves its last day read
        fl_filings = None
        if wanted is None or "FL" in wanted:
            from ucc.fl_download import fetch_new_days
            from ucc.lender_search import norm_name
            fl_names = _cms_healthcare_names(conn, "FL") | {
                norm_name(n) for n in _buyer_names(conn, "FL") + _get_known_operator_names(conn, "FL")}
            try:
                fl_filings = fetch_new_days(conn, fl_names)
            except Exception as e:
                logger.warning(f"FL UCC daily files failed: {e}")
                health.source_failed("UCC FL", e)
        ucc_articles = fetch_ucc_filings(
            known_operator_names=known_operator_names,
            ky_bulk_file_path=getattr(config, "ky_ucc_bulk_file_path", None),
            ky_search_names=ky_names or None,
            ky_individual_names=ky_individual_names or None,
            ny_search_names=ny_names or None,
            ny_individual_names=ny_individual_names or None,
            oh_search_names=oh_names or None,
            oh_individual_names=oh_individual_names or None,
            nj_search_names=nj_names or None,
            # A few dozen a run: CA throttles a session after ~55 searches
            # (2026-10-14); the saved offset carries the rest to later runs
            ca_search_names=ca_names[:CA_NAMES_PER_RUN] if ca_names else None,
            fl_filings=fl_filings,
            pa_search_names=pa_names or None,
            pa_lender_terms=pa_lenders,
            cms_healthcare_names=cms_hc_names,
            portal_lender_terms=portal_terms,
            id_search_names=id_names,
            id_healthcare_names=id_hc_names,
            states=ucc_states,
        )
        _record_ucc_run(wanted)
        if ca_names:
            _save_ca_offset(conn, ca_offset, len(ca_names))
        from ucc import lien_portal, ri, id as id_ucc
        if id_names and "ID" in id_ucc.LAST_SEARCHED:
            _save_offset(conn, ID_OFFSET_KEY, id_offset, id_ucc.LAST_SEARCHED["ID"], len(id_names), "ID")
        searched = {**lien_portal.LAST_SEARCHED, **ri.LAST_SEARCHED}
        for code, offset in portal_offsets.items():
            if code in searched:
                _save_offset(conn, PORTAL_LENDER_OFFSET_KEY.format(code.lower()), offset,
                             searched[code], len(portal_terms[code]), f"{code} lender")
        if pa_lenders:
            import scraper.ucc as ucc_step
            _save_offset(conn, PA_LENDER_OFFSET_KEY, pa_lender_offset,
                         ucc_step.LAST_PA_LENDER_SEARCHED, len(pa_lenders), "PA lender")
        if pa_names:
            import scraper.ucc as ucc_step
            _save_offset(conn, PA_OFFSET_KEY, pa_offset,
                         ucc_step.LAST_PA_DEBTOR_SEARCHED, len(pa_names), "PA")
        for art in ucc_articles:
            if not _article_exists(art["url"], conn):
                art["source_id"] = ucc_source_id
                new_articles.append(art)
        logger.info(f"UCC filings: {len(ucc_articles)} articles found")
    except Exception as e:
        logger.warning(f"UCC filing fetch skipped: {e}")
        health.source_failed("UCC", e)

    return new_articles


# ── Article processing ────────────────────────────────────────

def _fetch_and_extract(article: dict) -> tuple[dict, str | None, list[dict]]:
    """Fetch article text and call Claude. No DB operations — safe to run in a thread."""
    raw_text = article.get("raw_text")
    if not raw_text:
        health.attempted("Article text fetch")
        raw_text, headline = fetch_article(article["url"])
        if not raw_text:
            health.failed("Article text fetch", article["url"])
        # Google Alert titles are text fragments; the page has the headline
        if headline and looks_like_snippet(article.get("title"), article["url"]):
            article["title"] = headline
    if not raw_text:
        return article, None, []
    raw_text = free_copy.augment(article, raw_text)
    health.attempted("Claude extraction")
    try:
        deals = extract_deals(raw_text, article["url"], article.get("published_at"), title=article.get("title"))
    except Exception as e:
        logger.error(f"Extraction failed for {article['url']}: {e}")
        health.failed("Claude extraction", f"{article['url']}: {e}")
        return article, raw_text, []
    return article, raw_text, deals


async def _batch_fetch_extract(
    articles: list[dict],
    concurrency: int = 8,
) -> list[tuple[dict, str | None, list[dict]]]:
    """Fetch+extract multiple articles concurrently using a thread-pool semaphore.
    asyncio.to_thread keeps psycopg2 (not async-safe) out of threads; DB writes
    happen serially in the caller after this returns."""
    sem = asyncio.Semaphore(concurrency)

    async def _one(article: dict):
        async with sem:
            return await asyncio.to_thread(_fetch_and_extract, article)

    # Articles one at a time until one has reached Claude: that call writes
    # the cached instructions, and the rest, run together, read them. All at
    # once, every call wrote its own copy (2026-11-18 Gmail run: 5 writes,
    # 0 reads, $0.07 where uncached would have been $0.06)
    from pipeline import extractor as _ex
    first, calls = [], _ex.USAGE["calls"]
    while len(first) < len(articles) and _ex.USAGE["calls"] == calls:
        first.append(await _one(articles[len(first)]))
    return first + list(await asyncio.gather(*[_one(a) for a in articles[len(first):]]))


def _default_con_dates(article: dict, deals: list[dict]) -> list[dict]:
    """A CON filing that states no closing date is still dated by the filing
    itself; without this the site shows the day we ingested it instead."""
    if article.get("source_type") == "con" and article.get("published_at"):
        for d in deals:
            if not d.get("acquisition_date"):
                d["acquisition_date"] = str(article["published_at"])[:10]
    return deals


def _key_con_deals(article: dict, deals: list[dict]) -> list[dict]:
    """Key Claude-extracted CON deals on their filing, like pre-extracted ones.

    The generic hash is acquirer + state + month, so two filings by one buyer
    in the same month collided and the second was silently dropped (CA OHCA
    Sharon vs Alexandria Care Center, both BQ Operations, found 2026-10-06).
    """
    if article.get("source_type") == "con":
        for i, d in enumerate(deals):
            d.setdefault("_con_id", f"{article['url']}#{i}" if i else article["url"])
    return deals


def _merge_con_twin(deal: dict, conn):
    """A CON filing with the same buyer, state, closing date and size as a
    stored deal is the same portfolio transaction filed per facility
    (Summit Care -> BQ Operations: Alexandria and Sharon Care Centers, CA
    OHCA). idx_deals_semantic_dedup rejects it, so add its facilities to
    the stored deal instead of dropping them."""
    names = [n for n in (deal.get("facility_names") or []) if n]
    if not names:
        return
    # Merge into the largest stored copy: a batch filed per facility
    # (Philadelphia's five Joel Mayer Epstein homes, 2025-12-17) grows one
    # deal's count as each arrives, and growing a smaller copy could make it
    # identical to a bigger one -- which once crashed a whole run.
    with conn.cursor() as cur:
        cur.execute("SAVEPOINT con_twin")
        try:
            cur.execute("""
                UPDATE deals SET
                    facility_names = ARRAY(SELECT DISTINCT unnest(facility_names || %s::text[])),
                    facility_count = GREATEST(facility_count,
                        cardinality(ARRAY(SELECT DISTINCT unnest(facility_names || %s::text[])))),
                    updated_at = NOW()
                WHERE id = (
                    SELECT id FROM deals
                    WHERE acquiring_entity = %s AND states = %s AND acquisition_date = %s
                    ORDER BY facility_count DESC NULLS LAST LIMIT 1)
                RETURNING id
            """, (names, names, deal.get("acquiring_entity"), deal.get("states"),
                  deal.get("acquisition_date")))
            row = cur.fetchone()
            cur.execute("RELEASE SAVEPOINT con_twin")
        except psycopg2.errors.UniqueViolation as e:
            cur.execute("ROLLBACK TO SAVEPOINT con_twin")
            logger.warning(f"CON twin merge skipped for {names}: {e}")
            return
    if row:
        logger.info(f"CON filing merged into deal {row[0]}: + {names}")


def _store_article_result(article: dict, raw_text: str | None, deals: list[dict], conn) -> int:
    """DB-write half of the text-article path — called after async extraction."""
    article_id = _store_article(article, conn)
    if not raw_text:
        _mark_extraction_error(article_id, "No article text available", conn)
        return 0
    _update_article_text(article_id, raw_text, conn)
    free_copy.store(article_id, article, conn)
    if not deals:
        _mark_extraction_done(article_id, conn)
        return 0
    deals = deduplicate_batch(_key_con_deals(article, _default_con_dates(article, deals)))
    stored = 0
    for deal in deals:
        deal = normalize_deal(deal)
        hash_val = deal.get("dedup_hash") or make_dedup_hash(deal)
        if is_duplicate(hash_val, conn, deal):
            logger.debug(f"Skipping duplicate: {deal.get('acquiring_entity')}")
            continue
        try:
            with conn.cursor() as sp:
                sp.execute("SAVEPOINT before_deal")
            deal_id = _store_deal(deal, article_id, conn)
            # CON filings are already confirmed nursing-facility filings at the
            # source; the name-based AL/MC check would dismiss a mixed portfolio
            # over one "...Assisted Living" facility (Eagle Arc/Links, ME)
            if deal.get("_non_us_only"):
                logger.info(f"Auto-dismissing non-US deal: {deal.get('acquiring_entity')}")
                with conn.cursor() as sc:
                    sc.execute("UPDATE deals SET stage = 'dismissed' WHERE id = %s", (deal_id,))
            elif article.get("source_type") != "con" and is_out_of_scope(deal):
                logger.info(
                    f"Auto-dismissing out-of-scope PACE deal: "
                    f"{deal.get('acquiring_entity')} / {deal.get('operator_names')} "
                    f"/ {deal.get('facility_names')}"
                )
                with conn.cursor() as sc:
                    sc.execute("UPDATE deals SET stage = 'dismissed' WHERE id = %s", (deal_id,))
            else:
                _run_cms_matching(deal, deal_id, conn)
            stored += 1
        except Exception as e:
            if 'unique constraint' in str(e).lower() or 'uniqueviolation' in type(e).__name__:
                logger.debug(f"Semantic duplicate skipped: {deal.get('acquiring_entity')} {deal.get('states')}")
                with conn.cursor() as sp:
                    sp.execute("ROLLBACK TO SAVEPOINT before_deal")
                if article.get("source_type") == "con":
                    _merge_con_twin(deal, conn)
            else:
                raise
    _mark_extraction_done(article_id, conn)
    return stored


def process_article(article: dict, conn) -> int:
    article_id = _store_article(article, conn)

    # UCC-1 filings need routing (confirmation vs. new signal) instead of
    # the generic pre_extracted path below — a UCC-1 doesn't state an
    # acquirer/seller the way CHOW does, so it has to be matched against
    # existing deals first.
    if article.get("ucc_filing"):
        return _process_ucc_filing(article, article_id, conn)

    # CHOW deals are pre-extracted — skip Claude entirely
    if article.get("pre_extracted"):
        deal = {k: article[k] for k in [
            "acquiring_entity", "seller_entity", "operator_names",
            "facility_names", "states", "facility_count", "deal_value_m",
            "acquisition_date", "financing_amount_m", "lender", "rationale",
            "ccn", "ccns", "_con_id", "_cms_change_id",
        ] if k in article}
        deal["extraction_model"] = article.get("extraction_model", "chow_direct")
        deals = [deal]
        deals = deduplicate_batch(deals)
        stored = 0
        for d in deals:
            if d["extraction_model"] == "chow_direct" and _add_to_chow_deal(d, conn):
                _mark_extraction_done(article_id, conn)
                return 1
            hash_val = d.get("dedup_hash") or make_dedup_hash(d)
            if is_duplicate(hash_val, conn, d):
                continue
            # CON records can name a buyer (MI "... BY X OPCO LLC"), which
            # brings the semantic-dedup unique index into play; a collision
            # must skip this record, not abort the whole run
            with conn.cursor() as sp:
                sp.execute("SAVEPOINT before_deal")
            try:
                deal_id = _store_deal(d, article_id, conn)
            except psycopg2.errors.UniqueViolation:
                with conn.cursor() as sp:
                    sp.execute("ROLLBACK TO SAVEPOINT before_deal")
                logger.debug(f"Semantic duplicate skipped: {d.get('acquiring_entity')} {d.get('states')}")
                continue
            _run_cms_matching(d, deal_id, conn)
            stored += 1
        _mark_extraction_done(article_id, conn)
        return stored

    raw_text = article.get("raw_text")
    if not raw_text:
        health.attempted("Article text fetch")
        raw_text, headline = fetch_article(article["url"])
        if headline and looks_like_snippet(article.get("title"), article["url"]):
            with conn.cursor() as cur:
                cur.execute("UPDATE articles SET title = %s WHERE id = %s", (headline, article_id))
            article["title"] = headline
        if raw_text:
            _update_article_text(article_id, raw_text, conn)
        else:
            health.failed("Article text fetch", article["url"])

    if not raw_text:
        _mark_extraction_error(article_id, "No article text available", conn)
        return 0

    if free_copy.is_preview(raw_text, article["url"]):
        raw_text = free_copy.augment(article, raw_text)
        if article.get("free_copy_url"):
            _update_article_text(article_id, raw_text, conn)
            free_copy.store(article_id, article, conn)

    health.attempted("Claude extraction")
    try:
        deals = extract_deals(raw_text, article["url"], article.get("published_at"), title=article.get("title"))
    except Exception as e:
        logger.error(f"Extraction failed for {article['url']}: {e}")
        health.failed("Claude extraction", f"{article['url']}: {e}")
        _mark_extraction_error(article_id, str(e), conn)
        return 0

    if not deals:
        _mark_extraction_done(article_id, conn)
        return 0

    deals = deduplicate_batch(_key_con_deals(article, _default_con_dates(article, deals)))

    stored = 0
    for deal in deals:
        deal = normalize_deal(deal)
        hash_val = deal.get("dedup_hash") or make_dedup_hash(deal)
        if is_duplicate(hash_val, conn, deal):
            logger.debug(f"Skipping duplicate: {deal.get('acquiring_entity')}")
            continue
        try:
            with conn.cursor() as sp:
                sp.execute("SAVEPOINT before_deal")
            deal_id = _store_deal(deal, article_id, conn)
            # CON filings are already confirmed nursing-facility filings at the
            # source; the name-based AL/MC check would dismiss a mixed portfolio
            # over one "...Assisted Living" facility (Eagle Arc/Links, ME)
            if deal.get("_non_us_only"):
                logger.info(f"Auto-dismissing non-US deal: {deal.get('acquiring_entity')}")
                with conn.cursor() as sc:
                    sc.execute("UPDATE deals SET stage = 'dismissed' WHERE id = %s", (deal_id,))
            elif article.get("source_type") != "con" and is_out_of_scope(deal):
                logger.info(
                    f"Auto-dismissing out-of-scope PACE deal: "
                    f"{deal.get('acquiring_entity')} / {deal.get('operator_names')} "
                    f"/ {deal.get('facility_names')}"
                )
                with conn.cursor() as sc:
                    sc.execute("UPDATE deals SET stage = 'dismissed' WHERE id = %s", (deal_id,))
            else:
                _run_cms_matching(deal, deal_id, conn)
            stored += 1
        except Exception as e:
            if 'unique constraint' in str(e).lower() or 'uniqueviolation' in type(e).__name__:
                logger.debug(f"Semantic duplicate skipped: {deal.get('acquiring_entity')} {deal.get('states')}")
                with conn.cursor() as sp:
                    sp.execute("ROLLBACK TO SAVEPOINT before_deal")
                if article.get("source_type") == "con":
                    _merge_con_twin(deal, conn)
            else:
                raise

    _mark_extraction_done(article_id, conn)
    return stored


def _add_to_chow_deal(deal: dict, conn) -> bool:
    """CHOW has one row per facility, so a buyer taking over several homes
    the same day (TX/IN hospital districts: Sweeny 4, Pulaski 5, North Big
    Horn 6) is several rows with the same buyer, state and date. Those used
    to hit the semantic unique index and be dropped, leaving one deal that
    said "1 facility" (33 facilities lost by 2026-10-19). Add the row's
    facility to that deal instead. True if a deal took it."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT id FROM deals
            WHERE extraction_model = 'chow_direct' AND acquiring_entity = %s
              AND states = %s AND acquisition_date = %s AND merged_into IS NULL
            LIMIT 1
        """, (deal.get("acquiring_entity"), deal.get("states") or [], deal.get("acquisition_date")))
        row = cur.fetchone()
        if not row:
            return False
        deal_id = row[0]
        cur.execute("""
            SELECT DISTINCT ccn FROM cms_matches
            WHERE deal_id = %s AND match_method = 'chow_ccn_direct'
        """, (deal_id,))
        ccns = {r[0] for r in cur.fetchall()}
        if deal["ccn"] in ccns:
            return True
        ccns.add(deal["ccn"])
        _store_cms_matches(deal_id, _build_known_ccn_match({**deal, "ccns": sorted(ccns)}, conn), conn)
        cur.execute("UPDATE deals SET facility_count = %s, updated_at = now() WHERE id = %s",
                    (len(ccns), deal_id))
    logger.info(f"CHOW: added CCN {deal['ccn']} to {deal.get('acquiring_entity')!r} "
                f"{deal.get('acquisition_date')} -> {len(ccns)} facilities")
    return True


def _build_known_ccn_match(deal: dict, conn) -> list[dict]:
    """CHOW deals arrive with a CMS-verified CCN already known from the
    filing itself (CCN - BUYER column), and CMS Ownership-file changes
    with one per facility (ccns) — fuzzy-matching against
    cms_ownership_records would be an approximation of something we
    already have exactly, so build the match records directly instead."""
    ccns = deal.get("ccns") or [deal["ccn"]]
    method = "chow_ccn_direct" if deal.get("extraction_model") == "chow_direct" or not deal.get("ccns") else "cms_ownership_direct"
    with conn.cursor() as cur:
        cur.execute("SELECT ccn, provider_name, provider_state FROM cms_facilities WHERE ccn = ANY(%s)", (ccns,))
        facilities = {row[0]: row[1:] for row in cur.fetchall()}
    # Hospice / rehab hospital CCNs aren't in cms_facilities (nursing homes
    # only): the CMS card names each one (scraper/pac_owner_changes.py)
    for ccn, site in (deal.get("_ccn_names") or {}).items():
        facilities.setdefault(ccn, tuple(site))
    return [{
        "ccn":                  ccn,
        "provider_name":        facilities.get(ccn, (None, None))[0],
        "owner_name":           deal.get("acquiring_entity"),
        "owner_type":           None,
        "provider_state":       facilities.get(ccn, (None, None))[1] or (deal.get("states") or [None])[0],
        "ownership_start_date": deal.get("acquisition_date"),
        "match_score":          100,
        "match_method":         method,
        "matched_on_field":     "ccn",
    } for ccn in ccns]


# A CMS ownership record older than this before a state filing belongs to the
# owner who is selling, so it can't confirm the sale
CON_CONFIRM_LOOKBACK_DAYS = 30


def _con_confirming_matches(deal_id, matches: list[dict], conn) -> list[dict]:
    """
    For a deal from a state pre-closing filing, only CMS records that start
    around or after the filing can confirm it. Anything older is the seller
    (audit 2026-09-30: 7 of 28 "confirmed" CON deals rested only on pre-filing
    owner/staff records, e.g. Ridgeway AL matched a 2025-11 owner for a
    2026-03 filing). Other deals' matches pass through unchanged.
    """
    with conn.cursor() as cur:
        cur.execute("""
            SELECT a.published_at::date FROM deals d
            JOIN articles a ON a.id = d.article_id JOIN sources s ON s.id = a.source_id
            WHERE d.id = %s AND s.source_type = 'con'
        """, (deal_id,))
        row = cur.fetchone()
    if not row or not row[0]:
        return matches
    floor = row[0] - timedelta(days=CON_CONFIRM_LOOKBACK_DAYS)
    return [m for m in matches
            if m.get("ownership_start_date") and str(m["ownership_start_date"])[:10] >= floor.isoformat()]


def _run_cms_matching(deal: dict, deal_id, conn):
    if deal.get("ccn") or deal.get("ccns"):
        matches = _build_known_ccn_match(deal, conn)
    elif deal.get("extraction_model") == "court_rss":
        # a big owner's bankruptcy (Genesis: 180 homes) doesn't say which
        # homes are sold; name matching would link them all
        matches = []
    else:
        matches = match_deal(deal, conn)
        if deal.get("extraction_model") == "ucc_filing":
            matches = [m for m in matches if m["match_score"] >= config.ucc_min_match_score]
    matches = enrich_matches(matches, deal.get("states") or [], conn)
    matches = flag_policy_risks(matches)
    stage, confidence = determine_stage(_con_confirming_matches(deal_id, matches, conn))
    if deal.get("extraction_model") == "nppes_npi" and stage == "confirmed":
        # the home is known, but the NPI is a sign of a change CMS hasn't
        # recorded yet: keep rechecking it (2026-12-18)
        stage = "detected"

    if matches:
        _store_cms_matches(deal_id, matches, conn)

    recheck_after = None
    if stage in ("detected", "pending_cms"):
        from datetime import date
        recheck_after = date.today() + timedelta(days=config.recheck_interval_days)

    _update_deal_stage(deal_id, stage, confidence, recheck_after, conn)


# ── UCC filing routing ────────────────────────────────────────
# Confirms an existing deal OR seeds a new one, per the RE/PE lender
# scoping + "both confirmation and new source" decision from the 6/17
# meeting. See ucc/integrator.py for the matching logic itself.

def _get_known_operator_names(conn, state: str = None) -> list[str]:
    """Pull entity names (LLC, Inc, Corp etc.) from deals DB for UCC search.
    Skips personal names — Organization search won't find them anyway.
    state limits it to deals involving that state (CA, whose portal blocks
    sustained volume, can't afford the full national list).

    Only deals found by an ownership source count: a UCC deal's debtor fed
    back in made every run's search list grow from the last run's results
    (PA 359 -> 376 names in one day), and dismissed or news deals brought
    in hospitals and home health agencies (2026-10-06 audit)."""
    import re
    from ucc.lender_search import _NOT_NURSING_HOME
    entity_pattern = re.compile(
        r'\b(LLC|INC|CORP|LTD|LP|LLP|HOLDINGS|GROUP|CARE|HEALTH|MANAGEMENT|'
        r'ASSOCIATES|SERVICES|CENTER|PARTNERS|TRUST|ACQUISITION|OPERATING)\b',
        re.IGNORECASE
    )
    with conn.cursor() as cur:
        cur.execute("""
            SELECT DISTINCT name FROM (
                SELECT unnest(operator_names) AS name FROM deals
                WHERE operator_names IS NOT NULL AND (%(state)s IS NULL OR %(state)s = ANY(states))
                  AND extraction_model IS DISTINCT FROM 'ucc_filing' AND stage <> 'dismissed'
                UNION
                SELECT acquiring_entity AS name FROM deals
                WHERE acquiring_entity IS NOT NULL AND (%(state)s IS NULL OR %(state)s = ANY(states))
                  AND extraction_model IS DISTINCT FROM 'ucc_filing' AND stage <> 'dismissed'
            ) t
        """, {"state": state})
        all_names = [row[0] for row in cur.fetchall() if row[0]]
    # an NPI group card's buyer label ("X LLC and 7 related companies") isn't a
    # company name; its companies are in operator_names (2026-12-21)
    group_label = re.compile(r" and \d+ related compan(y|ies)$", re.IGNORECASE)
    return [n for n in all_names if entity_pattern.search(n) and not _NOT_NURSING_HOME.search(n.upper())
            and not group_label.search(n)]


def _buyer_names(conn, state: str) -> list[str]:
    """UCC debtor-search names for a state: CHOW buyers, and new licensees
    CHOW hasn't listed yet (scraper/licensee_names.py), which CHOW only
    publishes about a year after closing."""
    with conn.cursor() as cur:
        cur.execute("SAVEPOINT licensee_names")
    try:
        new = new_licensee_names(conn, state)
    except Exception as e:
        with conn.cursor() as cur:
            cur.execute("ROLLBACK TO SAVEPOINT licensee_names")
        logger.warning(f"New licensee names for {state} skipped: {e}")
        new = []
    chow = get_chow_operator_names(state)
    seen = {n.upper() for n in chow}
    return chow + [n for n in new if n.upper() not in seen]


CA_OFFSET_KEY = "ucc_ca_next_offset"
CA_NAMES_PER_RUN = 30
PA_LENDER_OFFSET_KEY = "ucc_pa_lender_next_offset"
PA_OFFSET_KEY = "ucc_pa_next_offset"
PORTAL_LENDER_OFFSET_KEY = "ucc_{}_lender_next_offset"  # AR, NM (ucc/lien_portal.py), RI (ucc/ri.py)
ID_OFFSET_KEY = "ucc_id_next_offset"


def _get_id_search_names(conn) -> list[str]:
    """Idaho has ~80 homes, so its debtor search can take more than CHOW
    buyers: those, Idaho deal names, and CMS organization owners with an
    ownership or control role (operators, landlords, holding companies),
    leaving out counties, hospital districts and trusts."""
    from ucc.id import NOT_A_HOME_OWNER
    with conn.cursor() as cur:
        cur.execute("""
            SELECT DISTINCT owner_name FROM cms_ownership_records
            WHERE provider_state = 'ID' AND owner_type = 'Organization' AND owner_role IN %s
        """, (_CMS_OWNERSHIP_RELEVANT_ROLES,))
        cms = [r[0] for r in cur.fetchall() if r[0]]
    names = _buyer_names(conn, "ID") + _get_known_operator_names(conn, "ID") + cms
    return [n for n in names if not NOT_A_HOME_OWNER.search(n)]


def _rotate_names(conn, names: list[str], key: str, label: str, keep_order: bool = False) -> tuple[list[str], int]:
    """Portals that block a run partway through (CA after ~160 names, PA's
    lender search after 14 lenders) start each run where the last one
    stopped: put the names in a stable order, then rotate to the offset
    saved under key in cms_load_checkpoints."""
    from cms.fetch_cms import _get_checkpoint
    if not keep_order:
        names = sorted({n.strip() for n in names if n and n.strip()}, key=str.upper)
    if not names:
        return names, 0
    offset = _get_checkpoint(conn, key) % len(names)
    logger.info(f"{label} UCC: {len(names)} names, starting at #{offset} ({names[offset]})")
    return names[offset:] + names[:offset], offset


def _save_offset(conn, key: str, offset: int, searched: int, total: int, label: str) -> None:
    from cms.fetch_cms import _save_checkpoint
    _save_checkpoint(conn, key, (offset + searched) % total)
    conn.commit()
    logger.info(f"{label} UCC: searched {searched} of {total}; next run starts at #{(offset + searched) % total}")


def _rotate_ca_names(conn, names: list[str]) -> tuple[list[str], int]:
    return _rotate_names(conn, names, CA_OFFSET_KEY, "CA")


def _save_ca_offset(conn, offset: int, total: int) -> None:
    from ucc import ca_playwright
    _save_offset(conn, CA_OFFSET_KEY, offset, ca_playwright.LAST_SEARCHED, total, "CA")


def _cms_healthcare_names(conn, state: str = None) -> set[str]:
    """Normalized CMS organization owner and facility names, used to tell
    nursing home debtors from everything else in lender-search results.
    state limits it to that state's facilities: matching a statewide feed
    (FL) against national names let "CRUSH IT LLP", an Iowa home's
    contractor, pull in a Florida equipment loan."""
    from ucc.lender_search import norm_name
    with conn.cursor() as cur:
        cur.execute("""
            SELECT owner_name FROM cms_ownership_records
            WHERE owner_type = 'Organization' AND (%(st)s IS NULL OR provider_state = %(st)s)
              -- lenders CMS lists with a security/mortgage interest (BANK OF
              -- AMERICA CORP) aren't nursing home entities
              AND owner_role NOT LIKE '%%SECURITY INTEREST%%' AND owner_role NOT LIKE '%%MORTGAGE INTEREST%%' 
            UNION SELECT provider_name FROM cms_facilities WHERE %(st)s IS NULL OR provider_state = %(st)s
        """, {"st": state})
        names = {norm_name(r[0]) for r in cur.fetchall() if r[0]}
    return names | _cms_hospice_names(state)


def _cms_hospice_names(state: str = None) -> set[str]:
    """Hospice legal / d.b.a. names and their company owners from the newest
    cached CMS hospice files (scraper/pac_owner_changes.py keeps them in
    data/cms_pac), so UCC searches keep hospice debtors too (2026-12-03)."""
    import csv, glob, re
    from ucc.lender_search import norm_name
    owners = sorted(glob.glob("data/cms_pac/Hospice_All_Owners_*.csv"))
    enrolls = sorted(glob.glob("data/cms_pac/Hospice_Enrollments_*.csv"))
    if not owners or not enrolls:
        return set()
    names, eids = set(), set()
    with open(enrolls[-1], encoding="latin-1", newline="") as f:
        for r in csv.DictReader(f):
            if state and r.get("ENROLLMENT STATE") != state:
                continue
            eids.add(r["ENROLLMENT ID"])
            names |= {r.get("ORGANIZATION NAME") or "", r.get("DOING BUSINESS AS NAME") or ""}
    with open(owners[-1], encoding="latin-1", newline="") as f:
        for r in csv.DictReader(f):
            if r["ENROLLMENT ID"] in eids and r.get("TYPE - OWNER") == "O" \
                    and r.get("FINANCIAL INSTITUTION - OWNER") != "Y":
                names.add(r.get("ORGANIZATION NAME - OWNER") or "")
    # a hospital or health system enrolled as a hospice under its own name
    # (UofL Health-Louisville) would pull in all its equipment loans: keep a
    # system-like name only when it says hospice (KY run 2026-12-03)
    system = re.compile(r"HOSPITAL|MEDICAL|UNIVERSITY|SYSTEM|\bHEALTH\b|\bCLINIC", re.I)
    return {norm_name(n) for n in names if n.strip() and (re.search(r"HOSPICE", n, re.I) or not system.search(n))}


# Ownership/control roles only — excludes weaker-signal roles (ADP of the
# SNF, W-2 managing employee, corporate director/officer, trustee) that are
# mostly long-tenured administrators rather than beneficial owners. Each
# name here becomes one full NY UCC portal search (~6-10s, own browser
# session per ucc/ny_playwright.py), so narrow this further if runtime
# becomes a problem — e.g. drop OPERATIONAL/MANAGERIAL CONTROL and
# MANAGING CONTROL - GOVERNING BODY to keep only equity-ownership roles.
_CMS_OWNERSHIP_RELEVANT_ROLES = (
    '5% OR GREATER DIRECT OWNERSHIP INTEREST',
    '5% OR GREATER INDIRECT OWNERSHIP INTEREST',
    'DIRECT OWNERSHIP INTEREST',
    'INDIRECT OWNERSHIP INTEREST',
    'GENERAL PARTNERSHIP INTEREST',
    'LIMITED PARTNERSHIP INTEREST',
    'OPERATIONAL/MANAGERIAL CONTROL',
    'MANAGING CONTROL - GOVERNING BODY',
)


def _get_cms_individual_owner_names(conn, state: str) -> list[str]:
    """Pull individual (non-org) CMS owner names for a state, restricted to
    ownership/control roles — the reviewer's methodology: match CMS owner names
    (including individuals, which CHOW/deals-derived names never capture)
    against the UCC filing index."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT DISTINCT owner_name FROM cms_ownership_records
            WHERE provider_state = %s
              AND owner_type = 'Individual'
              AND owner_role = ANY(%s)
        """, (state, list(_CMS_OWNERSHIP_RELEVANT_ROLES)))
        return [row[0] for row in cur.fetchall() if row[0]]


def _fetch_existing_deals_for_ucc_matching(conn, states: list[str] = None) -> list[ExistingDeal]:
    """states scopes the query to just deals overlapping those states --
    important beyond correctness: this runs once per filing (called from
    _process_ucc_filing), so an unscoped --ucc-states NY run was
    re-fetching and reconstructing every deal in the entire table
    (1300+, all states) for every single NY filing processed."""
    with conn.cursor() as cur:
        if states:
            cur.execute("""
                SELECT id, operator_names, facility_names, acquisition_date, lender, states
                FROM deals
                WHERE states && %s
            """, ([s.upper() for s in states],))
        else:
            cur.execute("""
                SELECT id, operator_names, facility_names, acquisition_date, lender, states
                FROM deals
            """)
        return [
            ExistingDeal(
                id=row[0], operator_names=row[1] or [], facility_names=row[2] or [],
                acquisition_date=row[3], lender=row[4], states=row[5] or [],
            )
            for row in cur.fetchall()
        ]


_CMS_NAMES_BY_STATE: dict = {}


def _ucc_debtor_qualifies(filing, classification, conn) -> bool:
    """A filing from an unrecognized lender or a generic bank becomes a new
    deal only if its debtor looks like a nursing home: a CMS owner or
    facility name in that state, or nursing words in the name -- the test
    the lender search already uses. The classifier keeps unknown lenders
    "for review", which let any filing a name search returned through
    (CARPINTERIA FRUIT COMPANY, KEYSTONECARE HOME HEALTH; 2026-10-06 audit).
    Recognized healthcare/RE/PE lenders, and the nursing home lenders the
    lender search uses (CAPITAL FINANCE isn't in the classifier), don't
    need the check. NY's searches by CMS individual owners return people,
    which no name test can place, so CMS individual owners pass as before.
    So do the state's CHOW buyers and ownership-source deal names.
    Operating-company words count: these filings came from searching
    nursing home names, and opcos like "LEGACY NORTH ROYALTON OPERATING
    COMPANY" have no nursing word and no exact CMS name."""
    import re
    from ucc.lender_classifier import LenderCategory
    from ucc.lender_search import LENDER_TERMS, looks_like_nursing_home, norm_name
    if classification.category not in (LenderCategory.UNKNOWN, LenderCategory.BANK_GENERAL):
        return True
    lender = (filing.secured_party_name or "").upper()
    if any(lender.startswith(t) for t in LENDER_TERMS):
        return True
    debtor = filing.debtor_name or ""
    if re.search(r"\b(OPERATING|OPERATIONS|OPERATOR|OPCO|PROPCO|HOLDCO)\b", debtor.upper()):
        return True
    st = filing.state
    if st not in _CMS_NAMES_BY_STATE:
        # CMS lists people as "LAST, FIRST"; NY's portal returns "FIRST LAST"
        # and may add a middle initial ("ROBERT W HURLBUT"): match first + last
        people = {_first_last(" ".join(reversed([p.strip() for p in n.split(",", 1)])))
                  for n in _get_cms_individual_owner_names(conn, st)} if st in INDIVIDUAL_UCC_STATES else set()
        # Plus the state's CHOW buyers and ownership-source deal names (the
        # cleaned search list): EMBASSY PARK AVENUE, COMPLETE CARE AT HOLIDAY
        known = {norm_name(n) for n in _buyer_names(conn, st) + _get_known_operator_names(conn, st)}
        _CMS_NAMES_BY_STATE[st] = _cms_healthcare_names(conn, st) | people | known
    return (looks_like_nursing_home(debtor, _CMS_NAMES_BY_STATE[st])
            or _first_last(debtor) in _CMS_NAMES_BY_STATE[st])


def _first_last(name: str) -> str:
    from ucc.lender_search import norm_name
    parts = norm_name(name).split()
    return f"{parts[0]} {parts[-1]}" if len(parts) >= 2 else " ".join(parts)


def _process_ucc_filing(article: dict, article_id, conn) -> int:
    filing = article["_ucc_filing_obj"]
    classification = article["_ucc_classification"]

    # Audit log of every filing seen, regardless of relevance/routing outcome
    # below -- also the only place detail_url (real per-filing deep links,
    # currently NY only) gets persisted. save_ucc_filings previously existed
    # but was never actually called anywhere in the live pipeline.
    try:
        save_ucc_filings([filing], conn)
    except Exception as e:
        logger.warning(f"save_ucc_filings failed for {filing.state}/{filing.filing_number}: {e}")
        health.failed("UCC filing save", f"{filing.state}/{filing.filing_number}: {e}")

    if not classification.is_acquisition_relevant:
        logger.debug(
            f"UCC filing excluded (not RE/PE relevant): "
            f"{filing.secured_party_name} [{classification.category.value}]"
        )
        _mark_extraction_done(article_id, conn)
        return 0

    existing_deals = _fetch_existing_deals_for_ucc_matching(conn, states=[filing.state])
    result = route_filing(filing, existing_deals)

    if result.decision == RoutingDecision.CONFIRMATION:
        with conn.cursor() as cur:
            cur.execute("SELECT acquiring_entity FROM deals WHERE id = %s", (result.matched_deal_id,))
            row = cur.fetchone()
            cur.execute("""
                UPDATE deals
                SET ucc_confirmed = true,
                    lender = COALESCE(lender, %s)
                WHERE id = %s
            """, (backfill_lender(filing.secured_party_name, row[0] if row else None), result.matched_deal_id))
        logger.info(
            f"UCC confirmation: filing {filing.filing_number} ({filing.state}) "
            f"-> deal {result.matched_deal_id} (match score {result.match_score})"
        )
        _mark_extraction_done(article_id, conn)
        return 0

    if result.decision == RoutingDecision.NEW_SIGNAL:
        # NJ's non-certified search never returns a secured-party name (a
        # paid per-filing lookup would be needed) -- that's a known,
        # permanent source gap, not a sign the filing itself is
        # untrustworthy, so it's let through here unlike every other state
        # (where an empty secured-party name usually means a scraper
        # glitch worth staying cautious about). Its lender field below
        # gets an explicit placeholder instead of staying blank so a
        # viewer can tell at a glance that lender verification wasn't
        # possible for this deal, not just silently omitted.
        if not _ucc_debtor_qualifies(filing, classification, conn):
            logger.debug(
                f"UCC new-signal skipped: unrecognized lender and non-nursing-home debtor "
                f"{filing.debtor_name!r} (filing {filing.filing_number}, {filing.state})"
            )
            _mark_extraction_done(article_id, conn)
            return 0

        if not filing.secured_party_name and filing.state != "NJ":
            logger.debug(
                f"UCC new-signal skipped: no secured party "
                f"(filing {filing.filing_number}, {filing.state})"
            )
            _mark_extraction_done(article_id, conn)
            return 0

        deal = {
            "acquiring_entity": None,
            "seller_entity": None,
            "operator_names": [filing.debtor_name],
            "facility_names": (
                [f.strip() for f in filing.collateral_description.split("|") if f.strip()]
                if filing.collateral_description
                else [filing.debtor_name]
            ),
            "states": [filing.state],
            "facility_count": None,
            "deal_value_m": None,
            "acquisition_date": filing.filing_date.isoformat() if filing.filing_date else None,
            "financing_amount_m": None,  # UCC-1s don't reliably disclose amount
            "lender": filing.secured_party_name or (
                "Not available — NJ UCC search doesn't return lender names"
                if filing.state == "NJ" else None
            ),
            "extraction_model": "ucc_filing",
            "_ucc_filing_number": filing.filing_number,
        }
        # Same pattern as the CHOW pre_extracted path — deduplicate_batch
        # populates dedup_hash on the dict, _store_deal reads it from there
        deals = deduplicate_batch([deal])
        if not deals:
            _mark_extraction_done(article_id, conn)
            return 0
        deal = deals[0]

        hash_val = deal.get("dedup_hash") or make_dedup_hash(deal)
        if is_duplicate(hash_val, conn, deal):
            logger.debug(f"UCC new-signal skipped as duplicate: {filing.debtor_name}")
            _mark_extraction_done(article_id, conn)
            return 0

        try:
            with conn.cursor() as sp:
                sp.execute("SAVEPOINT before_ucc_deal")
            deal_id = _store_deal(deal, article_id, conn)
            _run_cms_matching(deal, deal_id, conn)
            _mark_extraction_done(article_id, conn)
            return 1
        except Exception as e:
            if 'unique constraint' in str(e).lower() or 'uniqueviolation' in type(e).__name__:
                logger.debug(f"UCC new-signal semantic duplicate skipped: {filing.debtor_name}")
                with conn.cursor() as sp:
                    sp.execute("ROLLBACK TO SAVEPOINT before_ucc_deal")
                _mark_extraction_done(article_id, conn)
                return 0
            raise

    # Shouldn't reach here (EXCLUDED already handled above), but fail safe
    _mark_extraction_done(article_id, conn)
    return 0


def recheck_pending(conn) -> int:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT id, acquiring_entity, seller_entity, operator_names,
                   facility_names, states, facility_count, deal_value_m,
                   acquisition_date, recheck_count, extraction_model
            FROM deals
            WHERE stage IN ('detected', 'pending_cms')
              AND (recheck_after IS NULL OR recheck_after <= CURRENT_DATE)
              AND recheck_count < %s
        """, (config.recheck_max_attempts,))
        cols = [d[0] for d in cur.description]
        pending = [dict(zip(cols, row)) for row in cur.fetchall()]

    count = 0
    for deal in pending:
        deal_id = deal.pop("id")
        recheck_count = deal.pop("recheck_count")
        _run_cms_matching(deal, deal_id, conn)
        _increment_recheck_count(deal_id, recheck_count + 1, conn)
        count += 1

    return count


# ── Database helpers ──────────────────────────────────────────

def ensure_ucc_source(conn) -> str:
    """The single `sources` row every UCC-1 article hangs off. Shared with
    scripts/ingest_manual_ucc.py -- an article without it has a NULL
    source_type, so the frontend shows it as "News" and export_deals.py
    can't turn its ucc:// URL into a real link."""
    return _ensure_source(
        type("S", (), {"name": "State UCC-1 Filings",
                       "url": "ucc://multi-state",
                       "source_type": "ucc"})(),
        conn
    )


def _sync_inactive_sources(conn):
    """Mirror active=False from the registry into the sources table.

    _ensure_source only runs for active sources, so a source switched off in
    scraper/sources.py otherwise stays active=True in the DB forever
    (Provider Magazine and Modern Healthcare, found 2026-10-06).
    """
    inactive = [s.url for s in ALL_SOURCES if not s.active]
    if not inactive:
        return
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE sources SET active = FALSE WHERE url = ANY(%s) AND active",
            (inactive,),
        )
    conn.commit()


def _ensure_source(source, conn) -> str:
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO sources (name, url, source_type, last_fetched_at)
            VALUES (%s, %s, %s, NOW())
            ON CONFLICT (url) DO UPDATE SET last_fetched_at = NOW()
            RETURNING id
        """, (source.name, source.url, source.source_type))
        return cur.fetchone()[0]


def _article_exists(url: str, conn) -> bool:
    if url in EXCLUDED_URLS:
        return True
    domain = urlparse(url).netloc.lower().removeprefix("www.")
    if domain in EXCLUDED_DOMAINS:
        return True
    if any(pattern in url for pattern in EXCLUDED_PATTERNS):
        return True
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM articles WHERE url = %s", (url,))
        return cur.fetchone() is not None


def _store_article(article: dict, conn) -> str:
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO articles (source_id, url, title, published_at, raw_text)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (url) DO NOTHING
            RETURNING id
        """, (
            article.get("source_id"),
            article["url"],
            article.get("title"),
            article.get("published_at"),
            article.get("raw_text"),
        ))
        row = cur.fetchone()
        return row[0] if row else _get_article_id(article["url"], conn)


def _get_article_id(url: str, conn) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM articles WHERE url = %s", (url,))
        return cur.fetchone()[0]


def _update_article_text(article_id, text: str, conn):
    with conn.cursor() as cur:
        cur.execute("UPDATE articles SET raw_text = %s WHERE id = %s", (text, article_id))


def _mark_extraction_done(article_id, conn):
    with conn.cursor() as cur:
        cur.execute("UPDATE articles SET extraction_done = TRUE WHERE id = %s", (article_id,))


_OBITUARY = re.compile(r"\bobituar(y|ies)\b|legacy\.com/|/obituaries?/|/tributes?/|funeral home", re.I)


def one_per_url(articles: list[dict]) -> list[dict]:
    """A story in both a feed and a Google Alert email was read by Claude twice
    in one run, since neither copy was in the DB yet, and two reads worded
    differently became two cards (181-bed PA CCRC, 2026-12-30). Keeps the first:
    feeds come before Gmail and carry the real headline."""
    first = {}
    for a in articles:
        first.setdefault(a["url"], a)
    return list(first.values())


def is_obituary(article: dict) -> bool:
    """A death notice: by its title or URL (an article about a home's
    closing can mention a funeral home in its text, so the text isn't read)."""
    return bool(_OBITUARY.search(article.get("title") or "") or _OBITUARY.search(article.get("url") or ""))


def _mark_extraction_error(article_id, error: str, conn):
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE articles SET extraction_done = TRUE, extraction_error = %s WHERE id = %s",
            (error, article_id)
        )


def _store_deal(deal: dict, article_id, conn) -> str:
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO deals (
                article_id, acquiring_entity, seller_entity, operator_names,
                facility_names, states, facility_count, deal_value_m,
                acquisition_date, financing_amount_m, lender,
                dedup_hash, extraction_model, summary,
                field_quotes, second_read, ungrounded
            ) VALUES (
                %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s
            ) RETURNING id
        """, (
            article_id,
            deal.get("acquiring_entity"),
            deal.get("seller_entity"),
            deal.get("operator_names") or [],
            deal.get("facility_names") or [],
            deal.get("states") or [],
            deal.get("facility_count"),
            deal.get("deal_value_m"),
            deal.get("acquisition_date"),
            deal.get("financing_amount_m"),
            deal.get("lender"),
            deal.get("dedup_hash"),
            deal.get("extraction_model"),
            # Claude's per-deal rationale, or a state filing's own summary
            deal.get("summary") or deal.get("rationale"),
            # News: the sentence each field came from, the second read's
            # disagreements, what grounding removed (shown when approving)
            # "_unquoted": fields filled without a quote, flagged for approval
            json.dumps({**deal["quotes"], **({"_unquoted": deal["unquoted"]} if deal.get("unquoted") else {})})
            if deal.get("quotes") is not None else None,
            json.dumps(deal["second_read"]) if deal.get("second_read") is not None else None,
            deal.get("ungrounded"),
        ))
        deal_id = cur.fetchone()[0]
    return find_and_resolve_fuzzy_duplicate(
        deal_id, conn, ccns=deal.get("ccns") or [deal.get("ccn")])


def _store_cms_matches(deal_id, matches: list[dict], conn):
    with conn.cursor() as cur:
        # keep scripts/enrich_ucc_facility_names.py's rows: a recheck
        # doesn't reproduce them, and enrichment won't redo a deal whose
        # facility name it already set. Also keep links a person approved
        # (scripts/approve_link.py) or the agent verified: the recheck had
        # been wiping them (2 of 19 approved 2026-10-28 gone by 11-02)
        cur.execute("""
            DELETE FROM cms_matches WHERE deal_id = %s AND match_method NOT LIKE 'ucc_debtor%%'
              AND match_method <> 'manual_reviewed' AND match_method NOT LIKE 'agent\\_%%'
        """, (deal_id,))
        # CMS lists one person once per role (officer, director, managing
        # employee...), and this table doesn't keep the role, so those rows
        # come out identical: keep one of each (17,351 copies on 2026-10-13)
        rows = {}
        for m in matches:
            row = (deal_id, m["ccn"], m["provider_name"], m["owner_name"],
                   m["owner_type"], m["provider_state"], m.get("ownership_start_date"),
                   m["match_score"], m["match_method"], m["matched_on_field"])
            rows.setdefault(row, None)
        if not rows:
            return
        psycopg2.extras.execute_values(cur, """
            INSERT INTO cms_matches
                (deal_id, ccn, provider_name, owner_name, owner_type,
                 provider_state, ownership_start_date, match_score,
                 match_method, matched_on_field)
            VALUES %s
        """, list(rows))


def _update_deal_stage(deal_id, stage: str, confidence, recheck_after, conn):
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE deals SET stage = %s, confidence = %s, recheck_after = %s
            WHERE id = %s
        """, (stage, confidence, recheck_after, deal_id))


def _increment_recheck_count(deal_id, new_count: int, conn):
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE deals SET recheck_count = %s WHERE id = %s",
            (new_count, deal_id)
        )


# ── Entry point ───────────────────────────────────────────────

if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _handle_shutdown)
    signal.signal(signal.SIGINT, _handle_shutdown)

    args = parse_args()

    if args.test_article:
        run_test_article(args.test_article)
    else:
        run(
            dry_run=args.dry_run,
            max_articles=args.max_articles,
            no_alerts=args.no_alerts,
            skip_ucc=args.skip_ucc,
            gmail_days_back=args.gmail_days_back,
            gmail_only=args.gmail_only,
            ucc_states=[s.strip() for s in args.ucc_states.split(",") if s.strip()] if args.ucc_states else None,
            ucc_only=args.ucc_only,
        )
        # non-zero when a source or step failed -- data that did succeed is
        # already committed; see pipeline/run_health.py
        sys.exit(health.report())

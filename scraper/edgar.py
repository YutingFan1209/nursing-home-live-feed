"""
SEC EDGAR full-text search scraper.
Uses EDGAR's EFTS (full-text search) API to find 8-K filings
mentioning nursing home acquisitions.

Two strategies:
1. Search by known REIT/operator entity names — catches their filings early
2. Broad keyword search — catches any company mentioning SNF acquisitions

The EFTS API is more reliable than the old RSS feed approach
and doesn't require pre-registering tickers.

API docs: https://efts.sec.gov/LATEST/search-index
"""

import logging
import os
import time
from datetime import datetime, timezone, timedelta
from typing import Optional

import requests
from tenacity import retry, stop_after_attempt, wait_exponential

from config import get_config
from pipeline.run_health import health

logger = logging.getLogger(__name__)
config = get_config()

# SEC requires a descriptive User-Agent with contact info
_contact_email = os.environ.get("EDGAR_CONTACT_EMAIL", "research@yourorg.org")
EDGAR_HEADERS = {
    "User-Agent": f"NursingHomeAcquisitionTracker/1.0 (health policy research; {_contact_email})",
    "Accept-Encoding": "gzip, deflate",
}

# EDGAR full-text search endpoint
EFTS_URL = "https://efts.sec.gov/LATEST/search-index"

# EDGAR filing viewer base URL
EDGAR_FILING_BASE = "https://www.sec.gov/Archives/edgar"

# Known SNF REITs and large operators (reference only: not searched by name,
# see fetch_edgar_filings)
KNOWN_ENTITIES = [
    "Welltower",
    "Sabra Health Care",
    "CareTrust REIT",
    "Omega Healthcare",
    "National Health Investors",
    "LTC Properties",
    "Ensign Group",
    "Genesis Healthcare",
    "Brookdale Senior Living",
    "SavaSeniorCare",
    "ProMedica",
    "Kindred Healthcare",
    "Diversicare",
    "National HealthCare",
    "Communicare Health",
    "Trilogy Health",
    "Prestige Healthcare",
]

# 8-K full-text searches, one per care type in scope
CARE_SEARCHES = [
    ("skilled nursing", '"acquisition" "skilled nursing"'),
    ("hospice", '"acquisition" "hospice"'),
    ("inpatient rehab", '"acquisition" "inpatient rehabilitation"'),
    # 2026-12-10: home health, assisted living and outpatient rehab (U.S.
    # Physical Therapy reports its clinic purchases in 8-Ks)
    ("home health", '"acquisition" "home health"'),
    ("assisted living", '"acquisition" "assisted living"'),
    ("outpatient rehab", '"acquisition" "outpatient physical therapy"'),
]

# Keywords that indicate acquisition-related 8-K content
ACQUISITION_KEYWORDS = [
    "skilled nursing",
    "nursing facility",
    "nursing home",
    "SNF acquisition",
    "post-acute",
]


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=3, max=30),
    reraise=True,
)
def _search_efts(params: dict) -> dict:
    """Query EDGAR full-text search API."""
    time.sleep(config.request_delay)
    resp = requests.get(EFTS_URL, params=params, headers=EDGAR_HEADERS, timeout=config.request_timeout)
    resp.raise_for_status()
    return resp.json()


def fetch_edgar_filings() -> list[dict]:
    """
    Search EDGAR for recent 8-K filings mentioning SNF acquisitions.
    Returns list of article-like dicts for the pipeline.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=config.max_article_age_days)
    date_from = cutoff.strftime("%Y-%m-%d")
    date_to = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    filings = []
    seen_ids = set()

    # Strategy 1 — care-type keyword searches across all filers. This used
    # to loop over KNOWN_ENTITIES with an "entity" parameter, but EFTS
    # ignores "entity" (only "entityName" filters; found 2026-11-25), so each
    # loop ran the same all-company search. That breadth is what found
    # deals, so it stays, once per care type: hospice and inpatient rehab
    # added 2026-11-25 for the hospice/rehab scope.
    for label, q in CARE_SEARCHES:
        health.attempted("EDGAR search")
        try:
            results = _search_efts({
                "q": q,
                "dateRange": "custom",
                "startdt": date_from,
                "enddt": date_to,
                "forms": "8-K",
            })
            hits = results.get("hits", {}).get("hits", [])
            logger.info(f"EDGAR search '{label}': {len(hits)} hits")
            for hit in hits:
                filing = _parse_hit(hit)
                if filing and filing["url"] not in seen_ids:
                    seen_ids.add(filing["url"])
                    filings.append(filing)
        except Exception as e:
            logger.warning(f"EDGAR search failed for '{label}': {e}")
            health.failed("EDGAR search", f"{label}: {e}")
            continue

    # Strategy 2 — broad keyword search for any company
    health.attempted("EDGAR search")
    try:
        results = _search_efts({
            "q": '"nursing home acquisition" OR "skilled nursing facility acquisition" OR "SNF portfolio"',
            "dateRange": "custom",
            "startdt": date_from,
            "enddt": date_to,
            "forms": "8-K",
        })
        hits = results.get("hits", {}).get("hits", [])
        logger.info(f"EDGAR broad search: {len(hits)} hits")
        for hit in hits:
            filing = _parse_hit(hit)
            if filing and filing["url"] not in seen_ids:
                seen_ids.add(filing["url"])
                filings.append(filing)
    except Exception as e:
        logger.warning(f"EDGAR broad search failed: {e}")
        health.failed("EDGAR search", f"broad search: {e}")

    logger.info(f"EDGAR: found {len(filings)} unique relevant filings")
    return filings


def _parse_hit(hit: dict) -> Optional[dict]:
    """Convert an EFTS search hit into an article-like dict."""
    try:
        src = hit.get("_source", {})
        file_id = hit.get("_id", "")
        file_date = src.get("file_date", "")
        company_names = src.get("display_names", ["Unknown"])
        company = company_names[0] if company_names else "Unknown"

        if not file_id or not file_date:
            return None

        # Build filing URL from file_id
        # file_id format: "0001234567-26-000123:document.htm"
        accession = file_id.split(":")[0] if ":" in file_id else file_id
        accession_clean = accession.replace("-", "")
        cik = src.get("ciks", ["0000000000"])[0].lstrip("0") or "0"
        filing_url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession_clean}/{file_id.split(':')[-1]}"

        published_at = None
        if file_date:
            try:
                published_at = datetime.strptime(file_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            except ValueError:
                pass

        return {
            "url": filing_url,
            "title": f"[EDGAR 8-K] {company} — filed {file_date}",
            "published_at": published_at,
            "raw_text": None,   # fetched separately if needed
            "source_type": "edgar",
            "_accession": accession,
            "_cik": cik,
            "_file_date": file_date,
            "_company": company,
        }
    except Exception as e:
        logger.warning(f"Failed to parse EDGAR hit: {e}")
        return None


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=20),
    reraise=False,
)
def fetch_filing_text(url: str) -> Optional[str]:
    """Fetch the text of an EDGAR filing document."""
    try:
        time.sleep(config.request_delay)
        resp = requests.get(url, headers=EDGAR_HEADERS, timeout=config.request_timeout)
        resp.raise_for_status()
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(resp.text, "html.parser")
        # Remove boilerplate
        for tag in soup(["script", "style", "nav", "footer"]):
            tag.decompose()
        return soup.get_text(separator="\n", strip=True)[:config.article_max_chars]
    except Exception as e:
        logger.warning(f"Failed to fetch filing text from {url}: {e}")
        return None

"""
Quarterly and annual reports (10-Q, 10-K) of the nursing home REITs and
large operators.

8-Ks and the news miss sales a REIT only reports in its quarterly report:
on 2026-12-21 LTC Properties' Q2/Q3 10-Qs held 3 sales we had no card for
(13 TX homes run by HMG, a 99-bed OR home, 2 TN homes). Each news run reads
these companies' EDGAR filing lists (one small JSON each) and, for every
10-Q / 10-K filed in the last LOOKBACK_DAYS that isn't stored yet, keeps
only the sentences about buying, selling or re-leasing facilities. Those
sentences become one EDGAR article, extracted by Claude like any other
(a few thousand tokens per report, ~$0.10 a quarter), and its cards are
held for the person's approval like every EDGAR card.
"""
import html
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import requests

from pipeline.run_health import health
from scraper.edgar import EDGAR_HEADERS

logger = logging.getLogger(__name__)

# SEC CIKs (company_tickers.json, 2026-12-21)
COMPANIES = {
    "Omega Healthcare Investors": "0000888491",
    "Sabra Health Care REIT": "0001492298",
    "CareTrust REIT": "0001590717",
    "LTC Properties": "0000887905",
    "National Health Investors": "0000877860",
    "Welltower": "0000766704",
    "Ventas": "0000740260",
    "American Healthcare REIT": "0001632970",
    "Strawberry Fields REIT": "0001782430",
    "Ensign Group": "0001125376",
    "PACS Group": "0002001184",
    "National HealthCare Corp": "0001047335",
    "Brookdale Senior Living": "0001332349",
}
FORMS = {"10-Q", "10-K"}
LOOKBACK_DAYS = 120
MAX_CHARS = 15000   # deal sentences kept per report

_VERB = r"\b(acquired|acquire|acquisition of|purchased|purchase of|sold|sale of|disposed of|disposition of|transitioned|re-leased|entered into a (new )?(master )?lease)\b"
_CARE = r"(skilled nursing|SNFs?\b|nursing (homes?|facilit)|assisted living|ALFs?\b|memory care|senior housing|seniors housing|post-acute|facilit|propert)"
_SENTENCE = re.compile(r"[^.;]{0,400}" + _VERB + r"[^.;]{0,400}" + _CARE + r"[^.]{0,300}\.", re.I)


def _get(url: str) -> requests.Response:
    time.sleep(0.3)   # SEC asks for <10 requests a second
    r = requests.get(url, headers=EDGAR_HEADERS, timeout=120)
    r.raise_for_status()
    return r


def deal_sentences(doc_html: str) -> str:
    """The report's sentences about buying, selling or re-leasing
    facilities, in order, without repeats, cut at MAX_CHARS."""
    text = re.sub(r"<[^>]+>", " ", doc_html)
    text = re.sub(r"\s+", " ", html.unescape(text))
    out, seen, size = [], set(), 0
    for m in _SENTENCE.finditer(text):
        s = m.group(0).strip()
        if s in seen or not re.search(r"\d", s):   # a deal sentence has a count, date or amount
            continue
        seen.add(s)
        if size + len(s) > MAX_CHARS:
            break
        out.append(s)
        size += len(s) + 2
    return "\n\n".join(out)


def recent_reports(cik: str, since: str) -> list[dict]:
    """10-Q / 10-K filings since a YYYY-MM-DD date, from EDGAR's filing list."""
    sub = _get(f"https://data.sec.gov/submissions/CIK{cik}.json").json()
    r = sub["filings"]["recent"]
    out = []
    for i, form in enumerate(r["form"]):
        if form in FORMS and r["filingDate"][i] >= since:
            acc = r["accessionNumber"][i].replace("-", "")
            out.append({"form": form, "filed": r["filingDate"][i], "period": r["reportDate"][i],
                        "url": f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc}/{r['primaryDocument'][i]}"})
    return out


def fetch_reit_reports(article_exists) -> list[dict]:
    """New 10-Q / 10-K reports as EDGAR articles carrying only their deal
    sentences (raw_text set, so the extractor doesn't fetch the page)."""
    since = (datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    articles = []
    for company, cik in COMPANIES.items():
        health.attempted("REIT 10-Q/10-K")
        try:
            for rep in recent_reports(cik, since):
                if article_exists(rep["url"]):
                    continue
                sentences = deal_sentences(_get(rep["url"]).text)
                if not sentences:
                    logger.info(f"REIT reports: {company} {rep['form']} {rep['period']}: no deal sentences")
                    continue
                articles.append({
                    "url": rep["url"],
                    "title": f"[EDGAR {rep['form']}] {company} — period ending {rep['period']}, filed {rep['filed']}",
                    "published_at": datetime.strptime(rep["filed"], "%Y-%m-%d").replace(tzinfo=timezone.utc),
                    "raw_text": (f"{company} {rep['form']} for the period ending {rep['period']} "
                                 f"(filed {rep['filed']}). This is the company's routine quarterly or annual report, so deals "
                                 f"completed during the period it covers (and after it) are current news for it, not past "
                                 f"background (exception 2 of the staleness rule). Sentences about facility acquisitions, sales "
                                 f"and lease transitions, quoted from the report. Each sale or purchase of specific "
                                 f"facilities is its own deal: list each one separately, including sales where the "
                                 f"report does not name the buyer (the company is then the seller). Leave out totals "
                                 f"for a whole quarter or year that don't say which facilities or states.\n\n{sentences}"),
                    "source_type": "edgar",
                })
                logger.info(f"REIT reports: {company} {rep['form']} {rep['period']}: "
                            f"{sentences.count(chr(10) * 2) + 1} deal sentences")
        except Exception as e:
            logger.warning(f"REIT reports: {company} failed: {e}")
            health.failed("REIT 10-Q/10-K", f"{company}: {e}")
    return articles

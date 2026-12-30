"""
Regression tests for bugs that failed silently in production -- each one
let the pipeline log success while dropping data. No network or database:
I/O is monkeypatched.

Run with: venv/bin/python3 -m pytest tests/
"""
import logging
from datetime import date, datetime, timedelta, timezone

import pytest
import requests

import scraper.chow as chow
import scraper.rss as rss
from pipeline.dedup import make_dedup_hash
from pipeline.source_health import check_source_health
from scripts.export_deals import _news_deal_type, _ucc_fields
from ucc.lender_classifier import LenderCategory, classify_secured_party


# ── UCC dedup (fixed 2026-09-21) ──────────────────────────────
# New-signal UCC deals have no acquirer/count/value, so the generic hash
# collapsed to state+month and every later same-month filing was dropped.

def _ucc_signal(filing_number):
    return {"extraction_model": "ucc_filing", "_ucc_filing_number": filing_number,
            "states": ["OH"], "acquisition_date": "2026-03-10",
            "acquiring_entity": None, "facility_count": None, "deal_value_m": None}


def test_ucc_same_state_same_month_filings_get_distinct_hashes():
    assert make_dedup_hash(_ucc_signal("OH001")) != make_dedup_hash(_ucc_signal("OH002"))


def test_ucc_same_filing_hashes_stably():
    assert make_dedup_hash(_ucc_signal("OH001")) == make_dedup_hash(_ucc_signal("OH001"))


def test_news_loans_hash_on_lender_and_amount():
    # Dwight's $46.5M Ohio loan collided with an unrelated Dayton sale (2026-10-26)
    sale = {"acquiring_entity": None, "states": ["OH"], "acquisition_date": None, "facility_count": 1, "deal_value_m": None}
    loan = {**sale, "financing_amount_m": 46.5, "lender": "Dwight Capital"}
    assert make_dedup_hash(loan) != make_dedup_hash(sale)
    assert make_dedup_hash(loan) != make_dedup_hash({**loan, "financing_amount_m": 54.5})
    assert make_dedup_hash(loan) == make_dedup_hash({**loan, "lender": "Dwight Capital LLC"})
    # a deal with a buyer keeps its old key
    bought = {**sale, "acquiring_entity": "Ensign Group"}
    assert make_dedup_hash(bought) == make_dedup_hash({**bought, "financing_amount_m": 20, "lender": "CIBC"})


# ── Lender classifier (NJ fix, 2026-09-22) ────────────────────
# NJ's free search never returns a secured party; those filings must stay
# relevant, while a missing name elsewhere means unknown/possible bug.

def test_nj_missing_lender_is_still_relevant():
    assert classify_secured_party("", "NJ").is_acquisition_relevant


def test_missing_lender_outside_nj_is_not_relevant():
    assert not classify_secured_party("", "NY").is_acquisition_relevant


def test_equipment_vendor_excluded():
    result = classify_secured_party("SNAP-ON CREDIT LLC", "NY")
    assert result.category == LenderCategory.EQUIPMENT_VENDOR
    assert not result.is_acquisition_relevant


# ── CHOW freshness (fixed 2026-09-22) ─────────────────────────
# A 90-day effective-date window never matched anything because CHOW's
# effective dates lag publication by months. "New" now means "key never
# seen before", with old rows marked seen but not turned into deals.

def _chow_row(ccn, buyer, effective):
    return {"EFFECTIVE DATE": effective.strftime("%m/%d/%Y"), "ORGANIZATION NAME - BUYER": buyer,
            "ORGANIZATION NAME - SELLER": "Seller LLC", "CCN - BUYER": ccn,
            "ENROLLMENT STATE - BUYER": "OH", "CHOW TYPE TEXT": "CHANGE OF OWNERSHIP"}


@pytest.fixture
def chow_env(monkeypatch):
    seen = set()
    recent = date.today() - timedelta(days=200)  # outside the old 90-day window
    ancient = date.today() - timedelta(days=chow.CHOW_RECENCY_DAYS + 30)
    rows = [_chow_row("365001", "Recent Buyer LLC", recent), _chow_row("365002", "Old Buyer LLC", ancient)]
    monkeypatch.setattr(chow, "_discover_chow_csv_url", lambda: "https://example.test/chow.csv")
    monkeypatch.setattr(chow, "_download_chow_csv", lambda url: rows)
    monkeypatch.setattr(chow, "_load_seen_chow_keys", lambda conn: set(seen))
    monkeypatch.setattr(chow, "_mark_chow_keys_seen", lambda conn, keys: seen.update(keys))
    monkeypatch.setattr(chow, "_load_home_states", lambda conn: {})
    return seen


def test_chow_lagged_effective_date_still_becomes_a_deal(chow_env):
    deals = chow.fetch_chow_deals(conn=None)
    assert [d["acquiring_entity"] for d in deals] == ["Recent Buyer LLC"]


def test_chow_old_rows_are_marked_seen_without_becoming_deals(chow_env):
    chow.fetch_chow_deals(conn=None)
    assert {k[1] for k in chow_env} == {"Recent Buyer LLC", "Old Buyer LLC"}


def test_chow_second_run_returns_nothing_new(chow_env):
    chow.fetch_chow_deals(conn=None)
    assert chow.fetch_chow_deals(conn=None) == []


# ── RSS fetch (fixed 2026-09-23) ──────────────────────────────
# feedparser's own urllib fetch failed CERTIFICATE_VERIFY_FAILED on every
# feed and reported it as an empty feed; nothing was logged.

FEED_XML = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>Operator acquires 5 nursing homes</title><link>https://example.test/a</link></item>
<item><title>Staffing survey results</title><link>https://example.test/b</link></item>
</channel></rss>"""


class _Resp:
    content = FEED_XML
    status_code = 200  # rss._http_get checks for a 403 before falling back to curl_cffi
    def raise_for_status(self): pass


def test_rss_fetch_failure_is_logged(monkeypatch, caplog):
    def boom(*a, **kw):
        raise requests.exceptions.SSLError("CERTIFICATE_VERIFY_FAILED")
    monkeypatch.setattr(rss.requests, "get", boom)
    with caplog.at_level(logging.ERROR):
        assert rss.fetch_feed("https://example.test/feed") == []
    assert "CERTIFICATE_VERIFY_FAILED" in caplog.text


def test_rss_parses_fetched_content_and_filters(monkeypatch):
    monkeypatch.setattr(rss.requests, "get", lambda *a, **kw: _Resp())
    assert [a["url"] for a in rss.fetch_feed("https://example.test/feed")] == ["https://example.test/a"]


# ── Source health ─────────────────────────────────────────────

class _FakeConn:
    def __init__(self, rows): self.rows = rows
    def cursor(self): return self
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def execute(self, *a): pass
    def fetchall(self): return self.rows


def test_source_health_flags_silent_and_stale_sources():
    now = datetime(2026, 9, 23, tzinfo=timezone.utc)
    conn = _FakeConn([
        ("Skilled Nursing News", "https://skillednursingnews.com/feed/", "rss", now - timedelta(days=125)),
        ("Senior Housing News", "https://seniorhousingnews.com/feed/", "rss", None),
        ("Google Alerts (Gmail)", "gmail://googlealerts-noreply@google.com", "rss", now - timedelta(days=1)),
        ("Provider Magazine", "https://www.providermagazine.com/feed/", "rss", None),  # inactive
    ])
    warnings = check_source_health(conn, now=now)
    assert len(warnings) == 2
    assert any("Skilled Nursing News" in w and "125 days" in w for w in warnings)
    assert any("Senior Housing News" in w and "never" in w for w in warnings)


# ── Export deal typing ────────────────────────────────────────

def test_ucc_fields_amendment_and_lien_and_financing():
    base = {"ucc_state": "NY", "source_title": "UCC-1 filing: ACME SNF LLC / SOME BANK, N.A. (NY)"}
    assert _ucc_fields({**base, "lender": "SOME BANK, N.A."}, None, "UCC3")["deal_type"] == "amendment"
    assert _ucc_fields({**base, "lender": "SNAP-ON CREDIT LLC"}, None, "UCC-1")["deal_type"] == "non_deal_lien"
    fields = _ucc_fields({**base, "lender": "SOME BANK, N.A."}, None, "UCC1")
    assert fields["deal_type"] == "financing"
    assert fields["lender_category"] == "Bank"
    assert fields["ucc_debtor"] == "ACME SNF LLC"  # fell back to the title


def test_ucc_fields_nj_placeholder_lender_has_no_category():
    deal = {"ucc_state": "NJ", "lender": "Not available — NJ UCC search doesn't return lender names"}
    assert _ucc_fields(deal, "HAMILTON OPERATOR LLC", "UCC-1")["lender_category"] is None


def test_news_deal_type_financing_only_from_extracted_fields():
    assert _news_deal_type({"financing_amount_m": 27, "lender": "CIBC"}) == "financing"
    assert _news_deal_type({"financing_amount_m": 27, "acquiring_entity": "PACS"}) == "ownership_change"
    assert _news_deal_type({"source_title": "Bridge Logistics refinances"}) == "ownership_change"


def test_news_refinancing_split_from_summary():
    assert _news_deal_type({"financing_amount_m": 53, "lender": "CIBC",
        "summary": "CIBC closed a $53M cash-out refinancing for a 9-facility portfolio"}) == "refinancing"
    assert _news_deal_type({"financing_amount_m": 32.45,
        "summary": "Ziegler closed a placement to refinance existing 2019 bonds"}) == "refinancing"
    assert _news_deal_type({"financing_amount_m": 11, "lender": "CIBC",
        "summary": "CIBC closed an $11M commercial mortgage for a skilled nursing facility"}) == "financing"
    # no amount: a portfolio loan split across deals, refinancing only if its first sentence says so
    assert _news_deal_type({"lender": "MONTICELLOAM",
        "summary": "MONTICELLOAM provided loans to refinance three Virginia SNFs. Part of $195.7M."}) == "refinancing"
    assert _news_deal_type({"lender": "MONTICELLOAM",
        "summary": "MONTICELLOAM financed the acquisition of four Indiana SNFs. It also includes a Virginia refinancing."}) == "ownership_change"


# ── Data-quality guards (2026-10-12) ──────────────────────────
# Non-US deals with no state, PACE programs, and street-number buyer names
# showing up in the feed.

from pipeline.al_mc_scope import is_out_of_scope
from pipeline.normalizer import normalize_deal, normalize_entity_name


def test_street_number_names_keep_legal_suffix():
    assert normalize_entity_name("101 W State Street Holdings LLC") == "101 W State Street Holdings LLC"
    assert normalize_entity_name("620 HEATHWOOD DRIVE OPCO LLC") == "620 Heathwood Drive Opco LLC"
    assert normalize_entity_name("CASCADIA HEALTHCARE INC") == "Cascadia Healthcare"


def test_stateless_foreign_deal_is_flagged_non_us():
    uk = normalize_deal({"acquiring_entity": "CareTrust", "states": [],
                         "rationale": "CareTrust acquired three UK care homes for $34 million"})
    assert uk.get("_non_us_only")
    us = normalize_deal({"acquiring_entity": "Sienna", "states": ["OH"],
                         "rationale": "Canadian operator Sienna acquired an Ohio SNF"})
    assert not us.get("_non_us_only")
    unknown = normalize_deal({"acquiring_entity": "Welltower", "states": [],
                              "rationale": "Welltower acquired 41 skilled nursing facilities"})
    assert not unknown.get("_non_us_only")
    new_england = normalize_deal({"acquiring_entity": "Athena", "states": [],
                                  "rationale": "Athena acquired four New England nursing homes"})
    assert not new_england.get("_non_us_only")
    lnt = normalize_deal({"acquiring_entity": "CareTrust", "states": [],
                          "seller_entity": "LNT Care Developments Holdings Limited"})
    assert lnt.get("_non_us_only")
    us_lp = normalize_deal({"acquiring_entity": "KTLA Properties Limited Partnership", "states": []})
    assert not us_lp.get("_non_us_only")


def test_assisted_living_is_in_scope():
    # AL / memory care in scope since 2026-11-12; only PACE is auto-dismissed
    assert not is_out_of_scope({"acquiring_entity": "Northstar Senior Living",
                                "facility_names": ["Cherry Hills Assisted Living & Memory Care"]})


def test_pace_program_is_out_of_scope():
    assert is_out_of_scope({"acquiring_entity": "One Senior Care", "seller_entity": "PACE North",
                            "rationale": "expanding its all-inclusive care program"})
    assert not is_out_of_scope({"acquiring_entity": "Pace Healthcare Group", "facility_names": ["Oak Manor"],
                                "rationale": "acquired a 120-bed SNF"})


# ── Run health (2026-09-23) ───────────────────────────────────
# Failures used to be logged and forgotten; runs that lost whole sources
# still exited 0.

from pipeline.run_health import EXIT_UNHEALTHY, RunHealth


def test_run_health_clean_run_exits_zero():
    h = RunHealth()
    h.attempted("Article text fetch", 26)
    h.failed("Article text fetch", "https://example.test/paywalled")  # 1 of 26: tolerated
    assert h.problems() == []
    assert h.report() == 0


def test_run_health_source_failure_fails_run():
    h = RunHealth()
    h.source_failed("RSS feed https://example.test/feed", "CERTIFICATE_VERIFY_FAILED")
    assert h.report() == EXIT_UNHEALTHY


def test_run_health_high_failure_rate_fails_run():
    h = RunHealth()
    h.attempted("Claude extraction", 8)
    for i in range(2):
        h.failed("Claude extraction", f"article {i}: credit balance too low")
    assert len(h.problems()) == 1


def test_run_health_failure_without_known_attempts_fails_run():
    h = RunHealth()
    h.failed("UCC filing save", "OH/123: connection reset")
    assert h.problems()


def test_rss_fetch_failure_reports_source_failure(monkeypatch):
    from pipeline.run_health import health
    health.reset()
    def boom(*a, **kw):
        raise requests.exceptions.SSLError("CERTIFICATE_VERIFY_FAILED")
    monkeypatch.setattr(rss.requests, "get", boom)
    rss.fetch_feed("https://example.test/feed")
    assert any("example.test/feed" in p for p in health.problems())
    health.reset()


# ── CA OHCA notice parsing (2026-10-06) ───────────────────────

def test_ca_ohca_parses_rows_and_screens_snf_text():
    from scraper.con_ca import _SNF_RE, _parse_notices
    page = """<table><tr><th>MCN Parties</th><th>Type</th><th>Date</th><th>CMIR?</th></tr>
      <tr><td><a href="https://hcai.ca.gov/document/a/">Madera SNF Operations LLC</a></td>
          <td>Madera SNF Operations LLC is the licensee of Golden Madera Care Center, a skilled nursing facility.</td>
          <td>May 1, 2025</td><td>CMIR Waived</td></tr>
      <tr><td>No link</td><td>x</td><td>May 2, 2025</td><td></td></tr></table>"""
    notices = _parse_notices(page)
    assert len(notices) == 1
    assert notices[0]["submitted"] == date(2025, 5, 1)
    assert notices[0]["links"] == ["https://hcai.ca.gov/document/a/"]
    assert _SNF_RE.search(notices[0]["description"])
    assert not _SNF_RE.search("Abbott Laboratories is acquiring Exact Sciences Corporation")


def test_con_text_deals_from_different_filings_dont_collide():
    from main import _key_con_deals
    deal = {"acquiring_entity": "BQ Operations Holdings", "states": ["CA"], "acquisition_date": "2024-10-01"}
    a = _key_con_deals({"source_type": "con", "url": "https://x/alexandria"}, [dict(deal)])
    b = _key_con_deals({"source_type": "con", "url": "https://x/sharon"}, [dict(deal)])
    assert make_dedup_hash(a[0]) != make_dedup_hash(b[0])
    news = _key_con_deals({"source_type": "rss", "url": "https://x/n"}, [dict(deal)])
    assert "_con_id" not in news[0]


# ── UCC new-signal criteria (2026-10-06 audit) ────────────────

def test_unknown_lender_needs_nursing_home_debtor(monkeypatch):
    import main
    from types import SimpleNamespace
    from ucc.lender_classifier import classify_secured_party
    monkeypatch.setitem(main._CMS_NAMES_BY_STATE, "PA", {"EMBASSY PARK AVENUE", "ROBERT HURLBUT"})

    def ok(debtor, lender):
        f = SimpleNamespace(state="PA", debtor_name=debtor, secured_party_name=lender, filing_number="")
        return main._ucc_debtor_qualifies(f, classify_secured_party(lender, state="PA"), None)

    assert not ok("CARPINTERIA VALLEY ROOFING, INC.", "MONTECITO BANK & TRUST")
    assert ok("EMBASSY PARK AVENUE, LLC", "SIENA LENDING GROUP LLC")        # known name
    assert ok("ROBERT W HURLBUT", "HSBC BANK USA")                           # person, middle initial
    assert ok("SUNRISE NURSING AND REHABILITATION LLC", "SOME BANK, N.A.")   # nursing words
    assert ok("LEGACY NORTH ROYALTON OPERATING COMPANY", "SOME BANK, N.A.")  # opco
    assert ok("ANYTHING LLC", "CAPITAL FINANCE, LLC, AS AGENT")              # lender-search lender


def test_known_healthcare_lenders_are_recognized():
    for name in ["OHI ASSET (OH) SPRINGFIELD, LLC", "CAPITAL FINANCE, LLC, AS ADMINISTRATIVE AGENT",
                 "DMT SPE I LLC", "FORBRIGHT BANK, AS AGENT", "CIBC BANK USA",
                 "WHITE OAK HEALTHCARE FINANCE, LLC", "LANCASTER POLLARD MORTGAGE COMPANY"]:
        assert classify_secured_party(name).category == LenderCategory.REAL_ESTATE, name
    # General banks stay general
    assert classify_secured_party("TRUIST BANK, AS ADMINISTRATIVE AGENT").category == LenderCategory.BANK_GENERAL


# ── Same sale stored twice (2026-10-07) ───────────────────────

def test_same_sale_rules():
    from pipeline.same_sale import _filed_after_closing, _names_agree
    assert _names_agree("The Ensign Group", "Ensign Group, Inc.")
    assert _names_agree(None, "WEST BLOOMFIELD OPCO, LLC")          # blank = no info
    assert not _names_agree("Standard Bearer Healthcare", "The Ensign Group")
    con = {"source_type": "con", "extraction_model": "claude", "acquisition_date": date(2025, 11, 13)}
    chow = {"source_type": "chow", "extraction_model": "chow_direct", "acquisition_date": date(2025, 7, 1)}
    assert _filed_after_closing(con, chow)                           # filing 4 months after closing
    assert not _filed_after_closing({**con, "acquisition_date": date(2025, 6, 1)}, chow)


def test_same_sale_licensee_and_parent_merge_automatically():
    # CHOW names the licensee, the CMS ownership file its parent (2026-10-20)
    from pipeline.same_sale import _licensee_and_parent
    chow = {"extraction_model": "chow_direct", "acquisition_date": date(2025, 11, 1), "direct_ccns": {"115273"}}
    parent = {"extraction_model": "cms_owner_change", "acquisition_date": date(2025, 11, 1), "direct_ccns": {"115273"}}
    assert _licensee_and_parent(chow, parent)
    assert _licensee_and_parent(parent, {**chow, "acquisition_date": date(2025, 10, 31)})
    assert not _licensee_and_parent(chow, {**parent, "acquisition_date": date(2026, 4, 1)})   # months apart
    assert not _licensee_and_parent(chow, {**parent, "direct_ccns": set()})                    # name-guessed link only
    assert not _licensee_and_parent(chow, {**chow, "extraction_model": "con_direct"})          # CON stays in review


# ── Philadelphia notices (2026-10-08) ─────────────────────────

def test_phl_notices_dedupe_links_and_attach_exhibits_by_name():
    from scraper.con_phl import _parse_notices, _HOSPITAL
    page = """<main>
      <a href="/media/20260929151037/chapel-manor.pdf">Chapel Manor PDF</a>
      <a href="/media/20260929151037/chapel-manor.pdf"></a>
      <a href="/media/20260929151035/chapel-manor-exhibit-a.pdf">Chapel Manor, Exhibit A PDF</a>
      <a href="/media/20240516120907/Tulip-update.pdf">Tulip Special Care, LLC (5/15/24 update) PDF</a>
      <a href="/media/20240305091530/Tulip.pdf">Tulip Special Care, LLC PDF</a>
      <a href="/media/20221115092057/Hospital.pdf">Chestnut Hill Hospital PDF</a>
      <a href="/media/20220309104726/Restore.pdf">Restore Health at University City PDF</a></main>"""
    ns = {n["title"]: n for n in _parse_notices(page)}
    assert set(ns) == {"Chapel Manor", "Tulip Special Care, LLC", "Chestnut Hill Hospital", "Restore Health at University City"}
    assert ns["Chapel Manor"]["date"] == date(2026, 9, 29)
    assert ns["Chapel Manor"]["exhibits"] == ["Chapel Manor, Exhibit A"]
    assert ns["Tulip Special Care, LLC"]["exhibits"] == ["Tulip Special Care, LLC (5/15/24 update)"]
    assert _HOSPITAL.search("Chestnut Hill Hospital") and not _HOSPITAL.search("Restore Health at University City")


# ── UCC acquisition financing vs refinancing (2026-10-09) ─────

def test_ucc_category_and_repeats():
    from pipeline.ucc_category import categorize, collapse_repeats

    def ucc(debtor, lender, filed, ccns=("395001",), state="PA"):
        return {"source_type": "ucc", "deal_type": "financing", "ucc_state": state, "ucc_debtor": debtor,
                "lender": lender, "acquisition_date": filed, "ccns": list(ccns), "created_at": filed}
    owner_starts = {"395001": {date(2023, 5, 1)}}
    deals = [
        ucc("WEATHERWOOD REHABILITATION AND HEALTHCARE LLC", "GMCC II, LLC", "2023-05-08"),          # owner changed a week earlier
        ucc("WEATHERWOOD REHABILITATION AND HEALTHCARE LLC", "GREYSTONE SERVICING COMPANY LLC", "2026-03-27"),
        ucc("SPRUCE MANOR NURSING LLC", "CIBC BANK USA", "2018-02-08", ccns=()),
        ucc("SPRUCE MANOR NURSING LLC", "CIBC BANK USA", "2022-05-02", ccns=()),                     # same loan, filed again
        ucc("JEFFREY RUBIN", "YARDVILLE NATIONAL BANK", "2004-11-16", state="NY"),                     # a person
        ucc("JEFFREY RUBIN", "YARDVILLE NATIONAL BANK", "2006-04-19", state="NY"),
        ucc("EASTERN PINES CARE LLC", "Not available — NJ", "2022-01-05", ccns=(), state="NJ"),
        ucc("EASTERN PINES CARE LLC", "Not available — NJ", "2025-09-02", ccns=(), state="NJ"),
    ]
    categorize(deals, owner_starts)
    assert [d["deal_type"] for d in deals[:2]] == ["acquisition_financing", "refinancing"]
    assert deals[4]["deal_type"] == "financing"                       # persons stay uncategorised
    assert deals[7]["deal_type"] == "financing"                       # NJ: no lender, no history test
    out = collapse_repeats(deals)
    spruce = [d for d in out if d["ucc_debtor"].startswith("SPRUCE")]
    assert len(spruce) == 1 and spruce[0]["acquisition_date"] == "2022-05-02"
    assert spruce[0]["ucc_also_filed"] == ["2018-02-08"]
    assert len(out) == len(deals) - 1                                 # persons and NJ aren't collapsed


def test_collapse_repeats_keeps_sibling_collateral():
    from pipeline.ucc_category import collapse_repeats

    def ny(number, created, collateral=None):
        return {"source_type": "ucc", "deal_type": "financing", "ucc_state": "NY", "ucc_filing_number": number,
                "ucc_debtor": "GARDENS POST ACUTE LLC", "lender": "METROPOLITAN COMMERCIAL BANK",
                "acquisition_date": "2025-07-18", "created_at": created, "ccns": [],
                "ucc_collateral": collateral, "ucc_collateral_source": "filing_pdf_excerpt" if collateral else None}
    out = collapse_repeats([ny("050", "a", "the 5% equity interests"), ny("062", "b")])
    assert len(out) == 1 and out[0]["ucc_filing_number"] == "062"
    assert out[0]["ucc_collateral"] == "the 5% equity interests"
    assert out[0]["ucc_collateral_from"] == "050" and out[0]["ucc_collateral_source"] == "filing_pdf_excerpt"
    # A row with its own collateral keeps it, unlabelled
    out = collapse_repeats([ny("050", "a", "old"), ny("062", "b", "own")])
    assert out[0]["ucc_collateral"] == "own" and "ucc_collateral_from" not in out[0]


# ── Illinois HFSRB change-of-ownership projects (2026-10-12) ──────────────

from scraper.con_il import is_chow_text, is_ltc_title, list_projects, _project_year


def test_il_project_list_and_filters():
    page = ('<a href="/announcements/25-031-oak-hill-senior-living.html">25-031 Oak Hill Senior Living and '
            'Rehabilitation Center, Waterloo</a><a href="/announcements/26-002-advocate-lutheran-general-hospital.html">'
            '26-002 Advocate Lutheran General Hospital</a><a href="/announcements/E-031-24-premier.html">E-031-24 Premier '
            'Cardiac Surgery Center</a>')
    ps = list_projects(page)
    assert [p["code"] for p in ps] == ["25-031", "26-002", "E-031-24"]
    assert [is_ltc_title(p["title"]) for p in ps] == [True, False, False]
    assert _project_year("25-031") == 2025 and _project_year("E-031-24") == 2024


def test_il_sale_is_told_by_pre_and_post_transaction_owners():
    assert is_chow_text("Exact Legal Name of Site Owner: County of Stephenson (Pre-transaction) "
                        "Freeport Realty LLC (Post-transaction)")
    assert not is_chow_text("Exact Legal Name of Site Owner: County of DuPage")


# ── Hawaii SHPDA CON applications (2026-10-12) ────────────────────────────

from scraper.con_hi import is_nursing_acquisition, parse_rows


def test_hi_nursing_acquisitions_only():
    page = ("<table><tr><td>24-04A</td><td>Hawaii Health Systems Corporation-Oahu Region: Acquisition of Skilled "
            "Nursing Facility/Intermediate Care Facility services at 91-1204 Kealanani Avenue, Kapolei, Hawaii</td>"
            "<td><a href='/shpda/files/shd2404a.pdf'>shd2404a</a></td></tr>"
            "<tr><td>24-10A</td><td>PSH KM LLC: Addition of 140 SNF/ICF beds at 91-1360 Karayan Street</td><td></td></tr>"
            "<tr><td>24-16A</td><td>Kimura Home Health LLC: Acquisition of home health agency services</td><td></td></tr></table>")
    rows = parse_rows(page)
    assert [r["number"] for r in rows] == ["24-04A", "24-10A", "24-16A"]
    assert [is_nursing_acquisition(r) for r in rows] == [True, False, False]
    assert rows[0]["applicant"] == "Hawaii Health Systems Corporation-Oahu Region" and rows[0]["decision_url"]


# ── Rhode Island OHSD change-in-effective-control sheet (2026-10-27) ──────

from scraper.con_ri import decision_party, is_nursing_home, match_facility, parse_cec_rows


def test_ri_cec_rows_nursing_homes_and_buyer():
    sheet = (",Annual Report of Reviews 2026*,,,,,,,\n"
             "Change in Effective Control,,,,,,,,\n"
             "Applicant,Project Description,Date Application Filed/Resubmitted,Deficiency Letter,Review Commenced,"
             "Comment Period**,HSC Recommendation***,State Agency's Decision,Audio\n"
             '"Grove Opco, LLC",Change in Effective Control 10 Elm Street Operations d/b/a Elm Center,'
             "3/31/2026,4/27/2026,STATUS: Pending Completeness Review,,,,\n"
             "Home Agency LLC,\"Change in Effective Control of Helping Hands, a licensed home care provider located in "
             'East Providence",2/19/2026,,,,,,\n'
             '"Maple Health Center, Inc.",Change in Effective Control Maple Nursing & Rehabilitation Center,8/9/2024,TBD,'
             "Review,,11/19/2024 Pine Concepts 6 CEC Applications Report Adopted,"
             "12/12/2024 Pine Concepts 6 CEC Applications State agency decision letter,\n"
             "Initial Licensure,,,,,,,,\n"
             "Someone,Proposes a nursing facility,1/1/2026,,,,,,\n")
    rows = parse_cec_rows(sheet)
    assert [r["applicant"] for r in rows] == ["Grove Opco, LLC", "Home Agency LLC", "Maple Health Center, Inc."]
    homes = [("Elm Center", "10 Elm Street"), ("Providence Pines Rehab Center", "1 Oak Road")]
    # Matched by street address, though the text never says "nursing"
    assert match_facility(rows[0], homes) == "Elm Center" and is_nursing_home(rows[0], "Elm Center")
    # A town word ("Providence") is not a match; home care is not a nursing home
    assert match_facility(rows[1], homes) is None and not is_nursing_home(rows[1], None)
    # The applicant is the home's own company; the decision names the buyer
    assert is_nursing_home(rows[2], None) and decision_party(rows[2]) == "Pine Concepts"
    assert decision_party(rows[0]) is None


# ── Montana DPHHS CON monthly reports (2026-10-27) ────────────────────────

from scraper.con_mt import parse_chows


def test_mt_chow_rows_split_from_run_together_cells():
    text = ("Benefis Health System Great Falls Construct a new facility $13,065,106 5/6/26 May "
            "Pine Ridge Cut Bank CHOW N/A 5/28/26 N/A N/A 5/29/26 NR N/A "
            "Aspen Healthcare and Rehabilitation Clancy CHNOW N/A 7/30/26 Page 2 of 2 "
            "Ivy at Deer Lodge Deer Lodge CHOW N/A 6/26/25")
    rows = parse_chows(text, {"CUT BANK", "CLANCY", "DEER LODGE", "GREAT FALLS"})
    assert [(r["facility"], r["town"], r["received"].date().isoformat()) for r in rows] == [
        ("Pine Ridge", "Cut Bank", "2026-05-28"),
        ("Aspen Healthcare and Rehabilitation", "Clancy", "2026-07-30"),
        ("Ivy at Deer Lodge", "Deer Lodge", "2025-06-26"),
    ]


def test_tn_agenda_chows_and_application_parties():
    """2026-10-27: Tennessee's HFC agenda lists nursing home CHOWs under
    "Qualifying Applications - (CHOWS)"; December 2025's list is numbered
    and one entry has no town. The CHOW application names the new licensee.
    Etowah has two homes whose names share "Health and Rehabilitation"."""
    from scraper.con_tn import parse_nursing_home_chows, parse_application, match_ccn
    agenda = ("C. Consideration and Ratification\n2. Qualifying Applications – (CHOWS)\n \n"
              "a. Assisted Care Living Facility\nCanterfield of Oak Ridge, Oak Ridge – License #399\n"
              "b. Nursing Homes\n1. Good Samaritan Society-Fairfield Glade dba The Preserve at Fairfield Glade "
              "– Lic. No. 389 2. Iris Cove Health & Rehabilitation fka Quince Nursing and\nRehabilitation "
              "Center, LLC, Memphis – Lic. No. 197\n \n3. Applications - Change of Ownership\n")
    rows = parse_nursing_home_chows(agenda)
    # Assisted care living is in scope since 2026-11-12 (kept since 11-25)
    assert [(r["facility"][:20], r["town"], r["number"], r["al"]) for r in rows] == [
        ("Canterfield of Oak R", "Oak Ridge", "399", True),
        ("Good Samaritan Socie", None, "389", False), ("Iris Cove Health & R", "Memphis", "197", False)]
    rows = rows[1:]
    app = ("Ownership of Building:\nName: Etowah Propco LLC    Phone Number: (646) 000-0000\n"
           "c. Legal Entity checked in 1.a:\nName: Etowah Opco LLC    Phone Number: (423) 000-0000\n"
           "b. If yes, list the name, address, and phone number of the holding company:\n"
           "Name: Etowah Opco Holdco LLC    Phone Number: (646) 000-0000\n")
    assert parse_application(app) == {"licensee": "Etowah Opco LLC", "holding": "Etowah Opco Holdco LLC",
                                      "building_owner": "Etowah Propco LLC"}
    homes = [("STARR REGIONAL HEALTH & REHABILITATION", "ETOWAH", "445277"),
             ("ETOWAH HEALTH AND REHABILITATION", "ETOWAH", "445422"),
             ("WYNDRIDGE HEALTH AND REHAB CTR", "CROSSVILLE", "445304"),
             ("THE PRESERVE AT FAIRFIELD GLADE", "CROSSVILLE", "445506")]
    assert match_ccn({"facility": "Etowah Health and Rehabilitation", "town": "Etowah"}, homes) == "445422"
    assert match_ccn({"facility": "Wyndridge Health and Rehabilitation Center", "town": "Crossville"}, homes) == "445304"
    assert match_ccn(rows[0], homes) == "445506"


def test_fl_licence_list_matched_to_cms_by_address():
    """2026-10-27: Florida's AHCA list has no CCN. Homes match CMS by street
    number + street in the same city ("ST PETERSBURG" is "SAINT PETERSBURG",
    "490 SOUTH OLD WIRE RD" is "490 S OLD WIRE RD"), then by name; two AHCA
    licences on one CMS home are left unmatched."""
    from scraper.licence_lists import match_ccns
    homes = [("APOLLO HEALTH AND REHABILITATION CENTER", "1000 24TH ST N", "SAINT PETERSBURG", "105001"),
             ("CYPRESS CARE CENTER", "490 S OLD WIRE RD", "WILDWOOD", "105002"),
             ("DEERFIELD BEACH HEALTH AND REHABILITATION CENTER", "401 E SAMPLE ROAD", "DEERFIELD BEACH", "105003"),
             ("TWIN ONE", "1 MAIN ST", "OCALA", "105004")]
    rows = [{"facility": "APOLLO HEALTHCARE & REHABILITATION CENTER", "address": "1000 24TH STREET N,", "city": "ST PETERSBURG"},
            {"facility": "CYPRESS CARE CENTER AND REHAB", "address": "490 SOUTH OLD WIRE RD", "city": "WILDWOOD"},
            {"facility": "DEERFIELD BEACH HEALTH AND REHABILITATION CENTER", "address": "", "city": "DEERFIELD BCH"},
            {"facility": "TWIN ONE", "address": "1 MAIN ST", "city": "OCALA"},
            {"facility": "TWIN ONE ANNEX", "address": "1 MAIN STREET", "city": "OCALA"},
            {"facility": "NOT IN CMS", "address": "9 ELM ST", "city": "OCALA"}]
    match_ccns(rows, homes)
    assert [r["ccn"] for r in rows] == ["105001", "105002", "105003", None, None, None]


def test_licence_list_new_licensee_not_spelling():
    """2026-10-27: MO's licence list names each home's licensee. Spelling,
    "#1" and 40-character truncation aren't a new licensee; CMS legal names
    that are street addresses aren't compared; a first run only reports
    licences from the last year; a later run diffs against the snapshot,
    and a changed home's snapshot waits until its record is stored."""
    from datetime import date
    from scraper.licence_lists import same_entity, detect_changes
    assert same_entity("WAVERLY #1, INC", "WAVERLY 1 INC")
    assert same_entity("LA BELLE MANOR, INC", "LABELLE MANOR INC")
    assert same_entity("JEFFERSON CITY NURSING AND REHABILITATION", "Jefferson City Nursing and Rehabilitation Center, LLC")
    assert not same_entity("MILAN SNF OPCO LLC", "BKY HEALTHCARE OF MILAN, INC")

    def row(ccn, licensee, d):
        return {"ccn": ccn, "licensee": licensee, "licence_date": d, "facility": "X", "city": "Y"}
    rows = [row("265001", "MILAN SNF OPCO LLC", date(2026, 6, 1)),
            row("265002", "OLD NAME LLC", date(2001, 1, 1)),           # old licence: not a recent sale
            row("265003", "KIRKWOOD WELLNESS LLC", date(2026, 8, 1)),  # CMS has only an address
            row("265004", "NEW BUYER LLC", date(2026, 7, 1)),          # CHOW file already has it
            row("999999", "NOT IN CMS LLC", date(2026, 7, 1))]
    cms = {"265001": ["BKY HEALTHCARE OF MILAN, INC"], "265002": ["DIFFERENT INC"],
           "265003": ["711 SOUTH KIRKWOOD ROAD"], "265004": ["SELLER INC"]}
    changes, snapshot = detect_changes("MO", rows, {}, cms, {"265004": ["New Buyer, LLC"]},
                                       lambda url: False, today=date(2026, 10, 27))
    assert [(c["ccn"], c["seller"]) for c in changes] == [("265001", "BKY HEALTHCARE OF MILAN, INC")]
    assert sorted(r["ccn"] for r in snapshot) == ["265002", "265003", "265004"]

    later = [row("265002", "FRESH OPCO LLC", None), row("265003", "KIRKWOOD WELLNESS, L.L.C.", None)]
    previous = {"265002": "OLD NAME LLC", "265003": "KIRKWOOD WELLNESS LLC"}
    changes, snapshot = detect_changes("CA", later, previous, cms, {}, lambda url: False)
    assert [(c["ccn"], c["seller"]) for c in changes] == [("265002", "OLD NAME LLC")]
    assert [r["ccn"] for r in snapshot] == ["265003"]
    changes, snapshot = detect_changes("CA", later, previous, cms, {}, lambda url: True)
    assert changes == [] and len(snapshot) == 2


def test_tx_tulip_rows_and_baseline():
    """2026-11-05: Texas's TULIP search lists each nursing facility (closed
    ones dropped); its page names the "Owner". No date, so a first read is
    only the baseline (a hospital district differing from CMS isn't a
    sale); a later read with a new owner is."""
    from scraper.tx_tulip import parse_detail, parse_result_row
    from scraper.licence_lists import detect_changes
    assert parse_detail("License Status: LICENSED\n\nOwnership Information\n\nOwner: South Limestone Hospital District\n\nCompact") \
        == "South Limestone Hospital District"
    assert parse_detail("Ownership Information\n") is None
    cells = ["Avir at Azalea Heights", "LICENSED", "SNF/NF", "Nursing", "", "", "3505 Old Jacksonville Rd",
             "Tyler", "Smith", "75701"]
    assert parse_result_row(cells, "u")["address"] == "3505 Old Jacksonville Rd"
    assert parse_result_row(["Gone Manor", "CLOSED"] + cells[2:], "u") is None

    rows = [{"ccn": "675001", "licensee": "West Wharton County Hospital District", "licence_date": None,
             "facility": "Avir at Azalea Heights", "city": "Tyler"}]
    cms = {"675001": ["AZALEA HEIGHTS OPCO LLC"]}
    changes, snapshot = detect_changes("TX", rows, {}, cms, {}, lambda url: False)
    assert changes == [] and len(snapshot) == 1
    changes, _ = detect_changes("TX", [{**rows[0], "licensee": "Newton County Hospital District"}],
                                {"675001": "West Wharton County Hospital District"}, cms, {}, lambda url: False)
    assert [(c["ccn"], c["seller"]) for c in changes] == [("675001", "West Wharton County Hospital District")]


def test_stuck_tab_close_doesnt_hang_the_ucc_run(monkeypatch):
    """2026-10-13: NY finished all its searches, then hung for 10 minutes
    on two tabs' page.close() (a Turnstile frame was still on them).
    A stuck tab is closed over CDP, then left behind with its results kept;
    a worker that raises keeps what it already found."""
    import threading
    import time
    import ucc.chrome_cdp as cdp
    closed = []
    monkeypatch.setattr(cdp, "close_target", lambda tid, port=9222: closed.append(tid) or True)
    never = threading.Event()

    def work(chunk, out, tab):
        tab["id"] = f"T-{chunk}"
        out.extend([chunk, chunk])
        tab["searched"] = time.time()
        if chunk == "stuck":
            never.wait()
        if chunk == "fails":
            raise RuntimeError("navigation interrupted")

    results = cdp.run_tab_workers(work, ["ok", "stuck", "fails"], "TEST", close_grace=0.5)
    assert sorted(results) == ["fails", "fails", "ok", "ok", "stuck", "stuck"]
    assert closed == ["T-stuck"]


def test_match_rows_for_one_owner_in_several_roles_are_stored_once():
    """CMS lists a person once per role; cms_matches has no role column, so
    those came out as identical rows (17,348 of them, 2026-10-13)."""
    import main
    stored = []

    class Cur:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def execute(self, *a): pass

    class Conn:
        def cursor(self): return Cur()

    import psycopg2.extras
    orig = psycopg2.extras.execute_values
    psycopg2.extras.execute_values = lambda cur, sql, rows: stored.extend(rows)
    try:
        m = {"ccn": "055919", "provider_name": "X", "owner_name": "JOHNSON, MARC", "owner_type": "Individual",
             "provider_state": "CA", "ownership_start_date": None, "match_score": 90,
             "match_method": "facility_name_fuzzy", "matched_on_field": "facility_names"}
        main._store_cms_matches("d1", [m, dict(m), {**m, "owner_name": "LANE, JOANNE"}], Conn())
    finally:
        psycopg2.extras.execute_values = orig
    assert len(stored) == 2


def test_a_new_source_records_its_first_check():
    """Illinois CON ran once and showed 'Never recorded': the first insert
    of a source row didn't set last_fetched_at (2026-10-13)."""
    import inspect
    import main
    import scraper.chow
    import scraper.cms_owner_changes
    for fn in (main._ensure_source, scraper.chow.get_chow_source_id, scraper.cms_owner_changes.ensure_source):
        sql = inspect.getsource(fn)
        assert "last_fetched_at)" in sql and "NOW())" in sql, fn.__name__


def test_ucc_source_links_2026_10_15():
    """Every UCC state gets a real link: FL's per-filing page is built from
    the number, OR has a portal (its deals shipped raw ucc:// keys), and an
    NY spreadsheet deal (made-up NYX- key) links to the real filing only
    when it's unambiguous."""
    from scripts.export_deals import _ucc_display_fields, _match_ny_spreadsheet
    url, _ = _ucc_display_fields("ucc://FL/20260303070X", "", None)
    assert url.startswith("https://floridaucc.com/search/details?") and "uccNumber=20260303070X" in url
    url, title = _ucc_display_fields("ucc://OR/94372864", "", None)
    assert url.startswith("https://secure.sos.state.or.us/") and "#94372864" in title
    url, title = _ucc_display_fields("ucc://NY/NYX-723ed67e0fa1a2a3", "", None)
    assert url.startswith("https://ucc-efiling.dos.ny.gov/") and "NYX" not in title
    index = {("JANE ROE", "2017-02-24"): [("BANK A", "111", "u1")],
             ("JOHN DOE", "2020-01-01"): [("BANK A", "222", "u2"), ("BANK B", "333", "u3")]}
    assert _match_ny_spreadsheet(index, "Jane Roe", "2017-02-24", "anyone") == ("111", "u1")
    assert _match_ny_spreadsheet(index, "John Doe", "2020-01-01", "Bank B") == ("333", "u3")
    assert _match_ny_spreadsheet(index, "John Doe", "2020-01-01", "Bank C") is None
    assert _match_ny_spreadsheet(index, "Nobody", "2020-01-01", "Bank A") is None
    # the portal lists a middle initial the spreadsheet left out
    index[(("RONALD", "STERN"), "2013-06-03")] = [("", "444", "u4")]
    assert _match_ny_spreadsheet(index, "Ronald Stern", "2013-06-03", "Bank D") == ("444", "u4")


# ── Fuzzy dedup across facilities (fixed 2026-10-19) ──────────
# Same-chain opcos named after their towns fuzzy-matched on acquirer, so
# CHOW takeovers of different homes on the same day merged into one deal.

def test_fuzzy_dedup_keeps_same_day_takeovers_of_different_facilities():
    from pipeline.dedup import _ccns_overlap_ok
    assert not _ccns_overlap_ok({"285108"}, {"285124"})
    assert _ccns_overlap_ok({"015379"}, {"015379", "015380"})
    assert _ccns_overlap_ok({"285108"}, set())
    assert _ccns_overlap_ok(set(), {"285124"})


def test_chow_same_month_takeovers_get_distinct_hashes():
    base = {"extraction_model": "chow_direct", "acquiring_entity": "FRIO HOSPITAL DISTRICT",
            "states": ["TX"], "facility_count": 1}
    a = make_dedup_hash({**base, "ccn": "675233", "acquisition_date": "2024-12-15"})
    b = make_dedup_hash({**base, "ccn": "675700", "acquisition_date": "2024-12-25"})
    c = make_dedup_hash({**base, "ccn": "675469", "acquisition_date": "2024-12-25"})
    assert len({a, b, c}) == 3
    assert a == make_dedup_hash({**base, "ccn": "675233", "acquisition_date": "2024-12-15"})


# ── NY individual searches (fixed 2026-10-20) ─────────────────
# Reading every result page pulled in everyone sharing an owner's name:
# 192 old car, farm and solar loans in one run, next to real guarantor
# filings (CIBC as agent against an Elderwood owner).

def test_ny_individual_filter_keeps_recent_commercial_drops_old_and_consumer():
    from ucc.base import UCCFiling
    from ucc.ny_playwright import keep_individual_filing
    today = date(2026, 10, 20)
    f = lambda lender, filed: UCCFiling(state="NY", debtor_name="GARRICK MOSSLEY", secured_party_name=lender,
                                        filing_number="1", filing_date=filed)
    assert keep_individual_filing(f("CIBC BANK USA, AS ADMINISTRATIVE AGENT", date(2025, 12, 31)), today)
    assert keep_individual_filing(f("", None), today)
    assert not keep_individual_filing(f("CIBC BANK USA", date(2023, 3, 31)), today)
    for lender in ("SHEFFIELD FINANCIAL, A DIVISION OF TRUIST BANK", "GOODLEAP,LLC", "LOANPAL, LLC",
                   "CAPITAL RESORTS GROUP LLC", "AMERICU CREDOIT UNION", "DEERE & COMPANY",
                   "IGS USB V, LLC", "INTERMEX WIRE TRANSFER LLC II"):
        assert not keep_individual_filing(f(lender, date(2026, 5, 1)), today), lender


# ── AR / NM lien portal lender search (added 2026-10-20) ──────

def test_ar_rows_split_debtor_and_lender_from_place():
    from ucc.lien_portal import rows_to_filings
    rows = {"3104524": {"DEBTOR": "BRYANT OPERATING SNF LLC - ROSENBERG, TX", "RECORD_NUM": "98260519289",
                        "UCC_RECORD_ID": 1900467, "RECORD_TYPE": "Lien Financing Statement",
                        "SEC_PARTY": "CAPITAL FUNDING, LLC, AS AGENT - BALTIMORE, MD", "STATUS": "Active",
                        "FILING_DATE": "8/11/2026 11:45 AM", "LAPSE_DATE": "8/11/2031 11:45 AM"}}
    f, = rows_to_filings(rows, "CAPITAL FUNDING")
    assert (f.debtor_name, f.secured_party_name) == ("BRYANT OPERATING SNF LLC", "CAPITAL FUNDING, LLC, AS AGENT")
    assert f.raw["address"] == "ROSENBERG, TX" and f.filing_number == "98260519289"
    assert f.filing_date == date(2026, 8, 11) and f.status == "active"


def test_lien_portal_splits_full_windows_and_checks_loose_matches():
    from ucc import lien_portal
    row = lambda n, lender: {"DEBTOR": f"HOME {n} SNF LLC - TOWN, NM", "RECORD_NUM": str(n), "SEC_PARTY": f"{lender} - X, MD",
                             "STATUS": "Active", "FILING_DATE": "5/1/2026 10:00 AM", "LAPSE_DATE": "5/1/2031 10:00 AM"}
    calls = []
    def fake(state, name, start, end, session):
        calls.append((start, end))
        if len(calls) == 1:                                   # the full 2-year window hits the cap
            return {str(i): row(i, "CAPITAL FUNDING, LLC") for i in range(100)}
        return {f"{start}-{i}": row(f"{start}{i}", "CAPITAL FUNDING, LLC" if i == 0 else "EXPRESS CAPITAL FUNDING, INC.")
                for i in range(3)}
    lien_portal._search_window, real = fake, lien_portal._search_window
    try:
        got = lien_portal.search_secured_party("NM", "Capital Funding", session=object(),
                                               today=date(2026, 10, 20), pause=lambda s: None)
    finally:
        lien_portal._search_window = real
    assert len(calls) == 3                                    # split once into two halves
    assert len(got) == 2 and all(f.secured_party_name == "CAPITAL FUNDING, LLC" for f in got)
    assert lien_portal.lender_matches("SECRETARY OF HOUSING AND URBAN DEVELOPMENT",
                                      "SECRETARY OF U.S. DEPARTMENT OF HOUSING & URBAN DEVELOPMENT")
    assert not lien_portal.lender_matches("CAPITAL FUNDING", "CLOUD CAPITAL FUNDING LLC")


# ── RI UCC lender search (2026-10-21) ──────────────────────────
from ucc import ri


def test_ri_results_and_history_parsing():
    results = """<table id="MainContent_grdSearchResults">
      <tr><th>Name</th><th>Name Type</th><th>City</th><th>State</th><th>Filing Type</th><th>Filing Number</th><th>Original Filing Number</th><th>Filing Date</th></tr>
      <tr><td><a href="UCCFilingHistory.aspx?SearchLapsed=False&UCC1=444600">CAPITAL FUNDING, LLC</a></td><td>SECURED PARTY</td><td>BALTIMORE</td><td>MD</td><td>UCC-1</td><td>202634846030</td><td>202634846030</td><td>10/13/2026</td></tr>
      <tr><td><a href="UCCFilingHistory.aspx?SearchLapsed=False&UCC1=387029">CAPITAL FUNDING ASAP LLC</a></td><td>SECURED PARTY</td><td>LAKEWOOD</td><td>NJ</td><td>UCC-1</td><td>202329088990</td><td>202329088990</td><td>05/19/2023</td></tr>
    </table>"""
    rows = ri.parse_results(results)
    assert [(r["ucc1"], r["filing_number"], r["date"]) for r in rows] == [
        ("444600", "202634846030", date(2026, 10, 13)), ("387029", "202329088990", date(2023, 5, 19))]
    history = """<table id="MainContent_tblFilingHistory">
      <tr><td align="center" colspan="4">UCC-1 Standard</td></tr>
      <tr><td colspan="4">Debtor(s)</td></tr>
      <tr><td colspan="2">ADVINIACARE PAWTUCKET PLEASANT REHAB CENTER, LLC<BR>544 PLEASANT STREET<BR>PAWTUCKET RI 02860</td><td colspan="2">&nbsp;</td></tr>
      <tr><td colspan="4">Secured Parties</td></tr>
      <tr><td colspan="2">CAPITAL FINANCE, LLC<BR>BALTIMORE MD 21230</td><td colspan="2">&nbsp;</td></tr>
      <tr><td align="center" colspan="4">UCC-3 TERMINATION</td></tr>
      <tr><td colspan="4">Debtor(s)</td></tr>
      <tr><td colspan="2">SOMEONE ELSE LLC<BR>X</td></tr>
    </table>"""
    got = ri.parse_history(history)
    assert got["debtors"] == [{"name": "ADVINIACARE PAWTUCKET PLEASANT REHAB CENTER, LLC",
                               "address": "544 PLEASANT STREET, PAWTUCKET RI 02860"}]
    assert got["terminated"]


def test_ri_history_keeps_the_initial_filings_collateral_verbatim():
    # the page shows collateral in a read-only textarea (2026-10-28); an
    # amendment's collateral box isn't the initial filing's
    history = """<table id="MainContent_tblFilingHistory">
      <tr><td align="center" colspan="4">UCC-1 Standard</td></tr>
      <tr><td colspan="4">Debtor(s)</td></tr>
      <tr><td colspan="2">QUILLMARK REHAB, LLC<BR>1 MAIN ST<BR>PROVIDENCE RI 02903</td></tr>
      <tr><td colspan="4">Collateral Information</td></tr>
      <tr><td colspan="4"><textarea readonly="readonly">
All assets of Debtor, whether now owned or hereafter acquired,  and all proceeds thereof.</textarea></td></tr>
      <tr><td align="center" colspan="4">UCC-3 AMENDMENT</td></tr>
      <tr><td colspan="4">Collateral Information</td></tr>
      <tr><td colspan="4"><textarea readonly="readonly">Equipment only.</textarea></td></tr>
    </table>"""
    got = ri.parse_history(history)
    assert got["collateral"] == "All assets of Debtor, whether now owned or hereafter acquired,  and all proceeds thereof."
    assert not got["terminated"]
    no_collateral = history.split('<tr><td colspan="4">Collateral')[0] + "</table>"
    assert ri.parse_history(no_collateral)["collateral"] is None


def test_ri_results_url_sends_every_form_key():
    url = ri.results_url("CAPITAL FUNDING")
    for key in ("txtLast=", "chkDebtor=", "chkSecuredParty=S", "txtName=CAPITAL+FUNDING", "lstDisplay=10000"):
        assert key in url


# ── ID UCC debtor search (2026-10-21) ──────────────────────────
from ucc import id as id_ucc


def test_id_rows_keep_ucc_only_and_split_parties():
    rows = {
        "1": {"TITLE": ["SNF BOISE OPERATING COMPANY, LLC - WOODS CROSS, UT"], "SEC_PARTY": ["ECAPITAL HEALTHCARE CORP. - AVENTURA, FL"],
              "RECORD_NUM": "20261111111", "FILING_DATE": "04/30/2026", "LAPSE_DATE": "04/30/2031", "RECORD_TYPE": "UCC", "STATUS": "Active", "ID": 1},
        "2": {"TITLE": ["SNF BOISE OPERATING CO LLC - BOISE, ID"], "SEC_PARTY": ["IDAHO DEPARTMENT OF LABOR - BOISE, ID"],
              "RECORD_NUM": "20212222222", "FILING_DATE": "03/19/2021", "RECORD_TYPE": "State Lien", "STATUS": "Released", "ID": 2},
    }
    got = id_ucc.rows_to_filings(rows, "BOISE SNF")
    assert len(got) == 1
    f = got[0]
    assert (f.debtor_name, f.secured_party_name, f.filing_date) == (
        "SNF BOISE OPERATING COMPANY, LLC", "ECAPITAL HEALTHCARE CORP.", date(2026, 4, 30))
    assert f.raw["address"] == "WOODS CROSS, UT" and f.status == "active"
    assert id_ucc.NOT_A_HOME_OWNER.search("BOUNDARY COUNTY") and not id_ucc.NOT_A_HOME_OWNER.search("BOISE SNF OPERATIONS LLC")


# ── UCC facility linking: portfolio companions (2026-10-21, CO) ──
# Property companies, holdcos and out-of-state LLCs had no CMS link, so the
# export couldn't tell refinancing from acquisition financing.
from scripts import enrich_ucc_facility_names as enrich


def _co_maps():
    by_state, names = {}, {}
    for ccn, name, city in [("065399", "RIO GRANDE REHABILITATION AND HEALTHCARE CENTER", "DEL NORTE"),
                            ("065306", "VALLEY REHABILITATION AND HEALTHCARE CENTER, THE", "SPRINGFIELD"),
                            ("065347", "VALLEY VIEW CARE CENTER", "PUEBLO"),
                            ("065291", "ROCK CREEK REHABILITATION AND HEALTHCARE CENTER", "MONTE VISTA"),
                            ("065391", "COLORADO VETERANS COMMUNITY LIVING CTR AT HOMELAKE", "MONTE VISTA")]:
        names[ccn] = name
        by_state.setdefault("CO", []).append((ccn, name, enrich._entity_key(name), enrich._core_key(name)))
        by_state.setdefault(("city", "CO", city), []).append((ccn, name))
    return by_state, names


def test_portfolio_companions_link_propcos_towns_and_parents():
    by_state, names = _co_maps()
    pm = lambda debtor, comp: enrich._portfolio_match(debtor, "CO", comp, by_state, names)
    # "VALLEY" alone also starts VALLEY VIEW: the companions decide
    assert pm("THE VALLEY REALTY LLC", {"065306", "065399"}) == (
        "ucc_debtor_portfolio_name", [("065306", "VALLEY REHABILITATION AND HEALTHCARE CENTER, THE")])
    assert pm("RIO GRANDE PROPCO LLC", set()) is None
    # two homes in Monte Vista; only one is in the portfolio
    assert pm("Monte Vista 2277 Realty LLC", {"065291", "065399"})[0] == "ucc_debtor_portfolio_town"
    assert pm("CENTENNIAL 7 MASTER TENANT LLC", {"065306", "065399"})[1] == [
        ("065306", names["065306"]), ("065399", names["065399"])]
    # one companion isn't a portfolio
    assert pm("113 SOUTH ROUTE 73 PROPCO HOLDCO LLC", {"065399"}) is None
    assert enrich.NOT_PORTFOLIO_LENDER.match("SECRETARY OF HOUSING AND URBAN DEVELOPMENT")
    assert not enrich.NOT_PORTFOLIO_LENDER.match("CAPITAL FUNDING, LLC; SECRETARY OF HOUSING & URBAN DEVELOPMENT")


def test_other_state_link_needs_a_registered_company_and_a_unique_name():
    national = {enrich._entity_key("THE CENTER AT PARMER"): {("676487", "THE CENTER AT PARMER", "TX")},
                enrich._entity_key("HERITAGE PARK NURSING CENTER"): {("555514", "Heritage Park Nursing Center", "CA")}}
    assert enrich._other_state_exact("THE CENTER AT PARMER, LLC", "CO", national) == ("676487", "THE CENTER AT PARMER", "TX")
    assert enrich._other_state_exact("HERITAGE PARK NURSING CENTER", "FL", national) is None


# ── CMS owner data lags months: no CMS-based "refinancing" after it (2026-10-21) ──

def test_refinancing_needs_owner_data_that_covers_the_filing():
    from pipeline.ucc_category import categorize, complete_through
    # 40 homes a month change hands through 2025-12, then CMS has only 2 a month
    owner_starts = {f"c{y}{m}{i}": {date(y, m, 1)} for y, m in [(2025, k) for k in range(1, 13)] for i in range(40)}
    owner_starts.update({f"late{m}{i}": {date(2026, m, 1)} for m in range(1, 8) for i in range(2)})
    owner_starts["065355"] = {date(1995, 10, 11)}
    assert complete_through(owner_starts, today=date(2026, 10, 21)) == date(2025, 12, 31)

    def ucc(filed):
        return {"source_type": "ucc", "deal_type": "financing", "ucc_state": "CO", "ucc_debtor": "HIGH PLAINS POST ACUTE LLC",
                "lender": "DMT SPE I LLC", "acquisition_date": filed, "ccns": ["065355"]}
    deals = [ucc("2025-06-01"), ucc("2026-06-01")]
    categorize(deals, owner_starts, today=date(2026, 10, 21))
    assert [d["deal_type"] for d in deals] == ["refinancing", "financing"]


def test_state_notice_date_marks_acquisition_financing():
    from pipeline.ucc_category import categorize
    owner_starts = {"395917": {date(2014, 1, 1)}}
    deals = [{"source_type": "con", "deal_type": "ownership_change", "acquisition_date": "2026-07-08", "ccns": ["395917"]},
             {"source_type": "ucc", "deal_type": "financing", "ucc_state": "PA", "ucc_debtor": "BM REHAB & NURSING CENTER LLC",
              "lender": "DMT SPE I LLC", "acquisition_date": "2026-07-08", "ccns": ["395917"]}]
    categorize(deals, owner_starts, today=date(2026, 10, 21))
    assert deals[1]["deal_type"] == "refinancing"                  # matcher ccns on a notice don't count
    categorize(deals, owner_starts, today=date(2026, 10, 21), notices=[deals[0]])
    assert deals[1]["deal_type"] == "acquisition_financing"
    assert owner_starts == {"395917": {date(2014, 1, 1)}}          # caller's dict untouched


# ── Audit 2026-10-21: labels that misread what a filing says ──

def test_operator_as_secured_party_is_an_operations_transfer():
    from pipeline.ucc_category import categorize, is_operator
    assert is_operator("CUTLER BAY SNF OPERATING LLC", "EAST RIDGE RETIREMENT VILLAGE, INC.")
    assert not is_operator("HEALTHCARE FINANCING OF AMERICA, LLC", "INTEGRATIVE HEALTH & REHAB LLC")
    assert not is_operator("SOVRAN HEALTH & REHAB CENTER, LLC",            # the debtor itself
                           "The Laurels of Gahanna, LLC, Sovran Health & Rehab Center, LLC")
    assert not is_operator("WASHINGTON OPERATIONS ASSOCIATES LL", "EMRYS TALLOWAY")  # a person's filing
    deals = [{"source_type": "ucc", "deal_type": "financing", "ucc_state": "FL", "ucc_debtor": "EAST RIDGE RETIREMENT VILLAGE, INC.",
              "lender": "CUTLER BAY SNF OPERATING LLC", "acquisition_date": "2025-06-23", "ccns": ["105508"]}]
    categorize(deals, {"105508": {date(2010, 4, 19)}}, today=date(2025, 6, 30))
    assert deals[0]["deal_type"] == "operations_transfer"            # was "refinancing" of the 2010 owner


def test_trust_added_next_to_owner_is_not_a_sale():
    from pipeline.ucc_category import owner_start_dates
    rows = [("105910", "CORAL REEF CENTER HOLDINGS LLC", date(2021, 3, 2)),
            ("105910", "MZM 2017 TRUST", date(2025, 2, 20)),
            ("366432", "IRREVOCABLE TRUST AGREEMENT OF BARRY A. KOHN", date(2024, 2, 15)),
            ("366432", "CHASE M. KOHN IRREVOCABLE TRUST", date(2024, 11, 1)),
            ("777777", "OLD OWNER LLC", date(2010, 1, 1)),
            ("777777", "NEW BUYER LLC", date(2025, 1, 1)),
            ("777777", "BUYER FAMILY TRUST", date(2025, 1, 1))]
    assert owner_start_dates(rows) == {"105910": {date(2021, 3, 2)}, "366432": {date(2024, 2, 15)},
                                       "777777": {date(2010, 1, 1), date(2025, 1, 1)}}


def test_equipment_lessors_named_like_healthcare_lenders():
    for name in ("LEAF CAPITAL FUNDING, LLC AND/OR ITS ASSIGNS", "MED ONE CAPITAL FUNDING, LLC",
                 "FIRST AMERICAN CAPITAL GROUP CORPORATION", "COACTIV CAPITAL PARTNERS, INC."):
        assert classify_secured_party(name).category == LenderCategory.EQUIPMENT_VENDOR, name
    assert classify_secured_party("CAPITAL FUNDING, LLC, AS AGENT").category == LenderCategory.REAL_ESTATE


def test_alert_title_from_another_story_counts_as_snippet():
    url = "https://skillednursingnews.com/2026/06/temperature-check-financing-is-top-factor-behind-stalled-nursing-home-deals/"
    assert rss.looks_like_snippet("Charlotte-area nursing homes, bringing operations to 32 locations with more", url)
    assert not rss.looks_like_snippet("Temperature Check: Financing Is Top Factor Behind Stalled Nursing Home Deals", url)
    assert not rss.looks_like_snippet("Company Announcements", "https://markets.ft.com/data/announce/detail?dockey=600-2026")


def test_same_sale_pairs_news_and_8k_on_seller_and_price(monkeypatch):
    import pipeline.same_sale as same_sale
    row = lambda i, src, buyer, value: {"id": i, "acquiring_entity": buyer, "seller_entity": "National Health Investors",
                                        "operator_names": None, "facility_names": None, "states": [], "facility_count": 35,
                                        "deal_value_m": value, "acquisition_date": date(2026, 7, 1), "stage": "detected",
                                        "ucc_confirmed": False, "extraction_model": None, "created_at": None,
                                        "source_type": src, "url": ""}
    deals = {"a": row("a", "edgar", "NHC/Op, L.P", 560.0), "b": row("b", "rss", None, 560.0), "c": row("c", "rss", None, 19.0)}
    monkeypatch.setattr(same_sale, "_load", lambda conn: deals)
    auto, review = same_sale.find_pairs(None)
    assert [(x["id"], y["id"]) for x, y, _ in auto] == [("a", "b")] and not review



def test_same_sale_keeps_existing_card_over_new_one(monkeypatch):
    """2026-11-30: a new two-home news card (held for review) absorbed the two
    approved one-home cards it matched and took them off the site. The
    existing card is kept; a new card wider than the existing one goes to
    review instead of being merged."""
    import pipeline.same_sale as same_sale
    row = lambda i, homes, filled: {"id": i, "acquiring_entity": "Infinite Care and Emerald Group",
                                    "seller_entity": "Hagler", "operator_names": None, "facility_names": homes,
                                    "states": ["NY"], "facility_count": len(homes), "deal_value_m": filled,
                                    "acquisition_date": None, "stage": "detected", "ucc_confirmed": False,
                                    "extraction_model": None, "created_at": None, "source_type": "rss", "url": ""}
    deals = {"old": row("old", ["Beth Abraham Center"], None),
             "new": row("new", ["Beth Abraham Center"], 89.0)}
    monkeypatch.setattr(same_sale, "_load", lambda conn: deals)
    merged = []
    monkeypatch.setattr(same_sale, "merge", lambda keep, drop, conn: merged.append((keep["id"], drop["id"])) or True)
    assert same_sale.resolve_new_deals(None, ["new"]) == (1, 0)
    assert merged == [("old", "new")]          # the new row is the richer one, but the existing card stays

    deals["new"] = row("new", ["Beth Abraham Center", "Holliswood Center"], 177.5)
    merged.clear()
    assert same_sale.resolve_new_deals(None, ["new"]) == (0, 1) and not merged

# ── Grounding and CCN guards (audit 2026-10-21) ───────────────
# Claude filled fields from its own knowledge (homes a notice never names, a
# buyer from a different story); CHOW's repeat-sale suffix made CCNs that
# match no home; news deals were linked to a namesake home in another town.

def test_grounding_drops_what_the_source_never_says():
    from pipeline.grounding import ground
    text = ("Cliveden Nursing and Rehabilitation Center and Tucker House Nursing and Rehabilitation "
            "Center in Philadelphia were sold by Cliveden Operating LLC to Gem Care Partners for $14,500,000.")
    deal = {"acquiring_entity": "Gem Care Partners", "seller_entity": "Cliveden Operating LLC",
            "facility_names": ["Cliveden Nursing and Rehabilitation Center", "Tucker House Nursing and Rehabilitation Center",
                               "Maplewood Nursing and Rehabilitation Center"], "deal_value_m": 14.5}
    named = list(deal["facility_names"])
    out = ground(deal, text)
    assert out["facility_names"] == named[:2] and out["deal_value_m"] == 14.5
    assert ground({"acquiring_entity": "PACS Group", "facility_names": [], "deal_value_m": None},
                  "Earnings call highlights: revenue grew 12%.") is None
    # An anonymous story stays
    assert ground({"acquiring_entity": None, "facility_names": [], "deal_value_m": None}, "A 32-unit community in Utah sold.")
    # A lender the story never names is dropped (Sabra, "Creekridge Capital")
    out = ground({"acquiring_entity": "Sabra Health Care REIT", "lender": "Creekridge Capital",
                  "facility_names": [], "deal_value_m": None}, "Sabra Health Care REIT bought two homes.")
    assert out["lender"] is None and out["acquiring_entity"] == "Sabra Health Care REIT"


def test_grounding_reads_prices_as_filings_write_them():
    from pipeline.grounding import value_in_text
    assert value_in_text(14.5, "purchase price of $14,500, excluding closing costs")   # SEC table, thousands
    assert value_in_text(0.11, "Consideration: $ _______111,688.89___")                # Alabama notice form
    assert value_in_text(0.47, "___468,957.14______$")
    assert value_in_text(30.0, "$18 million for the operations and $12 million for the real estate")
    assert not value_in_text(10.4, "sold for $15 million")


def test_chow_repeat_sale_suffix_is_the_same_home():
    assert chow.home_ccn("475025B") == "475025"
    assert chow.home_ccn("335331001") == "335331"
    assert chow.home_ccn(" 05a123 ") == "05A123"


def test_named_home_must_agree_with_linked_home():
    from pipeline.cms_confirm import facility_names_agree
    assert facility_names_agree("Optalis Health and Rehabilitation of Three", "OPTALIS HEALTH AND REHABILITATION OF THREE RIVERS")
    assert facility_names_agree("Vista Grande Villa", "VISTA GRANDE VILLA")
    assert not facility_names_agree("Moldaw Residences", "ESKATON VILLAGE CARMICHAEL")


def test_consistency_check_finds_the_audit_mistakes():
    from scripts.consistency_check import issues
    homes = {"075183": {"name": "ESKATON VILLAGE CARMICHAEL", "city": "CARMICHAEL", "state": "CA", "owners": []},
             "015147": {"name": "GLENWOOD POST ACUTE", "city": "BIRMINGHAM", "state": "AL", "owners": []}}
    deal = lambda i, **kw: {"id": i, "source_type": "rss", "states": ["CA"], "acquisition_date": "2026-06-01",
                            "facility_names": [], "ccns": [], **kw}
    found = {(k, i) for k, i, _ in issues({"facilities": homes, "deals": [
        deal("moldaw", facility_names=["Moldaw Residences"], ccns=["075183"]),
        deal("glenwood", source_type="con", states=["AL"], facility_names=["Glenwood Post Acute"], ccns=["015147"],
             acquiring_entity="211-213 Ana Drive Opco", seller_entity="211-213 Ana Drive Opco, LLC"),
        deal("chow-ut", source_type="chow", ccns=["015147"]),
    ]})}
    assert found == {("home_not_named", "moldaw"), ("buyer_is_seller", "glenwood"), ("home_in_other_state", "chow-ut")}


def test_cms_owner_must_be_the_buyer_side_to_confirm():
    from pipeline.deal_labels import cms_event
    class Cms:
        def __init__(self, owner, start): self.ev = {"date": start, "owner": owner, "owner_count": 1, "ccn": "145445",
                                                     "source": "CMS ownership data", "facility": None}
        def new_owner(self, ccns, when): return dict(self.ev)
    deal = {"deal_type": "ownership_change", "ccns": ["145445"], "acquisition_date": "2025-10-01",
            "acquiring_entity": "Accolade Healthcare of Waterloo", "seller_entity": "Monroe County, Illinois"}
    assert cms_event(deal, Cms("MONROE COUNTY", "2025-12-01")) is None          # the seller
    assert cms_event(deal, Cms("SH OPCO HOLDCO LLC", "2025-04-19")) is None     # unrelated, months before
    assert cms_event(deal, Cms("ACCOLADE HEALTHCARE OF WATERLOO LLC", "2025-04-19"))  # the buyer, early
    assert cms_event(deal, Cms("ARIA HOLDCO LLC", "2025-11-15"))                # a parent, after closing


def test_ucc_filing_is_on_file_not_confirmed():
    from pipeline.deal_labels import status
    assert status({"source_type": "ucc"}, None)["status"] == "on_file"


def test_news_lease_transition_is_a_lease_not_a_sale():
    from pipeline.deal_labels import transaction_type
    d = {"source_type": "rss", "deal_type": "ownership_change", "acquiring_entity": "Saber Healthcare",
         "seller_entity": "Ciena",
         "summary": "Omega Healthcare Investors completed a lease transition during Q2 2026, moving 18 leased "
                    "Laurels portfolio facilities from Ciena to Saber Healthcare's master lease. This was an "
                    "operator change, not a sale."}
    assert transaction_type(d) == "lease"


def test_true_filings_that_are_not_deals_are_non_deal_liens():
    from datetime import date
    from pipeline.deal_labels import is_not_a_deal
    today = date(2026, 10, 21)
    old = {"source_type": "ucc", "ucc_state": "NY", "individual_filing": True, "deal_type": "financing",
           "acquisition_date": "2007-05-14", "lender": "MANUFACTURERS & TRADERS TRUST COMPANY", "lender_category": "Bank"}
    assert is_not_a_deal(old, today)
    # A nursing home lender's filing against an owner stays (Elderwood)
    assert not is_not_a_deal({**old, "lender": "CAPITAL FINANCE, LLC", "lender_category": "Healthcare RE / HUD lender"}, today)
    assert not is_not_a_deal({**old, "lender": "BANK OF AMERICA, N.A., AS ADMINISTRATIVE AGENT"}, today)
    # So does one CMS dates put near a sale, and a recent one
    assert not is_not_a_deal({**old, "deal_type": "acquisition_financing"}, today)
    assert not is_not_a_deal({**old, "acquisition_date": "2025-09-25"}, today)
    # NY nursing home banks that sort as plain banks stay (fresh sample 2026-10-21)
    for lender in ("VNB NEW YORK, LLC", "BANK HAPOALIM B.M.", "SIGNATURE BANK", "THE PRIVATEBANK AND TRUST COMPANY"):
        assert not is_not_a_deal({**old, "lender": lender}, today)
    # Equipment and vendor liens don't
    assert is_not_a_deal({**old, "individual_filing": False, "lender": "RED-D-ARC INC"}, today)
    assert is_not_a_deal({**old, "individual_filing": False, "lender": "AIRX FERGUSON"}, today)
    fl = {"source_type": "ucc", "ucc_state": "FL", "ccns": None, "deal_type": "financing"}
    assert is_not_a_deal({**fl, "ucc_debtor": "ORLANDO SCHOOL OF NURSING LLC.", "lender": "TARGETED EDUCATION FINANCE FUND LLC"}, today)
    assert is_not_a_deal({**fl, "ucc_debtor": "JOY LIFE NURSING, INC., A FLORIDA CORPORATION", "lender": "DAMAS MIRIAM"}, today)
    assert is_not_a_deal({**fl, "ucc_debtor": "SKILLED NURSING SERVICES INC", "lender": "BITTY ADVANCE 2, LLC"}, today)
    # A new property company CMS doesn't list yet stays
    assert not is_not_a_deal({**fl, "ucc_debtor": "STUART FL PROPCO II LLC", "lender": "CAPITAL FUNDING, LLC"}, today)
    assert not is_not_a_deal({**fl, "ucc_debtor": "PINES NURSING HOME 2015, LLC", "lender": "OPTIMUMBANK"}, today)
    assert not is_not_a_deal({**fl, "ucc_debtor": "TAYLOR SNF PROPCO LLC", "lender": "FORBRIGHT BANK, AS AGENT"}, today)
    # A deal's assisted living and physician companies, in any state (spot check 2026-10-26)
    wo = {"source_type": "ucc", "ucc_state": "PA", "ccns": None, "deal_type": "financing",
          "lender": "WHITE OAK HEALTHCARE FINANCE, LLC, AS ADMINISTRATIVE AGENT"}
    for debtor in ("WSSH PHYSICIAN SERVICES MSO, LLC", "WSSH LTC ACO LEAD, LLC", "WSSH IP, LLC",
                   "BETHEL ASSISTED LIVING LLC", "MOUNTAIN HOME AL OPCO LLC"):
        assert is_not_a_deal({**wo, "ucc_debtor": debtor}, today)
    assert not is_not_a_deal({**wo, "ucc_debtor": "1770 BARLEY RD. OPCO, LLC"}, today)
    assert not is_not_a_deal({**wo, "ucc_debtor": "BETHEL SKILLED CARE LLC"}, today)
    # linked to a home, it stays
    assert not is_not_a_deal({**wo, "ucc_debtor": "BETHEL ASSISTED LIVING LLC", "ccns": ["555924"]}, today)


def test_oh_lender_list_drops_the_homes_own_entities():
    from scripts.export_deals import clean_lender
    assert clean_lender("OTTAWA SNF OPCO LLC\n\nMetropolitan Commercial Bank, as Agent") == "Metropolitan Commercial Bank, as Agent"
    assert clean_lender("LANCASTER POLLARD MORTGAGE COMPANY\n\nSECRETARY OF HOUSING AND URBAN DEVELOPMENT") == \
        "LANCASTER POLLARD MORTGAGE COMPANY; SECRETARY OF HOUSING AND URBAN DEVELOPMENT"
    assert clean_lender("FORBRIGHT BANK") == "FORBRIGHT BANK"


def test_ucc_match_needs_the_distinctive_words_to_agree():
    from datetime import date
    from ucc.base import UCCFiling
    from ucc.integrator import ExistingDeal, match_against_existing_deals
    f = lambda debtor: UCCFiling(state="PA", debtor_name=debtor, secured_party_name="X BANK",
                                 filing_number="1", filing_date=date(2025, 5, 21))
    deal = lambda name, **kw: ExistingDeal(id=1, operator_names=[name], facility_names=[],
                                           acquisition_date=kw.get("on", date(2025, 3, 1)), states=kw.get("states", ["PA"]))
    # Same words but the home's: Havencrest is not Oak Glen, Valley is not Apple Valley
    assert match_against_existing_deals(f("HAVENCREST REHABILITATION AND HEALTHCARE CENTER"),
                                        [deal("OAK GLEN HEALTHCARE AND REHABILITATION CENTER LLC")]) is None
    assert match_against_existing_deals(f("VALLEY POST-ACUTE AND REHAB LLC"), [deal("Apple Valley Post-Acute Rehab")]) is None
    # The same entity still matches across punctuation and OPCO/LLC
    assert match_against_existing_deals(f("4401 HAVERFORD AVENUE LLC"), [deal("4401 Haverford Avenue OPCO")])
    assert match_against_existing_deals(f("QUALITY LIFE SERVICES – SARVER, LLC"), [deal("QUALITY LIFE SERVICES SARVER LLC")])
    # A deal with no date and no state matches nothing (Sabra / Communicare)
    assert match_against_existing_deals(f("ONYX WELLNESS CENTER LLC"), [deal("ONYX WELLNESS CENTER LLC", on=None, states=[])]) is None


def test_several_debtors_on_one_filing_are_split_after_company_suffixes():
    from scripts.enrich_ucc_facility_names import split_debtors
    assert split_debtors("670 OH OPCO LLC, 600 NORTH BRUSH OPCO LLC") == ["670 OH OPCO LLC", "600 NORTH BRUSH OPCO LLC"]
    assert split_debtors("Schroer Properties of Newark South Inc, Altercare Newark South Inc") == \
        ["Schroer Properties of Newark South Inc", "Altercare Newark South Inc"]
    # A comma before the suffix is part of one name
    assert split_debtors("Oak Hills Manor, LLC") == ["Oak Hills Manor, LLC"]
    assert split_debtors("FORBRIGHT BANK") == ["FORBRIGHT BANK"]


def test_new_licensee_names_skip_buyers_chow_already_lists():
    from scraper.licensee_names import new_licensee_names

    class Cur:
        def __init__(self): self.n = 0
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def execute(self, sql, params=None): self.n += 1
        def fetchall(self):
            return {1: [("365380", "670 OH OPCO LLC")],                       # legal name changed
                    2: [("365510", "600 NORTH BRUSH OPCO LLC"), ("366000", "OLD OWNER LLC")],
                    3: [("366000", "OLD OWNER, LLC")]}[self.n]                 # CHOW already lists it
    class Conn:
        def cursor(self): return self.c
    conn = Conn(); conn.c = Cur()
    assert new_licensee_names(conn, "OH") == ["600 NORTH BRUSH OPCO LLC", "670 OH OPCO LLC"]


def test_ucc_debtors_named_by_street_address_or_town_link_to_the_home():
    """MD operators name homes' companies by address ("9101 SECOND AVENUE
    OPERATIONS LLC") or town ("DENTON MD PROPCO LLC"); 79 of 164 MD
    filings went unlinked without these rules (2026-10-21)."""
    from scripts.enrich_ucc_facility_names import _address_key, _address_match, _town_candidates
    assert _address_key("9101 SECOND AVENUE OPERATIONS LLC") == _address_key("9101 SECOND AVE") == ("9101", "SECOND")
    assert _address_key("22 S. ATHOL STREET, LLC") == ("22", "ATHOL")
    assert _address_key("ACME OPCO LLC") is None
    by_state = {("address", "MD", ("9101", "SECOND")): [("215060", "WOODSIDE")],
                ("address", "MD", ("1", "MAIN")): [("A", "X"), ("B", "Y")],
                ("city", "MD", "DENTON"): [("215999", "DENTON NURSING")]}
    assert _address_match("9101 SECOND AVENUE OPERATIONS, LLC", "MD", by_state) == ("215060", "WOODSIDE")
    assert _address_match("1 MAIN STREET LLC", "MD", by_state) is None  # two homes there
    assert _address_match("9101 SECOND AVENUE OPERATIONS LLC", "VA", by_state) is None
    assert _town_candidates("DENTON MD PROPCO LLC", "MD", by_state) == {("215999", "DENTON NURSING")}


def test_every_ucc_state_on_the_site_has_a_portal_link():
    """AZ, CO and MD records shipped the raw ucc://XX/... key, which no
    browser opens (2026-10-21); any state with UCC records needs a page."""
    from scripts.export_deals import UCC_PORTAL_URLS
    for state in ("NY", "KY", "OH", "PA", "NJ", "CA", "FL", "OR", "AR", "NM", "RI", "ID", "AZ", "CO", "MD",
                  "WI", "MO", "IN", "WV", "MA"):
        assert UCC_PORTAL_URLS[state].startswith("https://"), state


def test_ucc_debtor_matches_a_unique_cms_legal_name_2026_10_22():
    """The matcher never read legal business names: "EPWORTH REHABILITATION
    AND HEALTHCARE LLC" is Cedarwood's licensed company, but neither its
    facility nor its owner names match. Exactly one home in the state, or no
    legal-name answer."""
    from matcher import ownership

    class Cur:
        def __init__(self, rows): self.rows, self.description = rows, []
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def execute(self, sql, params=None): self.sql = sql
        def fetchall(self): return self.rows if "cms_facilities" in self.sql else []

    class Conn:
        def __init__(self, rows): self.rows = rows
        def cursor(self): return Cur(self.rows)

    cedarwood = ("395393", "CEDARWOOD REHABILITATION & HEALTHCARE CENTER", "Epworth Rehabilitation and Healthcare, LLC", "PA")
    deal = {"extraction_model": "ucc_filing", "states": ["PA"],
            "operator_names": ["EPWORTH REHABILITATION AND HEALTHCARE L.L.C."]}
    m = ownership.match_deal(deal, Conn([cedarwood, ("395000", "OTHER", "Other Care LLC", "PA")]))
    assert [(x["ccn"], x["match_method"], x["match_score"]) for x in m] == [("395393", "legal_name_exact", 100)]

    # two homes with that legal name: no legal-name answer, fuzzy scoring runs instead
    twin = ("395999", "SECOND HOME", "EPWORTH REHABILITATION AND HEALTHCARE LLC", "PA")
    assert ownership._legal_name_match(deal, Conn([cedarwood, twin])) is None
    # a name that only shares words isn't equal
    assert ownership._legal_name_match({**deal, "operator_names": ["EPWORTH REALTY LLC"]}, Conn([cedarwood])) is None
    # a one-word name is too thin once the suffix is gone: Corporation vs LLC
    fair_oaks = ("555153", "FAIR OAKS HEALTHCARE CENTER", "MACKENZIE LLC", "CA")
    assert ownership._legal_name_match({**deal, "states": ["CA"], "operator_names": ["MACKENZIE CORPORATION"]},
                                       Conn([fair_oaks])) is None
    # only UCC deals use it
    assert ownership.match_deal({**deal, "extraction_model": "chow_direct"}, Conn([cedarwood])) == []


# ── WI / MO browser-session debtor search (added 2026-10-27) ──

def test_wi_rows_and_search_name():
    from ucc.wi import rows_to_filings, search_name
    assert search_name("ARIA AT VILLA PINES, LLC") == "ARIA AT VILLA PINES"
    assert search_name("Avina Holdings Co. Inc.") == "Avina Holdings"
    f, = rows_to_filings([{"lienNumber": "250008123456", "filingType": "UCC1 Financing Statement",
                           "filingDate": "08/08/2025 10:15", "lapseDate": "08/08/2030", "lienStatus": "Active",
                           "city": "MILWAUKEE", "state": "WI", "fullName": "AVINA OF MILWAUKEE LLC",
                           "securedPartyFullName": "CIBC BANK USA"},
                          {"lienNumber": None, "fullName": "NO NUMBER LLC"}], "AVINA")
    assert (f.debtor_name, f.secured_party_name, f.filing_type) == ("AVINA OF MILWAUKEE LLC", "CIBC BANK USA", "UCC-1")
    assert f.filing_date == date(2025, 8, 8) and f.lapse_date == date(2030, 8, 8) and f.raw["address"] == "MILWAUKEE, WI"


def test_mo_rows_need_a_secured_party_from_the_image():
    from ucc.mo import rows_to_filings
    rows = [{"fileNo": "20251209001618885", "debtor": "Aspire Senior Living Advance, LLC", "address": "ADVANCE, MO",
             "date": "12/9/2025", "status": "Unlapsed",
             "parsed": {"form": "UCC1", "secured_party": "Advance Real Estate, Inc.", "collateral": "Tenant Items"}},
            {"fileNo": "20220609002451586", "debtor": "Aspire Senior Living Advance, LLC", "date": "6/9/2022",
             "status": "Unlapsed"}]                     # older than 2 years: no image, so no lender
    f, = rows_to_filings(rows, "ASPIRE SENIOR LIVING ADVANCE")
    assert (f.secured_party_name, f.filing_type, f.filing_date) == ("Advance Real Estate, Inc.", "UCC-1", date(2025, 12, 9))
    assert f.status == "active" and f.raw["collateral"] == "Tenant Items"
    assert f.collateral_description is None     # main.py would read it as facility names


def test_mo_service_supplier_liens_are_not_deals():
    from ucc.lender_classifier import classify_secured_party, LenderCategory
    for name in ["Express Medical Transportation LLC", "Clean Laundry Funding, a division of Western State Bank",
                 "Access Systems, Inc", "RJ Kool Company", "PWS THE LAUNDRY COMPANY"]:
        assert classify_secured_party(name).category == LenderCategory.EQUIPMENT_VENDOR, name
    assert classify_secured_party("CAPITAL FINANCE, LLC, AS AGENT").category != LenderCategory.EQUIPMENT_VENDOR


# ── Fuzzy dedup revived removed records (fixed 2026-11-05) ────
# A Q3 earnings repost fuzzy-matched a dismissed or merged row, which was kept
# and then re-staged by CMS matching: 4 removed records came back in one run.
def test_fuzzy_dedup_only_compares_live_rows():
    from pipeline.dedup import find_and_resolve_fuzzy_duplicate
    seen = []

    class Cur:
        description = [("id",), ("acquiring_entity",)]
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def execute(self, sql, args=None): seen.append(sql)
        def fetchone(self): return ("new", "LTC Properties")
        def fetchall(self): return []

    class Conn:
        def cursor(self): return Cur()

    find_and_resolve_fuzzy_duplicate("new", Conn())
    candidates = seen[-1]
    assert "stage <> 'dismissed'" in candidates and "merged_into IS NULL" in candidates


# --- PA licence applications: 5%+ owner list (2026-11-09) ---

def test_pa_con_typed_owner_answer_wins_over_attachment(monkeypatch):
    """Chandler Hall typed its owners and attached a management agreement:
    the typed answer is what gets read, and no attachment is fetched."""
    import scraper.con_pa as con_pa
    seen = {}
    monkeypatch.setattr(con_pa, "_read_owners", lambda block: seen.setdefault("block", block) and [])

    class NoFetch:
        def get(self, *a, **k):
            raise AssertionError("attachment fetched although the owners were typed")

    app = {"owners_file": "Management Agreement.pdf", "owners_text": "Lynn Jerath (indirect owner)"}
    con_pa.fetch_owners(NoFetch(), 1, app)
    assert seen["block"] == {"type": "text", "text": "Lynn Jerath (indirect owner)"}

    seen.clear()
    con_pa.fetch_owners(NoFetch(), 1, {"owners_file": "", "owners_text": "See attached"})
    assert not seen


def test_pa_con_owners_reach_summary_and_operator_names():
    import scraper.con_pa as con_pa
    app = {"facility": "Cedar Haven", "city": "Lebanon", "county": "Lebanon", "applicant": "Cedar Haven Healthcare Center LLC",
           "start_date": None, "previous_license": "", "previous_name": "", "beds": "", "landlord": "", "landlord_state": "",
           "manager": "", "owners": [{"name": "PA 5785 LLC", "kind": "organization"},
                                     {"name": "Gabriel Sebbag", "kind": "person"}]}
    deal = con_pa._application_deal(1, "09/21/2026", app)
    assert "Owners with 5% or more, per the application's ownership list: PA 5785 LLC; Gabriel Sebbag." in deal["raw_text"]
    assert "PA 5785 LLC" in deal["operator_names"] and "Gabriel Sebbag" not in deal["operator_names"]


# --- UCC loan context (2026-11-09) ---

def _ucc(debtor, lender, filed, deal_type="refinancing", ccns=None, state="NY"):
    return {"source_type": "ucc", "deal_type": deal_type, "ucc_state": state, "ucc_debtor": debtor,
            "lender": lender, "acquisition_date": filed, "ccns": ccns or []}


def test_ucc_context_hud_takeout_of_bridge_loan():
    from datetime import date
    from pipeline import ucc_context
    old = _ucc("Maple Opco LLC", "CAPITAL FUNDING, LLC, ITS SUCCESSORS AND ASSIGNS", "2023-02-01")
    new = _ucc("Maple Opco LLC", "SECRETARY OF HOUSING AND URBAN DEVELOPMENT", "2025-06-01", ccns=["335000"])
    idx = ucc_context.index([old, new])
    ctx = ucc_context.context(new, idx, {"335000": {date(2022, 12, 1)}})
    assert ctx["label"] == "Likely HUD takeout of a bridge loan"
    assert ctx["line"] == "Likely HUD takeout of a bridge loan · replaces Capital Funding (2023) · owner since Dec 2022"
    assert ctx["prior"][0]["lender"] == "Capital Funding"
    assert "HUD-insured" in ctx["collateral_guess"]


def test_ucc_context_same_lender_family_and_unknown_lenders_are_not_switches():
    from pipeline import ucc_context
    rows = [_ucc("Birch LLC", "GREYSTONE MONTICELLO FUNDING SH-77", "2024-01-01"),
            _ucc("Birch LLC", "1224 ROSSMOOR PARKWAY WC, LLC", "2024-06-01"),
            _ucc("Birch LLC", "GMCC I, LLC", "2025-01-01")]
    ctx = ucc_context.context(rows[2], ucc_context.index(rows), {})
    assert ctx["prior"] == [] and ctx["label"] == "Likely new loan for an existing owner"


def test_ucc_context_receivables_line_sits_alongside_and_portfolio_counts():
    from pipeline import ucc_context
    rows = [_ucc("Oak LLC", "FIFTH THIRD BANK", "2021-03-01")] + \
        [_ucc(n, "WHITE OAK HEALTHCARE FINANCE, LLC, AS AGENT", "2026-10-14") for n in ("Oak LLC", "Elm LLC", "Ash LLC")]
    ctx = ucc_context.context(rows[1], ucc_context.index(rows), {})
    assert ctx["label"] == "Likely a working-capital line"
    assert "alongside Fifth Third Bank (2021)" in ctx["line"] and "1 of 3 same-day filings" in ctx["line"]
    assert ctx["portfolio"]["borrowers"] == ["Ash LLC", "Elm LLC"]


def test_ny_con_apps_keeps_new_operator_and_control_transfers():
    from scraper.con_ny_apps import classify, interest_pct, to_deal
    base = {"facility_type": "Residential Health Care Facility", "project_status": "Under Review",
            "submission_type_s": "Application - Full Review - Establishment - Change in Ownership"}
    new_op = {**base, "current_operator_name": "Amsterdam Nursing Home Corporation (1992)",
              "proposed_operator_name": "Amsterdam Operations Associates, LLC",
              "project_description": "Establish Amsterdam Operations Associates, LLC as the new operator of X"}
    assert classify(new_op) == "new_operator"
    same = {**base, "current_operator_name": "Penfield Place, LLC", "proposed_operator_name": "Penfield Place, LLC",
            "project_description": "Transfer 90.1% ownership interest from one withdrawing member to the sole remaining member"}
    assert classify(same) == "interest"
    small = {**same, "submission_type_s": "Notice - Transfer of Ownership Interest",
             "project_description": "Transfer 20% ownership interest from one withdrawing member"}
    assert classify(small) is None
    assert classify({**new_op, "project_status": "Withdrawn"}) is None
    assert interest_pct("Transfer 50.095% ownership interest to two members") == 50.095
    d = to_deal({**new_op, "con_project_number": "262161", "application_received_date": "2026-10-28T00:00:00.000",
                 "facility_name": "Amsterdam Nursing Home Corp (1992)"}, "new_operator")
    assert d["acquiring_entity"] == "Amsterdam Operations Associates, LLC" and d["_con_id"] == "NY-262161"
    assert "pending sale" in d["raw_text"]


def test_nc_licence_xlsx_rows():
    import io
    from openpyxl import Workbook
    from scraper.licence_lists import parse_nc_xlsx
    wb = Workbook(); ws = wb.active
    ws.append([None, None, None, "Nursing Homes Facilities"])
    ws.append(["County", "License #", None, None, "DBA Name", "Name of Licensee Legal Name", None, "Administrator Name",
               None, "Facility Contact Number", "Facility Fax", "Site Address", "Site City"])
    ws.append(["Davidson", "NH0099", None, None, "Abbotts Creek Center", "SunBridge Regency-North Carolina LLC", None,
               "A", None, "", "", "877 Hill Everhart Rd.", "Lexington"])
    ws.append(["Wake", "HAL-001", None, None, "Not a nursing home", "X LLC"])
    buf = io.BytesIO(); wb.save(buf)
    rows = parse_nc_xlsx(buf.getvalue())
    assert rows == [{"ccn": None, "licensee": "SunBridge Regency-North Carolina LLC", "licence_date": None,
                     "facility": "Abbotts Creek Center", "city": "Lexington", "address": "877 Hill Everhart Rd."}]


def test_oh_licence_csv_cr_records_and_two_owners():
    """ODH's CSV export ends records in a bare CR and has HTML after the last
    one; a home listed with two owners keeps both."""
    from scraper.licence_lists import parse_oh_csv
    cols = ["NAME", "FACID", "STATEID", "MCARE_ID", "TELEPHONE", "FAXPHONE", "FACEMAIL", "ABBREV", "ADDRESS",
            "FAC_CITY", "FAC_ST", "FAC_ZIP", "FACTYPE", "OPERSTDESC", "CLOSEDDATE", "CNTYNAME", "LIC_BED_TOTAL",
            "OPENDATE", "BED_EFFECTIVE_DATE", "CERT_BED_TOTAL", "OWNCOMP", "OWNPHONE", "OWNADDR", "OWNCITY",
            "OWNST", "OWNZIP", "PRIMARYOWN", "OWNEROFCODE"]

    def rec(name, facid, owner, status="ACTIVE"):
        r = dict.fromkeys(cols, "")
        r.update(NAME=name, FACID=facid, ADDRESS="1 MAIN ST", FAC_CITY="XENIA", OPERSTDESC=status, OWNCOMP=owner)
        return "\r" + ",".join(f'"{r[c]}"' for c in cols)

    text = (",".join(f'"{c}"' for c in cols)
            + rec("REST HAVEN", "OHL1", "VOIERS ENTERPRISES, INC.") + rec("REST HAVEN", "OHL1", "REST HAVEN  NURSING HOME, INC.")
            + rec("ABACO", "OHL2", 'LONGTERM ""LODGING"", INC.') + rec("GONE", "OHL3", "X LLC", status="CLOSED")
            + '\r\n<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.0 Transitional//EN"><form name="Form1">')
    rows = {r["facility"]: r for r in parse_oh_csv(text)}
    assert set(rows) == {"REST HAVEN", "ABACO"}
    assert rows["REST HAVEN"]["licensee"] == "REST HAVEN NURSING HOME, INC. / VOIERS ENTERPRISES, INC."
    assert rows["ABACO"]["licensee"] == 'LONGTERM "LODGING", INC.'
    assert rows["ABACO"]["licence_date"] is None and rows["ABACO"]["address"] == "1 MAIN ST"


def test_mi_licence_rows_take_licensee_and_original_effective_date():
    from datetime import date
    from scraper.licence_lists import BROWSER_STATES, licence_list_deals, parse_browser_file
    state, rows = parse_browser_file({"state": "MI", "rows": [
        {"licenseName": "ABERDEEN REHABILITATION", "addressLine1": "5500 FORT ST", "city": "TRENTON",
         "licenseeEntityName": "SANA HEALTH, INC.", "originalEffectiveDate": "2008-06-25T00:00:00",
         "primaryStatus": "ACTIVE"},
        {"licenseName": "NO LICENSEE", "addressLine1": "1 A ST", "city": "X", "licenseeEntityName": None,
         "primaryStatus": "ACTIVE"}]})
    assert state == "MI" and state in BROWSER_STATES
    assert rows == [{"ccn": None, "licensee": "SANA HEALTH, INC.", "licence_date": date(2008, 6, 25),
                     "facility": "ABERDEEN REHABILITATION", "city": "TRENTON", "address": "5500 FORT ST"}]
    # main.py's loop must not try to fetch a browser-only state
    assert licence_list_deals("MI", None, lambda u: False) == []


def test_ky_and_wi_licence_xlsx_rows():
    """KY: nursing beds only (hospital acute rows dropped). WI: date row
    before the header, CCN from CERTIFICATION, owner kind suffix dropped."""
    import io
    from datetime import datetime
    from openpyxl import Workbook
    from scraper.licence_lists import parse_ky_xlsx, parse_wi_xlsx

    def xlsx(rows):
        wb = Workbook()
        for r in rows:
            wb.active.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    ky = parse_ky_xlsx(xlsx([
        ["License #", "Facility Name", "Address", "City", "OWNER", "NF", "NH"],
        [100295, "AUBURN  NURSING", "139 PEARL STREET", "AUBURN", "AUBURN OPCO LLC", 66, None],
        [100999, "SOME HOSPITAL", "1 A ST", "X", "HOSPITAL INC", None, None]]))
    assert ky == [{"ccn": None, "licensee": "AUBURN OPCO LLC", "licence_date": None,
                   "facility": "AUBURN NURSING", "city": "AUBURN", "address": "139 PEARL STREET"}]
    wi = parse_wi_xlsx(xlsx([
        [datetime(2026, 10, 22)],
        ["OWNER", "LIC#", "PROVIDER", "STREET", "CITY", "CERTIFICATION"],
        ["BEDROCK HCS AT ABBOTSFORD LLC (FOR PROFIT CORPORATION)", "2874", "ABBOTSFORD HCC", "600 E ELM ST",
         "ABBOTSFORD", "525435"],
        ["NO CCN HOME LLC (FOR PROFIT CORPORATION)", "1", "STATE ONLY", "1 B ST", "X", ""]]))
    assert wi == [{"ccn": "525435", "licensee": "BEDROCK HCS AT ABBOTSFORD LLC", "licence_date": None,
                   "facility": "ABBOTSFORD HCC", "city": "ABBOTSFORD", "address": "600 E ELM ST"}]


def test_ne_roster_text_licensee_wraps_and_ccn():
    """NE's roster PDF text: street and phone split over lines, a licensee
    that wraps, the CCN after the facility type; a home without a Medicare
    ID (veterans' home) is left out."""
    from scraper.licence_lists import parse_ne_text
    text = ("ALBION ( BOONE )  - \n68620\nGood Samaritan Society - Albion\n1222\n South \n7\nth Street\n(\n402\n) \n"
            "395-5050\n     FAX: (\n402\n) \n395-2303\nEVANGELICAL LUTHERAN GOOD \nSAMARITAN SOCIETY\n"
            "Gina Rankin, Administrator\nSNF/NF Dual \nCertification\n285197\n034001\nMedicare - \n0\n"
            "BELLEVUE ( SARPY )  - \n68123\nEastern Nebraska Veterans Home\n12505\nHARRISON TULL DR\n(\n402\n) \n"
            "595-2180\nSTATE OF NEBRASKA\nJohn Doe, Administrator\nNF Only\nNH\n0101\n")
    assert parse_ne_text(text) == [{"ccn": "285197", "licensee": "EVANGELICAL LUTHERAN GOOD SAMARITAN SOCIETY",
                                    "licence_date": None, "facility": "Good Samaritan Society - Albion",
                                    "city": "ALBION", "address": "1222 South 7 th Street"}]


def test_ks_directory_csv_uses_dba_rows_and_owner_change_dates():
    """KDADS CSV: Facility Name is the licensee only when a DBA is given;
    the Last Change Date counts only for owner/operator kinds of change."""
    from datetime import date
    from scraper.licence_lists import parse_ks_csv
    head = ("Facility Name,DBA,State ID,Facility Type,Address,City,County,State,Zipcode,Administrator Name,"
            "Inspection Results and Facility Details,Phone,Last Change Date,Last Change,Last Survey Posting Date\n")
    text = "\ufeff" + head + (
        "SALINA HEALTH CARE CENTER LLC,RIVERSTONE POST ACUTE,N1,Nursing Facility,1 MAIN ST,SALINA,SALINE,KS,"
        "67401,A B,x,785,07/10/2026,LESSEE,01/01/2026\n"
        "ACME CARE LLC,ACME HOME,N2,Nursing Facility,2 MAIN ST,TOPEKA,SHAWNEE,KS,66604,A B,x,785,"
        "04/06/2026,BED COUNT,01/01/2026\n"
        "LIFE CARE CENTER OF WICHITA,,N3,Nursing Facility,3 MAIN ST,WICHITA,SEDGWICK,KS,67208,A B,x,316,"
        "11/03/2026,ADMINISTRATOR/OPERATOR,01/01/2026\n")
    rows = parse_ks_csv(text)
    assert [r["licensee"] for r in rows] == ["SALINA HEALTH CARE CENTER LLC", "ACME CARE LLC"]
    assert rows[0]["licence_date"] == date(2026, 7, 10) and rows[0]["facility"] == "Riverstone Post Acute"
    assert rows[1]["licence_date"] is None


def test_wa_licence_number_diff_and_letter_licensee():
    """2026-11-10: WA's locator has no licensee, but a WA licence can't be
    transferred, so a new licence number is a new licensee. First read is
    the baseline; a later read with a new number is a record, its buyer
    from a DSHS letter showing that number (an older number's letter
    doesn't count); a buyer CHOW already names is left to CHOW."""
    from scraper.licence_lists import (_wa_fill_buyers, detect_changes, parse_wa_html, to_deal,
                                       wa_licensee_from_letter_text)
    page = ('<div id="content_search_results"><table><tr><th colspan="4" class="subhead">ABERDEEN</th></tr><tr>'
            '<td valign="top"><strong>Grays Harbor Health &amp; Rehabilitation Center</strong><br />License #: 1758\n'
            '</td>\n<td>\nTeresa Meyers<br />\n920 ANDERSON DRIVE<br />\nABERDEEN, WA 98520<br />\n(360) 532-5122<br />\n'
            'County: <strong>Grays Harbor</strong><br />\n<a href="http://maps.google.com/x">Directions</a></td></tr>')
    rows = parse_wa_html(page)
    assert rows == [{"facility": "Grays Harbor Health & Rehabilitation Center", "licence_no": "1758",
                     "licensee": "licence #1758", "licence_date": None,
                     "address": "920 ANDERSON DRIVE", "city": "ABERDEEN"}]
    letter = "State License #: 1758 \nLicensee Information: AVALON CARE CENTER - ABERDEEN LLC \n\nDear Administrator:"
    assert wa_licensee_from_letter_text(letter, "1758") == "AVALON CARE CENTER - ABERDEEN LLC"
    assert wa_licensee_from_letter_text(letter, "1801") is None

    rows[0]["ccn"] = "505016"
    cms = {"505016": ["920 ANDERSON DRIVE", "GRAYS HARBOR OPCO LLC"]}
    changes, snapshot = detect_changes("WA", rows, {}, cms, {}, lambda url: False)
    assert changes == [] and len(snapshot) == 1
    changes, snapshot = detect_changes("WA", rows, {"505016": "licence #1758"}, cms, {}, lambda url: False)
    assert changes == [] and len(snapshot) == 1

    new = [{**rows[0], "licence_no": "1801", "licensee": "licence #1801"}]
    changes, snapshot = detect_changes("WA", new, {"505016": "licence #1758"}, cms, {}, lambda url: False)
    assert len(changes) == 1 and snapshot == [] and changes[0]["seller"] == "GRAYS HARBOR OPCO LLC"
    kept = _wa_fill_buyers([dict(changes[0])], {"505016": "licence #1758"}, {}, [],
                           lookup=lambda n: ("NEW BUYER SNF LLC", "https://x/letter.pdf"))
    deal = to_deal("WA", kept[0])
    assert deal["acquiring_entity"] == "NEW BUYER SNF LLC" and deal["seller_entity"] == "GRAYS HARBOR OPCO LLC"
    assert "#1801 (was #1758)" in deal["raw_text"] and deal["acquisition_date"] is None
    unnamed = to_deal("WA", _wa_fill_buyers([dict(changes[0])], {}, {}, [], lookup=lambda n: (None, None))[0])
    assert unnamed["acquiring_entity"] is None and unnamed["operator_names"] == []
    settled = []
    assert _wa_fill_buyers([dict(changes[0])], {}, {"505016": ["New Buyer SNF, LLC"]}, settled,
                           lookup=lambda n: ("NEW BUYER SNF LLC", "u")) == [] and len(settled) == 1


def test_ia_licence_date_diff():
    """2026-11-10: Iowa's DIAL list names homes mostly by DBA, but a licence
    renews on the same date each year and a sale starts a new licence on the
    sale date. First read is the baseline; a renewal (same month/day) is not
    a change; an off-anniversary date is, with the buyer only when the new
    name is a company that isn't CMS's legal owner; CHOW-known buyers skip."""
    from datetime import date
    from scraper.licence_lists import _ia_deal, detect_changes, ia_related, parse_ia_json
    data = {"data": [
        {"id": 999, "name": "Accura Healthcare of Ames,  LLC", "fedNumber": "165423", "status": "Active",
         "city": "Ames", "currentLicenseDate": "2025-12-01T00:00:00", "classificationNumber": "850636"},
        {"id": 5, "name": "Iowa Veterans Home", "fedNumber": "16A002", "status": "Active",
         "city": "Marshalltown", "currentLicenseDate": "2026-01-05T00:00:00"}]}
    rows = parse_ia_json(data)
    assert len(rows) == 1 and rows[0]["licensee"] == "Accura Healthcare of Ames, LLC"
    assert rows[0]["licence_date"] == date(2025, 12, 1) and rows[0]["licence_no"] == "850636"
    cms = {"165423": ["ACCURA HEALTHCARE OF AMES LLC"]}
    no = lambda url: False
    changes, snap = detect_changes("IA", rows, {}, cms, {}, no)
    assert changes == [] and len(snap) == 1  # baseline

    renewed = [{**rows[0], "licence_date": date(2026, 12, 1), "prev_licence_date": date(2025, 12, 1)}]
    changes, snap = detect_changes("IA", renewed, {"165423": rows[0]["licensee"]}, cms, {}, no)
    assert changes == [] and len(snap) == 1

    sold = [{**rows[0], "licensee": "Ames Opco LLC", "facility": "Ames Opco LLC",
             "licence_date": date(2026, 3, 15), "prev_licence_date": date(2025, 12, 1)}]
    changes, snap = detect_changes("IA", sold, {"165423": rows[0]["licensee"]}, cms, {}, no)
    assert len(changes) == 1 and snap == [] and changes[0]["buyer"] == "Ames Opco LLC"
    changes[0]["related"] = ["Ames Opco LLC", "Opco Boone LLC"]
    deal = _ia_deal(changes[0])
    assert deal["acquiring_entity"] == "Ames Opco LLC" and deal["seller_entity"] == "ACCURA HEALTHCARE OF AMES LLC"
    assert deal["acquisition_date"] == "2026-03-15" and deal["url"].endswith("#licence-165423-2026-03-15")
    assert "groups it with Opco Boone LLC" in deal["raw_text"] and "listed as Accura" in deal["raw_text"]

    dba = [{**sold[0], "licensee": "Ames Care Center", "facility": "Ames Care Center"}]
    changes, _ = detect_changes("IA", dba, {"165423": "Ames Care Center"}, cms, {}, no)
    assert len(changes) == 1 and changes[0]["buyer"] is None
    assert _ia_deal(changes[0])["acquiring_entity"] is None

    changes, snap = detect_changes("IA", sold, {"165423": rows[0]["licensee"]}, cms,
                                   {"165423": ["AMES OPCO, LLC"]}, no)
    assert changes == [] and len(snap) == 1

    page = '<td id="entityName">\n  Opco Boone LLC(Free Standing NF/SNF)\n</td><td id="entityName">X Home(ALP)</td>'
    assert ia_related(1, get=lambda url: page) == ["Opco Boone LLC", "X Home"]


def test_ct_licence_number_diff():
    """2026-11-10: CT's eLicense roster has no licensee, but a sale issues a
    new licence number effective on the sale date. First read reports new
    numbers from the last CT_SEED_DAYS; a CHOW within 60 days is left to
    CHOW; the buyer is CMS's legal name only when CMS shows an owner
    starting within 45 days (a company name starting with a number counts)."""
    from datetime import date
    from scraper.licence_lists import _ct_deal, _ct_fill, detect_changes, parse_ct_csv
    text = ("FACILITY NAME,ADDRESS,CITY,STATE,ZIP,LICENSE NO.,STATUS,EFFECTIVE DATE,EXPIRATION DATE,\n"
            "AUTUMN LAKE HEALTHCARE AT GLEN HILL,1 GLEN HILL RD,DANBURY,CT,06811,2498,ACTIVE,09/01/2024,08/31/2026,\n"
            "OLD HOME,5 MAIN ST,HARTFORD,CT,06101,884C,ACTIVE,07/01/2009,06/30/2027,\n"
            "CLOSED HOME,9 ELM ST,HARTFORD,CT,06101,2400,INACTIVE,01/01/2025,,\n")
    rows = parse_ct_csv(text)
    assert [r["licence_no"] for r in rows] == ["2498", "884C"]
    assert rows[0]["licensee"] == "licence #2498" and rows[0]["licence_date"] == date(2024, 9, 1)
    rows[0]["ccn"], rows[1]["ccn"] = "075031", "075999"
    cms = {"075031": ["1 GLEN HILL RD OPCO LLC"], "075999": ["OLD HOME LLC"]}
    no = lambda url: False
    changes, snap = detect_changes("CT", rows, {}, cms, {}, no, today=date(2026, 11, 10))
    assert [c["licence_no"] for c in changes] == ["2498"] and len(snap) == 1
    assert changes[0]["seller"] == "1 GLEN HILL RD OPCO LLC"

    settled = []
    assert _ct_fill([dict(changes[0])], {}, {"075031": [date(2024, 9, 15)]}, {}, {}, settled) == []
    assert len(settled) == 1
    kept = _ct_fill([dict(changes[0])], {}, {}, {"075031": [date(2024, 9, 1)]},
                    {"075031": "1 GLEN HILL RD OPCO LLC"}, [])
    deal = _ct_deal(kept[0])
    assert deal["acquiring_entity"] == "1 GLEN HILL RD OPCO LLC" and deal["seller_entity"] is None
    assert deal["acquisition_date"] == "2024-09-01" and "#2498" in deal["title"]
    unnamed = _ct_deal(_ct_fill([dict(changes[0])], {}, {}, {"075031": [date(2016, 1, 1)]},
                                {"075031": "1 GLEN HILL RD OPCO LLC"}, [])[0])
    assert unnamed["acquiring_entity"] is None and unnamed["seller_entity"] == "1 GLEN HILL RD OPCO LLC"

    later = [{**rows[1], "licence_no": "2530", "licensee": "licence #2530", "licence_date": date(2026, 12, 1)}]
    changes, snap = detect_changes("CT", later, {"075999": "licence #884C"}, cms, {}, no)
    assert len(changes) == 1 and snap == []
    changes, snap = detect_changes("CT", rows[1:], {"075999": "licence #884C"}, cms, {}, no)
    assert changes == [] and len(snap) == 1


def test_cms_owner_change_screens():
    """2026-11-11 backfill screens: same-group sellers, TX public hospitals,
    trusts/districts, restructures and split same-day portfolios."""
    from datetime import date
    import scraper.cms_owner_changes as c
    assert c._family("OM HOLDCO 7 LLC") == c._family("OM HOLD CO 9 LLC") == "OM"
    assert c._family("1026 ENTERPRISES II LLC") == c._family("1026 ENTERPRISES II, LLC")
    assert c._family("MIDWEST SNF HOLDINGS LLC") != c._family("LOVELAND INVESTMENT GROUP LLC")
    for name in ("FANNIN COUNTY HOSPITAL AUTHORITY", "CANYONLANDS HEALTH CARE SPECIAL SERVICE DIST",
                 "SMITH FAMILY TRUST", "ESTATE OF JOHN DOE"):
        assert c._NOT_A_BUYER.search(name), name
    assert not c._NOT_A_BUYER.search("MUSTANG SNF HOLDINGS LLC")
    assert c._TX_HOSPITAL.search("OAKBEND MEDICAL CENTER") and c._TX_HOSPITAL.search("GONZALES HEALTHCARE SYSTEMS")
    start = date(2025, 6, 1)
    assert c._old_owner_stays(("1", start), {"1": [("OLD CO", date(2020, 1, 1))]})
    assert not c._old_owner_stays(("1", start), {"1": [("NEW CO", date(2025, 5, 20))]})
    d = date(2025, 2, 28)
    changes = {("A", d): [{"owner_name": "MIDWEST SNF HOLDINGS LLC"}],
               ("B", d): [{"owner_name": "MRCMM LLC"}],
               ("C", d): [{"owner_name": "MRCMM III LLC"}],
               ("D", d): [{"owner_name": "OTHER BUYER LLC"}]}
    shared = {("A", d): {"BHNV 2 LLC"}, ("B", d): {"BHNV 2 LLC", "RNR HOLDINGS LLC"}, ("C", d): {"RNR HOLDINGS LLC"}}
    groups = sorted(sorted(k[0] for k in g) for g in c._portfolios(changes, shared))
    assert groups == [["A", "B", "C"], ["D"]]


def test_ucc_town_and_sibling_rules_2026_11_11(monkeypatch):
    import scripts.enrich_ucc_facility_names as e
    by_state = {("city", "MA", "SOUTHBRIDGE"): [("225001", "SOUTHBRIDGE REHAB")]}
    assert e._town_candidates("SOUTHBRIDGE SNF OPERATIONS LLC", "MA", by_state) == {("225001", "SOUTHBRIDGE REHAB")}
    assert not e._town_candidates("HUNTSVILLE ROAD PROPERTY LLC", "MA", by_state)
    assert e.TOWN_GATE.search("SOUTHBRIDGE SNF OPERATIONS LLC") and not e.TOWN_GATE.search("SOUTHBRIDGE LLC")
    names = {"395480": "Mahoning Operating LLC", "055555": "San Luis Post Acute", "065555": "High Plains Post Acute"}
    monkeypatch.setattr(e, "CITY_BY_CCN", {"395480": "LEHIGHTON", "055555": "SAN LUIS OBISPO", "065555": "BRUSH"})
    # property company beside its operator, same lender and day
    assert e._portfolio_match("MAHONING REALTY LLC", "PA", {"395480"}, {}, names,
                              [("Mahoning Operating LLC", {"395480"})]) == \
        ("ucc_debtor_portfolio_sibling", [("395480", "Mahoning Operating LLC")])
    # a shared brand word that isn't the home's own name or town doesn't link
    assert e._portfolio_match("COMPASS HEALTH DBA ELM STREET MANOR", "CA", {"055555"}, {}, names,
                              [("COMPASS HEALTH SAN LUIS LLC", {"055555"})]) is None
    # other kinds of housing never link as siblings
    assert e._portfolio_match("HIGH PLAINS COTTAGES LLC", "CO", {"065555"}, {}, names,
                              [("HIGH PLAINS POST ACUTE LLC", {"065555"})]) is None


def test_ucc_distinct_word_rule_2026_11_11():
    import scripts.enrich_ucc_facility_names as e
    homes = {"AR": [("045295", "The Blossoms at Berryville", "THE BLOSSOMS AT BERRYVILLE HAMMONS AVENUE OPERATING LLC BERRYVILLE", "500 Hammons Avenue")],
             "OR": [("385222", "SAINT HELENS POST ACUTE", "SAINT HELENS POST ACUTE MAVERICKS BEACH LLC SAINT HELENS", "75 SHORE DRIVE")],
             "IN": [("155787", "INDIANA VETERANS HOME", "INDIANA VETERANS HOME STATE OF INDIANA WEST LAFAYETTE", "3851 N RIVER RD")],
             "PA": [("395904", "SANATOGA CENTER", "SANATOGA CENTER EVERGREEN ROAD OPERATIONS LLC POTTSTOWN", "225 EVERGREEN ROAD")]}
    assert e._distinct_word_match("HAMMONS AVENUE PROPERTY LLC", "AR", homes) == ("045295", "The Blossoms at Berryville")
    assert e._distinct_word_match("SOUTH BEACH MANOR OPCO, LLC", "OR", homes) is None
    assert e._distinct_word_match("Northwest Indiana Holdco LLC", "IN", homes) is None
    assert e._distinct_word_match("227 EVERGREEN ROAD OPCO, LLC", "PA", homes) is None
    assert e._distinct_word_match("225 EVERGREEN ROAD PROPCO, LLC", "PA", homes) == ("395904", "SANATOGA CENTER")


def test_ucc_word_rule_tiebreak_2026_11_11(monkeypatch):
    import scripts.enrich_ucc_facility_names as e
    monkeypatch.setattr(e, "CITY_BY_CCN", {"1": "TROY", "2": "TROY", "3": "POCAHONTAS", "4": "POCAHONTAS",
                                            "5": "SAINT PETERSBURG", "6": "BRADENTON"})
    monkeypatch.setattr(e, "LEGAL_BY_CCN", {"1": "TROY REHABILITATION AND HEALTHCARE CENTER LLC",
                                             "3": "RANDOLPH SNF OPERATIONS LLC"})
    homes = {"OH": [("1", "TROY REHABILITATION AND HEALTHCARE CENTER", "TROY REHABILITATION AND HEALTHCARE CENTER TROY", "1"),
                    ("2", "Vancrest-Upper Valley", "VANCREST UPPER VALLEY TROY", "2")],
             "AR": [("3", "POCAHONTAS HEALTHCARE AND REHABILITATION CENTER", "POCAHONTAS HEALTHCARE AND REHABILITATION CENTER RANDOLPH SNF OPERATIONS LLC POCAHONTAS", "1"),
                    ("4", "RANDOLPH COUNTY NURSING HOME", "RANDOLPH COUNTY NURSING HOME POCAHONTAS", "2")],
             "FL": [("5", "SOUTH HERITAGE HEALTH & REHABILITATION CENTER", "SOUTH HERITAGE HEALTH   REHABILITATION CENTER SAINT PETERSBURG", "1"),
                    ("6", "HERITAGE PARK HEALTH CENTER BY HARBORVIEW", "HERITAGE PARK HEALTH CENTER BY HARBORVIEW BRADENTON", "2")]}
    assert e._distinct_word_match("TROY REALTY LLC", "OH", homes) == ("1", "TROY REHABILITATION AND HEALTHCARE CENTER")
    assert e._distinct_word_match("TROY HOLDCO LLC", "OH", homes) is None          # a parent
    assert e._distinct_word_match("POCAHONTAS REALTY LLC", "AR", homes) is None    # legal name points elsewhere
    assert e._distinct_word_match("HERITAGE PARK NURSING CENTER", "FL", homes) is None  # not a town-named company


# --- Gold set 2026-11-16 -------------------------------------------------

def test_ucc_backfill_never_makes_the_buyer_its_own_lender():
    from pipeline.ucc_category import backfill_lender
    assert backfill_lender("GRAND MANOR SNF OPCO LLC", "Grand Manor SNF Opco LLC") is None
    assert backfill_lender("South County Health Care Center, L.L.C.", "SOUTH COUNTY HEALTH CARE CENTER, L.L.C.") is None
    assert backfill_lender("HIDDEN LAKE OPCO LLC", "Some Other Buyer LLC") is None   # an opco isn't a lender
    assert backfill_lender("", "X") is None
    assert backfill_lender("NEW PORT RICHEY PROPCO LLC", "OSL NPR OPERATING LLC") is None   # landlord
    assert backfill_lender("Capital Finance, LLC, as Administrative Agent", "MILAN SNF OPCO LLC")
    assert backfill_lender("SECRETARY OF HOUSING AND URBAN DEVELOPMENT, ORCF", "X")


def test_grounding_blanks_undisclosed_price_and_loan():
    from pipeline.grounding import ground
    text = "Strawberry Fields bought the Living Center. The parties did not disclose the final purchase price, " \
           "which exceeded the stalking-horse bid by approximately $2.3 million."
    d = ground({"acquiring_entity": "Strawberry Fields", "deal_value_m": 10.4, "financing_amount_m": 8.0,
                "facility_names": []}, text)
    assert d["deal_value_m"] is None and d["financing_amount_m"] is None


def test_grounding_blanks_a_date_the_source_doesnt_give():
    from pipeline.grounding import ground
    text = "Bristol Health sold the 128-bed nursing home in 2025 for $10.5 million to IM Buyer."
    d = ground({"acquiring_entity": "IM Buyer", "acquisition_date": "2025-10-21", "facility_names": []},
               text, "2026-06-06")
    assert d["acquisition_date"] is None
    # the same date in the text, or close to the article's date, is kept
    assert ground({"acquiring_entity": "IM Buyer", "acquisition_date": "2025-10-21", "facility_names": []},
                  text + " It closed Oct. 21.", "2026-06-06")["acquisition_date"]
    assert ground({"acquiring_entity": "IM Buyer", "acquisition_date": "2026-05-30", "facility_names": []},
                  text, "2026-06-06")["acquisition_date"]


def test_date_grounding_reads_padded_and_underlined_dates():
    from datetime import date
    from pipeline.grounding import date_in_text
    assert date_in_text(date(2025, 9, 1), "completion date: __September 01, 2025___")
    assert date_in_text(date(2026, 6, 30), "effective June 30: three Ohio homes")
    assert not date_in_text(date(2026, 4, 2), "completed in phases in June 2026", "2026-07-06")


def test_description_in_name_field():
    from pipeline.deal_labels import _looks_like_description as desc
    for s in ["A family-owned operator", "An institutional owner and operator (unnamed)",
              "Independent owner (Napa, California)", "West Coast owner-operator (unnamed)"]:
        assert desc(s), s
    for s in ["The Ensign Group", "A.G. Spanos", "Independence Health", "Avamere", "National HealthCare Corp"]:
        assert not desc(s), s


def test_ucc_same_loan_grouped():
    """A loan filed against the propco and the opco on one day is one card."""
    from pipeline.deal_groups import group, lender_key
    base = {"source_type": "ucc", "ccns": ["065366"], "states": ["CO"], "status": "on_file"}
    propco = {**base, "id": "p", "deal_type": "financing", "acquisition_date": "2025-12-03",
              "lender": "VIUM CAPITAL MORTGAGE, LLC", "ucc_debtor": "PINE RIDGE REALTY LLC"}
    opco = {**base, "id": "o", "deal_type": "refinancing", "acquisition_date": "2025-12-04",
            "lender": "Vium Capital Mortgage, LLC, its successors and assigns, as agent",
            "ucc_debtor": "PINE RIDGE REHABILITATION LLC"}
    other_lender = {**base, "id": "x", "deal_type": "financing", "acquisition_date": "2025-12-03",
                    "lender": "CAPITAL FUNDING, LLC", "ucc_debtor": "PINE RIDGE REALTY LLC"}
    later = {**opco, "id": "l", "acquisition_date": "2026-03-01"}
    amendment = {**opco, "id": "a", "deal_type": "amendment"}
    deals = [propco, opco, other_lender, later, amendment]
    group(deals, {})
    assert lender_key(propco["lender"]) == lender_key(opco["lender"])
    assert propco["grouped_into"] == "o" and opco["group_size"] == 2
    assert opco["ucc_debtor"] == "PINE RIDGE REHABILITATION LLC; PINE RIDGE REALTY LLC"
    for d in (other_lender, later, amendment):
        assert "grouped_into" not in d and d["group_size"] == 1


def test_tidy_lender():
    from scripts.export_deals import tidy_lender as t
    assert t("Capital Funding, LLC, its successors and assigns, as Agent on behalf of Lenders") == "Capital Funding, LLC, as Agent"
    assert t("CAPITAL FUNDING, LLC; SECRETARY OF HOUSING AND URBAN DEVELOPMENT, ORCF") == "CAPITAL FUNDING, LLC; HUD"
    assert t("INVESTORS BANK   ATTENTION: LOAN SERVICING") == "INVESTORS BANK"
    assert t("WALKER & DUNLOP, LLC; Walker & Dunlop, LLC") == "WALKER & DUNLOP, LLC"
    assert t("third-party debt") is None and t("unidentified life insurance company") is None
    for keep in ("eCapital Healthcare Corp.", "CIBC Bank USA, as Administrative Agent",
                 "OXFORD FINANCE LLC, AS AGENT (TERM LOAN)", "BOKF, NA DBA BOK FINANCIAL",
                 "Not available — NJ UCC search doesn't return the lender"):
        assert t(keep) == keep


def test_news_duplicates_grouped():
    from pipeline.deal_groups import same_deal
    n = {"source_type": "rss", "deal_type": "ownership_change", "states": ["WA"], "facility_count": 4}
    a = {**n, "buyer": "Ensign Group", "acquisition_date": "2026-10-02"}
    b = {**n, "buyer": "The Ensign Group", "acquisition_date": "2026-10-01"}
    assert same_deal(a, b)
    # same buyer, state and count but different prices: two sales (Welltower FL, 11-16)
    w = {**n, "buyer": "Welltower", "states": ["FL"], "facility_count": 3}
    assert not same_deal({**w, "deal_value_m": "143.00", "acquisition_date": "2026-11-12"},
                         {**w, "deal_value_m": "160.00", "acquisition_date": "2026-11-16"})
    # same closing date, state and count; one names only the seller
    s1 = {**n, "states": ["OH"], "facility_count": 3, "seller": "Saber Healthcare Group", "acquisition_date": "2026-06-30"}
    s2 = {**n, "states": ["OH"], "facility_count": 3, "acquisition_date": "2026-06-30"}
    assert same_deal(s1, s2)
    # state filing (licensee) + news (parent) on the same home
    con = {"source_type": "con", "deal_type": "ownership_change", "ccns": ["415099"], "buyer": "Pascoag Crystal Lake Rehab Center LLC", "acquisition_date": "2026-10-20"}
    rss = {**n, "states": ["RI"], "ccns": ["415099"], "buyer": "Health Concepts", "acquisition_date": "2026-10-19"}
    assert same_deal(con, rss)
    # CMS records of two different homes, same buyer: two deals
    c = {"source_type": "chow", "deal_type": "ownership_change", "states": ["TX"], "facility_count": 1, "buyer": "Frio Hospital District"}
    assert not same_deal({**c, "ccns": ["1"], "acquisition_date": "2024-12-15"}, {**c, "ccns": ["2"], "acquisition_date": "2024-12-25"})
    assert not same_deal({**c, "acquisition_date": "2024-12-15"}, {**c, "acquisition_date": "2024-12-25"})


def test_article_input_headline_and_preview():
    """Paywalled previews: headline first, related-story links dropped (Welltower FL, 2026-11-12)."""
    from pipeline.extractor import article_input
    raw = ("Preview this article 1 min\nNine facilities have traded hands.\n"
           "- Welltower buys three Broward nursing homes for $160M Welltower buys three Broward nursing homes for $160M\n"
           "- Welltower buys two Palm Beach County nursing homes for $48M Welltower buys two Palm Beach County nursing homes for $48M\n")
    out = article_input(raw, "Welltower buys 3 more South Florida nursing homes for $143M")
    assert out.startswith("Headline: Welltower buys 3 more South Florida nursing homes for $143M")
    assert "Only a preview" in out and "$160M" not in out and "$48M" not in out
    assert "Nine facilities have traded hands." in out
    # an ordinary article keeps its text, and its own list lines that aren't repeated links
    body = "Ensign bought two homes.\n- Sunrise Manor, Bay Shore NY\n"
    assert article_input(body, None) == body.strip()
    # a full article or an SEC filing gets no headline line (it pulled LTC's 8-K into one deal)
    full = "word " * 150
    assert article_input(full, "Some headline") == full.strip()
    assert not article_input("Preview this article\nshort", "[EDGAR 8-K] LTC").startswith("Headline")


def test_fuzzy_dedup_keeps_different_prices_apart():
    """Welltower $35M FL home vs its $49M Broward buy: same buyer/state/count, different sales (2026-11-17)."""
    from pipeline.dedup import _price_close_ok
    assert not _price_close_ok(35, 49)
    assert _price_close_ok(100, 103) and _price_close_ok(None, 49) and _price_close_ok(35, None)


def test_licence_batch_homes_stay_separate():
    """Same-day new licensees with one naming pattern are separate companies: one card each (2026-11-17)."""
    from pipeline.deal_groups import group
    rows = [{"id": f"x{i}", "deal_type": "ownership_change", "source_type": "con", "states": ["FL"],
             "acquisition_date": "2026-05-01", "facility_count": 1, "facility_names": [f"HOME {i} BY HARBORVIEW"],
             "buyer": f"HOME{i} HCC LLC", "seller": f"OLD{i} LLC", "ccns": [f"10{i}"], "status": "reported",
             "source_url": f"https://x#licensee-10{i}", "headline": [], "created_at": "2026-10-27"}
            for i in range(5)]
    group(rows, {})
    assert all(r["group_size"] == 1 and not r.get("grouped_into") for r in rows)


def test_record_links_open_the_record():
    """Source links open the home/filing/paragraph, not a search page (user rule 2026-11-17)."""
    from pipeline.record_links import record_url, text_fragment
    u = record_url("https://catalog.data.gov/dataset/skilled-nursing-facility-change-of-ownership#ccn-525317-02-28-2025", {})
    assert "CCN+-+BUYER%5D=525317" in u and "2025-02-28" in u
    assert "525317" in record_url("chow://ccn-525317-02282025", {})
    o = record_url("https://data.cms.gov/provider-data/dataset/y2hd-n93e#owner-x-2025-11-01",
                   {"ccns": ["255106"], "acquiring_entity": "MISSISSIPPI COMMCARE"})
    assert "255106" in o and "MISSISSIPPI+COMMCARE" in o
    text = "Roundup. Sunrise Manor sold. LTC LTC LTC LTC Properties bought it."
    assert text_fragment(text, "Sunrise Manor") == "#:~:text=Sunrise%20Manor"
    assert text_fragment("LTC Properties " * 5, "LTC Properties") == ""


def test_record_links_state_records():
    """User rule 2026-11-17: state records open the one record, not the list."""
    from pipeline.record_links import record_url
    assert record_url("https://health.data.ny.gov/Health/x/h343-jwie#project-262177", {}) \
        .endswith("h343-jwie.json?con_project_number=262177")
    assert "facility_name=CRESTWOOD+HEALTH+CARE+CENTER" in record_url(
        "https://data.mo.gov/Health/LTC-Directory/fenu-sipv#licensee-x", {"facility_names": ["CRESTWOOD HEALTH CARE CENTER"]})
    assert "CCN+-+BUYER%5D=505417B" in record_url(
        "https://catalog.data.gov/dataset/skilled-nursing-facility-change-of-ownership#ccn-505417B-10-01-2024", {})
    # a list page as the source: the DSHS letter naming the home
    text = "... Source: https://fortress.wa.gov/x/NHPubLookup.aspx https://fortress.wa.gov/x/RCSForms/NH/1755/a%20b.pdf"
    from pipeline import record_links
    record_links._pdf_cache = {"https://fortress.wa.gov/x/RCSForms/NH/1755/a%20b.pdf": ["one page"]}
    assert record_url("https://fortress.wa.gov/x/NHPubLookup.aspx#licensee-505211-licence-1755", {}, text) \
        == "https://fortress.wa.gov/x/RCSForms/NH/1755/a%20b.pdf"
    assert record_url("https://info.ncdhhs.gov/dhsr/coneed/reviews/index.html#exemption-5123", {}, "exemption 5123") \
        .endswith("index.html#:~:text=5123")


def test_unstated_loan_purpose_is_plain_financing():
    """'does not say whether the loan funds an acquisition or refinances debt'
    is not a refinancing (gold e1c1ab12, 2026-11-17)."""
    import importlib.util, pathlib
    spec = importlib.util.spec_from_file_location("export_deals", pathlib.Path(__file__).parent.parent / "scripts" / "export_deals.py")
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    d = {"financing_amount_m": 27, "summary": "CIBC closed a $27M mortgage for 4 SNFs. The article does not say whether "
         "the loan funds an acquisition or refinances debt."}
    assert m._news_deal_type(d) == "financing"
    assert m._news_deal_type({"financing_amount_m": 53, "summary": "CIBC closed a $53M cash-out refinancing."}) == "refinancing"


# News check 2026-11-17: loan wording, brokers, one-sided home lists

def test_bridge_acquisition_loan_is_acquisition_financing():
    from pipeline.deal_labels import transaction_type
    d = {"source_type": "rss", "deal_type": "financing",
         "summary": "Dwight closed an $11.4M bridge acquisition loan for a 351-bed assisted living portfolio."}
    assert transaction_type(d) == "acquisition_financing"
    d["summary"] = "MONTICELLOAM announced $180M in financing to fund the acquisition of a 12-facility portfolio."
    assert transaction_type(d) == "acquisition_financing"


def test_separate_loan_sentence_is_not_this_loans_purpose():
    from pipeline.deal_labels import transaction_type
    d = {"source_type": "rss", "deal_type": "financing",
         "summary": "SixCap closed a $2 million revolving line of credit to provide working capital. "
                    "It was completed alongside a separate real estate acquisition financing from an unnamed lending partner."}
    assert transaction_type(d) == "financing"


def test_arranger_is_not_lender_but_hud_lender_is():
    from pipeline.deal_labels import is_arranger
    assert is_arranger("Cambridge Realty Capital", "Cambridge Realty Capital arranged $21.5 million in bridge-to-HUD "
                       "acquisition financing. A regional commercial bank provided the first mortgage loan.")
    assert is_arranger("BWE", "BWE arranged financing on behalf of Lloyd Jones for AVIVA River Bend.")
    assert not is_arranger("Berkadia", "Berkadia arranged $39M in HUD loans for four senior living communities.")
    assert not is_arranger("Dwight Capital", "Dwight Capital closed a $20M HUD loan it arranged.")


def test_one_sided_home_names_still_merge_when_shape_matches():
    from pipeline.dedup import _same_shape
    a = {"facility_names": ["Delta Post Acute"], "states": ["CO"], "facility_count": 7, "extraction_model": "claude-sonnet-4-5"}
    b = {"facility_names": None, "states": ["CO"], "facility_count": 7, "extraction_model": "claude-sonnet-5-5"}
    assert _same_shape(a, b)
    assert not _same_shape(a, {**b, "facility_count": 6})
    assert not _same_shape(a, {**b, "states": ["CO", "UT"]})
    assert not _same_shape(a, {**b, "extraction_model": "chow_direct"})   # CHOW/notice pairs stay separate


def test_duplicate_rules_2026_11_20():
    """Duplicates a scan of the live site found uncaught (person chose all four fixes)."""
    from pipeline.deal_groups import group, same_deal
    own = {"deal_type": "ownership_change"}
    # 1. a portfolio loan's holding-company filing + one home's, days apart
    hold = {**own, "id": "h", "source_type": "ucc", "deal_type": "acquisition_financing", "ccns": ["1", "2", "3"],
            "lender": "CAPITAL FINANCE, LLC, AS AGENT", "acquisition_date": "2022-12-13", "ucc_debtor": "MD4 HOLDCO, LLC"}
    home = {**hold, "id": "p", "ccns": ["2"], "acquisition_date": "2022-12-20", "ucc_debtor": "PINES NURSING AND REHAB, LLC"}
    far = {**home, "id": "f", "acquisition_date": "2023-03-01"}
    deals = [hold, home, far]
    group(deals, {})
    assert home["grouped_into"] == "h" and hold["group_ccns"] == ["1", "2", "3"] and "grouped_into" not in far
    # 2. state filing names the parent, CMS the operating LLC
    con = {**own, "source_type": "con", "ccns": ["055191"], "buyer": "Kopion Healthcare Holdings, LLC", "acquisition_date": "2025-11-04"}
    chow = {**own, "source_type": "chow", "ccns": ["055191"], "buyer": "MADERA POST ACUTE LLC", "acquisition_date": "2025-11-04"}
    assert same_deal(con, chow)
    # ... but not the next sale of the home (seller of one = buyer of the other)
    nov = {**own, "source_type": "chow", "ccns": ["015201"], "buyer": "SouthCare Health and Rehab of Red Bay, LLC",
           "seller": "Generations of Red Bay", "acquisition_date": "2026-01-01"}
    jan = {**own, "source_type": "con", "ccns": ["015201"], "buyer": "Arabella Health & Wellness of Red Bay",
           "seller": "SouthCare Health and Rehab of Red Bay, LLC", "acquisition_date": "2026-01-20"}
    assert same_deal(nov, jan) is None
    # 3. a story about several homes and a licensee filing for one, cut-off name
    story = {**own, "source_type": "rss", "states": ["RI"], "facility_count": 3, "buyer": "Advinia Care",
             "facility_names": ["Warren Center", "Greenville Skilled Nursing and Rehabilitation"], "created_at": "2026-11-16"}
    filing = {**own, "source_type": "con", "states": ["RI"], "facility_count": 1, "ccns": ["415087"],
              "buyer": "AdviniaCare at Greenville, LLC", "facility_names": ["Greenville Skille"], "created_at": "2026-10-27"}
    assert same_deal(story, filing)
    assert same_deal({**story, "buyer": "Ensign", "facility_names": ["Bayside"]}, filing) is None
    # 4. near-equal numbers between two stories
    g1 = {**own, "source_type": "rss", "states": [], "seller": "Genesis Healthcare", "deal_value_m": "1000", "acquisition_date": "2026-10-14"}
    g2 = {**g1, "seller": "Genesis HealthCare", "deal_value_m": "996", "facility_count": 175}
    assert same_deal(g1, g2)
    assert same_deal(g1, {**g2, "deal_value_m": "900"}) is None
    o1 = {**own, "source_type": "rss", "states": ["OH"], "facility_count": 1, "deal_value_m": "10.50", "created_at": "2026-10-07"}
    o2 = {**o1, "buyer": "Green Palms of Shelby Propco LLC", "seller": "CWood Asset Ownership", "created_at": "2026-11-04"}
    assert same_deal(o1, o2) and same_deal({**o1, "buyer": "Someone Else"}, o2) is None


def test_related_cards_linked_not_grouped():
    """Buildings to one company, operations to another: two cards, linked (person 2026-11-20)."""
    from pipeline.deal_groups import group
    base = {"deal_type": "ownership_change", "source_type": "con", "ccns": ["015133"], "states": ["AL"]}
    prop = {**base, "id": "a", "buyer": "Northgate Property", "acquisition_date": "2026-03-31"}
    op = {**base, "id": "b", "buyer": "420 Dean Lane Opco", "acquisition_date": "2026-06-30"}
    group([prop, op], {})
    assert "grouped_into" not in prop and "grouped_into" not in op
    assert [r["id"] for r in prop["related"]] == ["b"] and [r["id"] for r in op["related"]] == ["a"]


def test_tx_al_licence_list_baseline_then_owner_change():
    """TX assisted living (2026-11-25): the first read is a baseline only
    (person's choice: no owner-since date to seed from); later, a changed
    owner is a card, and a home's Type A and Type B licences moving to one
    owner are a single card."""
    from scraper.licence_lists import detect_al_changes, _group_same_home, al_to_deal
    rows = [
        {"key": "1", "licensee": "BROOKDALE A LLC", "facility": "OAK HILLS", "city": "SAN ANTONIO",
         "address": "9505 FREDERICKSBURG RD", "beds": 70, "licence_date": None, "licence_no": 313364,
         "level": "assisted living facility (Type B)"},
        {"key": "2", "licensee": "BROOKDALE A LLC", "facility": "OAK HILLS", "city": "SAN ANTONIO",
         "address": "9505 FREDERICKSBURG ROAD", "beds": 25, "licence_date": None, "licence_no": 313365,
         "level": "assisted living facility (Type A)"},
        {"key": "3", "licensee": "OTHER HOME LLC", "facility": "ELM", "city": "DALLAS",
         "address": "1 ELM ST", "beds": 10, "licence_date": None, "licence_no": 1, "level": None},
    ]
    changes, snapshot = detect_al_changes("TX", rows, {}, lambda u: False)
    assert changes == [] and len(snapshot) == 3
    sold = [{**r, "licensee": "GEMSTONE OAK HILLS BUSINESS LLC"} if r["key"] in "12" else r for r in rows]
    changes, _ = detect_al_changes("TX", sold, {"1": "BROOKDALE A LLC", "2": "BROOKDALE A LLC",
                                                "3": "OTHER HOME LLC"}, lambda u: False)
    cards = _group_same_home(changes)
    assert len(cards) == 1 and cards[0]["beds"] == 95 and cards[0]["seller"] == "BROOKDALE A LLC"
    deal = al_to_deal("TX", cards[0])
    assert deal["title"].startswith("[TX AL licence] OAK HILLS: new owner GEMSTONE")
    assert "#alf-licensee-" in deal["url"]


def test_ks_al_directory_skips_nursing_facilities():
    """KS assisted living (2026-11-30): homes that also hold a nursing
    facility licence stay with the nursing home track; the licensee is the
    Facility Name, the home is the DBA when there is one."""
    from scraper.licence_lists import parse_ks_al_csv
    text = ("Facility Name,DBA,State ID,Facility Type,Address,City,County,State,Zipcode,Administrator Name,"
            "Inspection Results and Facility Details,Phone,Last Change Date,Last Change\n"
            "TRINITY HOME PLUS LLC,MAXWELL HOME,B059015,Home Plus,101 N MAXWELL,MCPHERSON,,KS,,,,,,\n"
            "SOME NF LLC,,N001,Nursing Facility<BR> Assisted Living Facility,1 A ST,TOPEKA,,KS,,,,,,\n"
            "HERITAGE AVONLEA OF OLATHE LLC,,N046035, Assisted Living Facility<BR>Adult Day Care,625 N LINCOLN ST,OLATHE,,KS,,,,,,\n")
    rows = parse_ks_al_csv(text)
    assert [r["key"] for r in rows] == ["B059015", "N046035"]
    assert rows[0]["licensee"] == "TRINITY HOME PLUS LLC" and rows[0]["facility"] == "Maxwell Home"
    assert rows[0]["level"] == "Home Plus home" and rows[1]["level"] == "assisted living facility"


def test_mi_acq_under_lease_is_a_sale_new_lease_is_a_lease():
    """Person 2026-11-30: Michigan 'ACQ NH BY X [20 YR LEASE]' is a new
    operator taking over the home under a lease -- a purchase, like buying
    operations subject to a lease. 'NEW 36-MTH LEASE' stays a lease."""
    from pipeline.deal_labels import transaction_type
    card = lambda title: {"id": "t", "source_type": "con", "deal_type": "ownership_change",
                          "title": title, "summary": title}
    assert transaction_type(card("[MI CON] 26-0285 ACQ NH BY GP SNF, LLC [20 YR LEASE]: The Rivers")) == "ownership_change"
    assert transaction_type(card("[MI CON] 26-0072 ACQ 179-BED NH BY BCR&NC, LLC [29- YR LEASE]: Commons")) == "ownership_change"
    assert transaction_type(card("[MI CON] 25-0374 NEW 36-MTH LEASE & NEW LANDLORD [WAIVER]: Optalis")) == "lease"


def test_tn_agenda_entry_names_buyer_home_and_seller():
    """TN assisted care living CHOWs (first read 2026-11-30) come without an
    application form; the agenda line itself names the parties."""
    from scraper.con_tn import agenda_parties
    assert agenda_parties("MCP Gallatin OpCo, LLC, Gallatin d/b/a The Capstone at Station Camp Assisted Living "
                          "and Memory Care, Gallatin f/k/a Gallatin SLP, LLC") == {
        "licensee": "MCP Gallatin OpCo, LLC", "seller": "Gallatin SLP, LLC",
        "home": "The Capstone at Station Camp Assisted Living and Memory Care"}
    p = agenda_parties("NHI Opco Crossville, LLC d/b/a Spring Arbor Crossville f/k/ a Dominion Crossville, LLC "
                       "d/b/a Dominion Senior Living of Crossville")
    assert (p["licensee"], p["home"], p["seller"]) == ("NHI Opco Crossville, LLC", "Spring Arbor Crossville",
                                                       "Dominion Crossville, LLC")
    assert agenda_parties("Canterfield of Oak Ridge") == {"licensee": None, "home": "Canterfield of Oak Ridge", "seller": None}


def test_tn_agenda_entry_without_fka_names_no_buyer():
    from scraper.con_tn import agenda_parties
    p = agenda_parties("Good Samaritan Society-Fairfield Glade dba The Preserve at Fairfield Glade")
    assert p["licensee"] is None and p["seller"] is None


def test_fuzzy_dedup_keeps_the_live_card(monkeypatch):
    """2026-11-30: a new Hospice News closing story, rated more complete,
    absorbed the live Becker's HCA -> Deaconess card; the new card was held,
    so the deal left the site. A live (not held) card is kept."""
    import pipeline.dedup as dedup
    cols = ["id", "acquiring_entity", "states", "facility_count", "deal_value_m",
            "acquisition_date", "operator_names", "facility_names", "created_at"]
    rows = {"new": ("new", "Deaconess Associations", ["TX", "VA"], 31, None, None, None, None, None),
            "live": ("live", "Deaconess Associations", [], None, None, None, None, None, None)}
    updates = []

    class Cur:
        description = [(c,) for c in cols]
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, args=None):
            self.sql = sql
            if sql.lstrip().startswith("UPDATE"):
                updates.append((sql.split()[3], args))
        def fetchone(self): return rows["new"]
        def fetchall(self): return [rows["live"]]

    conn = type("C", (), {"cursor": lambda self: Cur()})()
    monkeypatch.setattr(dedup, "_held_ids", lambda: set())
    assert dedup.find_and_resolve_fuzzy_duplicate("new", conn) == "live"
    monkeypatch.setattr(dedup, "_held_ids", lambda: {"live"})   # a held card: completeness decides
    assert dedup.find_and_resolve_fuzzy_duplicate("new", conn) == "new"


def test_feed_catch_up_pages_back_to_last_read(monkeypatch):
    """2026-11-30: feeds list ~10 items and runs aren't daily, so 80 Skilled
    Nursing News deal stories in a year were never read. A feed is now read
    back to its last run, paging older WordPress pages."""
    from datetime import datetime, timedelta, timezone
    import scraper.rss as rss
    now = datetime.now(timezone.utc)
    pages = {1: [now - timedelta(days=d) for d in (1, 5, 9)], 2: [now - timedelta(days=d) for d in (12, 20, 30)],
             3: [now - timedelta(days=d) for d in (40, 50)]}
    fetched = []

    def fake_get(url, timeout=30):
        n = int(url.split("paged=")[1]) if "paged=" in url else 1
        fetched.append(n)
        items = "".join(f"<item><title>Acme acquires home {d:%m%d}</title><link>https://x.test/{n}/{d:%m%d}</link>"
                        f"<pubDate>{d:%a, %d %b %Y %H:%M:%S} +0000</pubDate></item>" for d in pages.get(n, []))
        return type("R", (), {"content": f"<rss><channel>{items}</channel></rss>".encode(), "status_code": 200})()
    monkeypatch.setattr(rss, "_http_get", fake_get)
    monkeypatch.setattr(rss, "_is_acquisition_related", lambda t: True)
    got = rss.fetch_feed("https://x.test/feed/", since=now - timedelta(days=25))
    assert fetched == [1, 2] and len(got) == 5          # back to day 20; day 30 is before the last run
    fetched.clear()
    assert len(rss.fetch_feed("https://x.test/feed/")) == 2 and fetched == [1]   # no since: last 7 days only


def test_hospice_ccn_on_a_news_card_keeps_it_hospice():
    from pipeline.deal_labels import facility_type
    d = {"source_type": "rss", "source_title": "Lucent Health Group Acquires Chambers Home Health & Hospice",
         "facility_names": ["Chambers Home Health & Hospice"], "summary": "hospice provider", "ccns": ["741684"]}
    assert facility_type(d) == "hospice"
    assert facility_type({**d, "ccns": ["225387"]}) == "skilled_nursing"


def test_checked_hospice_link_groups_news_with_cms_record():
    """2026-11-30: Lucent's Chambers story and CMS's LHG CHAMBERS ACQUISITION
    CO record share a hospice CCN a person linked; the buyers' names differ."""
    from pipeline.deal_groups import same_deal
    news = {"id": "n", "deal_type": "ownership_change", "source_type": "rss", "buyer": "Lucent Health Group",
            "acquisition_date": None, "published_at": "2026-06-10", "created_at": "2026-11-30", "states": ["TX"], "provider_ccns": ["741684"],
            "ccn_reviewed": ["741684"]}
    cms = {"id": "c", "deal_type": "ownership_change", "source_type": "chow", "buyer": "LHG CHAMBERS ACQUISITION CO",
           "acquisition_date": "2026-06-05", "published_at": "2026-06-05", "states": ["TX"], "provider_ccns": ["741684"]}
    assert same_deal(news, cms)
    assert not same_deal({**news, "ccn_reviewed": None}, cms)    # unchecked: names must agree


def test_rehab_kept_to_freestanding_rehab_hospital_ccns():
    # 2026-11-30 backfill: the rehab flag also marked general hospitals
    # with a rehab unit (19T176 East Jefferson, 450271 Medical City Decatur)
    from scraper.pac_owner_changes import is_rehab_hospital_ccn
    assert is_rehab_hospital_ccn("673074") and is_rehab_hospital_ccn("183029")
    assert not is_rehab_hospital_ccn("19T176") and not is_rehab_hospital_ccn("450271")
    assert not is_rehab_hospital_ccn("45303600") and not is_rehab_hospital_ccn(None)


def test_hospice_list_change_detection():
    from scraper.licence_lists import detect_hospice_changes, hospice_to_deal
    rows = [{"key": "1", "licensee": "New Owner Hospice LLC", "facility": "Sunrise Hospice", "city": "Tampa",
             "address": "", "since": None},
            {"key": "2", "licensee": "Same Hospice, Inc.", "facility": "Same", "city": "Miami", "address": "", "since": None},
            {"key": "3", "licensee": "Brand New Hospice", "facility": "B", "city": "Ocala", "address": "", "since": None}]
    prev = {"1": "Old Owner Hospice Inc", "2": "SAME HOSPICE INC"}
    changes, snap = detect_hospice_changes("FL", rows, prev, lambda u: False)
    assert [c["key"] for c in changes] == ["1"] and changes[0]["seller"] == "Old Owner Hospice Inc"
    assert {r["key"] for r in snap} == {"2", "3"}  # unchanged + new program (opening, not a sale)
    d = hospice_to_deal("FL", changes[0], "101500")
    assert d["extraction_model"] == "con_hospice_licence" and d["ccns"] == ["101500"]
    assert detect_hospice_changes("FL", rows, {}, lambda u: False)[0] == []  # first read = baseline


def test_hospice_news_confirmed_by_cms_card_on_same_ccn():
    from pipeline.deal_labels import confirm_pac
    cms = {"id": "c", "source_type": "chow", "facility_type": "hospice", "provider_ccns": ["191510"],
           "acquisition_date": "2025-11-14", "buyer": "SUPERIOR HEALTH HOLDINGS INC"}
    news = {"id": "n", "source_type": "rss", "facility_type": "hospice", "deal_type": "ownership_change",
            "provider_ccns": ["191510"], "published_at": "2026-02-04", "status": "reported"}
    far = {**news, "id": "f", "published_at": "2027-01-04"}
    back = {**news, "id": "b", "seller": "Superior Health Holdings"}  # CMS buyer is this deal's seller
    assert confirm_pac([cms, news, far, back]) == 1
    assert news["status"] == "confirmed" and "2025-11-14" in news["status_detail"]
    assert far["status"] == "reported" and back["status"] == "reported"


def test_person_to_person_hospice_card_names_nobody():
    from datetime import date
    from scraper.pac_owner_changes import _individual_article
    from pipeline.deal_labels import buyer_fields
    p = {"ccn": "B21513", "name": "G AND G HOSPICE CARE INC", "city": "NORTH HOLLYWOOD", "state": "CA"}
    a = _individual_article("hospice", p, date(2026, 5, 15), 1, [], 1)
    assert a["acquiring_entity"] is None and "individual owner" in a["title"]
    f = buyer_fields({"source_type": "chow", "acquiring_entity": None, "summary": a["rationale"]})
    assert f["buyer"] is None and f["buyer_description"] == "an individual owner" and f["buyer_disclosure"] == "described"


def test_parent_change_names_and_grouping():
    from scraper.pac_owner_changes import _key, _pick_parent
    # holding-company renames are not departures
    assert _key("EDGEWOOD OP CO LLC") == _key("EDGEWOOD OPCO LLC")
    assert _key("REVELSTOKE CAPITAL PARTNERS FUND II, L.P.") == _key("REVELSTOKE CAPITAL PARTNERS FUND II LP")
    # the fund at the top, not its blockers / parallel vehicles / buyer shells
    names = ["ANCHOR MIDCO, LLC", "ANCHOR TOPCO, LP", "KINDERHOOK CAPITAL FUND 8, L.P.",
             "KINDERHOOK CAPITAL FUND 8 (BLOCKER), L.P.", "COMFORT BUYER, LLC"]
    assert _pick_parent(names) == "KINDERHOOK CAPITAL FUND 8, L.P."
    assert _pick_parent(["ACOF VII HOLDINGS, LP", "ARES CORPORATE OPPORTUNITIES FUND VII PARALLEL (TE), L.P.",
                         "ARES CORPORATE OPPORTUNITIES FUND VII, L.P."]) == "ARES CORPORATE OPPORTUNITIES FUND VII, L.P."


def test_cms_operational_control_card_is_control_change():
    from pipeline.deal_labels import transaction_type
    d = {"deal_type": "ownership_change", "source_type": "chow",
         "title": "[CMS Hospice Ownership] OSF HEALTHCARE MINISTRIES took operational control of 7 hospices (IL, MI)",
         "summary": "OSF HEALTHCARE MINISTRIES took operational control of 7 hospices"}
    assert transaction_type(d) == "control_change"


def test_rehab_units_kept_apart_from_rehab_hospitals():
    from scraper.pac_owner_changes import _in_scope
    hosp = {"SUBGROUP - REHABILITATION": "Y", "CCN": "453035"}
    unit = {"SUBGROUP - REHABILITATION": "Y", "CCN": "450271"}
    plain = {"SUBGROUP - REHABILITATION": "N", "CCN": "450100"}
    assert _in_scope("rehab", hosp) and not _in_scope("rehab", unit)
    assert _in_scope("rehab_unit", unit) and not _in_scope("rehab_unit", hosp) and not _in_scope("rehab_unit", plain)


def test_hospital_chow_rehab_scope_and_internal_merges():
    from scraper.pac_owner_changes import chow_kind, _chow_internal
    assert chow_kind("453048") == "rehab" and chow_kind("16T146") == "rehab_unit" and chow_kind("450100") is None
    row = lambda t, b, s, bd="", sd="": {"CHOW TYPE CODE": t, "ORGANIZATION NAME - BUYER": b, "ORGANIZATION NAME - SELLER": s,
                                         "DOING BUSINESS AS NAME - BUYER": bd, "DOING BUSINESS AS NAME - SELLER": sd}
    # a sale: a place name in common is not the same owner
    assert not _chow_internal(row("CH", "PAM SQUARED AT BEAUMONT LLC", "HEALTHSOUTH REHABILITATION HOSPITAL OF BEAUMONT, LLC"))
    # a system merging its own unit, and a system renaming its own hospital
    assert _chow_internal(row("AM", "THE NEW YORK AND PRESBYTERIAN HOSPITAL", "NEWYORK-PRESBYTERIAN BROOKLYN/METHODIST HOSPITAL"))
    assert _chow_internal(row("CH", "ENCOMPASS PAHS REHABILITATION HOSPITAL, LLC", "ENCOMPASS HEALTH REHABILITATION HOSPITAL OF LITTLETON"))


def test_hospice_pos_sales_name_buyer_only_from_dated_company_owner():
    from datetime import date
    from scraper.pac_owner_changes import pos_sale_articles
    sales = {("451500", date(2019, 10, 25)): {"name": "A Hospice", "city": "Waco", "state": "TX", "release": "2019-12-31"},
             ("451501", date(2019, 10, 25)): {"name": "B Hospice", "city": "Waco", "state": "TX", "release": "2019-12-31"},
             ("051502", date(2018, 3, 1)): {"name": "C Hospice", "city": "Fresno", "state": "CA", "release": "2018-12-31"}}
    owners = {"451500": [("CARE HOSPICE INC", "O", True, date(2019, 11, 1))],
              "451501": [("CARE HOSPICE INC", "O", True, date(2019, 10, 25))],
              "051502": [("SOME PERSON", "I", True, date(2018, 3, 1)), ("OLD CO LLC", "O", True, date(2012, 1, 1))]}
    arts, rows = pos_sale_articles(sales, owners, set())
    named = [a for a in arts if a["acquiring_entity"]]
    assert len(arts) == 2 and named[0]["facility_count"] == 2 and named[0]["acquiring_entity"] == "CARE HOSPICE INC"
    person = [a for a in arts if not a["acquiring_entity"]][0]
    assert "individual owner" in person["title"] and "SOME PERSON" not in str(person)
    assert len(rows) == 3


def test_hospice_pos_buyer_closest_owners_and_co_owners():
    from datetime import date
    from scraper.pac_owner_changes import _pos_buyer
    d = date(2018, 12, 31)
    assert _pos_buyer([("RES-CARE INC", "O", False, d), ("KKR AMERICAS FUND XII LP", "O", False, date(2019, 3, 5))], d) == "RES-CARE INC"
    assert _pos_buyer([("B LLC", "O", True, d), ("A LLC", "O", True, d)], d) == "A LLC / B LLC"


def test_hospice_pos_date_correction_is_one_sale(tmp_path):
    from datetime import date
    from scraper.pac_owner_changes import pos_hospice_sales
    hdr = "PRVDR_CTGRY_CD,PRVDR_NUM,FAC_NAME,CITY_NAME,STATE_CD,CHOW_DT,CHOW_PRIOR_DT\n"
    (tmp_path / "a.csv").write_text(hdr + "16,671686,HALLMARK HOSPICE,WACO,TX,20170512,\n")
    (tmp_path / "b.csv").write_text(hdr + "16,671686,TRADITIONS HOSPICE,WACO,TX,20170612,\n")
    sales = pos_hospice_sales([("2017-12-31", tmp_path / "a.csv"), ("2018-12-31", tmp_path / "b.csv")])
    assert list(sales) == [("671686", date(2017, 6, 12))]


def test_hospice_pos_news_evidence_file_and_brand_change():
    import importlib.util, pathlib
    spec = importlib.util.spec_from_file_location("hpn", pathlib.Path(__file__).parent.parent / "scripts" / "hospice_pos_news.py")
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    ev = m.load()
    assert all(r["verdict"] in ("buyer", "internal") and r["url"].startswith("http") and r["buyer"] for r in ev.values())
    assert m.brand_change("Hallmark Hospice", "Traditions Hospice")
    assert not m.brand_change("Faith Hospice Of S W Oklahoma", "Faith Hospice Of Sw Oklahoma")


def test_hospice_pos_reregistration_words():
    import importlib.util, pathlib
    spec = importlib.util.spec_from_file_location("hpn2", pathlib.Path(__file__).parent.parent / "scripts" / "hospice_pos_news.py")
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    assert m._words("CARTER HEALTHCARE ,LLC") & m._words("CARTER HEALTHCARE & HOSPICE") == {"carter"}
    assert not m._words("PAM SQUARED AT BEAUMONT LLC") & m._words("HEALTHSOUTH REHABILITATION HOSPITAL")
    assert not m._words("KINDRED HEALTHCARE") & m._words("Arkansas Department Of Health Hospice 9E")


def test_ny_hospice_duplicate_rows_are_not_a_new_licensee():
    from scraper import licence_lists as L
    text = ("fac_id,facility_name,fac_desc_short,operator_name,city,address1\n"
            "4545,Livingston County Hospice,HSPC,Rockland County,Mount Morris,1 Main\n"
            "4545,Livingston County Hospice,HSPC,Livingston County,Mount Morris,1 Main\n")
    rows = L.parse_ny_hospice(text)
    assert len(rows) == 1 and rows[0]["licensee"] == "Livingston County"
    for prev in ("Rockland County", "Livingston County"):
        changes, snap = L.detect_hospice_changes("NY", rows, {"4545": prev}, lambda u: False)
        assert changes == [] and snap[0]["licensee"] == prev


def test_score_counts_duplicate_merged_as_source_as_fixed(tmp_path, monkeypatch):
    import json
    from evals import score
    gold = [{"id": "dup1", "group": "news", "verdict": "duplicate", "note": "", "unsure_fields": [], "wrong_fields": []}]
    monkeypatch.setattr(score, "load_gold", lambda *a: gold)
    p = tmp_path / "e.json"
    p.write_text(json.dumps({"deals": [{"id": "host", "sources": [{"id": "dup1"}]}]}))
    res = score.score_export(p)
    assert res["records"]["news"] == [1, 1]


def test_ky_cell_keeps_secured_parties_apart():
    from bs4 import BeautifulSoup
    td = BeautifulSoup("<td>NEWPOINT REAL ESTATE CAPITAL LLC<br/>SECRETARY OF HUD</td>", "html.parser").td
    assert td.get_text("; ", strip=True) == "NEWPOINT REAL ESTATE CAPITAL LLC; SECRETARY OF HUD"
    import inspect
    from ucc import ky_playwright
    assert 'get_text("; ", strip=True)' in inspect.getsource(ky_playwright)


def test_equipment_renters_are_vendors_but_rental_lps_are_not():
    from ucc.lender_classifier import classify_secured_party as c
    assert not c("RESTAURANT REFRIGERATION RENTALS", state="CA").is_acquisition_relevant
    assert not c("TRIMARK USA, LLC (SERVICE AND RENTAL)", state="FL").is_acquisition_relevant
    assert c("HILLCREST RENTAL COMPANY L.P.", state="CA").is_acquisition_relevant


def test_landlord_lien_shown_only_when_recent():
    from datetime import date, timedelta
    from ucc.base import UCCFiling
    from scraper.ucc import _filing_to_article
    def art(name, days):
        f = UCCFiling(state="CA", debtor_name="X POST ACUTE LLC", secured_party_name=name,
                      filing_number=f"N{days}", filing_date=date.today() - timedelta(days=days))
        return _filing_to_article(f)["_ucc_classification"].is_acquisition_relevant
    assert art("2108 STILLMAN STREET LLC", 100)
    assert not art("2108 STILLMAN STREET LLC", 1000)
    assert not art("HILLCREST RENTAL COMPANY L.P.", 1000)
    assert art("GREYSTONE FUNDING COMPANY LLC", 1000)


def test_cms_penalties_rows_parse_fines_and_denials():
    # matcher/penalties.py: a fine keeps its dollars, a payment denial its
    # length in days; rows without a CCN or date are skipped
    from matcher.penalties import _rows
    head = ('"CMS Certification Number (CCN)","Provider Name","Penalty Date","Penalty Type","Fine ID",'
            '"Fine Amount","Payment Denial Start Date","Payment Denial Length in Days","Processing Date"\n')
    text = head + ('"015019","A",2024-09-01,Fine,38063,182968,,,2026-11-01\n'
                   '"015019","A",2024-09-01,Payment Denial,,,2024-10-01,42,2026-11-01\n'
                   '"","B",2024-09-01,Fine,1,5,,,2026-11-01\n')
    rows = _rows(text)
    assert rows == [("015019", "2024-09-01", "Fine", 182968.0, None, None, "2026-11-01"),
                    ("015019", "2024-09-01", "Payment Denial", None, "2024-10-01", 42, "2026-11-01")]


def test_ucc_filters_keep_hospices_not_hospitals():
    # hospice is in scope since 2026-12-03; hospitals and home health stay out
    from ucc.lender_search import looks_like_nursing_home
    from pipeline.deal_labels import facility_type, NOT_A_HOME_RE
    assert looks_like_nursing_home("BRISTOL HOSPICE - GEORGIA LLC", set(), strict=True)
    assert not looks_like_nursing_home("MERCY HOSPITAL INC", set(), strict=True)
    assert not looks_like_nursing_home("ABC HOME HEALTH LLC", set(), strict=True)
    assert not NOT_A_HOME_RE.search("LEGACY HOSPICE LLC")
    assert facility_type({"source_type": "ucc", "acquiring_entity": "Legacy Hospice LLC"}) == "hospice"
    assert facility_type({"source_type": "ucc", "acquiring_entity": "Sunrise Nursing LLC"}) == "skilled_nursing"


# ── NY UCC: failed searches retried once (added 2026-12-08) ───
# 2026-12-07: the CDP Chrome closed at 14:38 and the last 843 of 4,259
# names failed in under a second each, with no retry: they waited a day.

def test_ny_cdp_batch_retries_failed_searches_once(monkeypatch):
    import ucc.ny_playwright as ny
    from ucc.base import UCCFiling
    from pipeline.run_health import health

    class Fake:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        @property
        def chromium(self): return self
        def connect_over_cdp(self, url): return self
        def new_context(self): return self
        def new_page(self): return self
        def close(self): pass

    calls = {"round": 0}
    def search_one(page, name, is_individual=False, raise_errors=False):
        if calls["round"] == 0 and name != "A LLC":
            raise RuntimeError("Target page, context or browser has been closed")
        if name == "C LLC":
            raise RuntimeError("still down")
        return [UCCFiling(state="NY", debtor_name=name, secured_party_name="", filing_number=name)]

    def workers(work, chunks, label, port=9222):
        out = []
        for c in chunks:
            work(c, out, {})
        calls["round"] += 1
        return out

    failures = []
    monkeypatch.setattr(ny, "sync_playwright", lambda: Fake())
    monkeypatch.setattr(ny, "page_target_id", lambda c, p: "t")
    monkeypatch.setattr(ny, "_search_one", search_one)
    monkeypatch.setattr(ny, "run_tab_workers", workers)
    monkeypatch.setattr(ny, "_ensure_chrome_cdp", lambda url=None: None)
    monkeypatch.setattr(health, "failed", lambda kind, detail: failures.append(detail))

    got = ny.search_ny_batch_cdp(org_names=["A LLC", "B LLC", "C LLC"], max_workers=2)
    assert sorted(f.debtor_name for f in got) == ["A LLC", "B LLC"]
    assert calls["round"] == 2
    assert len(failures) == 1 and failures[0].startswith("C LLC")


def test_ny_cdp_tab_that_cannot_open_hands_back_all_its_names(monkeypatch):
    import ucc.ny_playwright as ny

    class Dead:
        def __enter__(self): raise RuntimeError("browser has been closed")
        def __exit__(self, *a): return False

    monkeypatch.setattr(ny, "sync_playwright", lambda: Dead())
    failed, tab = [], {}
    ny._search_chunk_cdp("http://x:9222", [("A LLC", False), ("SMITH, JO", True)], [], tab, failed)
    assert [(n, i) for n, i, _ in failed] == [("A LLC", False), ("SMITH, JO", True)]
    assert tab.get("searched")


# ── Held-card filters (person's choices 2026-12-08) ───────────
# 27 cards held by Claude's check 12-07/08, 23 hidden by hand, mostly for
# the same few reasons: these rules catch them before the check.

def test_non_deal_lenders_and_out_of_scope_debtors_are_non_deal_liens():
    from pipeline.deal_labels import is_not_a_deal
    for lender in ("INNOVATION REFUNDS, LLC", "VERITY LEGAL SERVICES, PLLC, AS REPRESENTATIVE",
                   "DORMITORY AUTHORITY OF THE STATE OF NEW YORK", "STEDDY FUNDS INC",
                   "CNH INDUSTRIAL CAPITAL AMERICA LLC"):
        assert is_not_a_deal({"ucc_state": "PA", "lender": lender, "ucc_debtor": "X NURSING LLC"}), lender
    assert is_not_a_deal({"ucc_state": "CA", "ucc_debtor": "PHYSICIANS PRIVATE DUTY NURSING LLC", "lender": "GRASSHOPPER BANK, N.A."})
    # a pediatric name linked to a home stays
    assert not is_not_a_deal({"ucc_state": "CA", "ucc_debtor": "PEDIATRIC NURSING CENTER LLC", "ccns": ["055001"],
                              "lender": "CIBC BANK USA"})
    assert not is_not_a_deal({"ucc_state": "PA", "ucc_debtor": "X NURSING LLC", "lender": "CIBC BANK USA"})


def test_non_deal_liens_skip_the_judge():
    from evals.holds import auto_approved
    assert auto_approved({"source_type": "ucc", "deal_type": "non_deal_lien"})
    assert not auto_approved({"source_type": "ucc", "deal_type": "financing"})


def test_new_old_unlinked_and_unlinked_person_filings_stay_off_site():
    from pipeline.deal_labels import stays_off_site
    base = {"source_type": "ucc", "created_at": "2026-12-08T13:00:00+00:00", "deal_type": "financing", "ccns": []}
    assert stays_off_site({**base, "acquisition_date": "2019-12-19"})
    assert not stays_off_site({**base, "acquisition_date": "2026-11-30"})
    assert not stays_off_site({**base, "acquisition_date": "2019-10-03", "deal_type": "acquisition_financing"})
    assert not stays_off_site({**base, "acquisition_date": "2019-12-19", "ccns": ["335381"]})
    # cards already on the site before the rule aren't touched
    assert not stays_off_site({**base, "created_at": "2026-12-07T13:00:00+00:00", "acquisition_date": "2019-12-19"})
    person = {**base, "individual_filing": True, "acquisition_date": "2026-12-03"}
    assert stays_off_site({**person, "lender": "PEAPACK PRIVATE BANK & TRUST", "ccns": ["335139"]})
    assert stays_off_site({**person, "lender": "MONTICELLOAM FUNDING, LLC", "lender_category": "Healthcare RE / HUD lender"})
    assert not stays_off_site({**person, "lender": "CIBC BANK USA", "lender_category": "Healthcare RE / HUD lender",
                               "ccns": ["335100"]})
    assert not stays_off_site({**person, "lender": "BANK OF AMERICA, AS ADMINISTRATIVE AGENT", "ccns": ["335100"]})
    assert not stays_off_site({**base, "source_type": "rss", "acquisition_date": "2019-12-19"})


# ── Florida management companies (person's choice 2026-12-08) ─

def test_fl_manager_shown_separately_from_group():
    from scraper.licence_lists import fl_managers
    from pipeline.deal_labels import buyer_manager
    text = ("Name,Owner,Management Company\n"
            "A,TALLAHASSEE OPCO 1 LLC,AMERICAN TRUST SENIOR CARE LLC\n"
            "B,TWO MGRS LLC,X MANAGEMENT LLC\nC,TWO MGRS LLC,Y MANAGEMENT LLC\n"
            "D,SELF RUN LLC,SELF RUN LLC\n")
    m = fl_managers(text)
    assert "TWOMGRS" not in m and len(m) == 2
    card = {"buyer": "Tallahassee Opco 1, LLC", "states": ["FL"]}
    assert buyer_manager(card, m) == "AMERICAN TRUST SENIOR CARE LLC"
    assert buyer_manager({**card, "states": ["GA"]}, m) is None
    assert buyer_manager({"buyer": "SELF RUN LLC", "states": ["FL"]}, m) is None
    assert buyer_manager({**card, "buyer_group": "American Trust Senior Care"}, m) is None


def test_split_deal_parses_state_parts():
    # scripts/split_deal.py: "TX=22" -> ("TX", 22), "or" -> ("OR", None); price wording
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("split_deal", Path(__file__).resolve().parent.parent / "scripts" / "split_deal.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert m.parse_part("TX=22") == ("TX", 22)
    assert m.parse_part("or") == ("OR", None)
    assert m.money(146) == "$146 million"
    assert m.money(1060) == "$1.06 billion"


def test_headline_names_state_when_no_home_or_count():
    # a sale split by state with no homes or count must not read the same twice
    from pipeline.deal_labels import headline
    d = {"deal_type": "ownership_change", "buyer": "Mission Healthcare", "seller": "Traditions Health",
         "states": ["OR"], "facility_count": None, "status": "reported", "source_type": "rss"}
    assert "".join(t for t, _ in headline(d, [])) == "Traditions Health sells to Mission Healthcare in OR"


def test_fl_pac_list_reports_owner_change_after_baseline():
    # Florida home health / outpatient rehab lists (2026-12-10): baseline first, then a new owner on a licence is a card.
    # A new name with the same Owner Since date is the list renaming the licensee, not a sale (2026-12-17:
    # NAVEN HEALTH INC <-> SPNN HOLDINGS, LLC flipped on 5 agencies, dates unchanged)
    from datetime import date
    from scraper import licence_lists as L
    head = "Name,Facility Type,License Number,Closed Date,Street City,Street Address,Owner,Owner Since\n"
    row = "Sunny HHA,Home Health Agency,299990001,,Tampa,1 Main St,{},{} 12:00:00 AM\n"

    class Cur:
        def __init__(s, store): s.store = store
        def __enter__(s): return s
        def __exit__(s, *a): pass
        def execute(s, q, args=None):
            if q.startswith("SELECT"): s.rows = [(k, lic, d) for k, (lic, d) in s.store.items()]
            else: s.store[args[1]] = (args[2], args[3])
        def fetchall(s): return s.rows

    class Conn:
        def __init__(s): s.store = {}
        def cursor(s): return Cur(s.store)
        def commit(s): pass

    L.PAC_LISTS["FL_HHA"]["min_rows"], keep = 1, L.PAC_LISTS["FL_HHA"]["min_rows"]
    try:
        c = Conn()
        assert L.pac_list_deals("FL_HHA", c, lambda u: False, text=head + row.format("Old Owner LLC", "6/1/2024")) == []
        # renamed on the list, same date: no card, and the snapshot takes the new name
        assert L.pac_list_deals("FL_HHA", c, lambda u: False, text=head + row.format("Old Owner Holdings Inc", "6/1/2024")) == []
        assert c.store["299990001"] == ("Old Owner Holdings Inc", date(2024, 6, 1))
        cards = L.pac_list_deals("FL_HHA", c, lambda u: False, text=head + row.format("New Owner Inc", "6/1/2026"))
        assert len(cards) == 1 and cards[0]["seller_entity"] == "Old Owner Holdings Inc"
        assert cards[0]["extraction_model"] == "con_home_health_licence"
        assert cards[0]["title"].startswith("[FL home health licence] ")
    finally:
        L.PAC_LISTS["FL_HHA"]["min_rows"] = keep


def test_ny_new_parent_headline_names_parent_not_dba_sentence():
    from pipeline.deal_labels import headline
    d = {"id": "x", "deal_type": "control_change", "source_type": "con", "buyer": "Adoration Home Health Acquisitions, LLC",
         "facility_names": ["Willcare"], "states": ["NY"],
         "summary": "Establish Adoration Home Health Acquisitions, LLC as the new active parent of Western Regional "
                    "Health Corporation Inc. d/b/a Willcare. Status: Under Review."}
    text = "".join(t for t, _ in headline(d, ["Willcare"]))
    assert text == "Adoration Home Health Acquisitions, LLC becomes active parent of Willcare", text


def test_pac_parent_only_shows_when_approved_and_never_maps_a_parent_down(monkeypatch):
    import pipeline.pac_parents as P
    from pipeline.deal_labels import party_groups
    idx = {"by_ccn": {"671592": {"VITASHOSPICESERVICES": "CHEMED CORPORATION"}},
           "by_name": {"EXAMPLEHOSPICECARE": "HUMANA INC", "CORNERSTONEHEALTHCARE": "SOME FUND LLC"},
           "reach": {}, "parents_keys": ["THEPENNANTGROUP"]}
    monkeypatch.setattr(P, "_index", lambda: idx)
    monkeypatch.setattr(P, "_review", lambda: {"approved": {"CHEMED CORPORATION": "CHEMED (VITAS)", "HUMANA INC": "HUMANA"},
                                               "rejected": {"SOME FUND LLC": "fund"}})
    monkeypatch.setattr(P, "_key", lambda n: "".join(ch for ch in n.upper() if ch.isalnum()).removesuffix("LLC").removesuffix("INC"))
    g = lambda buyer, ccns=(): party_groups({"facility_type": "hospice", "buyer": buyer, "provider_ccns": list(ccns)}, None)["buyer_group"]
    assert g("VITAS HOSPICE SERVICES, LLC", ["671592"]) == "CHEMED (VITAS)"
    assert g("EXAMPLE HOSPICE CARE INC") == "HUMANA"
    assert g("CORNERSTONE HEALTHCARE INC") is None          # rejected parent: nothing shown
    assert g("THE PENNANT GROUP") is None                   # a parent itself: not mapped down
    assert g("REVELSTOKE CAPITAL PARTNERS FUND II, L.P.") is None   # an investor buyer
    assert party_groups({"facility_type": "skilled_nursing", "buyer": "EXAMPLE HOSPICE CARE INC"}, None)["buyer_group"] is None


def test_later_article_saying_closed_ends_pending():
    """Strawberry Fields, Angola IN (2026-12-11): the Q3 report said pending,
    a later release merged into the card said closed; the card kept 'to acquire'."""
    from datetime import date
    from pipeline.deal_labels import status
    d = {"id": "x", "source_type": "rss", "summary": "Strawberry Fields REIT signed a purchase agreement; the deal is pending.",
         "acquisition_date": None, "created_at": "2026-11-06"}
    assert status(d, None, date(2026, 12, 11))["status"] == "expected"
    d["later_sources"] = [{"summary": "Strawberry Fields REIT completed the purchase, a closed sale.",
                           "acquisition_date": date(2026, 12, 11)}]
    s = status(d, None, date(2026, 12, 11))
    assert s["status"] == "reported" and "later article says the deal closed (2026-12-11)" in s["status_detail"]
    d["later_sources"] = [{"summary": "The deal is expected to close next month.", "acquisition_date": None}]
    assert status(d, None, date(2026, 12, 11))["status"] == "expected"


def test_ms_con_reads_page_data_in_old_and_new_inertia_layouts(monkeypatch):
    """MSDH moved its page JSON from a data-page attribute into a
    <script data-page="app" type="application/json"> tag (2026-12-11)."""
    import html, json
    import scraper.con_ms as M
    page = {"props": {"page": {"blocks": [{"label": "2026", "url": "/archive/con-weekly-reports-2026"}]}}}
    layouts = [
        f'<div id="app" data-page="{html.escape(json.dumps(page))}"></div>',
        f'<div data-page="app"></div><script data-page="app" type="application/json">{json.dumps(page)}</script>',
    ]
    for text in layouts:
        monkeypatch.setattr(M, "_get", lambda url, timeout=60, t=text: type("R", (), {"text": t})())
        assert M._page_links("https://msdh.ms.gov/x") == [("2026", "https://msdh.ms.gov/archive/con-weekly-reports-2026")]


def test_judge_sees_provider_ccns_as_the_cards_ccns():
    """Hospice cards keep their CCNs in provider_ccns; the judge called them missing (2026-12-11)."""
    from evals.judge import prompt
    assert 'ccns: ["381560", "381576"]' in prompt({"id": "x", "ccns": None, "provider_ccns": ["381560", "381576"]}, "")


def test_ca_ny_wi_pac_lists_parse_and_report_changes():
    # CA / NY / WI home health and hospice lists (2026-12-11): baseline first, later a new licensee is a card
    import io as _io
    from openpyxl import Workbook
    from scraper import licence_lists as L

    class Cur:
        def __init__(s, store): s.store = store
        def __enter__(s): return s
        def __exit__(s, *a): pass
        def execute(s, q, args=None):
            if q.startswith("SELECT"): s.rows = [(k, lic, d) for k, (lic, d) in s.store.items()]
            else: s.store[args[1]] = (args[2], args[3])
        def fetchall(s): return s.rows

    class Conn:
        def __init__(s): s.store = {}
        def cursor(s): return Cur(s.store)
        def commit(s): pass

    def run(key, first, second):
        keep, L.PAC_LISTS[key]["min_rows"] = L.PAC_LISTS[key]["min_rows"], 1
        try:
            c = Conn()
            assert L.pac_list_deals(key, c, lambda u: False, text=first) == []
            return L.pac_list_deals(key, c, lambda u: False, text=second)
        finally:
            L.PAC_LISTS[key]["min_rows"] = keep

    # CA: keyed on FACID; branch rows and other facility types skipped; CCN carried
    head = "FACID,FACNAME,FAC_FDR,LICENSE_STATUS_DESCRIPTION,ISFACMAIN,BUSINESS_NAME,CITY,ADDRESS,CCN\n"
    ca = ("1,Napa HH,HOME HEALTH AGENCY,ACTIVE,Y,{},NAPA,1 Main St,57123\n"
          "2,Napa HH Branch,HOME HEALTH AGENCY,ACTIVE,N,Other Co,NAPA,2 Main St,\n"
          "3,Napa Hospice,HOSPICE,ACTIVE,Y,Other Co,NAPA,3 Main St,551234\n")
    assert [r["key"] for r in L.parse_ca_pac(head + ca.format("Old Co"), "HOME HEALTH AGENCY")] == ["1"]
    cards = run("CA_HHA", head + ca.format("Old Co"), head + ca.format("\"CP Napa Valley HH, LLC\""))
    assert len(cards) == 1 and cards[0]["seller_entity"] == "Old Co" and cards[0]["ccns"] == ["057123"]
    assert cards[0]["acquiring_entity"] == "CP Napa Valley HH, LLC" and cards[0]["states"] == ["CA"]

    # NY: LHCSAs kept apart from CHHAs; an operator flip between two listed operators isn't a sale
    head = "fac_id,fac_desc_short,facility_name,operator_name,city,address1\n"
    ny = "77,LHCSA,Angels Care,{},Rochester,1 Main St\n77,LHCSA,Angels Care,Beta Care Inc,Rochester,1 Main St\n5,CHHA,X,Y Inc,Albany,2 St\n"
    assert [r["key"] for r in L.parse_ny_pac(head + ny.format("Alpha Care Inc"), "LHCSA")] == ["77"]
    only_beta = head + "77,LHCSA,Angels Care,Beta Care Inc,Rochester,1 Main St\n"
    assert run("NY_LHCSA", only_beta, head + ny.format("Alpha Care Inc")) == []  # Beta still listed
    cards = run("NY_LHCSA", head + ny.format("Alpha Care Inc"), head + ny.format("Aardvark Care Inc").replace("Beta", "Omega"))
    assert len(cards) == 1 and cards[0]["title"].startswith("[NY home care licence] ")

    # WI: no owner column; a new state licence number on the same Medicare number, no buyer named
    def wi(lic):
        wb = Workbook(); ws = wb.active
        ws.append(["Wisconsin home health directory"])
        ws.append(["Facility", "Address", "Lic #", "Provider #", "Fac #"])
        ws.append(["AVANTI HOME CARE", "1601 BEASER AVE ASHLAND, WI 54806", lic, "527225", "9"])
        buf = _io.BytesIO(); wb.save(buf); return buf.getvalue()
    cards = run("WI_HHA", wi(251), wi(990))
    assert len(cards) == 1 and cards[0]["acquiring_entity"] is None and cards[0]["seller_entity"] is None
    assert cards[0]["ccns"] == ["527225"] and "licence 990" in cards[0]["title"]
    assert run("WI_HHA", wi(251), wi(251)) == []


def test_gmail_alerts_read_every_page_and_shb_not_excluded():
    # 2026-12-11: only the first 50 alert emails were read; seniorshousingbusiness.com
    # (an RSS source since 11-25) was still domain-blocked, so it never stored an article
    from scraper import gmail_alerts as G
    from pipeline.excluded_urls import EXCLUDED_DOMAINS
    assert "seniorshousingbusiness.com" not in EXCLUDED_DOMAINS

    class Svc:
        def __init__(s): s.calls = []
        def users(s): return s
        def messages(s): return s
        def list(s, **kw):
            s.calls.append(kw.get("pageToken"))
            page = {None: ({"messages": [{"id": "a"}], "nextPageToken": "p2"}),
                    "p2": {"messages": [{"id": "b"}]}}[kw.get("pageToken")]
            return type("R", (), {"execute": lambda _s: page})()

    svc = Svc()
    keep = G._get_gmail_service, G._extract_articles_from_email
    G._get_gmail_service = lambda: svc
    G._extract_articles_from_email = lambda _svc, mid: [{"url": f"https://x/{mid}"}]
    try:
        assert [a["url"] for a in G.fetch_alert_articles(days_back=30)] == ["https://x/a", "https://x/b"]
        assert svc.calls == [None, "p2"]
    finally:
        G._get_gmail_service, G._extract_articles_from_email = keep


def test_tn_application_memo_names_buyer_and_seller():
    """2026-12-14: the 12/09/2026 agenda's linked PDFs were approval letters
    plus internal memos, not the form, so all 4 TN CHOW cards said the buyer
    wasn't named. The memo line names both sides."""
    from scraper.con_tn import parse_application
    memo = ("MEMORANDUM ... (License 19). This facility is currently owned by SunBridge Regency-Tennessee, LLC "
            "d/b/a Cumberland Village Care. The change of ownership applicant is 136 Davis Lane Opco, LLC\n"
            "d/b/a Cumberland Village Post Acute. Please review your files")
    p = parse_application(memo)
    assert (p["memo_licensee"], p["memo_seller"]) == ("136 Davis Lane Opco, LLC", "SunBridge Regency-Tennessee, LLC")
    p = parse_application("This facility is currently owned by Oasis Solutions LLC. The change of ownership "
                          "applicant is Grace Gardens Living, LLC doing business as Grace Gardens Living. Please")
    assert (p["memo_licensee"], p["memo_seller"]) == ("Grace Gardens Living, LLC", "Oasis Solutions LLC")


def test_pa_con_home_listed_under_buyer_name_uses_previous_name_as_home():
    """2026-12-14: DOH listed the home under the new licensee's name, so the
    previous licence's name (the home's old name) became the seller and the
    headline read "X to acquire X from <home>" (11 cards since 12-03)."""
    import scraper.con_pa as con_pa
    base = {"city": "Kingston", "county": "Luzerne", "start_date": None, "previous_license": "1",
            "beds": "", "landlord": "", "landlord_state": "", "manager": "", "owners": []}
    deal = con_pa._application_deal(1, "12/01/2026", {**base, "facility": "Riverside Post Acute LLC",
                                                     "applicant": "Riverside Post Acute LLC", "previous_name": "Oakview Manor"})
    assert deal["facility_names"] == ["Oakview Manor", "Riverside Post Acute LLC"] and deal["seller_entity"] is None
    deal = con_pa._application_deal(1, "12/01/2026", {**base, "facility": "Oakview Manor",
                                                     "applicant": "Riverside Opco LLC", "previous_name": "Oakview Manor Inc"})
    assert deal["facility_names"] == ["Oakview Manor"] and deal["seller_entity"] == "Oakview Manor Inc"


def test_whats_next_reads_ucc_run_dates_and_sorts_due_first():
    """2026-12-14: scripts/whats_next.py. A state's last UCC run is the later
    of its own date and an all-states run; a never-recorded routine sorts first."""
    import importlib.util
    from datetime import date
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("whats_next", Path(__file__).resolve().parent.parent / "scripts" / "whats_next.py")
    wn = importlib.util.module_from_spec(spec); spec.loader.exec_module(wn)
    runs = {"KY": "2026-12-01", "ALL": "2026-12-05"}
    assert wn.last_run(("ucc", "KY"), None, runs) == date(2026, 12, 5)
    assert wn.last_run(("ucc", "NM"), None, runs) == date(2026, 12, 5)
    assert wn.last_run(("ucc", "NM"), None, {}) is None


def test_pac_link_name_rule_links_only_a_unique_provider_name_in_the_state():
    from pipeline.pac_link import link
    idx = {"hospice": {("OR", "south coast hospice and palliative care services"): {"381530"},
                       ("TX", "faith hospice"): {"451111", "451112"}},
           "home_health": {}}
    deals = [
        {"id": "a", "source_type": "rss", "facility_type": "hospice", "states": ["OR"],
         "facility_names": ["South Coast Hospice & Palliative Care Services, Inc."], "deal_type": "ownership_change"},
        {"id": "b", "source_type": "rss", "facility_type": "hospice", "states": ["TX"],
         "facility_names": ["Faith Hospice"], "deal_type": "ownership_change"},      # two providers share it
        {"id": "c", "source_type": "ucc", "facility_type": "hospice", "states": ["OR"],
         "facility_names": ["South Coast Hospice"], "deal_type": "financing"},       # not the full name
        {"id": "d", "source_type": "rss", "facility_type": "hospice", "states": ["OR"], "provider_ccns": ["999999"],
         "facility_names": ["South Coast Hospice & Palliative Care Services"], "deal_type": "ownership_change"},
    ]
    assert link(deals, idx) == {"name": 1, "party": 0}
    assert deals[0]["provider_ccns"] == ["381530"] and deals[0]["pac_link"] == "name"
    assert not deals[1].get("provider_ccns") and not deals[2].get("provider_ccns")
    assert deals[3]["provider_ccns"] == ["999999"]          # a person's link is kept


def test_pac_link_party_rule_needs_one_cms_sale_with_the_same_buyer_and_seller():
    from pipeline.pac_link import link
    cms = {"id": "c1", "source_type": "chow", "facility_type": "hospice", "states": ["TN"], "provider_ccns": ["441529"],
           "buyer": "THE PENNANT GROUP INC", "seller": "LHC GROUP, INC", "acquisition_date": "2025-10-01"}
    same = {"id": "n1", "source_type": "rss", "facility_type": "hospice", "states": ["TN"], "deal_type": "ownership_change",
            "buyer": "The Pennant Group", "seller": "LHC Group", "published_at": "2025-11-20"}
    other_seller = dict(same, id="n2", seller="UnitedHealth Group")
    too_far = dict(same, id="n3", published_at="2024-01-01")
    deals = [cms, same, other_seller, too_far]
    assert link(deals, {"hospice": {}, "home_health": {}}) == {"name": 0, "party": 1}
    assert same["provider_ccns"] == ["441529"] and same["pac_link"] == "party"
    assert not other_seller.get("provider_ccns") and not too_far.get("provider_ccns")


def test_portfolio_folds_one_buyer_groups_homes_within_30_days():
    """Person's decision 2026-12-15: one buyer group's homes, same source, filed
    within 30 days of each other, show as one portfolio card; each keeps its card."""
    from pipeline.portfolios import portfolios
    def row(i, day, buyer, group=None, ftype="skilled_nursing", src="con"):
        return {"id": f"p{i}", "deal_type": "ownership_change", "source_type": src, "source_name": "Pennsylvania DOH",
                "facility_type": ftype, "states": ["PA"], "acquisition_date": day, "buyer": buyer, "buyer_group": group,
                "facility_names": [f"HOME {i}"], "status": "expected"}
    rows = [row(0, "2026-12-01", "Cottage Hill LLC", "PRESTIGE HEALTHCARE"),
            row(1, "2026-12-09", "Hanover LLC", "PRESTIGE HEALTHCARE"),
            row(2, "2026-12-31", "Lincoln LLC", "PRESTIGE HEALTHCARE"),      # 22 days after the last: same run
            row(3, "2027-03-01", "Ridley LLC", "PRESTIGE HEALTHCARE"),       # 2 months later: apart
            row(4, "2026-12-02", "Fern Hill LLC", "PRESTIGE HEALTHCARE", ftype="hospice"),  # other care type
            row(5, "2026-12-02", "Home5 HCC LLC"), row(6, "2026-12-02", "Home6 HCC LLC")]   # no group, different LLCs
    assert portfolios(rows) == {"portfolios": 1, "cards": 3}
    lead = next(r for r in rows if r.get("portfolio"))
    assert lead["portfolio"]["home_count"] == 3 and lead["portfolio"]["first"] == "2026-12-01"
    assert {r["id"] for r in rows if r.get("portfolio_of") == lead["id"]} == {"p0", "p1", "p2"} - {lead["id"]}
    assert not any(rows[i].get("portfolio_of") or rows[i].get("portfolio") for i in (3, 4, 5, 6))


def test_weekly_digest_counts_match_the_week_page_rules(tmp_path):
    """Person's decision 2026-12-15: a weekly digest feed + paste text, same numbers as the This week page."""
    from datetime import date
    from pipeline.weekly import summary, as_text, write_weekly_feed
    def row(i, day, deal_type="ownership_change", src="con", buyer=None, group=None, **kw):
        return {"id": f"w{i}", "created_at": f"{day}T10:00:00", "deal_type": deal_type, "source_type": src,
                "buyer": buyer or f"B{i}", "buyer_group": group, "states": ["PA"], "status": "expected",
                "headline": [[f"Deal {i}", ""]], **kw}
    deals = [row(1, "2026-12-07", buyer="Cottage LLC", group="PRESTIGE HEALTHCARE"),
             row(2, "2026-12-09", buyer="Hanover LLC", group="PRESTIGE HEALTHCARE"),
             row(3, "2026-12-13", deal_type="acquisition_financing", src="ucc"),
             row(4, "2026-12-14"),                                         # next week
             row(5, "2026-12-08", deal_type="non_deal_lien", src="ucc"),   # not counted
             row(6, "2026-12-08", grouped_into="w1")]                      # another source of w1
    s = summary(deals, [{"date": "2026-12-10", "text": "Note"}], date(2026, 12, 7))
    assert (s["owner"], s["financing"], s["early_total"]) == (2, 1, 3)
    text = as_text(s, "https://x/")
    assert "Prestige Healthcare: 2 homes (PA)" in text and "- Note" in text and "w=2026-12-07" in text
    assert write_weekly_feed(deals, [], str(tmp_path / "weekly.xml"), "now", "https://x/", today=date(2026, 12, 15)) == 1


def test_home_health_licence_cards_count_as_after_closing():
    """FL home health licence cards (anchor #fl-hha-licensee-) showed
    "Expected ... to acquire" though the new licence was already issued."""
    from pipeline.deal_labels import after_closing
    base = "https://quality.healthfinder.fl.gov/Facility-Search/FacilityLocateSearch"
    for anchor in ("#licensee-105597-x", "#hospice-licensee-1-x", "#fl-hha-licensee-21305096-x",
                   "#ny-chha-licensee-7-x"):
        assert after_closing({"source_url": base + anchor, "source_type": "con"}), anchor
    assert after_closing({"source_url": base + "#notice-12", "source_type": "con"}) is None


def test_pac_parent_subsidiary_needs_its_own_approval(monkeypatch):
    """LHC Group is the top owner of most of its agencies, but CMS lists it
    under UnitedHealth elsewhere: the rule proposes the pair, and it shows only
    once that pair is approved (Providence under Compassus is a joint venture,
    not a parent: 2026-12-15)."""
    import pipeline.pac_parents as pp
    idx = {"parents_keys": [pp._key("LHC GROUP INC"), pp._key("UNITEDHEALTH GROUP INCORPORATED")],
           "by_name": {pp._key("LHC GROUP INC"): "UNITEDHEALTH GROUP INCORPORATED"},
           "reach": {"LHC GROUP INC": 420, "UNITEDHEALTH GROUP INCORPORATED": 700}, "by_ccn": {}}
    monkeypatch.setattr(pp, "_index", lambda: idx)
    review = {"approved": {"UNITEDHEALTH GROUP INCORPORATED": "UNITEDHEALTH GROUP"}, "rejected": {}}
    monkeypatch.setattr(pp, "_review", lambda: review)
    assert pp.candidate("LHC GROUP, INC") == "UNITEDHEALTH GROUP INCORPORATED"
    assert pp.candidate("UNITEDHEALTH GROUP INCORPORATED") is None      # never maps downward
    assert pp.parent_of("LHC GROUP, INC") is None                        # pair not approved yet
    review["subsidiaries"] = {"approved": {pp._key("LHC GROUP INC"): "UNITEDHEALTH GROUP INCORPORATED"}}
    assert pp.parent_of("LHC GROUP, INC") == "UNITEDHEALTH GROUP"


def test_approve_link_keeps_the_export_name_links(monkeypatch):
    """2026-12-15: hand-linking Greenbriar to the Ohio CommuniCare card dropped
    the 3 homes the export had matched by name (name matching runs only while
    a card has no stored links). approve_link now stores them too."""
    import importlib, sys as _sys
    _sys.path.insert(0, "scripts")
    approve_link = importlib.import_module("approve_link")
    import pipeline.cms_confirm as cc

    class Index:
        def __init__(self, conn): pass
        def ccns_by_name(self, names, states):
            return ["365732", "365972"] if "Austintown Healthcare Center" in names else []
        def ccns_for_notice(self, names, states, text): return [], None

    class Cur:
        def __init__(self, row): self.row = row
        def execute(self, *a): pass
        def fetchone(self): return self.row

    monkeypatch.setattr(cc, "CmsIndex", Index)
    names = ["Greenbriar Healthcare Center", "Austintown Healthcare Center"]
    rss = Cur((names, None, ["OH"], "rss", "summary", "title"))
    assert approve_link.export_name_links(rss, None, "x") == ["365732", "365972"]
    ucc = Cur((names, None, ["OH"], "ucc", "summary", "title"))
    assert approve_link.export_name_links(ucc, None, "x") == []


def test_pac_parent_rejected_for_one_company_only(monkeypatch):
    """2026-12-15: CMS put Community Health Systems above "St. Joseph Health
    System" (a different St. Joseph); rejecting CHS outright would drop it
    from its own hospitals, so the rejection is for that one company."""
    import pipeline.pac_parents as P
    idx = {"by_ccn": {}, "by_name": {"STJOSEPHHEALTHSYSTEM": "CHS INC", "SOMEHOSPITAL": "CHS INC"},
           "reach": {}, "parents_keys": []}
    monkeypatch.setattr(P, "_index", lambda: idx)
    monkeypatch.setattr(P, "_review", lambda: {"approved": {"CHS INC": "CHS"}, "rejected": {},
                                               "subsidiaries": {"approved": {}, "rejected": {"STJOSEPHHEALTHSYSTEM": "different St. Joseph"}}})
    monkeypatch.setattr(P, "_key", lambda n: "".join(ch for ch in n.upper() if ch.isalnum()))
    assert P.parent_of("ST. JOSEPH HEALTH SYSTEM") is None
    assert P.parent_of("SOME HOSPITAL") == "CHS"


def test_two_buyers_take_a_plural_verb():
    """Weekly digest 2026-12-15: "Senior Living Transformation Company and Sabal
    Investment Holdings acquires"; one company with "and" in its name stays singular."""
    from pipeline.deal_labels import _two_parties
    assert _two_parties("Senior Living Transformation Company and Sabal Investment Holdings")
    assert _two_parties("Sunny View Opco LLC and Sunny View Propco LLC")
    assert _two_parties("Brandon Jackson 2026 Trust – GST Exempt and the Blake Jackson 2026 Trust – GST Exempt")
    assert not _two_parties("Tetra Health and Rehab Center, LLC")
    assert not _two_parties("Green Palms Health and Rehab Center of Shelby Propco LLC")
    assert not _two_parties("The Ensign Group")


def test_trace_buyers_ignores_landlords_and_split_chains():
    """2026-12-15: Welltower OP's other homes suggested "AVIR"; an owner spread
    over several chains (a landlord or investor) says nothing about the group."""
    from collections import Counter
    from scripts.trace_buyers import LANDLORD, NOT_GROUP, _clear
    assert LANDLORD.search("Welltower OP LLC") and LANDLORD.search("OMEGA HEALTHCARE INVESTORS")
    assert NOT_GROUP.search("BLACKROCK INC") and NOT_GROUP.search("BRANDYWINE PROPCO 1, LLC")
    assert not NOT_GROUP.search("CC LIVING HOLDING COMPANY LLC")
    assert _clear(Counter({"VI LIVING": 5})) == Counter({"VI LIVING": 5})
    assert _clear(Counter({"AVIR": 110, "PACS GROUP": 13, "ENSIGN": 60})) == Counter()


def test_operator_names_are_companies_not_people():
    # "Graduate Operator" (PA, 2025) read as a person, so its traced group
    # (Marquis) never showed (2026-12-15)
    from pipeline.ucc_category import is_person
    assert not is_person("Graduate Operator")
    assert is_person("JEFFREY RUBIN")


def test_merge_does_not_list_one_home_twice():
    # Same-sale merges listed one home under two names (2026-12-17): AdviniaCare RI
    # "Greenville Center" next to "Greenville Skilled Nursing and Rehabilitation",
    # DataMEDS "1201 Wilson Avenue, Bristol" next to "1201 Wilson Ave, Bristol, PA"
    from pipeline.dedup import merge_facility_names as m
    three = ["Greenville Skilled Nursing and Rehabilitation", "Respiratory and Rehabilitation Center of Rhode Island",
             "Warren Center"]
    assert m(three, ["Greenville Center"], 3) == three
    assert m(["1201 Wilson Ave, Bristol, PA"], ["1201 Wilson Avenue, Bristol"], 2) == ["1201 Wilson Ave, Bristol, PA"]
    # two real homes with a shared word stay, when the card has room for both or no count
    assert m(["Greenville Center"], ["Greenville North"], 2) == ["Greenville Center", "Greenville North"]
    assert m(["Greenville Skilled Nursing"], ["Greenville Center"], None) == ["Greenville Center", "Greenville Skilled Nursing"]
    assert m(["A Home"], [], 1) == ["A Home"] and m(None, None, None) == []
    assert m(["Birmingham Nursing and Rehabilitation Center East"], ["Birmingham Nursing and Rehabilitation Ctr LLC"], 1) == \
        ["Birmingham Nursing and Rehabilitation Center East", "Birmingham Nursing and Rehabilitation Ctr LLC"]


def test_al_and_hospice_lists_skip_a_rename_with_the_same_date():
    # FL AL Rivertown Senior Care: SARAH A ROPER -> RIVERTOWN SENIOR CARE, LLC "since 05/05/2014", read as a sale 2026-11-30
    from datetime import date
    from scraper import licence_lists as L
    row = {"key": "1", "licensee": "RIVERTOWN SENIOR CARE, LLC", "licence_date": date(2014, 5, 5), "licence_no": 1}
    prev = {"1": "SARAH A ROPER"}
    assert L.detect_al_changes("FL", [row], prev, lambda u: False, prev_dates={"1": date(2014, 5, 5)})[0] == []
    assert len(L.detect_al_changes("FL", [{**row, "licence_date": date(2026, 11, 1)}], prev, lambda u: False,
                                   prev_dates={"1": date(2014, 5, 5)})[0]) == 1
    h = {"key": "9", "licensee": "New Hospice LLC", "since": date(2020, 1, 1)}
    assert L.detect_hospice_changes("FL", [h], {"9": "Old Hospice Inc"}, lambda u: False, prev_dates={"9": date(2020, 1, 1)})[0] == []
    assert len(L.detect_hospice_changes("FL", [h], {"9": "Old Hospice Inc"}, lambda u: False)[0]) == 1


def test_old_state_filing_does_not_join_a_new_story_by_storage_date():
    # Mayflower's 2023 RI filing for Greenville (re-read 2026-11-25, undated) joined
    # Advinia's 2026 story about the same home (2026-12-17)
    from pipeline.deal_groups import same_deal
    story = {"deal_type": "ownership_change", "source_type": "rss", "buyer": "Advinia Care", "states": ["RI"],
             "facility_count": 3, "facility_names": ["Greenville Skilled Nursing and Rehabilitation"],
             "created_at": "2026-11-16", "published_at": "2026-11-16"}
    filing = {"deal_type": "ownership_change", "source_type": "con", "buyer": "Greenville Operations RI, LLC",
              "states": ["RI"], "facility_count": 1, "facility_names": ["Greenville Skilled Nursing and Rehabilitation"],
              "ccns": ["415087"], "created_at": "2026-11-25", "published_at": "2023-11-08"}
    assert same_deal(story, filing) is None
    assert same_deal(story, {**filing, "published_at": "2026-11-01"}) == "news and state filing name the same home"


def test_suggest_ccn_links_checks():
    """2026-12-17: scripts/suggest_ccn_links.py, the three checks used to hand-link 35 cards."""
    import importlib.util
    from datetime import date
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("scl", Path(__file__).resolve().parent.parent / "scripts" / "suggest_ccn_links.py")
    scl = importlib.util.module_from_spec(spec); spec.loader.exec_module(scl)
    homes = [("335130", "CareRite Center for Rehab", "QUEENS OPCO LLC", "157-15 19th Ave", "Whitestone", "NY", 120, None),
             ("335999", "CareRite Center for Rehab", "OTHER LLC", "9 Main St", "Albany", "NY", 80, None)]
    card = {"states": ["NY"], "facility_names": ["CareRite Center"]}
    # name + the street number in the text picks the right home of two
    assert scl.name_check(card, "the home at 157-15 19th Ave in Queens", homes) == [
        ("335130", scl.name_check(card, "the home at 157-15 19th Ave in Queens", homes)[0][1])]
    # name alone, nothing in the text to back it: no suggestion
    assert scl.name_check(card, "a home in New York", homes) == []
    idx = {"CA": {"CAMBRIDGE SIERRA HOLDINGS LLC": ("555435", "The Canyons Post-Acute", "Colton")}}
    assert scl.legal_check({"states": ["CA"]}, "Cambridge Sierra Holdings, LLC operates the home", idx)[0][0] == "555435"
    rows = [("676229", "THE ENSIGN GROUP INC", date(2026, 5, 1), "Trucare", "Columbus", "TX"),
            ("676257", "THE ENSIGN GROUP INC", date(2026, 5, 1), "Trucare", "Palestine", "TX")]
    c = {"buyer": "The Ensign Group", "deal_type": "ownership_change", "states": ["TX"], "acquisition_date": "2026-05-01"}
    assert {h[0] for h in scl.owner_check({**c, "facility_count": 17}, rows)} == {"676229", "676257"}
    # more CMS homes than the card counts: not this deal's homes
    assert scl.owner_check({**c, "facility_count": 1}, rows) == []
    # a refinancing has no new owner to look for
    assert scl.owner_check({**c, "deal_type": "refinancing", "facility_count": 17}, rows) == []


def test_bankruptcy_rss_parses_both_title_formats_and_keeps_chapter_11_signals(tmp_path):
    """2026-12-17: court RSS capture. C.D. Cal. writes "8:26-bk-13858-MH Name",
    Delaware "26-11603- Name"; only Chapter 11 bk entries are read, and only
    health care debtors or petition/sale events are saved."""
    from scraper import bankruptcy_rss as b
    item = ('<item><title>{t}</title><link>https://x/DktRpt.pl?1</link><description>Type: {ty} Office: 1 '
            'Chapter: {ch}  [{ev}] (&#x3C;a href=&#x27;x&#x27;&#x3E;1&#x3C;/a&#x3E;)</description>'
            '<guid>{g}</guid><pubDate>Thu, 17 Dec 2026 03:09:01 GMT</pubDate></item>')
    xml = "<rss><channel>" + "".join(item.format(**i) for i in [
        dict(t="8:26-bk-13858-MH Maya Cinemas North America, Inc.   ", ty="bk", ch="11", ev="Voluntary Petition (Chapter 11)", g="a"),
        dict(t="26-11603- Oakview Nursing Center LLC", ty="bk", ch="11", ev="Certificate of Service", g="b"),
        dict(t="26-11604- Some Retailer LLC", ty="bk", ch="11", ev="Certificate of Service", g="c"),
        dict(t="26-11605- Jane Doe", ty="bk", ch="13", ev="Voluntary Petition (Chapter 13)", g="d"),
        dict(t="26-50001- A v. B", ty="ap", ch="", ev="Order", g="e"),
    ]) + "</channel></rss>"
    rows = b.parse_feed(xml, "cacb")
    assert [(r["case"], r["debtor"]) for r in rows] == [
        ("8:26-bk-13858-MH", "Maya Cinemas North America, Inc."), ("26-11603", "Oakview Nursing Center LLC"),
        ("26-11604", "Some Retailer LLC")]
    assert [b.worth_keeping(r) for r in rows] == [True, True, False]
    s = b.capture(out_dir=tmp_path, courts=["cacb", "deb"], pause=0,
                  fetch=lambda c: xml if c == "cacb" else (_ for _ in ()).throw(OSError("down")))
    assert (s["courts_read"], list(s["courts_failed"]), s["new_entries"]) == (1, ["deb"], 2)
    # a second read of the same feed saves nothing new
    assert b.capture(out_dir=tmp_path, courts=["cacb"], pause=0, fetch=lambda c: xml)["new_entries"] == 0


def test_bankruptcy_capture_gap_is_flagged(tmp_path):
    import json
    from datetime import datetime, timezone
    from pipeline.source_health import check_bankruptcy_capture
    f = tmp_path / "last_capture.json"
    assert "never captured" in check_bankruptcy_capture(f)[0]
    f.write_text(json.dumps({"at": "2026-12-17T19:00:00+00:00", "courts_failed": {}}))
    assert check_bankruptcy_capture(f, now=datetime(2026, 12, 18, 20, tzinfo=timezone.utc)) == []
    assert "2 days ago" in check_bankruptcy_capture(f, now=datetime(2026, 12, 19, 20, tzinfo=timezone.utc))[0]


def test_bankruptcy_match_scope_and_watch_list():
    """2026-12-17: a Chapter 11 debtor is in scope by exact known name (CMS legal
    name/owner, card buyer/seller) or a care word; 'health'/'medical' alone isn't."""
    from pipeline.bankruptcy_match import in_scope, watch_list
    from pipeline.cms_confirm import entity_key
    names = {entity_key("Transitions Healthcare, LLC"): {"ccns": {"395585"}, "states": {"FL"}, "why": {"CMS owner of 1 nursing home(s)"}}}
    assert in_scope("TRANSITIONS HEALTHCARE LLC", names)["ccns"] == ["395585"]
    assert in_scope("Global Home Hospice Service, Incorporated", names)["why"] == ["care word in name"]
    assert in_scope("Platinum Healthcare Physical Medicine, PLLC", names) is None
    assert in_scope("White Wilson Medical Center PA", names) is None
    rows = watch_list([
        {"court": "flsb", "case": "26-1", "debtor": "Transitions Healthcare, LLC", "link": "x", "event": "Voluntary Petition (Chapter 11)", "published": "2026-12-16"},
        {"court": "flsb", "case": "26-1", "debtor": "Transitions Healthcare, LLC", "link": "x", "event": "Sell", "published": "2026-12-17"},
        {"court": "deb", "case": "26-2", "debtor": "Some Retailer LLC", "link": "y", "event": "Sell", "published": "2026-12-17"},
    ], names)
    assert [(r["case"], r["petition"], r["sale"]) for r in rows] == [("26-1", True, True)]


def test_bankruptcy_match_ampersand_equals_and():
    """2026-12-26: the court's "&" hid a New Jersey home CMS spells with "AND"."""
    from pipeline.bankruptcy_match import entity_key, in_scope
    names = {entity_key("VENETIAN CARE AND REHABILITATION CENTER"): {
        "ccns": {"315518"}, "states": {"NJ"}, "why": {"CMS legal name of a nursing home"}}}
    hit = in_scope("The Venetian Care & Rehabilitation Center, LLC", names, "njb")
    assert hit["ccns"] == ["315518"] and hit["check"] is None
    assert entity_key("Anderson Holland LLC") == "ANDERSONHOLLAND"   # only the whole word


def test_bankruptcy_sale_cards_and_status():
    """2026-12-17: only sale filings make cards (held, expected); a big owner's
    case links no homes; the debtor is the seller."""
    from datetime import date
    from pipeline.bankruptcy_match import sale_cards
    from pipeline.deal_labels import status

    class Cur:
        def execute(self, sql, args=None): self.args = args
        def fetchall(self): return [("PA",)]
    base = {"court": "flsb", "link": "https://ecf.flsb.uscourts.gov/cgi-bin/DktRpt.pl?1", "petition": True}
    cases = [
        {**base, "case": "26-1", "debtor": "Transitions Healthcare, LLC", "sale": True,
         "scope": {"ccns": ["395585", "395692"], "why": ["CMS owner of 2 nursing home(s)"]},
         "events": ["2026-12-16 Voluntary Petition (Chapter 11)", "2026-12-17 Motion to Sell"]},
        {**base, "case": "26-2", "debtor": "Genesis Healthcare, Inc.", "sale": True, "link": "https://x/2",
         "scope": {"ccns": [str(i) for i in range(180)], "why": ["CMS owner of 180 nursing home(s)"]},
         "events": ["2026-12-17 Notice, Sale"]},
        {**base, "case": "26-3", "debtor": "Oakview Nursing LLC", "sale": False, "link": "https://x/3",
         "scope": {"ccns": [], "why": ["care word in name"]}, "events": ["2026-12-17 Voluntary Petition (Chapter 11)"]},
    ]
    cards = sale_cards(cases, Cur(), lambda url: False)
    assert [c["seller_entity"] for c in cards] == ["Transitions Healthcare, LLC", "Genesis Healthcare, Inc."]
    assert (cards[0]["ccns"], cards[0]["states"], cards[0]["source_type"]) == (["395585", "395692"], ["PA"], "court")
    assert (cards[1]["ccns"], cards[1]["states"], cards[1]["facility_count"]) == ([], ["FL"], None)
    assert sale_cards(cases, Cur(), lambda url: True) == []
    s = status({"source_type": "court", "deal_type": "ownership_change"}, None, today=date(2026, 12, 17))
    assert s["status"] == "expected" and "court's approval" in s["status_detail"]


def test_bankruptcy_same_name_in_another_state_is_flagged_and_not_linked():
    """2026-12-17: 'Transitions Healthcare, LLC' (S.D. Fla.) was a Clearwater
    medical practice, not the manager of 5 PA homes with the same name."""
    from pipeline.bankruptcy_match import in_scope, sale_cards
    from pipeline.cms_confirm import entity_key
    names = {entity_key("Transitions Healthcare, LLC"): {"ccns": {"395585", "395692"}, "states": {"PA"},
                                                          "why": {"CMS manager of 2 nursing home(s)"}}}
    scope = in_scope("Transitions Healthcare, LLC", names, "flsb")
    assert "different company" in scope["check"]
    assert in_scope("Transitions Healthcare, LLC", names, "pawb")["check"] is None
    big = {entity_key("Genesis Healthcare, Inc."): {"ccns": {str(i) for i in range(180)}, "states": {"PA", "MD"}, "why": set()}}
    assert in_scope("Genesis Healthcare, Inc.", big, "txnb")["check"] is None   # chains file anywhere
    case = {"court": "flsb", "case": "26-26564", "debtor": "Transitions Healthcare, LLC", "link": "https://x",
            "scope": scope, "events": ["2026-12-17 Motion to Sell"], "sale": True, "petition": False}
    card = sale_cards([case], None, lambda u: False)[0]
    assert card["ccns"] == [] and card["states"] == ["FL"] and "To check" in card["raw_text"]


def test_bankruptcy_closed_sale_case_makes_no_new_card():
    """2026-12-17: Genesis's sale closed Oct 15, 2026; later 'sale' docket
    entries in 25-80185-sgj11 must not make an 'expected' card."""
    from pipeline.bankruptcy_match import sale_cards, case_closed
    assert case_closed("txnb", "25-80185-sgj11") and not case_closed("txnb", "25-80186-sgj11")
    case = {"court": "txnb", "case": "25-80185-sgj11", "debtor": "Genesis Healthcare, Inc.", "link": "https://x",
            "scope": {"ccns": [], "why": [], "check": None}, "events": ["2026-12-17 Motion to Sell"],
            "sale": True, "petition": False}
    assert sale_cards([case], None, lambda u: False) == []


def test_no_undefined_names_in_pipeline_code():
    """2026-12-18: same_sale.merge called merge_facility_names without
    importing it (6dde709); the news run died after storing 12 cards."""
    import subprocess, sys
    pf = __import__("importlib").util.find_spec("pyflakes")
    if pf is None:
        import pytest; pytest.skip("pyflakes not installed")
    out = subprocess.run([sys.executable, "-m", "pyflakes", "main.py", "pipeline", "scraper", "scripts", "evals"],
                         capture_output=True, text=True).stdout
    assert [l for l in out.splitlines() if "undefined name" in l] == []


def test_hud_loans_parse_match_and_attach():
    """2026-12-18: HUD Section 232 loans: keep 232 rows, match a home only on a
    clear name + city win, attach the first loan near the sale to its card."""
    from datetime import date, datetime
    from scraper.hud_loans import parse_rows, best_match, attach_loans
    hdr = ("HUD PROJECT NUMBER", "PROPERTY NAME", "PROPERTY CITY", "PROPERTY STATE", "PROPERTY ZIP", "UNITS",
           "INITIAL ENDORSEMENT DATE", "FINAL ENDORSEMENT DATE", "ORIGINAL MORTGAGE AMOUNT", "HOLDER NAME",
           "SERVICER NAME", "SECTION OF ACT CODE", "SOA CATEGORY/SUB CATEGORY")
    rows = [("FHA_BF90_RM_A", " 3"), hdr,
            ("04422149", "MEDILODGE OF HOWELL", "HOWELL", "MI", "48843", "120", datetime(2026, 11, 24), None, 33490300.0,
             "GREYSTONE FUNDING COMPANY LLC", None, "RNQ", "232/ 223(f)/Pur/Refin/ Nursing Hms"),
            ("1", "SOME APARTMENTS", "HOWELL", "MI", "", "80", datetime(2026, 1, 1), None, 1.0, "X", None, "x", "207/ 223(F) PUR/ REFIN HSG.")]
    loans = parse_rows(rows)
    assert [l["project_number"] for l in loans] == ["04422149"] and loans[0]["initial_endorsement"] == date(2026, 11, 24)
    homes = [("235331", "MEDILODGE OF HOWELL"), ("235999", "HOWELL CARE CENTER")]
    assert best_match("MEDILODGE OF HOWELL", homes)[0] == "235331"
    assert best_match("GILLETE NURSING HOME", [("1", "GILLETTE NURSING HOME")])[0] == "1"   # HUD typos
    # two homes too close to tell apart -> no match
    assert best_match("PINES", [("1", "THE PINES"), ("2", "PINES NURSING HOME")])[0] is None
    # a home named after its town is no match for another business in that town
    assert best_match("BEVERLY HILLS CARMEL RET HOTEL", [("1", "BEVERLY HILLS REHABILITATION CENTRE")], "BEVERLY HILLS")[0] is None
    assert best_match("MEADOWBROOK MANOR BOLINGBROOK", [("1", "MEADOWBROOK MANOR")], "BOLINGBROOK")[0] == "1"
    assert best_match("EXTENDICARE16-ARBORS WEST", [("1", "ARBORS WEST")], "WEST JEFFERSON")[0] == "1"

    class Cur:
        def execute(self, sql, args=None): pass
        def fetchall(self): return [("235331", "04422149", date(2026, 11, 24), 33490300, "GREYSTONE", "MEDILODGE OF HOWELL"),
                                    ("235331", "04400001", date(2019, 1, 1), 5000000, "OLD", "MEDILODGE OF HOWELL")]
    deals = [{"deal_type": "ownership_change", "ccns": ["235331"], "acquisition_date": "2026-03-01"},
             {"deal_type": "refinancing", "ccns": ["235331"], "acquisition_date": "2026-03-01"},
             {"deal_type": "ownership_change", "ccns": ["235331"], "acquisition_date": "2010-03-01"}]
    assert attach_loans(deals, Cur()) == 1
    assert deals[0]["hud_loan"]["amount_m"] == 33.49 and deals[0]["hud_loan"]["lender"] == "GREYSTONE"
    assert "hud_loan" not in deals[1] and "hud_loan" not in deals[2]


def test_warn_notices_normalize_filter_and_match():
    """2026-12-18: WARN watch list: care employers only, homes tied by city +
    name, no subset match without a city (Newport Healthcare 'Valley Vista',
    a behavioral health site, is not Valley Vista Post Acute)."""
    from datetime import date
    from scraper.warn_notices import normalize, is_care, match_home
    n = normalize({"Company": "Optalis Professional Services LLC dba Pickaway Manor", "Date Received": "4/29/2026",
                   "City/County": "Circleville/Pickaway", "Potential Number Affected": "122"})
    assert n["notice_date"] == date(2026, 4, 29) and "Pickaway Manor" in n["company"]
    assert is_care("Pickaway Manor Care Center") and is_care("San Vincente de Paul Skilled Nursing and Rehabilitation Center")
    assert not is_care("Crothall Healthcare-Houston") and not is_care("PetVet Care Centers")
    homes = [("365556", "PICKAWAY MANOR CARE CENTER", "CIRCLEVILLE"), ("055500", "Valley Vista Post Acute", "ESCONDIDO")]
    assert match_home({"company": "Optalis dba Pickaway Manor", "city": "Circleville/Pickaway"}, homes) == "365556"
    assert match_home({"company": "Monroe Operations, LLC, dba Newport Healthcare - Valley Vista", "city": ""}, homes) is None
    assert match_home({"company": "Valley Vista Post Acute", "city": ""}, homes) == "055500"
    # the address names the home when CMS spells it differently
    bronx = [("335763", "St Vincent Depaul Residence", "BRONX", "900 INTERVALE AVENUE")]
    assert match_home({"company": "San Vincente de Paul Skilled Nursing and Rehabilitation Center",
                       "city": "900 Intervale Avenue  Bronx, NY, 10459"}, bronx) == "335763"
    # same house number and "North", different street and town: no match
    visalia = [("555354", "DELTA HEALTHCARE & WELLNESS CENTER, LP", "VISALIA", "514 NORTH BRIDGE STREET")]
    assert match_home({"company": "Silverado Senior Living Managment Inc.", "city": "",
                       "text": "address: 514 North Prospect Avenue  Redondo Beach CA 90277"}, visalia) is None


def test_nppes_new_operator_npis():
    """2026-12-18: a new nursing facility NPI at an existing home's address,
    under another company's name, is a possible operator change (held card);
    the home's own name re-registering is not."""
    from datetime import date
    from scraper.nppes_npi import (street_key, same_operator, new_nursing_npis, match_homes, card,
                                   weekly_links, week_of, missed_weeks)
    from pipeline.deal_labels import status
    assert street_key("8835 Germantown Ave") == street_key("8835 GERMANTOWN AVENUE")
    assert street_key("514 North Prospect Ave") == street_key("514 PROSPECT ST")
    assert street_key("245 8th St") == street_key("245 EAST EIGHTH STREET")          # Watsontown, 2026-12-21
    assert street_key("125 School House Ln") == street_key("125 W SCHOOLHOUSE LANE")  # Maplewood
    assert street_key("125 Main St") != street_key("125 Maple St")
    assert same_operator("LITTLE RIVER NURSING & REHABILITATION INC", "LITTLE RIVER NURSING HOME")
    assert not same_operator("CLIVEDEN OPCO, LLC", "CL OPERATING, LLC")   # new opco named after the home
    assert not same_operator("YORK OPCO, LLC", None)                       # no licensee listed: keep
    base = {"Entity Type Code": "2", "Provider Enumeration Date": "12/09/2026",
            "Provider Organization Name (Legal Business Name)": "TUCKER OPCO, LLC", "Provider Other Organization Name": "",
            "Provider First Line Business Practice Location Address": "1001 Wallace St",
            "Provider Business Practice Location Address City Name": "PHILADELPHIA",
            "Provider Business Practice Location Address State Name": "PA",
            "Healthcare Provider Taxonomy Code_1": "314000000X", "NPI": "1022912947"}
    rows = [base, {**base, "NPI": "1", "Entity Type Code": "1"}, {**base, "NPI": "2", "Provider Enumeration Date": "01/05/2015"},
            {**base, "NPI": "3", "Healthcare Provider Taxonomy Code_1": "207R00000X"}]
    npis = new_nursing_npis(rows, date(2026, 12, 7))
    assert [n["npi"] for n in npis] == ["1022912947"]
    homes = [("395461", "TUCKER HOUSE NURSING AND REHABILITATION CENTER", "PA", "PHILADELPHIA", "1001 WALLACE STREET", None),
             ("395999", "OTHER HOME", "PA", "PHILADELPHIA", "77 ELM STREET", "X")]
    pairs = match_homes(npis, homes)
    assert [(n["npi"], h[0]) for n, h in pairs] == [("1022912947", "395461")]
    # two homes at one address: no guess
    assert match_homes(npis, homes + [("395462", "TUCKER ANNEX", "PA", "PHILADELPHIA", "1001 WALLACE ST", None)]) == []
    c = card(*pairs[0], (date(2026, 12, 7), date(2026, 12, 13)))
    assert c["source_type"] == "npi" and c["ccns"] == ["395461"] and c["acquiring_entity"] == "TUCKER OPCO, LLC"
    assert "not a confirmed sale" in c["raw_text"]
    html = 'href="./NPPES_Data_Dissemination_120726_121326_Weekly_V2.zip" x NPPES_Data_Dissemination_December_2026_V2.zip'
    assert weekly_links(html) == ["NPPES_Data_Dissemination_120726_121326_Weekly_V2.zip"]
    assert week_of(weekly_links(html)[0]) == (date(2026, 12, 7), date(2026, 12, 13))
    done = {"NPPES_Data_Dissemination_113026_120626_Weekly_V2.zip": {}, "NPPES_Data_Dissemination_121426_122026_Weekly_V2.zip": {}}
    assert missed_weeks(done) == ["2026-12-07..2026-12-13"]
    # one official signing several homes' new companies in a week = one card (2026-12-21)
    from scraper.nppes_npi import week_cards
    wk = (date(2026, 12, 7), date(2026, 12, 13))
    a = dict(npis[0], official="MALKY FRIEDMAN")
    b = dict(npis[0], npi="1880598788", name="CLIVEDEN OPCO, LLC", official="MALKY FRIEDMAN")
    c2 = dict(npis[0], npi="1", name="OTHER OPCO LLC", official="SOMEONE ELSE")
    hb = ("395852", "CLIVEDEN NURSING AND REHABILITATION CENTER", "PA", "PHILADELPHIA", "6400 GREENE STREET", "CL OPERATING, LLC")
    hc = ("395999", "OTHER HOME", "PA", "PHILADELPHIA", "77 ELM STREET", "X")
    cards = week_cards([(a, homes[0]), (b, hb), (c2, hc)], wk)
    assert sorted(c["facility_count"] for c in cards) == [1, 2]
    g = next(c for c in cards if c["facility_count"] == 2)
    assert set(g["ccns"]) == {"395461", "395852"} and "FRIEDMAN" not in g["raw_text"] + g["title"] + g["acquiring_entity"]
    assert g["acquiring_entity"].endswith("and 1 related company")
    s = status({"source_type": "npi", "deal_type": "ownership_change"}, None, today=date(2026, 12, 18))
    assert s["status"] == "expected" and "NPI" in s["status_detail"]


def test_obituaries_skipped_before_extraction():
    """2026-12-21: Google Alerts bring obituaries that name a nursing home;
    they are stored as skipped, never sent to Claude."""
    from main import is_obituary
    assert is_obituary({"title": "Obituary: Lawrence L. Rogers, Sr. (Porto Funeral Homes) | Milford, CT Patch",
                        "url": "https://patch.com/connecticut/milford/obituary-lawrence-l-rogers-sr-porto-funeral-homes"})
    assert is_obituary({"title": "Kari Turner | Obituaries | pinecountynews.com", "url": "https://pinecountynews.com/x"})
    assert is_obituary({"title": "Joann K. Hartley (2026) - Toledo, OH", "url": "https://www.legacy.com/us/obituaries/toledoblade/name/joann-hartley"})
    assert not is_obituary({"title": "Sale of Maple Healthcare closes", "url": "https://news.example.com/maple-sale"})
    assert not is_obituary({"title": "Nearly one-third of older adults died after unplanned intensive interventions",
                            "url": "https://www.mcknights.com/news/nearly-one-third-of-older-adults-died"})


def test_reit_report_deal_sentences():
    """2026-12-21: 10-Q sales missed by 8-Ks/news; only sentences about
    buying/selling facilities with a number in them go to Claude."""
    from scraper.reit_filings import deal_sentences
    doc = ("<p>Revenue grew.</p><p>During the three months ended September 30, 2026, we sold a portfolio "
           "of 13 SNFs with 1,750 beds located in Texas operated by HMG Healthcare, LLC.</p>"
           "<p>We may sell properties in the future.</p><p>Interest expense rose by $3 million.</p>")
    out = deal_sentences(doc)
    assert "13 SNFs with 1,750 beds" in out
    assert "may sell" not in out and "Interest" not in out
    assert deal_sentences(doc + doc).count("13 SNFs") == 1


# ── Sales with no named buyer (2026-12-24) ────────────────────

def test_sales_without_a_buyer_do_not_collide():
    # A 168-unit Indian Harbour Beach sale was dropped as a duplicate of an
    # unrelated Daytona Beach nursing home: both only had state + 1 home
    base = {"acquiring_entity": None, "states": ["FL"], "acquisition_date": None, "facility_count": 1, "deal_value_m": None}
    daytona = {**base, "rationale": "Closed sale of a 99-bed skilled nursing facility in Daytona Beach."}
    harbour = {**base, "rationale": "Sale of a 168-unit senior community in Indian Harbour Beach."}
    assert make_dedup_hash(daytona) != make_dedup_hash(harbour)
    assert make_dedup_hash(daytona) == make_dedup_hash(dict(daytona))
    # the homes count first, whatever the wording around them
    named = {**harbour, "facility_names": ["Harbour Place", "Sea View"]}
    assert make_dedup_hash(named) == make_dedup_hash({**daytona, "facility_names": ["Sea View", "HARBOUR PLACE "]})
    # then the seller, then the exact price ($18M and $23M both round to $20M)
    assert make_dedup_hash({**harbour, "seller_entity": "LTC Properties"}) == make_dedup_hash({**daytona, "seller_entity": "LTC Properties LLC"})
    assert make_dedup_hash({**base, "deal_value_m": 18}) != make_dedup_hash({**base, "deal_value_m": 23})


def test_two_unnamed_sales_in_one_article_both_stay():
    from pipeline.dedup import deduplicate_batch
    base = {"acquiring_entity": None, "states": ["OK"], "acquisition_date": None, "facility_count": 1, "deal_value_m": None}
    a, b = {**base, "rationale": "40-unit memory care in Tulsa"}, {**base, "rationale": "90-bed nursing home in Lawton"}
    assert len(deduplicate_batch([a, b, dict(a)])) == 2


# ── Code review fixes (2026-12-29) ────────────────────────────

def test_old_key_rows_still_block_repeats_of_the_same_unnamed_sale():
    import hashlib
    from datetime import date
    from unittest.mock import MagicMock
    from pipeline.dedup import is_duplicate
    deal = {"acquiring_entity": None, "states": ["OH"], "acquisition_date": "2026-11-05", "facility_count": 2,
            "deal_value_m": None, "seller_entity": "Acme Care LLC", "facility_names": []}
    old_key = hashlib.sha256("|OH|2026-11|2|".encode()).hexdigest()[:16]

    def conn(seller):
        cur = MagicMock()
        cur.description = [(c,) for c in ("id", "seller_entity", "facility_names", "states", "facility_count",
                                          "deal_value_m", "acquisition_date", "financing_amount_m", "lender", "summary")]
        cur.fetchone.return_value = None        # the new key is not stored
        cur.fetchall.side_effect = lambda: (
            [("old1", seller, [], ["OH"], 2, None, date(2026, 11, 20), None, None, "x")]
            if cur.execute.call_args[0][1] == (old_key,) else [])
        c = MagicMock()
        c.cursor.return_value.__enter__.return_value = cur
        return c

    assert is_duplicate(make_dedup_hash(deal), conn("Acme Care"), deal)
    assert not is_duplicate(make_dedup_hash(deal), conn("Someone Else"), deal)   # same old key, another sale
    named = {**deal, "acquiring_entity": "Buyer LLC"}
    assert not is_duplicate(make_dedup_hash(named), conn("Acme Care"), named)


def test_unnamed_sales_told_twice_are_listed_not_merged(monkeypatch):
    from datetime import datetime
    import pipeline.same_sale as S

    def card(i, day, **kw):
        return {"id": i, "acquiring_entity": None, "seller_entity": None, "facility_names": [], "states": ["FL"],
                "facility_count": 1, "deal_value_m": None, "acquisition_date": None, "extraction_model": "claude-x",
                "created_at": datetime(2026, 12, day), "summary": i, "source_type": "rss", "stage": "detected", **kw}
    cards = [card("a", 1), card("b", 3), card("other-count", 3, facility_count=4), card("named", 3, acquiring_entity="Buyer"),
             card("loan", 3, financing_amount_m=20.0),
             card("99-bed home", 3, states=["OH"]), card("a 168-unit community", 3, states=["OH"])]
    monkeypatch.setattr(S, "_load", lambda conn: {c["id"]: c for c in cards})
    auto, review = S.find_pairs(None)
    assert auto == [] and [(x["id"], y["id"]) for x, y, _ in review] == [("a", "b")]
    assert S.find_pairs(None, only_ids={"named"}) == ([], [])


def test_pa_owner_list_skips_footnotes_and_stray_brackets():
    from scraper.con_pa import _first_json_list
    owners = [{"name": "A LLC"}]
    assert _first_json_list('Owners [1]: [{"name": "A LLC"}]') == owners
    assert _first_json_list('[] then [{"name": "A LLC"}]') == owners
    assert _first_json_list("No owners: []") == []
    assert _first_json_list("see note [1]") is None


def test_broad_real_estate_feeds_may_be_quiet_longer():
    from pipeline.source_health import _quiet_limit
    assert _quiet_limit("https://rebusinessonline.com/category/healthcare/feed/", "rss") == 45
    assert _quiet_limit("https://skillednursingnews.com/feed/", "rss") == 14


def test_story_in_feed_and_alert_is_read_once():
    """2026-12-30: Senior Housing News dealbook came by RSS and Gmail; both copies were extracted"""
    from main import one_per_url
    arts = [{"url": "a", "title": "feed"}, {"url": "b"}, {"url": "a", "title": "alert"}]
    assert one_per_url(arts) == [{"url": "a", "title": "feed"}, {"url": "b"}]


def test_list_of_names_in_the_reasoning_is_not_the_deals():
    """2026-12-30: 'str' object has no attribute 'get'"""
    from types import SimpleNamespace as NS
    from pipeline import extractor
    def read(text, before=dict(extractor.USAGE)):
        usage = NS(input_tokens=0, output_tokens=0, cache_read_input_tokens=0, cache_creation_input_tokens=0)
        try:
            return extractor.parse_response(NS(usage=usage, stop_reason="end_turn", content=[NS(type="text", text=text)]))
        finally:
            extractor.USAGE.clear()
            extractor.USAGE.update(before)
    assert read('Companies: ["NHI", "Saber"]. Deals: [{"states": ["OH"]}]') == [{"states": ["OH"]}]
    assert read('["NHI", "Saber"]') == []
    assert read('Nothing new here. []') == []


def test_michigan_layoff_notice_with_an_unknown_field():
    """2026-12-30: warn-scraper dropped the whole state over "First layoff date\""""
    from scraper.warn_notices import mi_rows, normalize
    html = ('<div class="search-results__section-content"><h3>Example Care Center</h3><ul>'
            '<li><strong>Site address: </strong>1 Main St., Livonia, MI 48152</li>'
            '<li><strong>First layoff date:</strong>&nbsp;1/4/2027</li></ul></div>')
    rows = mi_rows([{"Path": "/x/SearchData/2026/12/16/21/46/Example", "Html": html}, {"Path": "", "Html": ""}])
    assert len(rows) == 1
    n = normalize(rows[0])
    assert n["company"] == "Example Care Center" and str(n["notice_date"]) == "2026-12-16" and "Livonia" in n["city"]


def test_consolidated_alone_does_not_name_a_home():
    """CHS Consolidated Group -> Mayfair Village, whose legal name is Consolidated Resources (2026-12-30)"""
    from scripts.enrich_ucc_facility_names import _distinct_word_match
    homes = {"OH": [("365410", "MAYFAIR VILLAGE NURSING CARE CENTER",
                     "MAYFAIR VILLAGE NURSING CARE CENTER CONSOLIDATED RESOURCES HEALTH CARE COLUMBUS", "3000 BETHEL RD")]}
    assert _distinct_word_match("CHS CONSOLIDATED GROUP, LLC", "OH", homes) is None
    assert _distinct_word_match("MAYFAIR REALTY LLC", "OH", homes)

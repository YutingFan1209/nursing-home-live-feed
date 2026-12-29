"""
Labels for the public feed: what kind of event a record is, what kind of
facility, whether the buyer is known, how sure we are it happened, and the
headline. Applied when deals.json is written (scripts/export_deals.py), like
pipeline/ucc_category.py, so nothing is stored and the rules can be retuned.

The feed is read by researchers and legislators, so the rules lean toward
saying less: a label is only applied when the source text supports it.

All text rules read the deal's summary (Claude's one-line rationale, written
from the article) and the source title, never the raw article.
"""

import re
from datetime import date, timedelta

from rapidfuzz import fuzz

from pipeline.normalizer import looks_non_us
from pipeline.ucc_category import is_person, norm
from ucc.lender_classifier import LenderCategory, classify_secured_party



def _text(d: dict) -> str:
    return " ".join(filter(None, [d.get("summary"), d.get("source_title")]))


def _day(s):
    try:
        return date.fromisoformat(str(s)[:10]) if s else None
    except ValueError:
        return None


# ── Transaction type ─────────────────────────────────────────────────────
# A lease moves operations without a sale. Only when the transaction itself
# is the lease: MI CON "NEW 36-MTH LEASE", MS CON "CHOW (Lease)", news
# "executed a new lease". "ACQ 99 BED NH BY X [10-YR LEASE]" and "acquiring
# operations through lease arrangements" are purchases and stay sales.
_LEASE_RE = re.compile(
    r"\[MI CON\] [\d-]+ NEW [^:]*LEASE"
    r"|\[MS CON\] CHOW \(Lease\)"
    r"|\b(executed|arranged|signed|entered|entered into) an? (new )?[\w -]{0,30}\blease\b"
    r"|\bnew lease (commenced|began|started|took effect)\b",
    re.I)
# A new operator taking over under the landlord's lease: PACS taking over 32
# Omega-owned Florida homes "on Omega's master lease" is not a purchase
# Saber taking over Ciena's 18 Omega-leased homes: "a lease transition ...
# an operator change, not a sale" (2026-10-21 audit)
_OPS_TRANSFER_RE = re.compile(r"\b(takeover|took over|take over|transition\w*|transfer\w*) (of |the )?operations?\b"
                              r"|\blease transition\b|\boperator (change|transition)\b", re.I)
_LEASE_WORD_RE = re.compile(r"\b(lease|leases|rent)\b", re.I)
_SALE_RE = re.compile(r"\b(acquir\w*|purchas\w*|bought|sold|sale of|ACQ)\b", re.I)

# Control passes without a sale: ArchCare going from passive to active parent
# of Eger. Not "Acquisition of Control", which is Maine's term for any sale.
_CONTROL_RE = re.compile(
    r"\bpassive parent\b|\bactive parent\b|\bno purchase price\b|\bmember substitution\b"
    # NC exemption type, filed by the home's own licensee (2026-11-25)
    r"|\bchange in (the )?indirect ownership\b"
    r"|\bwithout (a|any) (sale|purchase)\b|\b(internal|corporate) reorganization\b"
    # a new manager isn't a new owner (Trustwell "assumed management of")
    r"|\b(assumed|assumes|assuming|took over|takes over) (the )?management\b"
    # NY CON member-interest transfers (scraper/con_ny_apps.py)
    r"|\bthe operator stays the same\b"
    # CMS operational / managerial control rows (scraper/pac_owner_changes.py)
    r"|\btook operational control\b", re.I)

_ACQ_FIN_RE = re.compile(
    r"\bacquisition financing\b|\bfor the (acquisition|purchase) of\b|\bto (acquire|purchase)\b"
    r"|\bfinanc\w* the (acquisition|purchase)\b|\bbridge-to-HUD acquisition\b"
    # "an $11.4M bridge acquisition loan", "to fund the acquisition of" (news check 2026-11-17)
    r"|\bacquisition (bridge )?loan\b|\bbridge acquisition\b|\bfund\w* the (acquisition|purchase)\b", re.I)
_REFI_RE = re.compile(r"\brefinanc\w*|\bcash-out\b|\brefund(ing)?\b", re.I)


# Consumer lenders: a filing from one against a person is a personal loan,
# not nursing home financing (NY individual filings from credit unions,
# Sheffield Financial, Snap-on tool credit, a storage company; the KY trial's
# 306 were all like this). 2026-10-12.
CONSUMER_LENDER_RE = re.compile(
    r"credit union|\bF\.?C\.?U\b|federal credit|sheffield financial|republic finance|heights finance|"
    r"\bdeere\b|kubota|harley|toyota|honda|nissan|ford motor credit|\bally (bank|financial)|santander consumer|"
    r"synchrony|goodleap|sunrun|\bsolar\b|mosaic solar|rent.to.own|self.?storage|extra space storage|"
    r"snap.?on|matco|mac tools|farm credit|agricultural credit|yamaha|polaris|bmw financial|"
    r"1st franklin|world acceptance|onemain|lendmark|mariner finance|regional finance|security finance|"
    r"tower loan|cnh industrial|caterpillar financial|"
    # NY individual run 2026-10-20: solar loans, timeshares, manufactured
    # homes, farm supply, powersports, card banks
    r"cred\w* union|loanpal|capital resorts|timeshare|vacation|resorts? group|21st mortgage|origen financial|"
    r"green ?tree|freedom road|great plains acceptance|merrick bank|groffdale|growmark|"
    r"social security administration|consumer finance|"
    # audit 2026-10-21: older personal and farm-equipment lenders
    r"american general finan|springleaf|citifinancial|household finance|beneficial (finance|mortgage)|"
    r"new holland credit|avco financial|associates financial|ubs bank usa|"
    # NY run 2026-11-11: home energy finance, money transfer
    r"\bIGS USB\b|intermex", re.I)

# Audit 2026-10-21 noise: true filings that aren't nursing home deals.
# A person's filing older than NY's two-year search window, from a lender
# that doesn't finance nursing homes (M&T 2007, Banco Popular 2017). Kept:
# nursing home and private credit lenders (e.g. Capital Finance's filings
# against an Elderwood owner) and any filing CMS dates put near a sale.
PERSON_FILING_MAX_AGE = timedelta(days=730)
HOME_LENDERS = ("Healthcare RE / HUD lender", "Private credit fund")
# A syndicate's agent or a deal's nominee lends to a business the owner
# guarantees (Bank of America as administrative agent, Carillo and Friedman 2018)
_DEAL_LENDER_RE = re.compile(r"\bAS (ADMINISTRATIVE |COLLATERAL )?AGENT\b|\bNOMINEE\b|\bLENDER,? LLC\b", re.I)
# Banks that lend to NY nursing homes but sort as plain banks: 11 of 30
# hidden records in the fresh sample (2026-10-21) were their loans to owners
_HOME_BANK_RE = re.compile(
    r"\bVNB NEW YORK|VALLEY NATIONAL|PRIVATE ?BANK AND TRUST|HAPOALIM|SIGNATURE BANK|DORAL HEALTHCARE"
    r"|METROPOLITAN NATIONAL BANK|FORTRESS CREDIT", re.I)
# Florida's daily file is matched on words like "Nursing" and "Rehab": a
# filing linked to no home is kept unless it's plainly another business
# (nursing schools, home care, pharmacy, sports and physical therapy; hospice is in scope since 2026-12-03
# clinics: Premier Athletic Rehab Center, 2026-11-02) or another kind of loan
# (merchant cash advances, copiers, a person as lender)
NOT_A_HOME_RE = re.compile(
    r"school|education|home ?care|home health|pharmacy|nursing services|staffing|spinal|"
    r"pediatric|mobility|allied health|nursing on demand|\bshop\b|"
    r"athletic|physical therap|physiotherap|sports medicine", re.I)
# A nursing home deal's companion companies, filed the same day as its
# homes: the assisted or independent living side and physician, ACO and IP
# holding companies (spot check 2026-10-26: Bethel Assisted Living, Mountain
# Home AL OpCo, WSSH Physician Services MSO). Only when linked to no home.
COMPANION_ENTITY_RE = re.compile(
    r"\b(ASSISTED LIVING|INDEPENDENT LIVING|MEMORY CARE|AL (OPCO|PROPCO|OPERATIONS|TENANT)|IL OPCO"
    r"|PHYSICIAN SERVICES|MSO|ACO|IP,? (LLC|INC))\b", re.I)
SMALL_BUSINESS_LENDER_RE = re.compile(
    r"bitty advance|ace funding|dash funding|seamless funding|lcf group|funding metrics|biz capital|"
    r"olympus lending|mazel tov|alternative funding group|funding strategy partners|middesk|copiers|"
    r"targeted education finance", re.I)
# A lender with no business word in its name is a person ("DAMAS MIRIAM");
# is_person() is for debtors and passes "FORBRIGHT BANK, AS AGENT"
_BUSINESS_WORD_RE = re.compile(
    r"BANK\b|\b(BANCORP|N\.?A|LLC|L\.?L\.?C|INC|CORP\w*|CO|COMPANY|LP|L\.?P|LTD|FUND|CAPITAL|TRUST|FINANC\w*|"
    r"CREDIT|LENDING|FUNDING|AGENT|SECRETARY|DEPARTMENT|ASSOCIATION|PARTNERS|GROUP|HOLDINGS?|SERVIC\w*|"
    r"MANAGEMENT|INVESTORS?|MORTGAGE|COALITION|PLAN)\b", re.I)


# Lenders whose liens aren't facility loans, from cards Claude's check held
# and the person hid (2026-12-07/08): tax-refund (ERC) advances, a law firm
# or filing service filing "as representative" for an unnamed party, the NY
# state bond authority, a cash-advance funder, farm and construction
# equipment credit
NON_DEAL_LENDER_RE = re.compile(
    r"INNOVATION REFUNDS|\bREFUNDS?,? (LLC|INC)|LEGAL SERVICES|\bAS REPRESENTATIVE\b|\bPLLC\b|"
    r"DORMITORY AUTHORITY|STEDDY|CNH INDUSTRIAL|NEW HOLLAND", re.I)
# Not nursing homes in any state, when linked to no home (Physicians Private
# Duty Nursing, Prescribed Pediatric Extended Care; 2026-12-07)
_NOT_A_HOME_ANY_STATE_RE = re.compile(r"private duty|pediatric", re.I)


def is_personal_loan(d: dict) -> bool:
    return bool(d.get("individual_filing") and CONSUMER_LENDER_RE.search(d.get("lender") or ""))


def is_not_a_deal(d: dict, today: date = None) -> bool:
    """A UCC filing that is real but not a nursing home deal (see
    PERSON_FILING_MAX_AGE and NOT_A_HOME_RE)."""
    filed = str(d.get("acquisition_date") or "")[:10]
    if (d.get("individual_filing") and d.get("deal_type") == "financing" and filed
            and filed < ((today or date.today()) - PERSON_FILING_MAX_AGE).isoformat()
            and d.get("lender_category") not in HOME_LENDERS and not _DEAL_LENDER_RE.search(d.get("lender") or "")
            and not _HOME_BANK_RE.search(d.get("lender") or "")):
        return True
    if not d.get("ccns") and COMPANION_ENTITY_RE.search(d.get("ucc_debtor") or ""):
        return True
    if NON_DEAL_LENDER_RE.search(d.get("lender") or ""):
        return True
    if not d.get("ccns") and _NOT_A_HOME_ANY_STATE_RE.search(d.get("ucc_debtor") or ""):
        return True
    if d.get("ucc_state") == "FL" and not d.get("ccns"):
        lender = d.get("lender") or ""
        return bool(NOT_A_HOME_RE.search(d.get("ucc_debtor") or "") or SMALL_BUSINESS_LENDER_RE.search(lender)
                    or (lender and not _BUSINESS_WORD_RE.search(lender)))
    # Equipment and vendor liens (welding gear, HVAC) the classifier now knows
    return classify_secured_party(d.get("lender") or "").category == LenderCategory.EQUIPMENT_VENDOR


# Rules for UCC cards first seen from this day on (the person's choices
# 2026-12-08, forward tracking): cards already on the site aren't touched
FORWARD_RULES_FROM = date(2026, 12, 8)
STALE_FILING_AGE = timedelta(days=730)


def stays_off_site(d: dict) -> str | None:
    """Why a newly found UCC card stays in the database but off the site,
    without Claude's check (they were held and hidden every time):
    - a filing over two years old when found, linked to no home (8 of the
      21 cards the person hid 2026-12-03..08, none of the 30 released)
    - a person's filing unless CMS ties the person to a home and the lender
      lends to nursing homes (6 of 7 new person cards hidden; the 888
      older person cards stay)"""
    if d.get("source_type") != "ucc":
        return None
    seen = _day(str(d.get("created_at") or "")[:10])
    if not seen or seen < FORWARD_RULES_FROM:
        return None
    filed = _day(d.get("acquisition_date"))
    if (not d.get("ccns") and filed and seen - filed > STALE_FILING_AGE
            and d.get("deal_type") not in ("acquisition_financing", "operations_transfer")):
        return "an old filing linked to no home"
    if d.get("individual_filing"):
        lender = d.get("lender") or ""
        home_lender = (d.get("lender_category") in HOME_LENDERS or _DEAL_LENDER_RE.search(lender)
                       or _HOME_BANK_RE.search(lender))
        if not (d.get("ccns") and home_lender):
            return "a person's filing not tied to a home"
    return None


_UNSTATED_RE = re.compile(r"(does not|doesn't|did not|do not)\b[^.]{0,60}?\b(say|state|specify)|not (stated|disclosed|specified) whether", re.I)
# A sentence about a different loan ("completed alongside a separate real
# estate acquisition financing from an unnamed lender") isn't this loan's purpose
# ("following earlier CFG bridge-to-HUD acquisition financing"). Only the part
# from that point on is dropped: "a HUD refinancing loan ..., separate from a
# second loan" still says refinancing (CFG release 2026-11-20)
_OTHER_LOAN_RE = re.compile(r"\bseparate\b|\bdifferent lender\b"
                            r"|\b(following|after) (an? |the )?(earlier|prior|previous)\b", re.I)


def stated_purpose(summary: str | None) -> str:
    """The summary without sentences saying the loan's purpose isn't given
    ("The article does not say whether the loan funds an acquisition or
    refinances debt" is neither an acquisition loan nor a refinancing)."""
    return " ".join(_OTHER_LOAN_RE.split(x, 1)[0] for x in re.split(r"(?<=\.)\s", summary or "")
                    if not _UNSTATED_RE.search(x))


def is_arranger(lender: str | None, summary: str | None) -> bool:
    """The summary says the named lender arranged the loan and never that it
    lent, provided, funded or closed it: a broker, not the lender ("Cambridge
    Realty Capital arranged $21.5 million ... A regional commercial bank
    provided the first mortgage"; "BWE arranged financing"). 2026-11-17."""
    if not lender or not summary:
        return False
    name = re.escape(re.split(r"\s+", lender.strip())[0])
    arranged = re.search(rf"\b{name}\b[^.]{{0,60}}?\barrang", summary, re.I)
    lent = re.search(rf"\b{name}\b[^.]{{0,60}}?\b(provid|originat|lent\b|lend|fund|closed|issued|made)", summary, re.I)
    if not arranged or lent:
        return False
    # HUD lenders say they "arranged" the HUD loans they originate (Berkadia's
    # $39M): only a broker when someone else is named as providing the loan
    someone_else = re.search(r"\b(provided|originated|lent|funded)\b", summary, re.I)
    return bool(someone_else) or not re.search(r"\bHUD\b", summary)


def transaction_type(d: dict) -> str:
    """deal_type with leases, control changes and news financing subtypes
    split out. UCC types come from pipeline/ucc_category.py and pass through,
    except a person's loan from a consumer lender, which is a non-deal lien."""
    if d.get("id") in DEAL_TYPE_OVERRIDES:
        return DEAL_TYPE_OVERRIDES[d["id"]]
    dt = d.get("deal_type") or "ownership_change"
    if d.get("source_type") == "ucc":
        return "non_deal_lien" if is_personal_loan(d) or is_not_a_deal(d) else dt
    text = _text(d)
    if dt == "ownership_change":
        # News: the card's own summary only. A roundup's headline covers other
        # deals ("Dealbook: ... SRI Assumes Management", 2026-11-25 Timberdale)
        ctl = (d.get("summary") or "") if d.get("source_type") in ("rss", "edgar") else text
        if _CONTROL_RE.search(ctl) and not d.get("deal_value_m"):
            return "control_change"
        if _LEASE_RE.search(text) and not (d.get("source_type") in ("rss", "edgar") and _SALE_RE.search(d.get("summary") or "")):
            return "lease"
        summary = d.get("summary") or ""
        if (d.get("source_type") in ("rss", "edgar") and _OPS_TRANSFER_RE.search(summary)
                and _LEASE_WORD_RE.search(summary) and not _SALE_RE.search(summary)):
            return "lease"
        return dt
    if dt in ("financing", "refinancing", "acquisition_financing"):
        summary = stated_purpose(d.get("summary"))
        # "for the acquisition of" wins over "refinancing" in the same line
        if _ACQ_FIN_RE.search(summary):
            return "acquisition_financing"
        if _REFI_RE.search(summary):
            return "refinancing"
        return "financing"
    return dt


# ── Facility type ────────────────────────────────────────────────────────
_SNF_RE = re.compile(
    r"skilled nursing|\bSNFs?\b|nursing (home|facilit|center|centre|cent|and rehab|& rehab)"
    r"|post-acute|long-term care|\bRHCF\b|rehabilitation (center|centre|and nursing|& nursing)"
    r"|health (care|and rehabilitation) center|\bcare center\b|convalescent|nursing\b", re.I)
# Assisted living and memory care are in scope alongside nursing homes
# (user decision 2026-11-12); independent living and other senior housing
# are not
_AL_RE = re.compile(
    r"assisted living|memory care|\bALFs?\b|personal care home|supportive living|residential care"
    # AL / memory care operators (pipeline/al_mc_scope.AL_MC_ONLY_OPERATORS)
    r"|Sunrise Senior Living|Benchmark Senior Living|Avanti Senior Living", re.I)
_SENIOR_RE = re.compile(
    r"independent living|senior living|senior housing|seniors housing"
    r"|\bCCRC\b|continuing care retirement|life plan|retirement communit|\bunits?\b", re.I)
_HOSPITAL_RE = re.compile(r"\bhospital\b|\bmedical center\b", re.I)
# Hospice and inpatient rehab hospitals are in scope since 2026-11-23 (first
# version; outpatient therapy was a question for the reviewer)
_HOSPICE_RE = re.compile(r"\bhospices?\b", re.I)
_REHAB_RE = re.compile(r"inpatient rehab|\bIRFs?\b|rehab(ilitation)? hospital", re.I)
# Home health and outpatient therapy clinics are in scope since 2026-12-03
# (reviewer); news is read for them since 2026-12-10. Only when the text names
# no nursing home / AL, whose "skilled nursing" words would otherwise win
_HOME_HEALTH_RE = re.compile(r"home health|home healthcare|home care agenc|\bHHAs?\b|home-based skilled", re.I)
_OUTPATIENT_RE = re.compile(r"outpatient (rehab|physical|therap|occupational)|physical therapy|occupational therapy"
                            r"|speech therapy|therapy clinic|\bPT clinics?\b|physical therapist", re.I)
_FACILITY_WORDS_RE = re.compile(r"nursing (home|facilit)|skilled nursing (facilit|center)|\bSNFs?\b|assisted living"
                                r"|memory care|\bCCRC\b|senior living", re.I)
_AL_ONLY_FILING_RE = re.compile(r"assisted living|memory care|\bSCALF\b|\bALF\b|specialty care", re.I)
# State filing sources that keep AL / memory care beside nursing homes, with
# the words each state's filings use for it (NC licenses AL as adult care
# homes, "rest home" the older name; its filter only lets these through
# when they aren't a licensed nursing home)
_AL_FILING_SOURCES = {
    "[AL CON]": _AL_ONLY_FILING_RE,
    "[NC CON]": re.compile(r"assisted living|memory care|adult care|rest home|senior living", re.I),
    "[MS CON]": re.compile(r"personal care home|assisted living", re.I),
    "[TN CHOW]": re.compile(r"assisted care living|assisted living", re.I),
}
# CMS owner-file sources that are hospice / rehab by construction
# (scraper/pac_owner_changes.MODEL_FACILITY_TYPE)
_MODEL_FACILITY_TYPE = {"cms_hospice_owner_change": "hospice", "cms_rehab_owner_change": "rehab",
                        "cms_rehab_unit_owner_change": "rehab", "cms_home_health_owner_change": "home_health",
                        "con_hospice_licence": "hospice", "con_al_licence": "assisted_living",
                        "con_home_health_licence": "home_health", "con_outpatient_licence": "outpatient_rehab"}

# home_health joins hospice and outpatient_rehab (therapy clinic chains) is its
# own type, apart from inpatient "rehab" (reviewer, 2026-12-03). outpatient_rehab
# has no source yet: the type and filter exist, records come later.
# LTACHs (long-term acute care hospitals) are intentionally out, no type,
# pending a decision (reviewer, 2026-12-03).
FACILITY_TYPES = ("skilled_nursing", "assisted_living", "hospice", "home_health", "rehab", "outpatient_rehab",
                  "senior_living", "hospital", "non_us", "unknown")
# What the site shows; the rest is left out of the export
SITE_FACILITY_TYPES = ("skilled_nursing", "assisted_living", "hospice", "home_health", "rehab", "outpatient_rehab")
PAC_FACILITY_TYPES = ("hospice", "home_health", "rehab", "outpatient_rehab")

# News that says only "senior living" / "seniors housing" about operators or
# homes that are assisted living / memory care (hand review 2026-11-12, from
# the operator's known focus or the article's own details)
FACILITY_TYPE_OVERRIDES = {
    "ccead255-563a-4126-b293-f19ed3d45035": "assisted_living",  # Clarion Partners, Mandarin Grove (FL) + Traditions of Smyrna (TN): FL licenses the first as AL, listings show AL / memory care at the second (2026-12-29)
    "630d6fd6-c5ec-44ac-8e13-6e8abec96110": "assisted_living",  # Murray Drive ALF OpCo LLC (NM UCC, Capital Funding): ALF by its name (judge, person 2026-12-07)
    "3ad8210a-aa3b-4f28-b78e-2287d31010d1": "assisted_living",  # Fleming Farms (AL SHPDA CO2027-005): SCALF memory care (judge 2026-12-03)
    "f15adfa8-b7e8-4cb6-8ae0-79a47748f7b6": "home_health",  # Choice Arkansas Home Health (AR UCC, Oxford Finance); paired with its hospice card 6c41fb05 (person 2026-12-04)
    "9bb3c08f-c189-4ae9-8ec0-c5c0754ac7d2": "skilled_nursing",  # Summit Healthcare REIT 8-K: the person confirmed nursing homes (2026-11-30)
    "0fc4c0a7-73db-4a21-aea7-f07c0fd542c4": "assisted_living",  # Agemark, River's Edge (CA): AL/MC operator
    "6966c1a2-180e-4a0c-9d02-6dcee4aee375": "assisted_living",  # Kaplan, Cottages of Perry Hall (MD): AL/MC
    "62c65322-678c-4232-b08e-a306d4c37a17": "assisted_living",  # Brookdale buying 30 leased communities: mainly AL/MC
    "8de7de7d-e6e7-47c7-b15f-1aacf66f6c7a": "assisted_living",  # KindCare, Stonehenge (GA): AL/MC operator
    "d4b10d9a-b072-4dcb-894a-e74f129862dc": "assisted_living",  # Sonida, 7 communities: mainly AL/MC
    "e1066357-6030-455b-89bf-b07ea86c4da1": "assisted_living",  # Cavalier, Riverchase (AL): AL/MC operator
    "6bb93ac0-c7e5-464b-9235-f2ad0e68bd79": "assisted_living",  # western NY portfolio, 298 *licensed* beds (adult homes/ALRs)
    # LTC SHOP buys run by AL/MC operators
    "c00e1a0e-8220-42e4-ba8c-478d22249a36": "assisted_living",  # Residences at Wellpoint (AL), Charter
    "c6a6b844-151c-495c-a8e9-1de0f2c1431f": "assisted_living",  # Phoenix, MorningStar
    "950716c0-d366-4c4e-9df9-d44a3273bea4": "assisted_living",  # Freeburg IL, Arrow
    "c25314db-de2d-4106-bfff-034bea48a01a": "assisted_living",  # MN x4, Lifespark
    "b318f2c4-2cec-4e83-88d1-c16a5b2eb1d9": "assisted_living",  # GA x3, Arbor Company
    "1f79ed56-37eb-4f5b-a49f-3dc74a7a745e": "assisted_living",  # Stevens Point WI, Health Dimensions
    "10d9acc7-dcd7-4d4e-9f40-c4e091d929a0": "assisted_living",  # MN x2, Lifespark
    "61a61202-16ec-4c20-b5fd-c522b2c5cbc0": "assisted_living",  # CO/NM, MorningStar
    "07982910-ee4c-4cc0-9ba8-c3bb6788df10": "assisted_living",  # Land O'Lakes FL, Charter
    "483f0bdf-f365-4072-8b30-4092f64ac9b8": "assisted_living",  # VA/MD, IntegraCare
    "b76eba27-05f3-406e-99c2-7df5eb577010": "assisted_living",  # Owens Cross Roads AL, Charter
    # the source doesn't say what kind of home it is: kept off the site (hand review 2026-11-17)
    "aadc71e0-4dfa-4609-a666-d6001055b34c": "unknown",  # Welltower $49M "120-unit" in Broward FL
    "b48265b8-8a17-46af-a4dc-2dcf98f0116d": "assisted_living",  # LTC: the 17 are the senior housing homes, not the 3 SNFs
    "1125399b-531a-482f-ba16-b6823ac5646a": "assisted_living",  # SNN/SHN backfill, checker fix approved by the person 2026-11-30
    "5e26c503-a11e-4d6d-8e59-061117833499": "assisted_living",  # SNN/SHN backfill, checker fix approved by the person 2026-11-30
    "1f0fcf6d-8094-4da9-8b5c-2e7913ad2a96": "assisted_living",  # SNN/SHN backfill, checker fix approved by the person 2026-11-30
    "ecee08b2-0d9c-44a5-b0db-a8dc951f5895": "assisted_living",  # SNN/SHN backfill, checker fix approved by the person 2026-11-30
    "25829e15-f268-48d6-a38b-eb84d929b737": "assisted_living",  # SNN/SHN backfill, checker fix approved by the person 2026-11-30
    "5826eb20-2c5f-404a-9b0c-5ea4c82ecac0": "assisted_living",  # SNN/SHN backfill, checker fix approved by the person 2026-11-30
    "b134916a-3575-4864-ae09-21c680244c3c": "assisted_living",  # SNN/SHN backfill, checker fix approved by the person 2026-11-30
    "107ec775-c2bf-4265-a3bd-3e5753ff83d0": "assisted_living",  # SNN/SHN backfill, checker fix approved by the person 2026-11-30
    "471a4641-e5e7-416a-867b-02b974d61f13": "assisted_living",  # SNN/SHN backfill, checker fix approved by the person 2026-11-30
    "405fadd7-1271-4cac-ba82-6171f3e8f2eb": "assisted_living",  # SNN/SHN backfill, checker fix approved by the person 2026-11-30
}

# Audit sample of 2026-11-17, verdicts confirmed by hand review: what the
# source supports where the text rules read it wrongly
DEAL_TYPE_OVERRIDES = {
    "5c7e056e-b3b1-4476-9e56-afc5131c5502": "lease",                  # MI LOI Commons Farmington Hills: "[29-YR LEASE]" (judge 2026-12-10, person asked 12-11)
    "04d3a448-7bc1-4a1e-bff2-e5b153e1fcec": "ownership_change",       # MI LOI West Bloomfield: a change of owner, not a lease (audit 2026-12-08, person agreed 12-10)
    "3f90e5d9-3e16-48cc-8218-486045cc02c9": "refinancing",            # PA UCC Statesman / CIBC 2022: no sale near the filing (audit 2026-12-08, person agreed 12-10)
    "c352af6e-9f4a-4988-8c7e-6f29e581a507": "lease",                  # AL SHPDA Bridgewood Gardens: new operating lease replacing Welltower Pegasus, no assets bought (person 2026-12-07)
    "cc662a67-b9e6-4b76-9165-f0330019dea2": "financing",              # Betsy Ross Operations NY UCC: purpose not stated, no recent CMS change (person 2026-12-07)
    "93c0f41a-86eb-40ea-bd31-e461dccb324c": "ownership_change",       # WA CN: LLC membership interest sold to Heart to Heart Hospice (2026-11-30)
    "3695f66a-e176-4d49-b095-29520ed86b9a": "financing",              # MA $11M CIBC: purpose not stated
    "d59ee023-f879-48d9-bf66-cf3d733fe3ad": "financing",              # $180M BHI: purpose not stated
    "e1831ae2-f8ae-46fc-99cf-c05d8414967a": "acquisition_financing",  # bridge loans fund 4 IN purchases (+3 VA refi)
    "84ec4898-8d71-4c1d-a21c-4eed8506708e": "operations_transfer",    # Discovery bought management contracts, not homes
    "ea24c91c-dd24-4628-acbd-303cb72d961b": "ownership_change",       # Southern Bloom: a plain sale
    "9c47c487-3247-4789-81bd-11cd4a741484": "financing",              # UCC a year before the debtor's CHOW
    "d2053216-6f56-4c90-ac47-2f4bddde4459": "financing",              # UCC six years after the only CHOW
    "e2ee505d-2f27-42ca-a678-78ec6ce8b7e5": "non_deal_lien",          # CareOne Pharmacy: a vendor's lien
    "c6b58586-af38-4206-8982-573117886cf2": "non_deal_lien",          # OHI (Omega) landlord lien on its tenant
    # news check of 2026-11-17, hand-reviewed
    "1e72bb02-f8dc-4007-8e48-8e566a3932a7": "acquisition_financing",  # Dwight "$11.4MM Bridge Acquisition"
    "5e917e44-c2fd-46b8-8476-ba247ba83111": "acquisition_financing",  # $160M bridge funds the purchase
    "312a521c-659a-4545-9ebd-9ce69988d1b6": "financing",              # $2M ABL is working capital
    "6de5a0cd-64b0-482f-baa6-859174b60c7d": "financing",              # purpose not stated
    "335c39ed-29f6-4e7d-a407-a9aff831b0a9": "operations_transfer",    # Vierra took over operations, no sale
    # news approval 2026-11-23, person agreed
    "99e9a2ef-909c-45d7-905f-64ab0daff2de": "financing",              # Centennial $51.2M construction loan, Terraces of Hialeah
    "488a329e-5bbc-4931-90dc-5fce4703dfa1": "ownership_change",       # Hidden Springs VA sold to Logos/Viva
    "c992ac25-b446-4dd6-984b-2f25c5b6fd71": "ownership_change",       # San Antonio AL/MC sold to a local owner-operator
    "f2ae1b2c-5b15-417d-afe9-00b206aaa00a": "non_deal_lien",          # NY: Woodycrest Propco (the home's landlord) lien on its operator
    "21bd77f9-ae69-42ae-b88c-f01edc7d363e": "non_deal_lien",          # NY: Martine Center, secured party 12 Tibbits SNF Realty is the landlord (judge, person 2026-12-10)
    # AL SHPDA notices re-read 2026-11-25, checker's verdicts confirmed by hand
    "df5ed740-3e0e-40d9-b906-d8056d5f0381": "operations_transfer",    # Autumn Cove MC: new operator, $0, owner keeps the property
    "f611d281-d348-42a7-b0f3-ec86c324cf60": "control_change",         # Legacy Hospice of the East: merger at the indirect parent
    "93c0f41a-86eb-40ea-bd31-e461dccb324c": "control_change",         # WA: Heart'n Soul's LLC membership interest to Heart to Heart Hospice
    # Hospice News backfill 2026-11-30, person agreed: no new majority owner / nonprofit affiliations
    "6215f55e-754e-4291-baf9-9418a48b9cb7": "control_change",         # Humana sells its 40% Gentiva stake (CD&R keeps the majority)
    "c66e69f7-4351-45b2-ae62-fb4febacc742": "control_change",         # Compassus-Providence 50/50 JV, Oregon
    "6005a06c-a74c-4d7a-9224-31d023096d32": "control_change",         # Empath becomes Trustbridge's parent, "rather than a conventional sale"
    "fe72eac1-22dc-4960-a3a0-9a636e520510": "control_change",         # Sangre de Cristo / HomeCare & Hospice of the Valley affiliation
    "aa0bc5e3-eb61-49bd-be9c-c2db2c5bd0d1": "control_change",         # Chapters Health / Housecall Providers affiliation
    "51db32f0-027a-48e4-ac6b-3b6a84dbbf5e": "control_change",         # Center for Hospice Care / VNA Hospice NWI affiliation
    "c8b8b7d2-9817-4b9e-a7d3-18426dfb713d": "control_change",         # Inspire / Cadre Hospice affiliation, December 2025
    "fc274642-a572-4181-92d0-485d4bd44c46": "financing",  # SNN/SHN backfill, checker fix approved by the person 2026-11-30
    "955096fd-d957-4e52-bba5-073b59049d1c": "control_change",  # SNN/SHN backfill, checker fix approved by the person 2026-11-30
    "d5cf04e4-b62d-420c-b547-2680436ab4e7": "lease",  # SNN/SHN backfill, checker fix approved by the person 2026-11-30
    "471a4641-e5e7-416a-867b-02b974d61f13": "refinancing",  # SNN/SHN backfill, checker fix approved by the person 2026-11-30
    "5fd09c13-3455-4366-917c-8f65fc3cce86": "financing",  # SNN/SHN backfill, checker fix approved by the person 2026-11-30
    "a28b37c4-277f-4167-b956-fbb36bc7dd74": "acquisition_financing",  # SNN/SHN backfill, checker fix approved by the person 2026-11-30
}
# CCNs the exact-name match got wrong: same name, different home
WRONG_CCNS = {
    "57b4ab04-0e16-41ff-a293-dcf314830ebe": {"055353", "055459"},  # Covenant's Shoreline (Oxnard) and Buena Vista (Santa Barbara), not Long Beach / Anaheim
    "d5a7a72b-2b2f-4ae8-b715-55e46067b871": {"495213"},  # Bayside in Virginia Beach VA; the article's is in OH
    "24798d77-9292-4998-8f94-c0b62d50537a": {"225489", "225558"},  # Globe: Vantage's 9 MA homes unnamed; owner-name match only
}
# A likely buyer / seller the source doesn't name, found by a person or by us
# in another record (person's design 2026-11-25): shown on the card as
# "possibly <name>" under the missing name and in Details tagged Inferred,
# with the evidence; never filled into buyer / seller. Only used while the
# card has no named party on that side.
POSSIBLE_PARTIES = {
    "c992ac25-b446-4dd6-984b-2f25c5b6fd71": {"buyer": {
        "name": "Gemstone Senior Living",
        "evidence": "San Antonio company; new Texas licence 10/30/2026 at 9505 Fredericksburg Rd "
                    "(former Brookdale, 95 beds with memory care), three weeks before the report.",
        "source_label": "Texas HHSC assisted living directory",
        "source_url": "https://www.hhs.texas.gov/providers/long-term-care-providers/assisted-living-facilities-alf"}},
}
# The group behind an operator LLC that CMS doesn't list yet (a new buyer),
# traced by hand (user rule 2026-12-02: know who's behind every name):
# the LLC's NPI record names a signer whose phone is also on sister homes'
# NPI records, and CMS lists those homes under one chain. Keyed by
# entity_key of the LLC; groups only, never a person's name. Used only when
# CMS's own chain data has nothing for the name.
# Traced 2026-12-02: 1,128 untraced buyers by name, 530 by the home's address;
# kept when the group covers >=2 sister homes and >=3x any other group (99 buyers).
TRACED_GROUPS = {
    "REXMANDARINSHOPCO": {"group": "CLARION PARTNERS", "evidence": "Senior Housing News 2026-12-04: Clarion Partners acquired Mandarin Grove (Jacksonville) and Traditions of Smyrna, operated by Vitality Senior Living; Florida's assisted living list names the same home and manager. Checked by hand, person approved 2026-12-29."},  # REX Mandarin SH OpCo LLC (FL)
    "SSLEEICOMMUNITYHC": {"group": "PACS GROUP", "evidence": "scripts/trace_buyers.py 2026-12-23 (npi_phone): npi_phone: NPI 1164331476 shares phone with 7 traced buyer(s). Checked by hand, person approved 2026-12-23."},  # SS LEE I COMMUNITY HC, LLC (FL)
    "GREENVILLEOPERATIONSRI": {"group": "ADVINIACARE", "evidence": "scripts/trace_buyers.py 2026-12-23 (npi_phone): npi_phone: NPI 1942082300 shares phone with 2 traced buyer(s). Checked by hand, person approved 2026-12-23."},  # Greenville Operations RI, LLC (RI)
    "SANFORD": {"group": "GOOD SAMARITAN SOCIETY", "evidence": "scripts/trace_buyers.py 2026-12-23 (cms_by_name): cms_by_name: buyer owns 85 other homes in this chain. Checked by hand, person approved 2026-12-23."},  # SANFORD (NE)
    "CHARLOTTEGLENHEALTHCARE": {"group": "THE ENSIGN GROUP", "evidence": "scripts/trace_buyers.py 2026-12-23 (npi_phone): npi_phone: NPI 1437085263 shares phone with 35 traced buyer(s). Checked by hand, person approved 2026-12-23."},  # CHARLOTTE GLEN HEALTHCARE, INC. (FL)
    "REELFOOTHEALTHCAREANDREHAB": {"group": "PRESTIGE HEALTHCARE ADMINISTRATIVE SERVICES", "evidence": "scripts/trace_buyers.py 2026-12-23 (npi_phone): npi_phone: NPI 1235008418 shares phone with 1 traced buyer(s). Checked by hand, person approved 2026-12-23."},  # REELFOOT HEALTHCARE AND REHAB LLC (TN)
    "SELECTHEALTHCARE": {"group": "RELIABLE HEALTH CARE MANAGEMENT", "evidence": "scripts/trace_buyers.py 2026-12-23 (cms_by_name+cms_co_owner): cms_co_owner: 2 other homes of new owner(s) SELECT HEALTH CARE INC | cms_by_name: buyer owns 2 other homes in this chain. Checked by hand, person approved 2026-12-23."},  # SELECT HEALTH CARE INC (GA)
    "BAKOPCOHOLDINGS": {"group": "BAO OPCO HOLDINGS", "evidence": "scripts/trace_buyers.py 2026-12-23 (cms_co_owner): cms_co_owner: 5 other homes of new owner(s) AGTL HOLDINGS, LLC, BAK OPCO HOLDINGS LLC. Checked by hand, person approved 2026-12-23."},  # BAK OPCO HOLDINGS LLC (KY)
    "PROVIDENCERIPROPERTYHOLDINGSANDPAWTUCKETRIPROPERTYHOLDINGS": {"group": "ADVINIACARE", "evidence": "scripts/trace_buyers.py 2026-12-23 (cms_co_owner): cms_co_owner: 7 other homes of new owner(s) POINTE GROUP CARE LLC. Checked by hand, person approved 2026-12-23."},  # Providence RI Property Holdings LLC and Pawtucket RI Property Holdings LLC (RI)
    "RMCENTERPRISES": {"group": "ROCKY MOUNTAIN CARE", "evidence": "scripts/trace_buyers.py 2026-12-23 (cms_co_owner): cms_co_owner: 10 other homes of new owner(s) BALL VENTURES LLC, BV OPERATIONS LLC.. Checked by hand, person approved 2026-12-23."},  # RMC ENTERPRISES LLC (ID)
    "CRESTCRJSHOLDCO": {"group": "CREST HEALTHCARE CONSULTING", "evidence": "scripts/trace_buyers.py 2026-12-23 (cms_co_owner): cms_co_owner: 1 other homes of new owner(s) CREST CRJS HOLDCO LLC, CREST CRJS TBD HOLDCO LLC. Checked by hand, person approved 2026-12-23."},  # CREST CRJS HOLDCO LLC (IL)
    "IGNITEMEDICALRESORTTULSA": {"group": "IGNITE MEDICAL RESORTS", "evidence": "scripts/trace_buyers.py 2026-12-23 (cms_co_owner+npi_mail): cms_co_owner: 44 other homes of new owner(s) GOLD PEARL, LLC, IGNITE TULSA LLC | npi_mail: NPI 1891507620 shares mail with 2 traced buyer(s). Checked by hand, person approved 2026-12-23."},  # IGNITE MEDICAL RESORT TULSA, LLC (OK)
    "OTTERBEINHOME": {"group": "OTTERBEIN SENIORLIFE", "evidence": "scripts/trace_buyers.py 2026-12-23 (cms_by_name): cms_by_name: buyer owns 20 other homes in this chain. Checked by hand, person approved 2026-12-23."},  # OTTERBEIN HOME (OH)
    "OAKGLENHEALTHCAREANDREHABILITATIONCENTER": {"group": "PRESTIGE HEALTHCARE ADMINISTRATIVE SERVICES", "evidence": "scripts/trace_buyers.py 2026-12-23 (cms_co_owner): cms_co_owner: 6 other homes of new owner(s) AYSAN TR, OAK GLEN OPCO HOLDCO LLC. Checked by hand, person approved 2026-12-23."},  # OAK GLEN HEALTHCARE AND REHABILITATION CENTER LLC (PA)
    "37603EUCLIDAVEOHOWNER": {"group": "PACS GROUP", "evidence": "scripts/trace_buyers.py 2026-12-23 (cms_co_owner): cms_co_owner: 163 other homes of new owner(s) 37603 EUCLID AVE OH OWNER LLC, PACS GROUP, INC.. Checked by hand, person approved 2026-12-23."},  # 37603 EUCLID AVE OH OWNER LLC (OH)
    "RYZEATHOMEWOOD": {"group": "ALIYA HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-23 (cms_co_owner+npi_mail): cms_co_owner: 7 other homes of new owner(s) ALIYA OPERATIONS HOLDINGS LLC, OPTIMUMBANK | npi_mail: NPI 1538977517 shares mail with 1 traced buyer(s). Checked by hand, person approved 2026-12-23."},  # RYZE AT HOMEWOOD LLC (IL)
    "4401HAVERFORDAVENUE": {"group": "ALLAIRE HEALTH SERVICES", "evidence": "scripts/trace_buyers.py 2026-12-23 (cms_co_owner): cms_co_owner: 4 other homes of new owner(s) 4401 HAVERFORD AVE LLC, GRANDVIEW CONSULTING COMPANY INC. Checked by hand, person approved 2026-12-23."},  # 4401 Haverford Avenue LLC (PA)
    "GETTYSBURGPAOPCO": {"group": "VALLEY WEST HEALTH", "evidence": "PA DOH change-of-ownership applications (2026-12-22): the 5%+ owners are Western PA Opco Holdings II LLC, ISKEB 2024 Trust and Keystone Ventures LLC; CMS SNF All Owners file: Western PA Opco Holdings I LLC, ISKEB Western PA LLC and Keystone Ventures LLC own the 11 PA homes CMS lists under the chain Valley West Health, all named '<town> PA Opco LLC'. Traced 2026-12-23."},  # Gettysburg PA Opco LLC (traced 2026-12-23)
    "WESTSHOREPAOPCO": {"group": "VALLEY WEST HEALTH", "evidence": "PA DOH change-of-ownership applications (2026-12-22): the 5%+ owners are Western PA Opco Holdings II LLC, ISKEB 2024 Trust and Keystone Ventures LLC; CMS SNF All Owners file: Western PA Opco Holdings I LLC, ISKEB Western PA LLC and Keystone Ventures LLC own the 11 PA homes CMS lists under the chain Valley West Health, all named '<town> PA Opco LLC'. Traced 2026-12-23."},  # West Shore PA Opco LLC (traced 2026-12-23)
    "CAMPHILLPAOPCO": {"group": "VALLEY WEST HEALTH", "evidence": "PA DOH change-of-ownership applications (2026-12-22): the 5%+ owners are Western PA Opco Holdings II LLC, ISKEB 2024 Trust and Keystone Ventures LLC; CMS SNF All Owners file: Western PA Opco Holdings I LLC, ISKEB Western PA LLC and Keystone Ventures LLC own the 11 PA homes CMS lists under the chain Valley West Health, all named '<town> PA Opco LLC'. Traced 2026-12-23."},  # Camp Hill PA Opco LLC (traced 2026-12-23)
    "POTTSVILLEPAOPCO": {"group": "VALLEY WEST HEALTH", "evidence": "PA DOH change-of-ownership applications (2026-12-22): the 5%+ owners are Western PA Opco Holdings II LLC, ISKEB 2024 Trust and Keystone Ventures LLC; CMS SNF All Owners file: Western PA Opco Holdings I LLC, ISKEB Western PA LLC and Keystone Ventures LLC own the 11 PA homes CMS lists under the chain Valley West Health, all named '<town> PA Opco LLC'. Traced 2026-12-23."},  # Pottsville PA Opco LLC (traced 2026-12-23)
    "SUNBURYPAOPCO": {"group": "VALLEY WEST HEALTH", "evidence": "PA DOH change-of-ownership applications (2026-12-22): the 5%+ owners are Western PA Opco Holdings II LLC, ISKEB 2024 Trust and Keystone Ventures LLC; CMS SNF All Owners file: Western PA Opco Holdings I LLC, ISKEB Western PA LLC and Keystone Ventures LLC own the 11 PA homes CMS lists under the chain Valley West Health, all named '<town> PA Opco LLC'. Traced 2026-12-23."},  # Sunbury PA Opco LLC (traced 2026-12-23)
    "ODYSSEYHEALTHCARE": {"group": "GENTIVA", "evidence": "CMS Hospice All Owners file (2026-09-29): Odyssey Healthcare LP, LLC sits under Falcon Hospice, LP / KAH Hospice Company (CD&R Falcon Holdings 60%, Humana 40%), i.e. Gentiva."},  # ODYSSEY HEALTHCARE LP, LLC (traced 2026-12-15)
    "ACGACQUISITION": {"group": "AGAPE CARE GROUP", "evidence": "CMS Hospice All Owners file (2026-09-29): ACG Acquisition LLC sits under ACG Parent Holdings, LP, whose owners are Linden Capital Partners funds and Ridgemont's REP AGP II Holdco; Hospice News 2025-11-13: Linden bought Agape Care Group from Ridgemont."},  # ACG ACQUISITION LLC (traced 2026-12-15)
    "CUROHEALTHSERVICESHOLDINGS": {"group": "GENTIVA", "evidence": "CMS Hospice All Owners file (2026-09-29): Curo Health Services Holdings sits under Charlotte Midco / Falcon Hospice, LP / KAH Hospice Company (CD&R 60%, Humana 40%), i.e. Gentiva, since 2022."},  # CURO HEALTH SERVICES HOLDINGS, INC (traced 2026-12-15)
    "LIBERTYLONGTERMCARE": {"group": "LIBERTY HEALTHCARE GROUP", "evidence": "CMS SNF All Owners file (2026-11-12): Liberty Long Term Care LLC (Wilmington, NC) is owned 100% by Liberty Healthcare Group, LLC on 22 of its 26 homes."},  # LIBERTY LONG TERM CARE LLC (traced 2026-12-15)
    "GBHHCHOLDING": {"group": "TRADITIONS HEALTH", "evidence": "CMS Provider of Services and Hospice All Owners files: every hospice GBHHC Holding Corporation bought (2020-21) operates as Traditions Health, and CMS lists Traditions Health, LLC beside GBHHC as an owner of them (Traditions is owned by Revelstoke Capital funds)."},  # GBHHC HOLDING CORPORATION (traced 2026-12-15)
    "ZOHARHEALTHCARE": {"group": "INTREPID USA", "evidence": "CMS Provider of Services and HHA All Owners files: every hospice Zohar Healthcare LLC bought (2016-19) operates as Intrepid USA Hospice, and CMS lists Intrepid U.S.A., Inc. beside Zohar as an owner."},  # ZOHAR HEALTHCARE LLC (traced 2026-12-15)
    "TCFIIICHINVESTOR": {"group": "CHOICE HEALTH AT HOME", "evidence": "CMS Hospice and HHA All Owners files: TCFIII CH Investor LLC (a Trive Capital Fund III vehicle) owns its hospices and agencies through Choice Health at Home Holdings / Choice Health at Home, LLC (Tyler, TX)."},  # TCFIII CH INVESTOR LLC (traced 2026-12-15)
    "ERNESTHEALTH": {"group": "ONE EQUITY PARTNERS", "evidence": "CMS Hospital All Owners file (2026-09-29): One Equity Partners VII funds own Ernest Health through Epoch Parent / Epoch Acquisition; Ernest Health became indirect owner of the Reunion rehab hospitals from 2026-07-31."},  # Ernest Health (gold check, person 2026-12-15)
    "SERENESANDSHEALTHCARE": {"group": "THE ENSIGN GROUP", "evidence": "scripts/trace_buyers.py 2026-12-15 (npi_phone): NPI phone: NPI 1245150820 shares phone with 31 traced buyer(s). Checked by hand, person approved 2026-12-15."},  # Serene Sands Healthcare LLC (FL)
    "SSLEEIICOMMUNITYHC": {"group": "PACS GROUP", "evidence": "scripts/trace_buyers.py 2026-12-15 (npi_phone): NPI phone: NPI 1326957671 shares phone with 2 traced buyer(s). Checked by hand, person approved 2026-12-15."},  # SS LEE II COMMUNITY HC, LLC (FL)
    "SSSARASOTACOMMUNITYHC": {"group": "PACS GROUP", "evidence": "scripts/trace_buyers.py 2026-12-15 (npi_phone): NPI phone: NPI 1982513222 shares phone with 2 traced buyer(s). Checked by hand, person approved 2026-12-15."},  # SS SARASOTA COMMUNITY HC, LLC (FL)
    "SSPINELLASVIICOMMUNITYHC": {"group": "PACS GROUP", "evidence": "scripts/trace_buyers.py 2026-12-15 (npi_phone): NPI phone: NPI 1043129356 shares phone with 2 traced buyer(s). Checked by hand, person approved 2026-12-15."},  # SS PINELLAS VII COMMUNITY HC, LLC (FL)
    "SSOKALOOSACOMMUNITYHC": {"group": "PACS GROUP", "evidence": "scripts/trace_buyers.py 2026-12-15 (npi_phone): NPI phone: NPI 1134038458 shares phone with 2 traced buyer(s). Checked by hand, person approved 2026-12-15."},  # SS OKALOOSA COMMUNITY HC, LLC (FL)
    "SSPINELLASIICOMMUNITYHC": {"group": "PACS GROUP", "evidence": "scripts/trace_buyers.py 2026-12-15 (npi_phone): NPI phone: NPI 1326957622 shares phone with 2 traced buyer(s). Checked by hand, person approved 2026-12-15."},  # SS PINELLAS II COMMUNITY HC, LLC (FL)
    "HEALTHCAREAUTHORITYOFCITYOFHUNTSVILLE": {"group": "HUNTSVILLE HOSPITAL HEALTH SYSTEM", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name): CMS owners: buyer owns 3 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # THE HEALTH CARE AUTHORITY OF THE CITY OF HUNTSVILLE (TN)
    "WILLOWSPRINGSSNFOPERATIONS": {"group": "LYON HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (npi_phone): NPI phone: NPI 1740148915 shares phone with 1 traced buyer(s). Checked by hand, person approved 2026-12-15."},  # Willow Springs SNF Operations LLC (WA)
    "SHUKSANSNFOPERATIONS": {"group": "LYON HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (npi_phone): NPI phone: NPI 1710845987 shares phone with 1 traced buyer(s). Checked by hand, person approved 2026-12-15."},  # Shuksan SNF Operations LLC (WA)
    "GILLESPIEGROVEHEALTHCARE": {"group": "THE ENSIGN GROUP", "evidence": "scripts/trace_buyers.py 2026-12-15 (npi_phone): NPI phone: NPI 1144156985 shares phone with 31 traced buyer(s). Checked by hand, person approved 2026-12-15."},  # GILLESPIE GROVE HEALTHCARE, INC. (FL)
    "SIESTASPRINGHEALTHCARE": {"group": "THE ENSIGN GROUP", "evidence": "scripts/trace_buyers.py 2026-12-15 (npi_phone): NPI phone: NPI 1790611523 shares phone with 31 traced buyer(s). Checked by hand, person approved 2026-12-15."},  # SIESTA SPRING HEALTHCARE, INC. (FL)
    "CAROLINECREEKHEALTHCARE": {"group": "THE ENSIGN GROUP", "evidence": "scripts/trace_buyers.py 2026-12-15 (npi_phone): NPI phone: NPI 1245166099 shares phone with 31 traced buyer(s). Checked by hand, person approved 2026-12-15."},  # Caroline Creek Healthcare, Inc. (FL)
    "HERINGTONHEALTHCARECENTER": {"group": "SWEETWATER CARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (npi_phone): NPI phone: NPI 1316809528 shares phone with 1 traced buyer(s). Checked by hand, person approved 2026-12-15."},  # HERINGTON HEALTH CARE CENTER LLC (KS)
    "COLLEGEHILLHEALTHCARECENTER": {"group": "SWEETWATER CARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (npi_phone): NPI phone: NPI 1780544866 shares phone with 1 traced buyer(s). Checked by hand, person approved 2026-12-15."},  # COLLEGE HILL HEALTH CARE CENTER LLC (KS)
    "SALINAHEALTHCARECENTER": {"group": "SWEETWATER CARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (npi_phone): NPI phone: NPI 1023978103 shares phone with 1 traced buyer(s). Checked by hand, person approved 2026-12-15."},  # SALINA HEALTH CARE CENTER LLC (KS)
    "CCLIVINGHOLDING": {"group": "VI LIVING", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 5 other homes of new owner(s) CC LIVING HOLDING COMPANY LLC, CC LIVING LLC | CMS owners: buyer owns 3 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # CC LIVING HOLDING COMPANY LLC (SC)
    "AVALONHOLDCOEQUITIES": {"group": "AVALON HEALTH CARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 19 other homes of new owner(s) AVALON HEALTH CARE MANAGEMENT INC, AVALON HOLDCO EQUITIES, L.L.C. | CMS owners: buyer owns 1 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # AVALON HOLDCO EQUITIES, L.L.C. (WA)
    "IGNITEALBEMARLEPROPERTY": {"group": "ATRIUM HEALTH", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 4 other homes of new owner(s) THE CHARLOTTE-MECKLENBURG HOSPITAL AUTHO. Checked by hand, person approved 2026-12-15."},  # Ignite Albemarle Property, LLC (NC)
    "KEYSTONEHOLDINGGROUPII": {"group": "ELEVATE CARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 5 other homes of new owner(s) KEYSTONE HOLDING GROUP II LLC | CMS owners: buyer owns 5 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # KEYSTONE HOLDING GROUP II LLC (IL)
    "JOURNEYPEACHGAHOLDCO": {"group": "JOURNEY HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 70 other homes of new owner(s) 3 BEES HOLDINGS LLC, AJOJ HOLDINGS LLC | CMS owners: buyer owns 1 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # JOURNEY PEACH GA HOLDCO LLC (GA)
    "ARCHESHEALTHCARE": {"group": "OPCO SKILLED MANAGEMENT", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 75 other homes of new owner(s) 850 COUNTRY MANOR LANE MO, LLC, ARCHES HEALTHCARE LLC | CMS owners: buyer owns 2 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # ARCHES HEALTHCARE LLC (MO)
    "RI5HOLDCOOP": {"group": "ADVINIACARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name): CMS owners: buyer owns 3 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # RI 5 HOLDCO OP, LLC (RI)
    "GSEWHOLDCO": {"group": "JOURNEY HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 69 other homes of new owner(s) 3 BEES HOLDINGS LLC, AJOJ HOLDINGS LLC. Checked by hand, person approved 2026-12-15."},  # GSEW HOLDCO LLC (GA)
    "CHOUGHHOLDINGS": {"group": "SABER HEALTHCARE GROUP", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 242 other homes of new owner(s) CHOUGH HOLDINGS, LLC, OHI ASSET SABER OPCO JV, LLC. Checked by hand, person approved 2026-12-15."},  # CHOUGH HOLDINGS, LLC (VA)
    "VOLUNTEERSOFAMERICANATIONALSERVICES": {"group": "VOLUNTEERS OF AMERICA SENIOR LIVING", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 4 other homes of new owner(s) VOLUNTEERS OF AMERICA NATIONAL SERVICES | CMS owners: buyer owns 4 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # VOLUNTEERS OF AMERICA NATIONAL SERVICES (FL)
    "CEDARHAVENOPERATIONS": {"group": "AUTUMN LAKE HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 42 other homes of new owner(s) BRAND SONNENSCHINE LLP, ESRI HOLDCO LLC. Checked by hand, person approved 2026-12-15."},  # CEDAR HAVEN OPERATIONS LLC (RI)
    "SMREHAB": {"group": "AUTUMN LAKE HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 42 other homes of new owner(s) ACCORD CONSULTANTS, BRAND SONNENSCHINE LLP. Checked by hand, person approved 2026-12-15."},  # SM REHAB (MD)
    "KAYLORFROSTBURG": {"group": "AUTUMN LAKE HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 42 other homes of new owner(s) ACCORD CONSULTANTS, BRAND SONNENSCHINE LLP. Checked by hand, person approved 2026-12-15."},  # KAYLOR FROSTBURG LLC (MD)
    "2310SELDRIDGEPKWYHOLDINGS": {"group": "AVIR HEALTH GROUP", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 32 other homes of new owner(s) 2310 S ELDRIDGE PKWY HOLDINGS LLC, GRAF HOLDINGS LLC. Checked by hand, person approved 2026-12-15."},  # 2310 S ELDRIDGE PKWY HOLDINGS LLC (TX)
    "1424FALLBROOKDRHOLDINGS": {"group": "AVIR HEALTH GROUP", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 44 other homes of new owner(s) 1424 FALLBROOK DR HOLDINGS LLC, ANA TX HOLDINGS, LLC. Checked by hand, person approved 2026-12-15."},  # 1424 FALLBROOK DR HOLDINGS LLC (TX)
    "GHCHAMLINOPERATIONS": {"group": "AVIR HEALTH GROUP", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 1 other homes of new owner(s) GHC HAMLIN OPERATIONS, LLC, GHC LTC MANAGEMENT, LLC. Checked by hand, person approved 2026-12-15."},  # GHC HAMLIN OPERATIONS, LLC (TX)
    "ERWINHOLDCO": {"group": "CCH HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 21 other homes of new owner(s) 1026 ENTERPRISES II LLC, 1026 ENTERPRISES II, LLC. Checked by hand, person approved 2026-12-15."},  # ERWIN HOLDCO LLC (TN)
    "JBEASTENDINVESTMENTS": {"group": "CCH HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 2 other homes of new owner(s) CCH HEALTHCARE OH LLC | CMS owners: buyer owns 1 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # JB EAST END INVESTMENTS, LLC (OH)
    "BARNESVILLESNFHEALTHCARE": {"group": "CCH HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 2 other homes of new owner(s) CCH HEALTHCARE OH LLC. Checked by hand, person approved 2026-12-15."},  # BARNESVILLE SNF HEALTHCARE LLC (OH)
    "VOPSLSHOLDCO": {"group": "SENIOR LIFESTYLE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 9 other homes of new owner(s) ARHC TRS HOLDCO, LLC, FMR LLC | CMS owners: buyer owns 1 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # VOP SLS HOLDCO, LLC (ME)
    "VOPSONATAVEROBEACH": {"group": "SENIOR LIFESTYLE", "evidence": "scripts/trace_buyers.py 2026-12-15 (npi_phone): NPI: NPI 1780552034 shares phone with 1 traced buyer(s). Checked by hand, person approved 2026-12-15."},  # VOP SONATA VERO BEACH, LLC (FL)
    "VOPSONATABOCARATON": {"group": "SENIOR LIFESTYLE", "evidence": "scripts/trace_buyers.py 2026-12-15 (npi_phone): NPI: NPI 1871461129 shares phone with 1 traced buyer(s). Checked by hand, person approved 2026-12-15."},  # VOP SONATA BOCA RATON, LLC (FL)
    "CIENAMICHIGANOPERATIONSGROUPII": {"group": "CIENA HEALTHCARE/LAUREL HEALTH CARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 50 other homes of new owner(s) CIENA HEALTHCARE MANAGEMENT INC, CIENA MICHIGAN OPERATIONS GROUP II, LLC. Checked by hand, person approved 2026-12-15."},  # CIENA MICHIGAN OPERATIONS GROUP II, LLC (MI)
    "HAMILTONNURSING": {"group": "CIENA HEALTHCARE/LAUREL HEALTH CARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 29 other homes of new owner(s) HAMILTON OPCO LLC, LAUREL HEALTH CARE COMPANY. Checked by hand, person approved 2026-12-15."},  # HAMILTON NURSING (OH)
    "PCCHICAGOTOPCO": {"group": "COMPLETE CARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 1 other homes of new owner(s) PC CHICAGO TOPCO LLC | CMS owners: buyer owns 1 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # PC CHICAGO TOPCO LLC (IL)
    "PCWCMOPCOHOLDCO": {"group": "COMPLETE CARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 4 other homes of new owner(s) PC WCM OPCO HOLDCO LLC, PC WCM TOPCO LLC | CMS owners: buyer owns 2 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # PC WCM OPCO HOLDCO LLC (WI)
    "FORRESTOPCO": {"group": "EXCELCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 1 other homes of new owner(s) AAR OPCO HOLDINGS LLC, FORVIS MAZARS LLP. Checked by hand, person approved 2026-12-15."},  # FORREST OPCO LLC (MO)
    "ISLANDHCOPERATIONS": {"group": "EXCELCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 1 other homes of new owner(s) FORVIS MAZARS LLP, REVACH LLC. Checked by hand, person approved 2026-12-15."},  # ISLAND HC OPERATIONS LLC (MO)
    "MEMPHIS2OPCOHOLDCO": {"group": "LYON HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 6 other homes of new owner(s) BTF TN HOLDINGS LLC, JNL 2024 FAM TR | CMS owners: buyer owns 1 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # MEMPHIS 2 OPCO HOLDCO LLC (TN)
    "KY10SNFOPERATIONSHOLDINGS": {"group": "LYON HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 19 other homes of new owner(s) BTF KY HOLDINGS LLC, HVH KY 10 SNF CONSULTING LLC | CMS owners: buyer owns 3 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # KY 10 SNF OPERATIONS HOLDINGS LLC (KY)
    "LITCHFIELDOPCO": {"group": "VIVO HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 30 other homes of new owner(s) HAVENCARE MANAGEMENT LLC, JEK HOLDINGS LLC. Checked by hand, person approved 2026-12-15."},  # LITCHFIELD OPCO LLC (CT)
    "VALERIEOPCO": {"group": "VIVO HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 30 other homes of new owner(s) HAVENCARE MANAGEMENT LLC, JEK HOLDINGS LLC. Checked by hand, person approved 2026-12-15."},  # VALERIE OPCO LLC (CT)
    "PCMHOLDINGSI": {"group": "THE CARPENTER HEALTH NETWORK", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 7 other homes of new owner(s) PCM HOLDINGS I, INC, PCM INTERMEDIATE HOLDINGS LLC. Checked by hand, person approved 2026-12-15."},  # PCM HOLDINGS I, INC (LA)
    "KANNAPOLISPARENTCO": {"group": "AVARDIS HEALTH", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 111 other homes of new owner(s) CLR HOLDCO LLC, FC ENCORE KANNAPOLIS LLC. Checked by hand, person approved 2026-12-15."},  # KANNAPOLIS PARENTCO LLC (MS)
    "11565HARTSROADPARENT": {"group": "AVIATA HEALTH GROUP", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 5 other homes of new owner(s) 11565 HARTS ROAD HOLDCO LLC, 11565 HARTS ROAD PARENT LLC. Checked by hand, person approved 2026-12-15."},  # 11565 HARTS ROAD PARENT LLC (FL)
    "ETNCHOLDINGS": {"group": "BRIGHTON HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 2 other homes of new owner(s) CTNC HOLDINGS LLC, ETNC HOLDINGS LLC | CMS owners: buyer owns 1 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # ETNC HOLDINGS LLC (NC)
    "CASCADIAOREGONOPERATIONS": {"group": "CASCADIA HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 219 other homes of new owner(s) CASCADIA HC GROUP LLC, CASCADIA HEALTHCARE LLC | CMS owners: buyer owns 4 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # CASCADIA OREGON OPERATIONS LLC (OR)
    "TN3OPCOHOLDINGS": {"group": "CHAMPION CARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 2 other homes of new owner(s) 800 VOLUNTEER DRIVE TN LLC, TN3 OPCO HOLDINGS LLC | CMS owners: buyer owns 2 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # TN3 OPCO HOLDINGS LLC (TN)
    "POTTSVILLESNFOPERATIONS": {"group": "EDEN SENIOR CARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (npi_mail+npi_phone): NPI: NPI 1215761879 shares phone with 6 traced buyer(s) | NPI: NPI 1215761879 shares mail with 6 traced buyer(s). Checked by hand, person approved 2026-12-15."},  # POTTSVILLE SNF OPERATIONS, LLC (PA)
    "ELEVATIONHOLDINGSGEORGIA": {"group": "ELEVATION HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 12 other homes of new owner(s) ELEVATION HEALTHCARE LLC, ELEVATION HOLDINGS GEORGIA LLC | CMS owners: buyer owns 3 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # ELEVATION HOLDINGS GEORGIA LLC (GA)
    "LEXINGTONSNFOPERATIONS": {"group": "EMERALD HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner+npi_phone): CMS owners: 53 other homes of new owner(s) 2770 PALUMBO MASTER TENANT LLC, EMERALD HEALTHCARE LLC | NPI: NPI 1164311098 shares phone with 1 traced buyer(s). Checked by hand, person approved 2026-12-15."},  # LEXINGTON SNF OPERATIONS LLC (KY)
    "TARAGAHOLDCO": {"group": "EMPIRE CARE CENTERS", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 20 other homes of new owner(s) EMPIRE CARE CENTERS LLC, TARA GA HOLDCO LLC | CMS owners: buyer owns 1 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # TARA GA HOLDCO LLC (GA)
    "ENCOREPORTHOLDINGS": {"group": "ENCORE HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 10 other homes of new owner(s) 255 POSSUM PARK RD OWNER LLC, ASBS DE OPCO HOLDINGS LLC | CMS owners: buyer owns 1 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # ENCORE PORT HOLDINGS LLC (DE)
    "HEALTHSCHOLARSHIPS": {"group": "ETHICA HEALTH", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 68 other homes of new owner(s) CLINICAL SERVICES INC, HEALTH SCHOLARSHIPS INC | CMS owners: buyer owns 23 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # HEALTH SCHOLARSHIPS INC (GA)
    "PALMERAVENUESNFOPERATIONSHOLDINGS": {"group": "INFINITE CARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 3 other homes of new owner(s) MYITCREW INC, NATIONAL DATACARE LLC. Checked by hand, person approved 2026-12-15."},  # PALMER AVENUE SNF OPERATIONS HOLDINGS LLC (NY)
    "GREENWOODPROPCORI": {"group": "JOURNEY HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 1 other homes of new owner(s) ESRI HOLDCO LLC, GREENWOOD OPERATIONS HOLDINGS LLC. Checked by hand, person approved 2026-12-15."},  # Greenwood Propco RI LLC (RI)
    "KAPALUABEACH": {"group": "KALESTA HEALTHCARE GROUP", "evidence": "scripts/trace_buyers.py 2026-12-15 (npi_mail+npi_phone): NPI: NPI 1184413239 shares phone with 2 traced buyer(s) | NPI: NPI 1184413239 shares mail with 10 traced buyer(s). Checked by hand, person approved 2026-12-15."},  # Kapalua Beach, LLC (WA)
    "EASTCAROLINAOPERATORHOLDINGS": {"group": "LIFEWORKS REHAB", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 18 other homes of new owner(s) 2575 WEST 5TH STREET LLC, BRIDGEWATER NC HOLDINGS II LLC. Checked by hand, person approved 2026-12-15."},  # EAST CAROLINA OPERATOR HOLDINGS LLC (NC)
    "GRADUATEOPERATOR": {"group": "MARQUIS HEALTH SERVICES", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner+npi_phone): CMS owners: 152 other homes of new owner(s) GRADUATE HOLDCO LLC, MARQUIS LIMITED LLC | NPI: NPI 1245050376 shares phone with 28 traced buyer(s). Checked by hand, person approved 2026-12-15."},  # Graduate Operator (PA)
    "FOURINONEOPERATOR": {"group": "MEDILODGE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 10 other homes of new owner(s) BABAS 2013 LLC, B&Y HEALTHCARE S CORP | CMS owners: buyer owns 2 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # FOURINONE OPERATOR LLC (MI)
    "POKY5R": {"group": "PIVOTAL HEALTH CARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 38 other homes of new owner(s) PIVOTAL HEALTH CARE LLC, POKY - 5R LLC | CMS owners: buyer owns 7 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # POKY - 5R LLC (MO)
    "MIDWESTSNFHOLDINGS": {"group": "RECOVER-CARE HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 80 other homes of new owner(s) BHNV 2 LLC, BK 5 HUD FACILITIES LLC. Checked by hand, person approved 2026-12-15."},  # MIDWEST SNF HOLDINGS LLC (KS)
    "SABERPAHOLDINGS": {"group": "SABER HEALTHCARE GROUP", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 3 other homes of new owner(s) SABER PA HOLDINGS, LLC | CMS owners: buyer owns 3 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # SABER PA HOLDINGS, LLC (PA)
    "SOUTHSTONEHEALTHCARE": {"group": "THE ENSIGN GROUP", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 288 other homes of new owner(s) ENSIGN SERVICES INC, SOUTHSTONE HEALTHCARE LLC | CMS owners: buyer owns 1 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # SOUTHSTONE HEALTHCARE LLC (AL)
    "CONTINENTALMERGERSUB": {"group": "TRILOGY HEALTH SERVICES", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 362 other homes of new owner(s) CONTINENTAL MERGER SUB LLC, GAHC3 TRILOGY JV LLC | CMS owners: buyer owns 96 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # CONTINENTAL MERGER SUB LLC (OH)
    "NORTHWESTIOWAHOSPITAL": {"group": "TRINITY HEALTH", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 10 other homes of new owner(s) TRINITY CONTINUING CARE SERVICES. Checked by hand, person approved 2026-12-15."},  # NORTHWEST IOWA HOSPITAL CORPORATION (IA)
    "MELBOPCOMANAGER": {"group": "VENZA CARE MANAGEMENT", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 16 other homes of new owner(s) MELB OPCO MANAGER LLC, VERTEX FINANCIAL SERVICES LF LLC | CMS owners: buyer owns 16 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # MELB OPCO MANAGER LLC (AL)
    "OMNIAOPCOHOLDINGS": {"group": "VILLA HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_by_name+cms_co_owner): CMS owners: 20 other homes of new owner(s) OMNIA OPCO HOLDINGS LLC, TODD A STERN 2015 IRRV INS TR | CMS owners: buyer owns 15 other homes in this chain. Checked by hand, person approved 2026-12-15."},  # OMNIA OPCO HOLDINGS LLC (MI)
    "STANTHONYSENIORSERVICES": {"group": "WESTERN HOME COMMUNITIES", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 6 other homes of new owner(s) BRIGHTON CONSULTING GROUP LLC, EIDE BAILLY LLP. Checked by hand, person approved 2026-12-15."},  # ST ANTHONY SENIOR SERVICES LLC (IA)
    "COTTAGEHILLPOSTACUTE": {"group": "PRESTIGE HEALTHCARE ADMINISTRATIVE SERVICES", "evidence": "PA DOH licence application: owned by Star PA I Holdings LLC and the Gold, Silver and Copper PA Trusts; CMS lists the 6 other PA homes Star PA I Holdings owns under the Prestige Healthcare Administrative Services chain (plus 3 DE homes of its sister Star DE I Holdings)."},  # Cottage Hill Post Acute LLC (traced 2026-12-14)
    "HANOVERPOSTACUTE": {"group": "PRESTIGE HEALTHCARE ADMINISTRATIVE SERVICES", "evidence": "PA DOH licence application: owned by Star PA I Holdings LLC and the Gold, Silver and Copper PA Trusts; CMS lists the 6 other PA homes Star PA I Holdings owns under the Prestige Healthcare Administrative Services chain (plus 3 DE homes of its sister Star DE I Holdings)."},  # Hanover Post Acute LLC (traced 2026-12-14)
    "HILLSIDENORTHPOSTACUTE": {"group": "PRESTIGE HEALTHCARE ADMINISTRATIVE SERVICES", "evidence": "PA DOH licence application: owned by Star PA I Holdings LLC and the Gold, Silver and Copper PA Trusts; CMS lists the 6 other PA homes Star PA I Holdings owns under the Prestige Healthcare Administrative Services chain (plus 3 DE homes of its sister Star DE I Holdings)."},  # Hillside North Post Acute LLC (traced 2026-12-14)
    "PREMIERLIVINGANDHEALTHCARECENTER": {"group": "PRESTIGE HEALTHCARE ADMINISTRATIVE SERVICES", "evidence": "scripts/trace_buyers.py 2026-12-15 (cms_co_owner): CMS owners: 2 other homes of new owner(s) PREMIER LIVING SNF HOLDCO LLC are in the Prestige Healthcare Administrative Services chain, the same group already shown for 3 PA buyers. Checked by hand, person approved 2026-12-15."},  # Premier Living and Healthcare Center LLC (NC)
    "BLUEBONNETHEALTHCARE": {"group": "THE ENSIGN GROUP", "evidence": "scripts/trace_buyers.py 2026-12-17 (cms_by_name): CMS lists Bluebonnet Healthcare with operational/managerial control of Millbrook Healthcare and Rehabilitation Center (TX), a home in The Ensign Group chain. Checked by hand 2026-12-17 (person's auto-approve work block)."},  # BLUEBONNET HEALTHCARE, INC.
    "MORRISHEALTHMANAGEMENT": {"group": "BANECARE MANAGEMENT", "evidence": "scripts/trace_buyers.py 2026-12-17 (cms_by_name): CMS lists Morris Health Management LLC as 100% direct owner of 5 MA homes in the BaneCare Management chain (John Scott House, Bay Path at Duxbury, Craneville, Harbor House, Hancock Park). Checked by hand 2026-12-17."},  # MORRIS HEALTH MANAGEMENT LLC
    "FRISCOHOLDINGII": {"group": "HCA HEALTHCARE", "evidence": "scripts/trace_buyers.py 2026-12-17 (cms_by_name): CMS lists Frisco Holding II as a 5% or greater indirect owner of 3 homes in the HCA Healthcare chain (NC, TX), since 2006 and 2019, and of no other chain. Checked by hand, person approved 2026-12-17."},  # Frisco Holding II (CO rehab hospital)
    "SEVENSPECIES": {"group": "BRIA HEALTH SERVICES", "evidence": "scripts/trace_buyers.py 2026-12-17 (cms_by_name): CMS lists Seven Species LLC as an indirect owner of 2 IL homes in the Bria Health Services chain (Nexus at Elmwood, Bria of Godfrey). Checked by hand 2026-12-17."},  # SEVEN SPECIES LLC
    "CCRCOPCOVENTURES": {"group": "HEALTHPEAK PROPERTIES, INC.", "evidence": "scripts/trace_buyers.py 2026-12-17 (cms_co_owner + cms_by_name): CMS lists CCRC OpCo Ventures LLC and HCP MA3 GP Holding (Healthpeak, formerly HCP) as new owners of The Inn at Freedom Village (PA) from 2026-03-19; CMS's chain for the home is Healthpeak Properties. Checked by hand 2026-12-17."},  # CCRC OPCO VENTURES LLC
    "LAKECATHERINEHOLDINGS": {"group": "LINKS HEALTHCARE GROUP", "evidence": "scripts/trace_buyers.py 2026-12-17 (npi_mail): its NPI record shares a mailing address with 9 buyers already traced to Links Healthcare Group. Checked by hand 2026-12-17."},  # LAKE CATHERINE HOLDINGS LLC
    "HILLSIDESOUTHPOSTACUTE": {"group": "PRESTIGE HEALTHCARE ADMINISTRATIVE SERVICES", "evidence": "PA DOH licence application: owned by Star PA I Holdings LLC and the Gold, Silver and Copper PA Trusts; CMS lists the 6 other PA homes Star PA I Holdings owns under the Prestige Healthcare Administrative Services chain (plus 3 DE homes of its sister Star DE I Holdings)."},  # Hillside South Post Acute LLC (traced 2026-12-14)
    "LINCOLNPOSTACUTE": {"group": "PRESTIGE HEALTHCARE ADMINISTRATIVE SERVICES", "evidence": "PA DOH licence application: owned by Star PA I Holdings LLC and the Gold, Silver and Copper PA Trusts; CMS lists the 6 other PA homes Star PA I Holdings owns under the Prestige Healthcare Administrative Services chain (plus 3 DE homes of its sister Star DE I Holdings)."},  # Lincoln Post Acute LLC (traced 2026-12-14)
    "LUZERNEPOSTACUTE": {"group": "PRESTIGE HEALTHCARE ADMINISTRATIVE SERVICES", "evidence": "PA DOH licence application: owned by Star PA I Holdings LLC and the Gold, Silver and Copper PA Trusts; CMS lists the 6 other PA homes Star PA I Holdings owns under the Prestige Healthcare Administrative Services chain (plus 3 DE homes of its sister Star DE I Holdings)."},  # Luzerne Post Acute LLC (traced 2026-12-14)
    "FERNHILLPOSTACUTE": {"group": "PRESTIGE HEALTHCARE ADMINISTRATIVE SERVICES", "evidence": "PA DOH licence application: owned by Star PA I Holdings LLC and the Gold, Silver and Copper PA Trusts; CMS lists the 6 other PA homes Star PA I Holdings owns under the Prestige Healthcare Administrative Services chain (plus 3 DE homes of its sister Star DE I Holdings)."},  # Fern Hill Post Acute LLC (traced 2026-12-14)
    "MILESTONEPOSTACUTE": {"group": "PRESTIGE HEALTHCARE ADMINISTRATIVE SERVICES", "evidence": "PA DOH licence application: owned by Star PA I Holdings LLC and the Gold, Silver and Copper PA Trusts; CMS lists the 6 other PA homes Star PA I Holdings owns under the Prestige Healthcare Administrative Services chain (plus 3 DE homes of its sister Star DE I Holdings)."},  # Milestone Post Acute LLC (traced 2026-12-14)
    "RIDLEYPOSTACUTE": {"group": "PRESTIGE HEALTHCARE ADMINISTRATIVE SERVICES", "evidence": "PA DOH licence application: owned by Star PA I Holdings LLC and the Gold, Silver and Copper PA Trusts; CMS lists the 6 other PA homes Star PA I Holdings owns under the Prestige Healthcare Administrative Services chain (plus 3 DE homes of its sister Star DE I Holdings)."},  # Ridley Post Acute LLC (traced 2026-12-14)
    "136DAVISLANEOPCO": {"group": "NEW GENERATION HEALTH", "evidence": "Tennessee CHOW application (12/09/2026 agenda): the 136 Davis Lane Opco is an assignee of 101 W State Street Holdings LLC under its 2026-10-14 purchase of Genesis HealthCare operations; CMS lists NewGen companies as owners of 39 homes."},  # Cumberland Village Post Acute, La Follette TN (traced 2026-12-14)
    "215RICHARDSONWAYOPCO": {"group": "NEW GENERATION HEALTH", "evidence": "Tennessee CHOW application (12/09/2026 agenda): the 215 Richardson Way Opco is an assignee of 101 W State Street Holdings LLC under its 2026-10-14 purchase of Genesis HealthCare operations; CMS lists NewGen companies as owners of 39 homes."},  # Willow Ridge Post Acute, Maynardville TN (traced 2026-12-14)
    "NHIOPCOCLARKSVILLETN": {"group": "NATIONAL HEALTH INVESTORS", "evidence": "NPI registry: the NHI OpCo LLCs in CO and KY are signed by an executive on 615-890-9100, the number National Health Investors lists for its Murfreesboro TN headquarters; the TN CHOW application (12/09/2026 agenda) shows NHI PropCo Clarksville TN buying the building from Arcadia, leased to this OpCo under a RIDEA lease, managed by Allegro Living Management."},  # NHI OpCo Clarksville TN, LLC (traced 2026-12-14)
    "1GLENHILLRDOPCO": {"group": "AUTUMN LAKE HEALTHCARE", "evidence": "NPI registry (CT): the signer on its record also signs for 6 homes CMS lists under Autumn Lake Healthcare."},  # 1 GLEN HILL RD OPCO LLC
    "4210HICKMANRDOPCO": {"group": "SHLOMO HOFFMAN", "evidence": "NPI registry (IA): the signer on its record also signs for 7 homes CMS lists under Shlomo Hoffman."},  # 4210 Hickman Rd Opco LLC
    "ACCURAHEALTHCAREOFCARLISLE": {"group": "ACCURA HEALTHCARE", "evidence": "NPI registry (IA): the signer on its record also signs for 6 homes CMS lists under Accura Healthcare."},  # ACCURA HEALTHCARE OF CARLISLE LLC
    "ACCURAHEALTHCAREOFCRESTON": {"group": "ACCURA HEALTHCARE", "evidence": "NPI registry (IA): the signer on its record also signs for 13 homes CMS lists under Accura Healthcare."},  # ACCURA HEALTHCARE OF CRESTON LLC
    "ACCURAHEALTHCAREOFFRANKLIN": {"group": "ACCURA HEALTHCARE", "evidence": "NPI registry (NE): the signer on its record also signs for 8 homes CMS lists under Accura Healthcare."},  # ACCURA HEALTHCARE OF FRANKLIN, LLC
    "ACCURAHEALTHCAREOFFULLERTON": {"group": "ACCURA HEALTHCARE", "evidence": "NPI registry (NE): the signer on its record also signs for 8 homes CMS lists under Accura Healthcare."},  # ACCURA HEALTHCARE OF FULLERTON, LLC
    "ACCURAHEALTHCAREOFHARTINGTON": {"group": "ACCURA HEALTHCARE", "evidence": "NPI registry (NE): the signer on its record also signs for 7 homes CMS lists under Accura Healthcare."},  # ACCURA HEALTHCARE OF HARTINGTON, LLC
    "ACCURAHEALTHCAREOFMUSCATINE": {"group": "ACCURA HEALTHCARE", "evidence": "NPI registry (IA): the signer on its record also signs for 7 homes CMS lists under Accura Healthcare."},  # ACCURA HEALTHCARE OF MUSCATINE LLC
    "ACCURAHEALTHCAREOFNELIGH": {"group": "ACCURA HEALTHCARE", "evidence": "NPI registry (NE): the signer on its record also signs for 8 homes CMS lists under Accura Healthcare."},  # ACCURA HEALTHCARE OF NELIGH LLC
    "ACCURAHEALTHCAREOFNEWHAMPTON": {"group": "ACCURA HEALTHCARE", "evidence": "NPI registry (IA): the signer on its record also signs for 7 homes CMS lists under Accura Healthcare."},  # ACCURA HEALTHCARE OF NEW HAMPTON, LLC
    "ACCURAHEALTHCAREOFNORTHPLATTE": {"group": "ACCURA HEALTHCARE", "evidence": "NPI registry (NE): the signer on its record also signs for 7 homes CMS lists under Accura Healthcare."},  # ACCURA HEALTHCARE OF NORTH PLATTE LLC
    "ACCURAHEALTHCAREOFONAWA": {"group": "ACCURA HEALTHCARE", "evidence": "NPI registry (IA): the signer on its record also signs for 6 homes CMS lists under Accura Healthcare."},  # ACCURA HEALTHCARE OF ONAWA LLC
    "ACCURAHEALTHCAREOFOTTUMWA": {"group": "ACCURA HEALTHCARE", "evidence": "NPI registry (IA): the signer on its record also signs for 8 homes CMS lists under Accura Healthcare."},  # Accura Healthcare of Ottumwa LLC
    "ACCURAHEALTHCAREOFSOUTHDESMOINES": {"group": "ACCURA HEALTHCARE", "evidence": "NPI registry (IA): the signer on its record also signs for 7 homes CMS lists under Accura Healthcare."},  # Accura Healthcare of South Des Moines LLC
    "ACCURAHEALTHCAREOFTEKAMAH": {"group": "ACCURA HEALTHCARE", "evidence": "NPI registry (NE): the signer on its record also signs for 8 homes CMS lists under Accura Healthcare."},  # ACCURA HEALTHCARE OF TEKAMAH, LLC
    "ACCURAHEALTHCAREOFTOLEDO": {"group": "ACCURA HEALTHCARE", "evidence": "NPI registry (IA): the signer on its record also signs for 7 homes CMS lists under Accura Healthcare."},  # ACCURA HEALTHCARE OF TOLEDO LLC
    "ACHOPCO": {"group": "EPHRAM LAHASKY", "evidence": "NPI registry (MA): the NPI registered at the home's address after the sale (Westfield Rehabilitation And Health Center Llc) has a signer who also signs for 3 homes CMS lists under Ephram Lahasky."},  # ACH OPCO LLC
    "ACTSRETIREMENTLIFECOMMUNITIES": {"group": "ACTS RETIREMENT-LIFE COMMUNITIES", "evidence": "NPI registry (PA): the signer on its record also signs for 12 homes CMS lists under Acts Retirement-Life Communities."},  # ACTS RETIREMENT-LIFE COMMUNITIES INC
    "ARABELLAHEALTHWELLNESSOFVERNON": {"group": "ARABELLA HEALTHCARE MANAGEMENT", "evidence": "NPI registry (AL): the NPI registered at the home's address after the sale (Arabella Health & Wellness Of Vernon Opco Llc) has a signer who also signs for 10 homes CMS lists under Arabella Healthcare Management."},  # Arabella Health & Wellness of Vernon
    "ARIAATVILLAPINES": {"group": "AVINA HEALTHCARE", "evidence": "NPI registry (WI): the signer on its record also signs for 12 homes CMS lists under Avina Healthcare."},  # ARIA AT VILLA PINES, LLC
    "ASPIRESENIORLIVINGCARTHAGE": {"group": "ASPIRE SENIOR LIVING", "evidence": "NPI registry (MO): the signer on its record also signs for 5 homes CMS lists under Aspire Senior Living."},  # ASPIRE SENIOR LIVING CARTHAGE LLC
    "ASPIRESENIORLIVINGJOPLIN": {"group": "ASPIRE SENIOR LIVING", "evidence": "NPI registry (MO): the signer on its record also signs for 5 homes CMS lists under Aspire Senior Living."},  # ASPIRE SENIOR LIVING JOPLIN LLC
    "ASPIRESENIORLIVINGPLEASANTHILL": {"group": "ASPIRE SENIOR LIVING", "evidence": "NPI registry (MO): the signer on its record also signs for 5 homes CMS lists under Aspire Senior Living."},  # ASPIRE SENIOR LIVING PLEASANT HILL LLC
    "ASPIRESENIORLIVINGROARINGRIVER": {"group": "ASPIRE SENIOR LIVING", "evidence": "NPI registry (MO): the signer on its record also signs for 5 homes CMS lists under Aspire Senior Living."},  # ASPIRE SENIOR LIVING ROARING RIVER LLC
    "ASPIRESENIORLIVINGWARSAW": {"group": "ASPIRE SENIOR LIVING", "evidence": "NPI registry (MO): the signer on its record also signs for 5 homes CMS lists under Aspire Senior Living."},  # ASPIRE SENIOR LIVING WARSAW LLC
    "ASPIRESENIORLIVINGWEBBCITY": {"group": "ASPIRE SENIOR LIVING", "evidence": "NPI registry (MO): the signer on its record also signs for 5 homes CMS lists under Aspire Senior Living."},  # ASPIRE SENIOR LIVING WEBB CITY LLC
    "BERNARDSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # BERNARD SNF OPCO LLC
    "BRIDGEWOODSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # BRIDGEWOOD SNF OPCO LLC
    "BROOKFIELDSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # BROOKFIELD SNF OPCO LLC
    "BRUNSWICKSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # BRUNSWICK SNF OPCO LLC
    "CAPECODBAYHOLDINGS": {"group": "LINKS HEALTHCARE GROUP", "evidence": "NPI registry (CA): the signer on its record also signs for 4 homes CMS lists under Links Healthcare Group."},  # Cape Cod Bay Holdings
    "CASSVILLESNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # CASSVILLE SNF OPCO LLC
    "CEDARHAVENHEALTHCARECENTER": {"group": "CEDAR VIEW HOLDINGS", "evidence": "NPI registry (PA): the signer on its record also signs for 5 homes CMS lists under Cedar View Holdings."},  # Cedar Haven Healthcare Center LLC
    "CEGSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # CEG SNF OPCO LLC
    "CHARITONPARKSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # CHARITON PARK SNF OPCO LLC
    "CHESWICKREHABILITATIONNURSING": {"group": "KADIMA HEALTHCARE GROUP", "evidence": "NPI registry (PA): the signer on its record also signs for 3 homes CMS lists under Kadima Healthcare Group."},  # CHESWICK REHABILITATION & NURSING, LLC
    "COVENTRYOPERATIONSRI": {"group": "ADVINIACARE", "evidence": "NPI registry (RI): the NPI registered at the home's address after the sale (Adviniacare Respiratory & Rehabilitation At Coventry Llc) has a signer who also signs for 7 homes CMS lists under Adviniacare."},  # COVENTRY OPERATIONS RI LLC
    "CRESTWOODSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # CRESTWOOD SNF OPCO LLC
    "EASTSIDEREHABILITATIONHEALTHCARECENTER": {"group": "TUTERA SENIOR LIVING & HEALTH CARE", "evidence": "NPI registry (IL): the signer on its record also signs for 8 homes CMS lists under Tutera Senior Living & Health Care."},  # EASTSIDE REHABILITATION & HEALTH CARE CENTER LLC
    "EASTVIEWSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # EASTVIEW SNF OPCO LLC
    "EDGEWOODSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # EDGEWOOD SNF OPCO LLC
    "EMUNAHHOSPICE": {"group": "THE ROSENBERG FAMILY", "evidence": "NPI registry (OH): the signer on its record also signs for 2 homes CMS lists under The Rosenberg Family."},  # EMUNAH HOSPICE LLC
    "FAIRVIEWSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # FAIR VIEW SNF OPCO LLC
    "FORSYTHREHABILITATIONHEALTHCARECENTER": {"group": "TUTERA SENIOR LIVING & HEALTH CARE", "evidence": "NPI registry (MO): the signer on its record also signs for 6 homes CMS lists under Tutera Senior Living & Health Care."},  # FORSYTH REHABILITATION & HEALTH CARE CENTER LLC
    "FOURSEASONSSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # FOUR SEASONS SNF OPCO LLC
    "FRANCISCANVILLASNFOPERATIONS": {"group": "SKYBLUE HEALTHCARE", "evidence": "NPI registry (OK): the signer on its record also signs for 9 homes CMS lists under Skyblue Healthcare."},  # FRANCISCAN VILLA SNF OPERATIONS LLC
    "GLENWOODREHABILITATIONHEALTHCARECENTER": {"group": "TUTERA SENIOR LIVING & HEALTH CARE", "evidence": "NPI registry (MO): the signer on its record also signs for 6 homes CMS lists under Tutera Senior Living & Health Care."},  # GLENWOOD REHABILITATION & HEALTH CARE CENTER LLC
    "GPSNF": {"group": "PREFERRED CARE", "evidence": "NPI registry (MI): the signer on its record also signs for 5 homes CMS lists under Preferred Care."},  # GP SNF, LLC
    "GRANDMANORSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # GRAND MANOR SNF OPCO LLC
    "GREENVILLESNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # GREENVILLE SNF OPCO LLC
    "GREGORYRIDGESNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # GREGORY RIDGE SNF OPCO LLC
    "HARBOURWOODOPCO": {"group": "VIVO HEALTHCARE", "evidence": "NPI registry (FL): the signer on its record also signs for 2 homes CMS lists under Vivo Healthcare."},  # Harbourwood Opco LLC
    "HERITAGESNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # HERITAGE SNF OPCO LLC
    "HERITAGEWELLNESSREHABILITATION": {"group": "OPCO SKILLED MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 6 homes CMS lists under Opco Skilled Management."},  # HERITAGE WELLNESS & REHABILITATION LLC
    "HIDDENLAKEOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # HIDDEN LAKE OPCO LLC
    "HIGHLIGHTHCOFMORRISON": {"group": "JENMAX GROUP", "evidence": "NPI registry (IL): the NPI registered at the home's address after the sale (Hadara Health & Wellness Of Morrison Llc) has a signer who also signs for 4 homes CMS lists under Jenmax Group."},  # HIGHLIGHT HC OF MORRISON, LLC
    "HIGHLIGHTHCOFROCHELLE": {"group": "JENMAX GROUP", "evidence": "NPI registry (IL): the NPI registered at the home's address after the sale (Hadara Health & Wellness Of Rochelle Llc) has a signer who also signs for 4 homes CMS lists under Jenmax Group."},  # HIGHLIGHT HC OF ROCHELLE, LLC
    "HILLSIDESNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # HILLSIDE SNF OPCO LLC
    "JEFFERSONCITYWELLNESSREHABILITATION": {"group": "OPCO SKILLED MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 6 homes CMS lists under Opco Skilled Management."},  # JEFFERSON CITY WELLNESS & REHABILITATION LLC
    "JEFFERSONMOHEALTHCARE": {"group": "MGM HEALTHCARE", "evidence": "NPI registry (MO): the signer on its record also signs for 10 homes CMS lists under Mgm Healthcare."},  # JEFFERSON MO HEALTHCARE LLC
    "KAANAPALIBEACH": {"group": "KALESTA HEALTHCARE GROUP", "evidence": "NPI registry (WA): the signer on its record also signs for 7 homes CMS lists under Kalesta Healthcare Group."},  # Kaanapali Beach, LLC
    "KIRKWOODWELLNESSREHABILITATION": {"group": "OPCO SKILLED MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 6 homes CMS lists under Opco Skilled Management."},  # KIRKWOOD WELLNESS & REHABILITATION LLC
    "LEGENDARYSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # LEGENDARY SNF OPCO LLC
    "MARSHALLSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # MARSHALL SNF OPCO LLC
    "MARYVILLEREHABILITATIONHEALTHCARECENTER": {"group": "TUTERA SENIOR LIVING & HEALTH CARE", "evidence": "NPI registry (MO): the signer on its record also signs for 6 homes CMS lists under Tutera Senior Living & Health Care."},  # MARYVILLE REHABILITATION & HEALTH CARE CENTER LLC
    "MASCOUTAHREHABANDNURSING": {"group": "STERN CONSULTANTS", "evidence": "NPI registry (IL): the signer on its record also signs for 7 homes CMS lists under Stern Consultants."},  # MASCOUTAH REHAB AND NURSING LLC
    "MILANSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # MILAN SNF OPCO LLC
    "MILFORDMEADOWSCARECENTER": {"group": "EMERALD HEALTHCARE", "evidence": "NPI registry (NE): the signer on its record also signs for 2 homes CMS lists under Emerald Healthcare."},  # MILFORD MEADOWS CARE CENTER LLC
    "MLOPGODDARD": {"group": "MEDICALODGES, INC.", "evidence": "NPI registry (KS): the signer on its record also signs for 17 homes CMS lists under Medicalodges, Inc.."},  # ML-OP GODDARD LLC
    "NATHANRICHARDSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # NATHAN RICHARD SNF OPCO LLC
    "NICKSSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the NPI registered at the home's address after the sale (Nick'S Snf Opco Llc) has a signer who also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # NICK’S SNF OPCO LLC
    "ODESSASNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # ODESSA SNF OPCO LLC
    "OHIOLIVINGHOLDINGS": {"group": "OHIO LIVING COMMUNITIES", "evidence": "NPI registry (OH): the signer on its record also signs for 13 homes CMS lists under Ohio Living Communities."},  # OHIO LIVING HOLDINGS
    "OMCIOPERATIONS": {"group": "SKYBLUE HEALTHCARE", "evidence": "NPI registry (OK): the signer on its record also signs for 9 homes CMS lists under Skyblue Healthcare."},  # OMCI OPERATIONS LLC
    "OZARKMOHEALTHCARE": {"group": "MGM HEALTHCARE", "evidence": "NPI registry (MO): the signer on its record also signs for 10 homes CMS lists under Mgm Healthcare."},  # OZARK MO HEALTHCARE LLC
    "PAINESVILLESNFOPCO": {"group": "GARDEN SPRINGS HEALTHCARE", "evidence": "NPI registry (OH): the signer on its record also signs for 2 homes CMS lists under Garden Springs Healthcare."},  # PAINESVILLE SNF OPCO LLC
    "PARKSIDECARE": {"group": "CALDERA CARE", "evidence": "NPI registry (WA): the signer on its record also signs for 5 homes CMS lists under Caldera Care."},  # Parkside Care LLC
    "PARKWAYSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # PARKWAY SNF OPCO LLC
    "PINELLASOPCO": {"group": "VIVO HEALTHCARE", "evidence": "NPI registry (FL): the signer on its record also signs for 2 homes CMS lists under Vivo Healthcare."},  # PINELLAS OPCO LLC
    "PLEASANTVALLEYOPCO": {"group": "SHLOMO HOFFMAN", "evidence": "NPI registry (IA): the signer on its record also signs for 7 homes CMS lists under Shlomo Hoffman."},  # Pleasant Valley Opco LLC
    "PORTAGEVILLESNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # PORTAGEVILLE SNF OPCO LLC
    "POSTACUTEHOLDINGS": {"group": "COMMCARE CORPORATION", "evidence": "NPI registry (LA): the signer on its record also signs for 18 homes CMS lists under Commcare Corporation."},  # POST ACUTE HOLDINGS LLC
    "RESTHAVENSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # REST HAVEN SNF OPCO LLC
    "RUBYSTARHOLDINGS": {"group": "SPYGLASS HEALTHCARE", "evidence": "NPI registry (CA): the signer on its record also signs for 3 homes CMS lists under Spyglass Healthcare."},  # RUBYSTAR HOLDINGS, LLC
    "SARCOXIESNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # SARCOXIE SNF OPCO LLC
    "SOUTHCOUNTYSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # SOUTH COUNTY SNF OPCO LLC
    "SOUTHHAMPTONREHABILITATIONHEALTHCARECENTER": {"group": "TUTERA SENIOR LIVING & HEALTH CARE", "evidence": "NPI registry (MO): the signer on its record also signs for 6 homes CMS lists under Tutera Senior Living & Health Care."},  # SOUTH HAMPTON REHABILITATION & HEALTH CARE CENTER LLC
    "STEELVILLEHEALTHCARE": {"group": "MGM HEALTHCARE", "evidence": "NPI registry (MO): the signer on its record also signs for 10 homes CMS lists under Mgm Healthcare."},  # STEELVILLE HEALTHCARE LLC
    "STELIZABETHSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the NPI registered at the home's address after the sale (St. Elizabeth Snf Opco Llc) has a signer who also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # ST ELIZABETH SNF OPCO LLC
    "STONECRESTSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # STONECREST SNF OPCO LLC
    "STRAFFORDREHABILITATIONHEALTHCARECENTER": {"group": "TUTERA SENIOR LIVING & HEALTH CARE", "evidence": "NPI registry (MO): the signer on its record also signs for 6 homes CMS lists under Tutera Senior Living & Health Care."},  # STRAFFORD REHABILITATION & HEALTH CARE CENTER LLC
    "TAYLORSNFOPCO": {"group": "VIVO HEALTHCARE", "evidence": "NPI registry (FL): the signer on its record also signs for 2 homes CMS lists under Vivo Healthcare."},  # TAYLOR SNF OPCO LLC
    "VANTAGEATWORCESTER": {"group": "VANTAGE CARE", "evidence": "NPI registry (MA): the signer on its record also signs for 8 homes CMS lists under Vantage Care."},  # VANTAGE AT WORCESTER LLC
    "WARRENOPERATIONSRI": {"group": "ADVINIACARE", "evidence": "NPI registry (RI): the NPI registered at the home's address after the sale (Adviniacare At Warren Llc) has a signer who also signs for 7 homes CMS lists under Adviniacare."},  # WARREN OPERATIONS RI LLC
    "WELLSVILLESNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # WELLSVILLE SNF OPCO LLC
    "WESTFIELDREHABILITATIONANDHEALTHCENTER": {"group": "EPHRAM LAHASKY", "evidence": "NPI registry (MA): the signer on its record also signs for 3 homes CMS lists under Ephram Lahasky."},  # WESTFIELD REHABILITATION AND HEALTH CENTER LLC
    "WESTVIEWSNFOPCO": {"group": "RELIANT CARE MANAGEMENT", "evidence": "NPI registry (MO): the signer on its record also signs for 13 homes CMS lists under Reliant Care Management; CMS lists Reliant Care companies as owners of 30 of the 31 Missouri homes moved to new SNF Opco licensees on 2026-06-01."},  # WESTVIEW SNF OPCO LLC
    "WHITECOUNTYREHABANDNURSING": {"group": "STERN CONSULTANTS", "evidence": "NPI registry (IL): the signer on its record also signs for 7 homes CMS lists under Stern Consultants."},  # WHITE COUNTY REHAB AND NURSING LLC
    "WOODLANDHEALTHCARE": {"group": "MGM HEALTHCARE", "evidence": "NPI registry (MO): the signer on its record also signs for 10 homes CMS lists under Mgm Healthcare."},  # WOODLAND HEALTHCARE LLC
}

# Buyers that have only bid: "X bids for Y", not "X to acquire Y". Drop the
# entry once the sale is awarded (or give the card the winning buyer)
BID_ONLY = {
    "285f35fe-de08-4703-a06a-fc9341cb7916",  # Accela / Redeemer Health PA: auction 2027-01-27, other bidders interested (person 2026-12-15)
}

STATUS_OVERRIDES = {
    "285f35fe-de08-4703-a06a-fc9341cb7916": ("expected", "Expected: Accela has asked to be the baseline bidder; "
                                             "the bankruptcy auction is January 27, 2027"),  # person 2026-12-15
    "e458d5f1-8d19-42b5-acdb-18891311daa5": ("confirmed", "Confirmed: CMS's hospice owner records show Mission Healthcare Services "
                                             "as owner of Mission Hospice Services of Bakersfield from 2025-12-03"),  # 2026-12-14: CMS lumps Vistria's buyers under At Home Holdings
    "ebe1f325-fa5d-409a-8c10-f79a5ac7024c": ("confirmed", "Confirmed: CMS's hospice owner records show Mission Healthcare Services "
                                             "as owner of Mission Hospice of Portland from 2025-12-03"),  # 2026-12-14
    "d58350ca-0884-477b-babc-d15e3721110c": ("expected", "Expected: the Oklahoma notice lists the change of ownership as postponed"),  # audit 2026-12-08, person agreed 12-10
    "ad6f05e0-fa25-43b9-8669-8be403a1ccf5": ("reported", "Reported: New York DOH lists the application as Project Complete; "
                                             "not yet confirmed by CMS"),  # audit 2026-12-08, person agreed 12-10
    "7427c216-a972-4eef-af35-e6590ed13e36": ("confirmed", "Confirmed: CMS's hospice owner records show Kinderhook Capital "
                                             "Fund 8 as owner of 41 Enhabit hospices from 2026-05-15"),  # was expected (audit 12-08); CMS closing found 2026-12-14
    "26f92fe3-de4a-4df0-896f-185b952bf11b": ("expected", "Expected: a 2012 court ruling cleared the purchase; "
                                             "the article doesn't report it closing"),
    "c66e69f7-4351-45b2-ae62-fb4febacc742": ("expected", "Expected: Oregon approved the proposed joint venture; "
                                             "the article doesn't report it closing"),
    "f611d281-d348-42a7-b0f3-ec86c324cf60": ("reported", "Reported: the Alabama SHPDA notice says the transaction "
                                             "closed November 10, 2025; not yet confirmed by CMS"),
    "955096fd-d957-4e52-bba5-073b59049d1c": ("expected", "Expected: the article reports the deal as agreed, not yet closed"),  # SNN/SHN backfill, checker fix approved by the person 2026-11-30
    "9d60f524-0e78-4dd9-88ae-c5d574eddea2": ("expected", "Expected: the article reports the deal as agreed, not yet closed"),  # SNN/SHN backfill, checker fix approved by the person 2026-11-30
    "2b6c5462-310c-45e8-8320-430064b059a3": ("reported", "Reported: the article reports the deal; no closing record yet"),  # SNN/SHN backfill, checker fix approved by the person 2026-11-30
    "70332633-3889-4c74-9aa4-04f219b39fea": ("expected", "Expected: the article reports the deal as agreed, not yet closed"),  # SNN/SHN backfill, checker fix approved by the person 2026-11-30
    "315d6cc9-4c37-469c-97e0-ad9bd80001fa": ("expected", "Expected: the article reports the deal as agreed, not yet closed"),  # SNN/SHN backfill, checker fix approved by the person 2026-11-30
}


def _is_nursing_home_ccn(ccn: str) -> bool:
    """CMS numbers carry the provider type in their last four digits:
    nursing homes 5000-6499, hospices 1500-1799 (a hospice CCN linked to a
    news card made it a "nursing home" card, 2026-11-30)."""
    tail = str(ccn or "")[2:]
    return tail.isdigit() and 5000 <= int(tail) <= 6499


def facility_type(d: dict) -> str:
    """skilled_nursing covers any record with a nursing home in it (a CCRC's
    SNF beds, a hospital campus with an SNF). CMS, UCC and state CON records
    are all nursing-facility sources; news is read from its own words."""
    if d.get("id") in FACILITY_TYPE_OVERRIDES:
        return FACILITY_TYPE_OVERRIDES[d["id"]]
    if d.get("extraction_model") in _MODEL_FACILITY_TYPE:
        return _MODEL_FACILITY_TYPE[d["extraction_model"]]
    if d.get("source_type") == "con" and not _SNF_RE.search(" ".join([_text(d), *(d.get("facility_names") or [])])) \
            and not _AL_RE.search(_text(d)):
        # CA OHCA keeps hospice and rehab hospital notices too (2026-11-24);
        # every other state filing source is nursing homes / AL by construction
        if _HOSPICE_RE.search(_text(d)):
            return "hospice"
        if _REHAB_RE.search(_text(d)):
            return "rehab"
        # NY CON applications keep certified home health agencies (2026-12-10)
        if re.search(r"home health agenc", _text(d), re.I):
            return "home_health"
    al_re = next((r for p, r in _AL_FILING_SOURCES.items() if (d.get("source_title") or "").startswith(p)), None)
    own = " ".join([d.get("source_title") or "", *(d.get("facility_names") or [])])
    if d.get("source_type") == "con" and al_re and al_re.search(own) and not _SNF_RE.search(own):
        # Alabama SHPDA and NC exemptions keep AL / memory care filings too
        # (2026-11-25): the filing's own title and facility say AL, not SNF.
        # Those states only: other states' filings are nursing homes by
        # construction (OK's "Fairfax Behavioral Health and Memory Care" is
        # a nursing facility)
        return "assisted_living"
    if d.get("source_type") == "ucc" and not any(_is_nursing_home_ccn(c) for c in d.get("ccns") or []) \
            and _HOSPICE_RE.search(" ".join([d.get("ucc_debtor") or d.get("acquiring_entity") or "",
                                             *(d.get("facility_names") or [])])):
        # UCC searches keep hospice debtors since 2026-12-03
        return "hospice"
    if d.get("source_type") in ("chow", "ucc", "con"):
        return "skilled_nursing"
    if any(_is_nursing_home_ccn(c) for c in d.get("ccns") or []):
        # matched to a CMS-certified nursing home in the record's own state
        return "skilled_nursing"
    if looks_non_us(d):
        return "non_us"
    text = " ".join([_text(d), *(d.get("facility_names") or [])])
    if not _FACILITY_WORDS_RE.search(text) and not _HOSPICE_RE.search(text):
        if _OUTPATIENT_RE.search(text):
            return "outpatient_rehab"
        if _HOME_HEALTH_RE.search(text):
            return "home_health"
    if _SNF_RE.search(text):
        return "skilled_nursing"
    if _AL_RE.search(text):
        return "assisted_living"
    if _HOSPICE_RE.search(text):
        return "hospice"
    if _REHAB_RE.search(text):
        return "rehab"
    if _SENIOR_RE.search(text):
        return "senior_living"
    if _HOSPITAL_RE.search(text):
        return "hospital"
    return "unknown"


# ── Buyer ────────────────────────────────────────────────────────────────
# "Undisclosed" only when the source says so; "an unnamed buyer" just means
# the article doesn't name one
_UNDISCLOSED_RE = re.compile(
    r"\bundisclosed (buyer|purchaser|acquirer)\b"
    r"|\bbuyer (was|is|were|has) not (been )?(disclosed|named|identified)\b"
    r"|\bdid not (disclose|name|identify) the (buyer|purchaser)\b", re.I)
# "acquired by a national owner and a new operator entering the Ohio market"
_STOP = (r"(?=,|;|\.|\s(?:in|for|at|from|with|whose|who|that|which|as|on|to|after|"
         r"entering|seeking|marking|partnering|expanding|making|continuing|while)\b|$)")
_DESC_AFTER_RE = re.compile(
    r"\b(?:sold to|sale \w+ to|to|acquired by|purchased by|bought by|(?i:the buyer was|buyer was))\s+((?:an?|the)\s+[^,;.]{2,110}?)" + _STOP)
# "A private real estate investment group, using a New York-based operator, acquired"
_DESC_SUBJECT_RE = re.compile(
    r"(?:^|[;.] )((?:An?|The|a)\s+[^,;.]{2,80}?)(?:,[^,;.]{0,80},)?\s+(?:acquired|purchased|bought|is acquiring|is entering|has acquired|submitted the winning bid)\b")
_NOT_A_DESC_RE = re.compile(r"^(an?|the)\s+(undisclosed|buyer|purchaser|acquirer|portfolio|facility|price|sale|deal|transaction|\d)", re.I)
_UNNAMED_RE = re.compile(r"^(an?|the)\s+(unnamed|unidentified)\s+", re.I)


def _clean_description(desc: str) -> str | None:
    """'an unnamed Utah-based buyer' -> 'a Utah-based buyer'; nothing left
    but 'a buyer' -> None."""
    m = _UNNAMED_RE.match(desc)
    if m:
        rest = desc[m.end():]
        desc = ("an " if rest[:1].lower() in "aeio" else "a ") + rest  # "a Utah-based"
    if _NOT_A_DESC_RE.match(desc):
        return None
    return desc[0].lower() + desc[1:]
# Extraction sometimes puts a description in the name field: "regional
# owner/operator", "Ohio-based provider", seller "public"
# Lower-case first word, "X-based ...", or a lone adjective like "public".
# Case-sensitive on purpose: "National Healthcare Properties" is a company.
_DESC_AS_NAME_RE = re.compile(
    r"^[a-z]|^[A-Z][a-z]+-based [a-z]|^(Regional|National|Local|Public|Private|Nonprofit)( [a-z][\w/-]*)*$"
    # "A family-owned operator", "Independent owner (Napa, California)",
    # "West Coast owner-operator (unnamed)": fresh extractions, 2026-11-16 baseline
    r"|^(An?|The|Independent) [a-z]|.*\(unnamed\)\s*$")


def _looks_like_description(name: str | None) -> bool:
    return bool(name) and bool(_DESC_AS_NAME_RE.match(name.strip()))


_INDIVIDUAL_BUYER_RE = re.compile(r"were replaced by ((?:an|\d+) individual owners?)")


def buyer_fields(d: dict) -> dict:
    """buyer: a name; buyer_description: how the source describes an unnamed
    buyer ("a national owner"); buyer_disclosure: 'named', 'described',
    'undisclosed' (the source says so, or a state filing has no buyer
    field), 'not_named' (the source just doesn't say), or 'cms' (the
    source doesn't name them; the name is CMS's new owner of record)."""
    buyer, seller = d.get("acquiring_entity"), d.get("seller_entity")
    desc = None
    if _looks_like_description(buyer):
        desc, buyer = buyer, None
        desc = desc if re.match(r"(?i)an?\b|the\b", desc) else ("an " if desc[0].lower() in "aeiou" else "a ") + desc
    if _looks_like_description(seller):
        seller = None
    if buyer:
        return {"buyer": buyer, "seller": seller, "buyer_description": None, "buyer_disclosure": "named"}
    # The source doesn't name the buyer but CMS now lists the new owner
    event, sale = d.get("cms_event"), d.get("cms_sale")
    if event and event.get("owner") and d.get("source_type") != "chow":
        return {"buyer": event["owner"], "seller": seller, "buyer_description": desc, "buyer_disclosure": "cms"}
    if sale and d.get("source_type") != "chow":
        return {"buyer": sale["buyer"], "seller": seller, "buyer_description": desc, "buyer_disclosure": "cms"}
    summary = d.get("summary") or ""
    if _UNDISCLOSED_RE.search(summary):
        return {"buyer": None, "seller": seller, "buyer_description": None, "buyer_disclosure": "undisclosed"}
    if not desc:
        m = _DESC_AFTER_RE.search(summary) or _DESC_SUBJECT_RE.search(summary)
        if m:
            desc = _clean_description(m.group(1).strip())
    if desc:
        return {"buyer": None, "seller": seller, "buyer_description": desc, "buyer_disclosure": "described"}
    # CMS hospice cards where individuals replaced every owner: CMS names
    # them, the site doesn't (private individuals; pac_owner_changes)
    m = _INDIVIDUAL_BUYER_RE.search(summary) if d.get("source_type") == "chow" else None
    if m:
        return {"buyer": None, "seller": seller, "buyer_description": m.group(1), "buyer_disclosure": "described"}
    if d.get("source_type") in ("con", "chow"):
        return {"buyer": None, "seller": seller, "buyer_description": None, "buyer_disclosure": "undisclosed"}
    return {"buyer": None, "seller": seller, "buyer_description": None, "buyer_disclosure": "not_named"}


# ── Status ───────────────────────────────────────────────────────────────
_PENDING_RE = re.compile(
    r"\b(plans? to|agreed to|agrees to|will (acquire|sell|purchase)|to acquire|to sell|is acquiring|"
    r"are acquiring|is selling|is purchasing|expected to (close|be completed)|entered into an agreement|"
    r"signed a (definitive |non-binding )?(agreement|MOU|LOI)|under contract|pending|upon .{0,30}approval|"
    r"is transitioning|projected to close|set to close|"
    # a sale awaiting a court or regulator: "final court approval expected October 14"
    r"(court |final |regulatory )?approval (is |was )?expected|expected .{0,40}approval|awaiting .{0,40}approval|"
    r"subject to .{0,40}approval|asked to (give final approval|approve|confirm))\b", re.I)
_DONE_RE = re.compile(r"\b(completed|closed (on )?the|closed on|closed (its|their)|has acquired|finalized|took over|closed sale|"
                      r"(sale|deal|transaction) (that )?closed|"
                      # 2026-11-04: "all 11 had closed as of Nov 1", "The sale is closed", "is the new owner
                      # of". Not "has closed" ("does not say whether the deal has closed") and not a bare
                      # "acquired" ("acquired Genesis ... with final court approval expected")
                      r"(had|have) closed|closed as of|(sale|deal|transaction) (is|was|has been) closed|"
                      r"is (now )?the new owner)\b", re.I)


def cms_event(d: dict, cms) -> dict | None:
    """The CMS ownership change confirming an ownership deal: a new direct
    owner or a CHOW at one of its facilities within 6 months of the deal
    date (pipeline/cms_confirm.py). A CMS match on the facility alone isn't
    confirmation: Selectis' GA homes still list Selectis as owner, so that
    sale isn't confirmed yet. CMS records confirm themselves."""
    if d.get("source_type") == "chow":
        return {"date": d.get("acquisition_date") or (d.get("created_at") or "")[:10], "owner": d.get("acquiring_entity"),
                "ccn": (d.get("ccns") or [None])[0], "source": "CMS change-of-ownership record", "facility": None}
    if d.get("deal_type") != "ownership_change" or not cms:
        return None
    when = _day(d.get("acquisition_date")) or _day(d.get("published_at")) or _day(d.get("created_at"))
    ev = cms.new_owner(d.get("ccns"), when)
    if not ev or not ev.get("owner"):
        return ev
    # Who CMS names has to fit (2026-10-21): Monroe County, the seller of
    # Oak Hill, "confirmed" its own sale; a Brookdale Galleria owner change
    # four months before Brookdale's purchase, to an unrelated company, did too
    if same_party(ev["owner"], d.get("seller_entity")):
        return None
    buyer_side = [d.get("acquiring_entity")] + (d.get("operator_names") or [])
    early = AFTER_CLOSING_LOOKBACK if after_closing(d) else EARLY_EVENT
    if (date.fromisoformat(ev["date"]) < when - early
            and not any(same_party(ev["owner"], b) for b in buyer_side)):
        return None
    return ev


SALE_TYPES = ("ownership_change", "acquisition_financing")


def cms_sale(d: dict, cms) -> dict | None:
    """The sale in CMS's change-of-ownership file that this record is
    about: same facility, within 6 months of the deal date, with a buyer
    that fits (2026-10-22: sources often name neither party, but the CHOW
    file names both). CMS records and UCC filings that aren't acquisition
    financing have none."""
    if d.get("source_type") == "chow" or d.get("deal_type") not in SALE_TYPES or not cms:
        return None
    when = _day(d.get("acquisition_date")) or _day(d.get("published_at")) or _day(d.get("created_at"))
    sale = cms.sale(d.get("ccns"), when)
    if not sale:
        return None
    if same_party(sale["buyer"], d.get("seller_entity")) or same_party(sale["seller"], d.get("acquiring_entity")):
        return None   # the other way round: a different sale
    if d.get("source_type") == "ucc":
        # the filing's date and CMS timing already say it's this sale, unless
        # the borrower is the seller (Hilborn Care, sold to Macao Holdings)
        return None if same_party(sale["seller"], d.get("ucc_debtor")) else sale
    buyer_side = [d.get("acquiring_entity")] + (d.get("operator_names") or [])
    fits = any(same_party(sale["buyer"], b) for b in buyer_side)
    # A named buyer has to be CMS's buyer; an unnamed one can't be checked,
    # so only a sale on or after the deal date (or just before) counts
    if d.get("acquiring_entity") and not fits:
        return None
    early = AFTER_CLOSING_LOOKBACK if after_closing(d) else EARLY_EVENT
    if not fits and date.fromisoformat(sale["date"]) < when - early:
        return None
    return sale


# "from an Indiana-based private owner exiting the nursing home business",
# "The seller was a large owner/operator". A bare "by" isn't one: "run by
# an Ensign affiliate" names the operator, not the seller.
_SELLER_DESC_RE = re.compile(
    r"\b(?:[Tt]he seller (?:was|is)|sold by|(?:sale|purchase|acquisition|buying|bought|acquired|purchased|acquires|buys)"
    r"\b[^.;]{0,120}?\bfrom) ((?:an?|the) [^.,;]{3,70}?)(?=[.,;]| exiting| that| who| which| described| to | for | in )")
_SELLER_UNNAMED_RE = re.compile(r"^(an?|the) (unnamed|undisclosed|unidentified) seller$", re.I)


def seller_fields(d: dict, out: dict) -> dict:
    """The seller from the source, else CMS's (seller_disclosure 'cms'),
    else how the source describes an unnamed one ('described', with
    seller_description) or 'undisclosed'."""
    sale = d.get("cms_sale")
    if out.get("seller"):
        return {"seller_disclosure": "named", "seller_description": None}
    if sale and sale.get("seller") and not same_party(sale["seller"], out.get("buyer")):
        return {"seller": sale["seller"], "seller_disclosure": "cms", "seller_description": None}
    # a sale only: "acquisition financing from an unnamed lending partner" is the lender
    m = (_SELLER_DESC_RE.search(d.get("summary") or "")
         if d.get("source_type") in ("rss", "edgar") and d.get("deal_type") == "ownership_change" else None)
    if m and _SELLER_UNNAMED_RE.match(m.group(1)):
        return {"seller_disclosure": "undisclosed", "seller_description": None}
    if m and not re.match(r"(?i)(an?|the) (unnamed|undisclosed) (buyer|purchaser)", m.group(1)):
        desc = re.sub(r"^an? unnamed ", "", m.group(1))
        desc = desc if desc.lower().startswith(("a ", "an ", "the ")) else ("an " if desc[0].lower() in "aeiou" else "a ") + desc
        desc = re.sub(r"(?: in an? [\w -]+ (?:transaction|deal|sale))$", "", desc)
        return {"seller_disclosure": "described", "seller_description": desc}
    return {"seller_disclosure": None, "seller_description": None}


# A state filing older than this may predate a licensee change CMS has since recorded
LICENSEE_FRESH = timedelta(days=274)


def current_licensee(d: dict, cms, today: date) -> str | None:
    """For a state filing made before closing that names no seller: the
    home's licensee in CMS today (2026-10-22). Not called the seller: in a
    share transfer the licensee stays (Cliveden, Oklahoma stock transfers).
    None once CMS shows a new owner, when it is the buyer, or for an old filing."""
    if d.get("source_type") != "con" or d.get("deal_type") != "ownership_change" or d.get("seller") or not cms:
        return None
    if d.get("cms_event") or d.get("cms_sale"):
        return None
    when = _day(d.get("acquisition_date")) or _day(d.get("published_at")) or _day(d.get("created_at"))
    if not when or today - when > LICENSEE_FRESH:
        return None
    name = cms.current_licensee(d.get("ccns"))
    return None if not name or same_party(name, d.get("buyer")) else name


# A CMS owner change this much before the deal date confirms it only when
# CMS names the buyer (news often runs weeks after a closing)
EARLY_EVENT = timedelta(days=60)
# ...but a state record made after the sale took effect comes after CMS's
# (2026-10-27: Fairfield Glade's CHOW was 70 days before TN's meeting)
AFTER_CLOSING_LOOKBACK = timedelta(days=183)


def after_closing(d: dict) -> str | None:
    """What a state record made after the sale took effect shows, or None:
    a licence list's new licensee, Tennessee's HFC ratifying a CHOW."""
    url = d.get("source_url") or ""
    if "#alf-licensee-" in url:  # FL / MO assisted living (scraper/licence_lists.AL_LISTS)
        return "State licence list shows a new owner"
    # nursing home "#licensee-", hospice "#hospice-licensee-", home health
    # "#fl-hha-licensee-" / "#ny-chha-licensee-" etc. (PAC_LISTS; the FL home
    # health cards showed "Expected ... to acquire" until 2026-12-15)
    if re.search(r"#(?:[a-z]+-)*licensee-", url):
        return "State licence list shows a new licensee"
    if re.search(r"#licence-\d", url):  # IA: a new licence off the renewal anniversary
        return "State licence list shows a new licence"
    if "tn.gov/hfc/" in url and "#chow-" in url:
        return "State commission ratified the change of ownership"
    # PA DOH's decided list: the new operator's licence was approved
    # (Huntingdon Park, judge 2026-12-03: 9 such cards had shown "expected")
    if "#decided-" in url and (d.get("source_title") or "").endswith("(Approved)"):
        return "State approved the new operator's licence"
    # A state's own list of completed changes of ownership, sent in reply to
    # a records request (scripts/ingest_state_records.py, Iowa 26-5151)
    if "records request" in (d.get("source_name") or "").lower():
        return "State's list of completed ownership changes shows the sale"
    return None


def same_party(a: str | None, b: str | None) -> bool:
    """The same company or person, allowing for suffixes, word order and an
    added place ("Monroe County, Illinois"). Two names sharing one word
    ("ABC Healthcare", "XYZ Healthcare") are not."""
    a, b = norm(a or ""), norm(b or "")
    if not (a and b):
        return False
    short, long_ = sorted((set(a.split()), set(b.split())), key=len)
    return fuzz.token_sort_ratio(a, b) >= 85 or (len(short) >= 2 and short <= long_)


STALE_AFTER = timedelta(days=183)
# A pending deal is assumed closed once its expected close date passes
# (user rule 2026-11-12). State lists that give only a filing / received /
# notice date have no close date: those count as closed 90 days after that
# date, the usual notice period before a transfer.
CLOSE_DATE_SOURCES = ("Alabama", "California OHCA", "Illinois", "Maine", "Maryland", "Philadelphia")
FILING_TO_CLOSE = timedelta(days=90)


def assumed_close(d: dict) -> tuple[date | None, bool]:
    """(date after which a pending deal counts as closed, whether that's the
    source's own expected close date)"""
    when = _day(d.get("acquisition_date"))
    if d.get("source_type") != "con" or (d.get("source_name") or "").startswith(CLOSE_DATE_SOURCES):
        return when, True
    base = when or _day(d.get("published_at")) or _day(d.get("created_at"))
    return (base + FILING_TO_CLOSE if base else None), False


def status(d: dict, event: dict | None, today: date | None = None) -> dict:
    """confirmed / expected / unconfirmed (expected, but over 6 months on) /
    reported, or on_file for a UCC filing, with a line for the Details panel."""
    if d.get("id") in STATUS_OVERRIDES:
        st, detail = STATUS_OVERRIDES[d["id"]]
        return {"status": st, "status_detail": detail}
    today = today or date.today()
    src, when = d.get("source_type"), _day(d.get("acquisition_date"))
    if src == "chow":
        return {"status": "confirmed", "status_detail": "Confirmed: CMS change-of-ownership record"}
    # The filing is on record; that is not a confirmed sale (2026-10-21:
    # "Confirmed" reached readers through the CSV download and deals.json)
    if src == "ucc":
        return {"status": "on_file", "status_detail": "On file: UCC-1 financing statement on file with the state "
                "(a record of the loan, not of a sale)"}
    if event and d.get("deal_type") == "ownership_change":
        where = f" of {event['facility']}" if event.get("facility") else " at this facility"
        who = (f"{event['owner']} as owner" if event.get("owner")
               else f"{event['owner_count']} new owners" if event.get("owner_count", 0) > 1 else "a new owner")
        return {"status": "confirmed", "status_detail":
                f"Confirmed: {event['source']} shows {who}{where} from {event['date']}"}
    # Made after the sale took effect: not "before closing", and no reason
    # to doubt it closed (Capitol River, MO, licensed November 2025)
    shown = after_closing(d) if src == "con" else None
    if shown:
        # assisted living has no CMS record to confirm it against
        tail = ("assisted living isn't in CMS's records" if facility_type(d) == "assisted_living"
                else "not yet confirmed by CMS")
        return {"status": "reported", "status_detail": f"Reported: {shown}; {tail}"}
    closed_later = [s for s in d.get("later_sources") or () if _DONE_RE.search(s.get("summary") or "")
                    and not _PENDING_RE.search(s.get("summary") or "")]
    if closed_later and src != "con":
        # a later article on the same deal says it closed (merged sources)
        on = max((_day(s.get("acquisition_date")) for s in closed_later if s.get("acquisition_date")), default=None)
        return {"status": "reported", "status_detail": "Reported: a later article says the deal closed"
                + (f" ({on.isoformat()})" if on else "") + "; not yet confirmed by CMS"}
    if src == "npi":
        # a new operator's NPI at the home: around closing, or a re-registration
        return {"status": "expected", "status_detail":
                "Expected: a new company registered as the home's nursing facility (NPI); CMS hasn't recorded an ownership change yet"}
    if src == "court":
        # A sale in Chapter 11 needs the court's approval, often after an
        # auction; the feed gives the filing type only (bankruptcy_match.py)
        return {"status": "expected", "status_detail":
                "Expected: a sale was filed in bankruptcy court; it needs the court's approval and may go to auction"}
    future = when and when > today
    pending_words = _PENDING_RE.search(d.get("summary") or "") and not _DONE_RE.search(d.get("summary") or "")
    if src == "con" or future or pending_words:
        what = "State filing made before closing" if src == "con" else "Reported as pending"
        close, stated = assumed_close(d)
        if close and close < today:
            why = (f"expected to close {close.isoformat()}, a date that has passed" if stated
                   else f"filed over {FILING_TO_CLOSE.days} days ago (counted as closed from {close.isoformat()})")
            # "Likely closed", not "reported": nothing says it closed (person's
            # decision 2026-11-20, holdout: 9 such cards labelled wrong as "reported")
            return {"status": "likely_closed", "assumed_closed": True, "status_detail":
                    f"Likely closed (no confirmation): {what.lower()}; {why}; CMS records don't show it yet"}
        # Still pending long after the filing or report: don't keep calling
        # it expected (ArchCare at Eger, filed December 2025)
        # no deal date: measure from the source's publication date, not the
        # day this tracker happened to find it
        since = when or _day(d.get("published_at")) or _day(d.get("created_at"))
        if since and today - since > STALE_AFTER:
            if d.get("deal_type") != "ownership_change":
                # a lease or control change doesn't show up as a new CMS owner
                check = "this tracker hasn't seen a record of its completion"
            elif d.get("ccns"):
                check = "CMS shows no new owner at this facility since"
            else:
                check = "it isn't matched to a CMS facility, so completion can't be checked"
            return {"status": "unconfirmed", "status_detail":
                    f"Unconfirmed: {what.lower()} on {since.isoformat()}, over 6 months ago; {check}. "
                    "It may not have closed, or the records may not have caught up."}
        tail = (f"; expected to close {when.isoformat()}" if future
                # 2026-11-04: the date has passed; CMS's records lag the closing by months
                else f"; expected to close {when.isoformat()}, a date that has passed; "
                     "waiting for CMS records to show the new owner" if when
                else "; completion not yet confirmed by CMS")
        return {"status": "expected", "status_detail": f"Expected: {what}{tail}"}
    return {"status": "reported", "status_detail": "Reported: news or company filing, not yet confirmed by CMS"}


# ── Headline ─────────────────────────────────────────────────────────────
# A headline is a list of [text, style] segments; style '' (plain), 'muted',
# or 'undisclosed' (gray italics). The frontend only renders them.

def _target(d: dict, facilities: list[str]) -> str | None:
    if facilities:
        # One facility listed under its old and new names ("Serenity Estates of
        # Freeport", "Stephenson County Nursing Center") is still one
        more = len(facilities) - 1 if d.get("facility_count") != 1 else 0
        return facilities[0] + (f" and {more} more" if more else "")
    n = d.get("facility_count")
    if not n:
        return None
    count = "a facility" if n == 1 else f"{n} facilities"
    return f"{count} in {', '.join(d['states'])}" if d.get("states") else count


def _in_states(d):
    return f" in {', '.join(d['states'])}" if d.get("states") else ""


_ROLE_RE = re.compile(r"\b(?:to|as the(?: new)?) (active parent|sole member|active member|sole parent|co-operator|operator|parent)\b"
                      r"|\b(?:assumed|assumes|took over|takes over) (management)\b", re.I)
# stops at the next sentence: "d/b/a Willcare. Status: Under Review" (NY CON apps, 2026-12-10)
_DBA_RE = re.compile(r"\bd/b/a ([A-Z][\w&'.-]*(?: (?!Status\b|It\b|The\b|This\b)[A-Z][\w&'.-]*)*)")


_CO_END = re.compile(r"\b(LLC|L\.L\.C|Inc|Corp|Corporation|Company|Holdings|Partners|LP|L\.P|Trust|Exempt|REIT)\.?,?$", re.I)


def _two_parties(name: str | None) -> bool:
    """ "Sunny View Opco LLC and Sunny View Propco LLC" is two companies, so the
    verb is plural; "Tetra Health and Rehab Center, LLC" is one (2026-12-15:
    "...Company and Sabal Investment Holdings acquires" in the weekly digest)."""
    parts = re.split(r",? and (?:the )?", name or "")
    return len(parts) == 2 and all(_CO_END.search(p.strip()) for p in parts)


def headline(d: dict, facilities: list[str], show_individual_names: bool = True) -> list[list[str]]:
    dt, b = d["deal_type"], d
    target = _target(d, facilities)
    # Unconfirmed is still pending as far as anyone has recorded: same wording
    expected = d.get("status") in ("expected", "unconfirmed")

    if d.get("source_type") == "ucc":
        if d.get("individual_filing"):
            subject = d.get("ucc_debtor") if show_individual_names else "Individual owner"
        else:
            subject = (facilities[:1] or d.get("operator_names") or [d.get("ucc_debtor") or "Borrower"])[0]
        kind = {"amendment": "UCC-3 amendment",
                "non_deal_lien": "likely personal loan" if is_personal_loan(d) else "likely non-deal lien",
                "acquisition_financing": "acquisition financing", "refinancing": "refinancing",
                "operations_transfer": "likely operations transfer"}.get(dt, "UCC-1 financing")
        return [[subject, ""], [f" — {kind}", "muted"]]

    if dt == "control_change":
        entity = b.get("buyer") or (d.get("operator_names") or [None])[0]
        dba = _DBA_RE.search(d.get("summary") or "")
        dba_name = dba.group(1).rstrip(".") if dba else None
        # the d/b/a is the home's own name when the filing names its owner company
        entity = dba_name if dba_name and dba_name not in facilities else entity
        role = _ROLE_RE.search(d.get("summary") or "")
        facility = facilities[0] if facilities else target or "facility"
        if entity and role:
            what = "manager" if role.group(2) else role.group(1).lower()
            return [[entity, ""], [f" becomes {what} of ", "muted"], [facility, ""]]
        return [["Control change at ", "muted"], [facility, ""], *([[f" ({entity})", "muted"]] if entity else [])]

    if dt == "lease":
        place = target or f"facility{_in_states(d)}"
        if b.get("buyer"):
            return [[b["buyer"], ""], [" to lease " if expected else " leases ", "muted"], [place, ""]]
        return [["New lease" if not expected else "Pending lease", "muted"], [": ", "muted"], [place, ""]]

    if dt == "operations_transfer":       # news: a new operator or manager, no sale
        place = target or f"facility{_in_states(d)}"
        if b.get("buyer"):
            return [[b["buyer"], ""], [" to take over operations of " if expected else " takes over operations of ", "muted"], [place, ""]]
        return [["Operations transfer: ", "muted"], [place, ""]]

    if dt in ("financing", "acquisition_financing", "refinancing"):
        lender = d.get("lender") if d.get("lender") and not d["lender"].startswith("Not available") else None
        subject = target or " / ".join(filter(None, [b.get("buyer"), b.get("seller")]))
        verb = {"acquisition_financing": "finances acquisition of", "refinancing": "refinances"}.get(dt, "finances")
        if lender and subject:
            return [[lender, ""], [f" {verb} ", "muted"], [subject, ""]]
        noun = {"acquisition_financing": "acquisition financing", "refinancing": "refinancing"}.get(dt, "financing")
        if lender:
            return [[lender, ""], [f" — {noun}{_in_states(d)}", "muted"]]
        return [[subject, ""], [f" — {noun}", "muted"]] if subject else [[f"Facility {noun}{_in_states(d)}", "muted"]]

    # Ownership change
    buyer, seller = b.get("buyer"), b.get("seller")
    if seller == buyer or b.get("seller_disclosure") == "cms":
        seller = None   # a seller from CMS shows on the card, marked as such
    place = target or f"facility{_in_states(d)}"
    if buyer and b.get("buyer_disclosure") == "cms":
        # Name from CMS, not the source: say so, and don't call it a sale
        # (a stock transfer can give a facility new owners of record too)
        return [[place, ""], [" — new owner per CMS: ", "muted"], [buyer, ""]]
    if buyer:
        verb = " bids for " if d.get("id") in BID_ONLY else " to acquire " if expected else " acquire " if _two_parties(buyer) else " acquires "
        if target:
            out = [[buyer, ""], [verb, "muted"], [target, ""]]
            return out + ([[" from ", "muted"], [seller, ""]] if seller else [])
        if seller:
            # no home or count: name the state, or one sale split by state
            # reads as the same card twice (Mission / Traditions, CA and OR, 2026-12-10)
            return ([[seller, ""], [" to sell to " if expected else " sell to " if _two_parties(seller) else " sells to ", "muted"], [buyer, ""]]
                    + ([[_in_states(d), "muted"]] if d.get("states") else []))
        return [[buyer, ""], [f" — new owner{_in_states(d)}", "muted"]]
    if seller:
        out = [[seller, ""], [" to sell " if expected else " sell " if _two_parties(seller) else " sells ", "muted"], [target or "facility", ""]]
    else:
        out = [["Pending sale of " if expected else "Sale of ", "muted"], [place, ""]]
    disclosure = b.get("buyer_disclosure")
    if disclosure == "described":
        return out + [[" to ", "muted"], [b["buyer_description"], ""]]
    if disclosure == "undisclosed":
        return out + [[" · ", "muted"], ["Buyer not disclosed", "undisclosed"]]
    return out


# ── UCC narrative ────────────────────────────────────────────────────────

def _long_date(s) -> str | None:
    day = _day(s)
    return f"{day:%b} {day.day}, {day.year}" if day else None




def ucc_narrative(d: dict, facilities: list[str]) -> str | None:
    """One line on why a UCC filing got its category, written only from
    fields the record already has (the category rules in
    pipeline/ucc_category.py, the lender classifier, CMS's sale record), so
    nothing in it is invented. Borrower, lender, date and collateral are
    already on the card, so they aren't repeated. UCC filings never go
    through Claude, so they have no summary (2026-10-28)."""
    if d.get("source_type") != "ucc":
        return None
    home = (facilities or [None])[0] if (d.get("ccns") and not d.get("individual_filing")) else None
    sale, dt = d.get("cms_sale"), d.get("deal_type")
    if dt == "acquisition_financing" and sale and sale.get("buyer"):
        when = _long_date(sale.get("date"))
        seller = f" from {sale['seller']}" if sale.get("seller") else ""
        return (f"Likely purchase financing: CMS shows {sale['buyer']} buying {home or 'the home'}{seller}"
                f"{f', effective {when}' if when else ''}.")
    if dt == "acquisition_financing":
        return f"Likely purchase financing: CMS shows a new owner at {home or 'the home'} within six months of the filing."
    if dt == "refinancing" and d.get("ucc_category_basis") == "earlier_loan":
        return "Likely refinancing: the borrower had an earlier loan from a different lender."
    if dt == "refinancing":
        return f"Likely refinancing: the owner of {home or 'the home'} was in place more than six months before the filing."
    if dt == "operations_transfer":
        return "Possible sale: the lender is itself a nursing home operator, usually the incoming one."
    if dt == "non_deal_lien" and is_personal_loan(d):
        return "Probably a personal loan, not a nursing home deal."
    if dt == "non_deal_lien" and d.get("lender_category") == "Equipment / non-deal lien":
        return "Probably an equipment or service supplier's lien, not deal financing."
    if dt == "non_deal_lien":
        return "Probably not deal financing, going by the borrower or lender."
    if dt == "amendment":
        return "Changes an earlier filing; not a new loan."
    return f"Linked to {home}; no sale in CMS records yet." if home else "No sale in CMS records yet."


# ── Everything, for one exported deal ────────────────────────────────────

def label(d: dict, cms, facilities: list[str], today: date | None = None,
          show_individual_names: bool = True) -> dict:
    """Fields added to an exported deal. `cms` is a pipeline.cms_confirm.CmsIndex
    (None skips CMS confirmation); `facilities` is the facility list the card
    shows (individual filings use their CMS owner matches)."""
    out = {"deal_type": transaction_type(d), "facility_type": facility_type(d)}
    out["cms_event"] = cms_event({**d, **out}, cms)
    out["cms_sale"] = cms_sale({**d, **out}, cms)
    merged = {**d, **out}
    if out["deal_type"] in ("ownership_change", "lease", "control_change"):
        out.update(buyer_fields(merged))
    else:
        sale = out["cms_sale"]
        buyer = d.get("acquiring_entity") or (sale or {}).get("buyer")
        out.update({"buyer": buyer, "seller": d.get("seller_entity"), "buyer_description": None,
                    "buyer_disclosure": None if not buyer else "named" if d.get("acquiring_entity") else "cms"})
    if out["deal_type"] == "control_change":
        # No sale: no price. The organization taking control is shown when
        # the source names it (an affiliation's new parent: Chapters Health
        # for Housecall Providers; person's decision 2026-11-30), never one
        # filled in from CMS
        named = d.get("acquiring_entity") and not _looks_like_description(d.get("acquiring_entity"))
        out.update({"buyer": d["acquiring_entity"] if named else None, "buyer_disclosure": "named" if named else None,
                    "buyer_description": None})
    out.update(seller_fields({**d, **out}, out) if out["deal_type"] in SALE_TYPES
               else {"seller_disclosure": "named" if out.get("seller") else None, "seller_description": None})
    possible = POSSIBLE_PARTIES.get(d.get("id"), {})
    out["possible_buyer"] = possible.get("buyer") if not out.get("buyer") else None
    out["possible_seller"] = possible.get("seller") if not out.get("seller") else None
    out["current_licensee"] = current_licensee({**d, **out}, cms, today or date.today())
    out["cms_confirmed_on"] = out["cms_event"]["date"] if out["cms_event"] else None
    out.update(party_groups({**d, **out}, cms))
    merged = {**d, **out}
    out.update(status(merged, out["cms_event"], today))
    merged = {**d, **out}
    out["headline"] = headline(merged, facilities, show_individual_names)
    out["ucc_narrative"] = ucc_narrative(merged, facilities)
    return out


PAC_TYPES = {"hospice", "home_health", "rehab", "outpatient_rehab"}


def party_groups(d: dict, cms) -> dict:
    """The group behind a bare operator LLC: CMS's chain (affiliated entity)
    for buyer, seller and UCC borrower, when that LLC is a home's licensed
    company in CMS's file today (user rule 2026-12-02: know who's behind every
    name). None when the name already is the group, or a person."""
    from pipeline.cms_confirm import entity_key
    traced = {}

    def group(side, name):
        if not name or is_person(name):
            return None
        g = cms.group_of(name) if cms else None
        if not g and entity_key(name) in TRACED_GROUPS:
            g = TRACED_GROUPS[entity_key(name)]["group"]
            traced[side] = TRACED_GROUPS[entity_key(name)]["evidence"]
        if not g and d.get("facility_type") in PAC_TYPES:
            # hospices, home health, rehab: CMS's owner files, parents a person approved
            from pipeline.pac_parents import parent_of
            g = parent_of(name, d.get("provider_ccns") or d.get("ccns") or ())
        return g if g and not same_party(name, g) else None
    out = {"buyer_group": group("buyer", d.get("buyer")), "seller_group": group("seller", d.get("seller")),
           "borrower_group": group("borrower", d.get("ucc_debtor")) if d.get("source_type") == "ucc" else None}
    # Which of those came from a hand trace, with its evidence (else per CMS)
    out["groups_traced"] = {k: v for k, v in traced.items() if out.get(f"{k}_group")} or None
    return out


def buyer_manager(d: dict, fl_managers: dict) -> str | None:
    """The management company Florida's facility file names for the homes
    of this card's buyer (an FL card only). None when it's the buyer itself
    or the buyer's group already says it."""
    from pipeline.cms_confirm import entity_key
    buyer = d.get("buyer")
    if not buyer or "FL" not in (d.get("states") or []) or is_person(buyer):
        return None
    m = fl_managers.get(entity_key(buyer))
    if not m or same_party(m, buyer) or (d.get("buyer_group") and same_party(m, d["buyer_group"])):
        return None
    return m


def is_individual_filing(d: dict) -> bool:
    from pipeline.individual_owners import STATES
    return d.get("source_type") == "ucc" and d.get("ucc_state") in STATES and is_person(d.get("ucc_debtor"))


# ── Hospice / rehab hospital: CMS confirmation ──────────────────────────
# Their CCNs aren't in the nursing home CMS index, so a news story or state
# notice about a hospice sale never turned Confirmed. The CMS hospice /
# rehab cards (scraper/pac_owner_changes.py) are the record: a card on the
# same CCN within PAC_CONFIRM_DAYS whose buyer isn't this deal's seller
# confirms it (2026-11-30: 23 news / state hospice cards linked to CCNs).
PAC_CONFIRM_DAYS = 183


def confirm_pac(deals: list[dict]) -> int:
    index: dict = {}
    for d in deals:
        if d.get("source_type") == "chow" and d.get("facility_type") in PAC_FACILITY_TYPES:
            when = _day(d.get("acquisition_date")) or _day(d.get("published_at"))
            for c in d.get("provider_ccns") or []:
                index.setdefault(c, []).append((when, d))
    n = 0
    for d in deals:
        if (d.get("source_type") == "chow" or d.get("facility_type") not in PAC_FACILITY_TYPES
                or d.get("deal_type") != "ownership_change" or d.get("status") == "confirmed"
                or d.get("id") in STATUS_OVERRIDES):
            continue
        when = _day(d.get("acquisition_date")) or _day(d.get("published_at"))
        if not when:
            continue
        hits = [(w, c) for ccn in d.get("provider_ccns") or [] for w, c in index.get(ccn, [])
                if w and abs((w - when).days) <= PAC_CONFIRM_DAYS
                and not same_party(c.get("buyer"), d.get("seller"))]
        if not hits:
            continue
        w, c = min(hits, key=lambda h: abs((h[0] - when).days))
        kind = "hospice" if d.get("facility_type") == "hospice" else "hospital"
        d["status"] = "confirmed"
        d["status_detail"] = (f"Confirmed: CMS's {kind} owner records show {c.get('buyer') or 'a new owner'} "
                              f"as owner from {w.isoformat()}")
        d.pop("assumed_closed", None)
        n += 1
    return n

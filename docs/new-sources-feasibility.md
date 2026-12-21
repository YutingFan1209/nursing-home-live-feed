# New sources after bankruptcy: feasibility (2026-12-18)

Three candidates checked on Dec 18: state WARN layoff notices, state health care
transaction notice laws, and HUD Section 232 insured loans. All free; robots.txt
checked for every site that would be read by script.

## 1. HUD Section 232 insured loans: build

- **Where:** HUD "Insured Multifamily Mortgages", monthly Excel files
  (`hud.gov/sites/default/files/Housing/documents/FHA-BF90-RM-A.xlsx` active,
  `...-T.xlsx` terminated). robots.txt allows `/sites/`.
- **What it has:** property name, city, state, zip, units, initial and final
  endorsement dates, original mortgage amount, holder and servicer (the lender),
  Section of Act code. Section 232 rows are split into nursing homes, assisted
  living and board and care.
- **Fresh:** the Dec 18 download runs to Nov 24, 2026.
- **Volume:** about 390 Section 232 loans a year (2025: 382, 2026: 393); 256 since
  June 2026.
- **Value measured:** of the 256 loans since June 2026, 91 matched a CMS home by
  name and city (score 88+), and 37 of those homes had a card in the two years
  before the loan. HUD loans mostly refinance a recent purchase, so they confirm
  sales and add the lender and amount. The other 54 are leads: a refinancing, or a
  sale we missed (e.g. 5 Civita Care Centers in CT).
- **Limit:** "Pur/Refin" doesn't say whether the loan financed a purchase. About
  two-thirds of rows (mostly assisted living) don't match a CMS home by name.

## 2. State WARN layoff notices: watch list, not cards

- **Where:** Stanford Big Local News `warn-scraper` (Apache 2.0, PyPI), 39 states.
  Virginia's scraper uses a stealth browser, so it's excluded (no bot-wall bypass).
  Its FL and MI scrapers failed on Dec 18; IL's site disallows only SemrushBot.
- **Volume measured (7 states, CA NY OH NJ TX IL WA):** of about 4,300 notices
  since 2025, 55 carry care words in the employer name. Of those, roughly 10 are
  nursing homes or assisted living. Most are closures, hospitals or home care.
- **Best example:** Optalis Professional Services, Pickaway Manor (Circleville OH,
  CCN 365556), filed 2026-04-29 for 122 workers on 2026-06-30: "Pickaway manor
  has hired a new management company". That's a manager change, which we keep
  apart from buyers, and it wasn't on the site.
- **Verdict:** low yield for sales. Worth a cheap weekly read that flags notices
  naming a CMS home (closures and operator or manager changes) for a person to
  check, without making cards automatically.

## 3. State health care transaction notice laws: mostly closed

| State | Nursing homes covered | Notices public | Verdict |
|---|---|---|---|
| CA (OHCA) | yes, SNF notices kept | yes | already live (`scraper/con_ca.py`) |
| OR (HCMO) | no: OHA does not review long-term or residential care | yes | skip; SNF operators show up only in wider deals (Pennant/Signature) |
| NY (PHL 45-A) | unclear; 11 notices total by May 2025 | summaries posted | skip; NY CON apps and PHHPC agendas already cover NY homes |
| MA (HPC MCN) | providers over the revenue threshold | form posted | low; DPH's own nursing home closure / ownership change page is the better MA source |
| IN (IC 25-1-8.5) | — | confidential | closed |
| WA (RCW 19.390) | hospitals and provider organizations | quarterly AG list from 2026 | skip; WA homes come from the licence-number diff |
| MN (145D) | nursing homes and assisted living excluded | — | closed |
| CT, IL, NV, NM, CO, RI, ME, VT | hospitals / practices / not stated | not posted | closed for now |

The only follow-up worth a small scraper: Massachusetts DPH "Information about
nursing home closures", which lists pending nursing home ownership changes (an
undated search snippet said none were pending; the page itself wasn't read).

Sources: McGuireWoods pre-transaction notice tracker; Bass Berry 2026 session
summary; OHA HCMO FAQ; NY DOH material transactions page; Indiana AG reporting
FAQ; HUD multifamily insured mortgages page.

## Built 2026-12-18 (person chose all three)

- HUD: `scraper/hud_loans.py` (monthly, table `hud_loans`). First load: 4,056
  Section 232 loans, 1,732 tied to a CMS home (city words dropped, portfolio
  prefixes like "EXTENDICARE16-" stripped, a one-word name must match whole).
  14 sale cards get a HUD loan note; 35 leads in `data/hud_loan_leads.csv`.
- WARN: `scraper/warn_notices.py` (weekly, 40 states listed). First read: 37
  states read, MI / MS / TN failed in warn-scraper itself (MS needs camelot,
  not installed). 8 care notices in the last 90 days; homes tied by street
  address + city, by name within the city, or an exact name statewide.
- MA DPH page: mass.gov answers scripts with "Not allowed" (403). Read in the
  person's own Chrome on 2026-12-21: "There are no nursing home ownership changes
  pending at this time"; the newest closure listed is Berkeley Retirement Home
  (Aug 2025), so the page is rarely updated. No scraper: a one-minute look in the
  monthly own-Chrome round (https://www.mass.gov/info-details/information-about-nursing-home-closures,
  section "Pending nursing home change of ownership in Massachusetts").

## Round 2 (2026-12-18): chain changes and NPI registrations

**CMS chain changes: built as a watch list.** CMS's archive answers scripts
with 403, so past changes can't be measured. `pipeline/chain_changes.py` keeps
each home's chain in `cms_chain_history` (seeded with 14,717 homes on Dec 18)
and logs CHAIN WATCH lines when a home moves to another chain; the first ones
can show up at the January Provider Information load.

**NPI registrations (NPPES weekly files): strong.** download.cms.gov publishes a
weekly incremental file (6.6 MB zip; no robots.txt). In the week of Dec 7-13,
2026: 7,125 organization NPIs, 73 new nursing facility / assisted living NPIs,
15 of them at the street address of an existing CMS home. 8 are new "OPCO,
LLC" companies at Pennsylvania homes (Care Pavilion, Cliveden, Milton, York,
Tucker House, Parkhouse, Maplewood, Watsontown) whose last card is the June
2025 change to "CL / CP / MA / TH Operating": a second operator change we have
no card for. Others: Hazen AR Opco (Maple Healthcare), Parma Rehab LLC (OH),
Careview Transitional Care of Weston (WI), Little River (AR), Warrensville
Rehab (OH). A new NPI can also be an internal re-registration, so each needs a
check against CMS / state records before it is called a sale.

**State LLC registries: not built (2026-12-21).** Florida's daily filings come only
over SFTP with a login, so the person would have to download them. New York's
corporation list (data.ny.gov n9v6-gdp6) is open: buyer LLCs were registered from 3
weeks (Smithtown Acquisition I) to 10 months (Pawling SNF) to 2+ years (Bay Shore and
Rockaway OPCO, shells formed together in 2024) before our first signal, and 3 of 10
weren't in it at all. Of 38 new entities with care words in Sep-Nov 2026, nearly all
were therapy practices, nurses' PLLCs and animal rescues; a registration has no
facility address to tie it to a home. The NPI file catches the same companies once
they register at a home's address.

**NPI grouping (2026-12-21, person's choice).** New operator NPIs in one weekly file
with the same authorized official and state become one card. On Dec 7-13 the same
official signed 8 "<Home> OPCO, LLC" NPIs at the 8 "PA 8 Master Tenant" homes (card
4e7b7743). The official's name is used only for grouping, never shown.

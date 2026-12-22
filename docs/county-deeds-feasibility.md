# County deed records: feasibility (2026-12-22)

Question: can county deed records show nursing home sales before CMS does, and
can we read them without scraping portals that forbid it?

## What a deed catches

A deed records a change of **building** ownership. Many nursing home deals
only change the operator (a new licensee leases the building), and those
leave no deed: the three Philadelphia operator changes in CMS's CHOW file
since 2025 (Maplewood, Care Pavilion, Graduate) had no deed at the time.
So deeds are a complement to the CHOW file, licence lists and UCC filings,
not a replacement: they catch propco sales, sale-leasebacks and REIT
purchases, which the operator-side sources often miss.

Mortgages are recorded at the same place, often the same day as the deed,
which overlaps with what the UCC searches already find.

## Test: Philadelphia, every nursing home address, 2024 on

Philadelphia's Real Estate Transfer data (OpenDataPhilly, `rtt_summary` on
phl.carto.com) is free, has an SQL API, and lists grantors, grantees,
document type, recording date and consideration. One query per address for
the city's 47 nursing homes (25 s in all):

| Home | Recorded | What | Did we have it? |
|---|---|---|---|
| Pennypack Rehab (395135) | 2026-01-22 | Deed to Pennypack Garden Realty LLC ($10) + BLKM Funding mortgage | **No** |
| Fairview Rehab (395782) | 2026-02-02 | Deed to Fairview Garden Realty LLC ($10) + BLKM Funding mortgage | **No** |
| Independence Rehab (395330) | 2025-10-16 | Deed to 600 W Cheltenham Propco ($10M) + DMT mortgage | Yes, UCC card the same month |
| Cliveden (395852) | 2025-06-02 | Deed from a G&E HC REIT II entity ($13.2M) + Capital Funding mortgage | Yes |
| West Park (395686) | 2024-08-07 | Deed from St Ignatius Nursing Home ($9.9M) | No (older) |
| York (395687) | 2025-06-06 | Capital Funding mortgage | No |
| University City (395722) | 2025-09-16 | Truist mortgage | No (only a 2022 loan) |
| Accela Somerton (395084), Roosevelt (395537) | 2026 | Mortgages | Yes, UCC cards |

Pennypack and Fairview: the same pattern on the same two months (a "Garden
Realty" grantee, a $10 deed, a BLKM Funding mortgage whose borrowers include
an "… Acquisition" company), while CMS still shows the same operator group
at both. Likely a sale of the buildings to a new landlord with the operator
staying, or a related-party restructuring: a lead for a person to check,
not yet a card.

Takeaway: in one city, deed records found 2 recent building transfers and 2
mortgages we have nothing on, and matched the date of the UCC filings where
we had them.

## Where deed data is open (no portal scraping)

| Place | Data | Names? | Notes |
|---|---|---|---|
| Philadelphia | OpenDataPhilly RTT (`rtt_summary`, SQL API) | Grantor + grantee | Tested above; also has UCC fixture filings |
| New York City | ACRIS on NYC Open Data (master `bnx9-e6tj`, parties `636b-3b5g`, legals `8h5j-fqxa`) | Full party names | Socrata API; join on document_id |
| Cook County, IL | Assessor parcel sales (`wvhk-k5uv`) | Buyer + seller | By PIN: needs each home's PIN |
| Allegheny County, PA | WPRDC property sales | **No** (date, price, parcel) | Flags a sale, no parties |

Most other counties put deeds behind recorder portals (often with terms that
forbid automated searches, per-page fees or captchas); those would need the
same robots/terms check as the UCC states before anything is built.

## Cook County deed parties (checked 2026-12-22)

The Assessor's sales data leaves buyer and seller blank on many sales (3 of
the first 4). The deeds themselves are on the Clerk's recordings search
(crs.cookcountyclerkil.gov): its robots.txt allows general access, but the
Clerk's website disclaimer excludes "use of data mining, use of robots or
Bots, or use of other data gathering and extraction tools". So no script,
and no Claude-driven browser either: a person looks up a sale by PIN by hand.

## Options

1. **Philadelphia + NYC + Cook, monthly, free.** Map each nursing home in those
   places to its parcel or address once, then query new deeds and mortgages
   since the last run; new ones become held cards ("building sold" or "new
   mortgage") or watch-list lines. Roughly a day to build.
2. **Watch list only** for a start: write new deeds at nursing home addresses to
   `data/deed_watch.csv`, like the WARN and HUD lists, and see a few months'
   yield before making cards.
3. **Leave it** and pick up only what UCC filings already catch.

**Decided 2026-12-22: option 2** (the person chose the watch list). Built as
`scraper/deed_watch.py`, run monthly from `main.py`. Whether building-only
sales with the same operator belong on the site is still open (a question for the reviewer).

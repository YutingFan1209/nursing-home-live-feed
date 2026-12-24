# Bankruptcy filings as a source: feasibility (2026-12-17)

Why: operator bankruptcies often lead to home sales (a court-approved sale under
section 363, usually with a stalking-horse bidder and an auction). Example
already on the site: Redeemer Health's two Pennsylvania homes, with Accela as
baseline bidder and an auction on Jan 27, 2027, found through the news.

## Routes checked

| Route | Free? | Automated access | Verdict |
|---|---|---|---|
| **Court RSS feeds** (`https://ecf.<court>.uscourts.gov/cgi-bin/rss_outside.pl`) | Yes, no login | No robots.txt (404); official public feed | **Use.** 71 of 93 bankruptcy courts publish one |
| CourtListener API (Free Law Project) | Yes | Needs a free account token (the person creates it); search returns 401 without one | Possible second route for history and search; not needed to start |
| Claims-agent case sites: Kroll, Omni | Yes | robots.txt allows `*` but disallows ClaudeBot and says `ai-train=no, use=reference`, with no grant for AI input | Don't automate. A person can read a case page by hand |
| Claims-agent case sites: Epiq, Verita (KCC) | Yes | Cloudflare challenge on robots.txt itself | Not automatable (no bot-wall bypass) |
| Stretto | Yes | robots.txt allows everything but /wp-admin | Possible for single case pages later |
| PACER | $0.10 a page, $0.12 from Jan 1, 2027 | Login; official search API | Don't scrape. Use for single cases: see "PACER itself" below (checked 2026-12-24) |

## What the RSS feeds give

- Every docket entry in the court **for the last 24 hours only** (Delaware 593 items, New Jersey 1,495, SDNY 993 on Dec 17), with case number, debtor name, chapter and entry type (e.g. "Voluntary Petition", "Motion to Sell", "Notice of Auction", "Order Approving Sale").
- Most entries are Chapter 13 and 7 consumer cases. Filtering to Chapter 11 plus health care words in the debtor name (nursing, rehab, health care, senior, hospice, home health, care center) plus our known operator names leaves a handful a day.
- No document text without PACER. A feed entry is a signal ("X filed Chapter 11", "motion to sell Y"). Buyer and price usually come from the news or a free claims-agent page, read by a person.

**Rechecked 2026-12-24:** 14 of the courts listed below now return entries: ilnb, ilsb, mab, mnb, vaeb, ganb, ohnb,
utb, alnb, insb, pawb, nvb, tnwb, lawb. Added to the daily capture the same day (86 courts). Still missing: S.D. Texas (404, Houston),
E.D. New York, W.D. Michigan, E.D. North Carolina and N. Mariana Islands (empty), Puerto Rico (connection reset);
Guam answers with 2 entries, none Chapter 11.

**Courts without a usable feed** (no feed, or empty on Dec 17): Southern District of Texas (Houston, a major Chapter 11 venue), Eastern District of New York, Northern and Southern Illinois, Massachusetts, Minnesota, Eastern Virginia, Utah, Northern Alabama, Southern Indiana, Western Pennsylvania, Western Michigan, Nevada, Eastern North Carolina, Western Tennessee, Puerto Rico, Guam, Northern Mariana Islands, Northern Georgia, Western Louisiana, Northern Ohio (timed out). Northern Texas timed out but returned items.
Houston matters most: large health care Chapter 11s are often filed there or in Delaware or New Jersey.

## The constraint: a 24-hour window

A feed only shows the last day, so a run must happen **every day** or entries are lost. The pipeline is run by hand every two days or so (the daily job is off on purpose). Options:

1. A small daily job that only saves the 71 feeds' Chapter 11 entries to `data/` (about 71 requests, no Claude, under a minute). The pipeline reads the saved entries when it next runs.
2. Run only when the pipeline runs and accept gaps (about half of all days missed).
3. Use CourtListener, which keeps feed history, instead (needs the person's free account token).

**Decided 2026-12-17: option 1.** Live: `scraper/bankruptcy_rss.py` + `scripts/bankruptcy_capture.py`, run daily at 20:00 by launchd (`scripts/com.nursinghome.bankruptcy.plist`, installed in ~/Library/LaunchAgents). Saved: every entry of a health care-named debtor plus petitions and sale events of any Chapter 11 case (about 60 KB a day; all Chapter 11 entries would be about 1 MB). The pipeline's SOURCE HEALTH check warns when the last capture is 2+ days old. First day: 72 courts, 166 entries, among them Inspired Healthcare Capital Holdings (N.D. Tex.), the seller on the Orchard at Brookhaven card.

## Next: turning entries into cards (not built yet)

- `scraper/bankruptcy_rss.py`: read the 71 feeds; keep Chapter 11 entries whose debtor matches the health care words or a known operator/seller name in the DB; store each new case once, plus later entries of sale motions, auction notices and sale orders.
- A card only when there is a sale signal (sale motion, stalking-horse, auction, sale order), shown as "expected"; a bare petition is a watch-list item, not a card.
- Feed polite use: one request per court per day, 1 s apart.

## PACER itself (checked 2026-12-24)

**Verdict: don't scrape it. The free court feeds already say when something is filed; use PACER by hand to read the
sale papers of the few cases that matter.**

- **Rules.** Scripts aren't banned: PACER asks commercial users who scrape to do large pulls 6 p.m.-6 a.m. Central.
  Collecting data in a way that avoids billing is prohibited, repeated automated use of the free parts counts as misuse,
  and accounts that cause disruption can be suspended ([policy](https://pacer.uscourts.gov/policy-procedures),
  [developer page](https://pacer.uscourts.gov/file-case/developer-resources)).
- **Cost.** $0.10 a page, at most $3 per document or docket sheet; searches have no cap and a search with no match still
  costs a page. Nothing is owed up to $30 a quarter. From Jan 1, 2027: $0.12 a page (so $3.60 per document) and
  $40 a quarter ([notice](https://www.azb.uscourts.gov/news/pacer-temporary-fee-increase-effective-jan-1-2027)).
- **Official API (PACER Case Locator).** Finds cases and parties by name, court, chapter and filing date, 54 results a
  page, every search billed. It has a free test environment. Its two searches (case, party) return no docket entries or
  documents, so it can't show a sale motion, buyer or price
  ([guide](https://pacer.uscourts.gov/help/pacer/pacer-case-locator-pcl-api-user-guide)).
  Its one real use here: new Chapter 11 cases in Houston, which has no feed.
- **Research fee exemption.** For scholarly projects of limited scope, not for redistribution on the internet or
  commercial use ([page](https://pacer.uscourts.gov/my-account-billing/billing/fee-exemption-request-researchers)).
  A public site is a poor fit; ask the courts before relying on it.
- **CourtListener.** Free account: 5 docket alerts and 5 daily search alerts by email, 125 API calls a day
  ([tiers](https://free.law/membership/)). Its API terms exclude building tools for organizations, non-profits included
  ([terms](https://free.law/membership/allowed-api-usage/)), so ask them before wiring it in. Its PACER purchase API
  adds what is bought to their public archive and doesn't work with accounts that have MFA on.

What a case costs: docket sheet + sale motion + sale order is at most $10.80 at 2027 prices, so about 3 cases a quarter
stay within the free $40, more when the papers are short. In the first week of capture, 28 cases were in scope and
1 open case had a sale filing (Remember Me Senior Care, E.D. Tenn. 1:25-bk-10451).

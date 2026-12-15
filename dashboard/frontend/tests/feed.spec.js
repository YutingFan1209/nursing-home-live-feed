import { test, expect } from "@playwright/test";
import { open, card, columns, IDS, fixture } from "./helpers.js";
import { nameOverlap, sameName, uccWhyNow, mergeUccDuplicates, groupUccBatches, statusMeaning } from "../src/derive.js";

// Column roles, in order: who, counterparty, where, when
const ROLE_LABELS = [
  /^(Buyer|Lender|Operator)$/,
  /^(Seller|Borrower|Landlord or prior operator|Prior operator|Filed against \(individual\))$/,
  /^(Facility|Facilities|Home|Possible homes( \(\d+\))?)$/,
  // date roles from src/derive.js primaryDate
  /^(Effective|Expected close|Expected close \(in filing\)|Filed|Reported|Decision posted|Council vote|Deal date in source)$/,
];

test.describe("cards", () => {
  test("(a) every card shows four labeled columns in the same order; UCC cards show lender and filing date, nothing more", async ({ page }) => {
    let ucc = 0;
    for (const tab of ["", "financing"]) {
      await open(page, `scope=1${tab ? `&tab=${tab}` : ""}`);
      const cards = page.locator('article[id^="record-"]');
      const n = await cards.count();
      expect(n).toBeGreaterThan(0);
      for (let i = 0; i < n; i++) {
        const id = await cards.nth(i).getAttribute("id");
        if (await cards.nth(i).getAttribute("data-source") === "ucc") {
          ucc++;
          const text = await cards.nth(i).innerText();
          expect(text, id).toMatch(/Lender\s*\S/);
          expect(text, id).toMatch(/Filed [A-Z][a-z]{2} \d{1,2}, \d{4}/);
          // the face stays short: the filing number and portal link live in Details
          expect(text, id).not.toMatch(/Filings? #\S+/);
          expect(text.split("\n").filter(l => l.trim()).length, `${id} face lines`).toBeLessThanOrEqual(5);
          continue;
        }
        const cols = await columns(cards.nth(i));
        expect(cols.map(c => c.label), id).toHaveLength(4);
        cols.forEach((c, j) => {
          expect(c.label, `${id} column ${j + 1}`).toMatch(ROLE_LABELS[j]);
          expect(c.value, `${id} column ${j + 1} value`).not.toBe("");
        });
      }
    }
    expect(ucc, "fixture has a UCC card").toBeGreaterThan(0);
  });

  test("(b) missing values say why, never blank", async ({ page }) => {
    await open(page, "scope=1");
    const cols = async (id) => columns(card(page, id));
    expect((await cols(IDS.undisclosedBuyer))[0]).toEqual({ label: "Buyer", value: "Undisclosed" });
    expect((await cols(IDS.lease))[0]).toEqual({ label: "Operator", value: "Not named in source" });
    expect((await cols(IDS.lease))[1].value).toBe("Not reported");
    expect((await cols(IDS.oldCon))[1]).toEqual({ label: "Seller", value: "Not reported" });
    await open(page, "scope=1&tab=financing");
    expect((await cols(IDS.acqFinancing))[1]).toEqual({ label: "Borrower", value: "Not reported" });
  });

  test("(c) a pending sale never says Confirmed, collapsed or expanded", async ({ page }) => {
    await open(page);
    for (const id of [IDS.pendingSale, IDS.undisclosedBuyer]) {
      const c = card(page, id);
      await expect(c).toContainText("Expected");
      await c.getByRole("button", { name: "Details" }).click();
      await expect(page.locator(`#details-${id}`)).toBeVisible();
      expect(await c.innerText()).not.toMatch(/confirmed/i);
    }
  });

  test("(d) UCC filings against a person say so, and never Confirmed", async ({ page }) => {
    await open(page, "tab=financing");
    const c = card(page, IDS.individualUcc);
    await expect(c).toContainText("Filed against an individual");
    expect(await c.innerText()).not.toMatch(/\bConfirmed\b/);
  });
});

test("(e) tabs switch and their counts match the cards shown", async ({ page }) => {
  await open(page);
  const tabs = page.getByRole("tab");
  await expect(tabs).toHaveCount(2);
  for (let i = 0; i < 2; i++) {
    await tabs.nth(i).click();
    await expect(tabs.nth(i)).toHaveAttribute("aria-selected", "true");
    await expect(tabs.nth(1 - i)).toHaveAttribute("aria-selected", "false");
    const count = Number((await tabs.nth(i).locator("span").innerText()).replace(/,/g, ""));
    await expect(page.locator('article[id^="record-"]')).toHaveCount(count);
  }
  // fixture: 6 ownership-type records, 2 financing (the UCC loan and the news
  // acquisition financing). Since 2026-11-12 the export decides scope, so the
  // default view hides only hospice/rehab (care filter), not senior living
  await expect(tabs.nth(0)).toContainText("6");
  await expect(tabs.nth(1)).toContainText("2");
});

test("(e2) arrow keys move between tabs and the panel follows", async ({ page }) => {
  await open(page);
  const tabs = page.getByRole("tab");
  await tabs.nth(0).focus();
  await page.keyboard.press("ArrowRight");
  await expect(tabs.nth(1)).toBeFocused();
  await expect(tabs.nth(1)).toHaveAttribute("aria-selected", "true");
  await expect(page.getByRole("tabpanel")).toHaveAttribute("aria-labelledby", await tabs.nth(1).getAttribute("id"));
  await expect(card(page, IDS.individualUcc)).toBeVisible();
});

test.describe("(f) keyboard", () => {
  // Tab from the top of the page until the button has focus, then Enter, Escape
  async function tabTo(page, name) {
    const target = page.getByRole("button", { name });
    for (let i = 0; i < 40; i++) {
      await page.keyboard.press("Tab");
      if (await target.evaluate(el => el === document.activeElement)) return target;
    }
    throw new Error(`Tab never reached ${name}`);
  }
  for (const [name, re] of [["More filters", /More filters/], ["About this data", /About this data/]]) {
    test(`${name} opens with Enter and closes with Escape`, async ({ page }) => {
      await open(page);
      const btn = await tabTo(page, re);
      await expect(btn).toHaveAttribute("aria-expanded", "false");
      await page.keyboard.press("Enter");
      await expect(btn).toHaveAttribute("aria-expanded", "true");
      await expect(page.locator(`[id="${await btn.getAttribute("aria-controls")}"]`)).toBeVisible();
      await page.keyboard.press("Escape");
      await expect(btn).toHaveAttribute("aria-expanded", "false");
      await expect(btn).toBeFocused();
    });
  }
});

test("(g) Details has four sections (UCC: three groups) and a working permalink", async ({ page }) => {
  await open(page);
  const id = IDS.pendingSale;
  await card(page, id).getByRole("button", { name: "Details" }).click();
  const details = page.locator(`#details-${id}`);
  await expect(details.locator("h3")).toHaveText(["Transaction overview", "Verification", "Narrative context", "Source documentation"]);
  const link = details.getByRole("link", { name: "Permalink to this record" });
  const href = await link.getAttribute("href");
  expect(href).toMatch(new RegExp(`\\?id=${id}$`));
  await page.goto(href);
  await expect(page.getByRole("region", { name: "Single record" }).locator(`#record-${id}`)).toBeVisible();

  // UCC-1: the filing / what we matched / about this record (collapsed)
  await open(page, "tab=financing");
  const u = IDS.individualUcc;
  await card(page, u).getByRole("button", { name: "Details" }).click();
  const ud = page.locator(`#details-${u}`);
  await expect(ud.locator("h3")).toHaveText(["The filing", "What we matched, and how sure we are", "About this record"]);
  await expect(ud).toContainText("Recorded with the state; we have not checked whether it has since lapsed or been terminated.");
  // no collateral text and no inferred guess: no collateral row at all
  await expect(ud).not.toContainText("Collateral");
  await expect(ud).toContainText("FiledSep 25, 2026 · found Oct 2");
  // possible homes are linked rows: "Name · City, ST (CCN …)"
  await expect(ud.getByRole("link", { name: /\(CCN 335063\)$/ })).toHaveAttribute("href", "?ccn=335063");
  await expect(ud.getByRole("link", { name: /NY UCC-1 filing #20260925130862-8/ })).toBeVisible();
  const text = await ud.innerText();
  for (const gone of [/^Type\b/m, /^Source type/m, /^Sources\b/m, /^Location/m, /^Facility type/m, /Narrative context/, /Linked CMS owner/, /Found by tracker/])
    expect(text, `${gone} should not be in UCC Details`).not.toMatch(gone);
  await expect(ud.getByText(u, { exact: true })).toBeHidden();
  await ud.getByText("About this record").click();
  await expect(ud.getByText(u, { exact: true })).toBeVisible();
  const uhref = await ud.getByRole("link", { name: "Permalink to this record" }).getAttribute("href");
  expect(uhref).toMatch(new RegExp(`\\?id=${u}$`));
});

test("(h) no horizontal scroll at 375px", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  const noScroll = async (what) => {
    const [sw, cw] = await page.evaluate(() => [document.documentElement.scrollWidth, document.documentElement.clientWidth]);
    expect(sw, `${what}: scrollWidth ${sw} > clientWidth ${cw}`).toBeLessThanOrEqual(cw);
  };
  await open(page, "scope=1");
  await noScroll("default view");
  await page.getByRole("button", { name: /About this data/ }).click();
  await noScroll("About menu open");
  await card(page, IDS.cmsSale).getByRole("button", { name: "Details" }).click();
  await noScroll("Details open");
  await open(page, "scope=1&tab=financing");
  for (const d of fixture.deals.filter(x => x.id === IDS.individualUcc || x.id === IDS.acqFinancing))
    await card(page, d.id).getByRole("button", { name: "Details" }).click();
  await noScroll("financing tab, Details open");
});

test("(i) a UCC link that only reaches a search page copies the filing number", async ({ page, context }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await context.route(/bizfileonline\.sos\.ca\.gov/, route => route.fulfill({ body: "portal" }));
  const ca = { ...fixture.deals.find(d => d.id === IDS.individualUcc), ucc_state: "CA",
    ucc_filing_number: "U260079323028", ucc_search_page: true,
    source_url: "https://bizfileonline.sos.ca.gov/search/ucc" };
  await page.route(/deals\.json/, route => route.fulfill({
    json: { ...fixture, deals: fixture.deals.map(d => d.id === ca.id ? ca : d) } }));
  await page.goto("./?tab=financing");
  await card(page, ca.id).getByRole("button", { name: "Details" }).click();
  const details = page.locator(`#details-${ca.id}`);
  const popup = page.waitForEvent("popup");
  await details.getByRole("link", { name: /CA UCC-1 filing #U260079323028/ }).click();
  await popup;
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe("U260079323028");
  await expect(details.getByRole("status")).toContainText("paste it into the portal's search box");
});

test("(j) the CSV download has a UTF-8 BOM and the Excel download is a workbook", async ({ page }) => {
  await open(page);
  for (const [name, start] of [["↓ CSV", [0xEF, 0xBB, 0xBF]], ["↓ Excel", [0x50, 0x4B, 0x03, 0x04]]]) {
    const download = page.waitForEvent("download");
    await page.getByRole("button", { name }).click();
    const file = await download;
    const bytes = await new Promise(async resolve => {
      const chunks = [];
      (await file.createReadStream()).on("data", c => chunks.push(c)).on("end", () => resolve(Buffer.concat(chunks)));
    });
    expect([...bytes.subarray(0, start.length)]).toEqual(start);
    expect(file.suggestedFilename()).toMatch(name === "↓ CSV" ? /\.csv$/ : /\.xlsx$/);
  }
});

test("(k) a UCC filing's collateral shows in Details, quoted", async ({ page }) => {
  const ri = { ...fixture.deals.find(d => d.id === IDS.individualUcc), ucc_state: "RI",
    ucc_collateral: "All assets of Debtor, whether now owned or hereafter acquired, and all proceeds thereof." };
  await page.route(/deals\.json/, route => route.fulfill({
    json: { ...fixture, deals: fixture.deals.map(d => d.id === ri.id ? ri : d) } }));
  await page.goto("./?tab=financing");
  await card(page, ri.id).getByRole("button", { name: "Details" }).click();
  await expect(page.locator(`#details-${ri.id}`)).toContainText(
    "Collateral (as filed)All assets of Debtor, whether now owned or hereafter acquired, and all proceeds thereof. · quoted from the state's filing page");
});

test("(k2) long collateral starts at three lines and expands", async ({ page }) => {
  const long = Array.from({ length: 12 }, (_, i) => `(${i + 1}) all equipment, inventory and general intangibles of the Healthcare Facility;`).join("\n");
  const ri = { ...fixture.deals.find(d => d.id === IDS.individualUcc), ucc_state: "RI", ucc_collateral: long };
  await page.route(/deals\.json/, route => route.fulfill({
    json: { ...fixture, deals: fixture.deals.map(d => d.id === ri.id ? ri : d) } }));
  await page.goto("./?tab=financing");
  await card(page, ri.id).getByRole("button", { name: "Details" }).click();
  const details = page.locator(`#details-${ri.id}`);
  const text = details.getByText("(1) all equipment", { exact: false });
  const clamped = (await text.boundingBox()).height;
  await details.getByRole("button", { name: "show all" }).click();
  expect((await text.boundingBox()).height).toBeGreaterThan(clamped * 2);
  await expect(details.getByRole("button", { name: "show less" })).toHaveAttribute("aria-expanded", "true");
});

test("(l) UCC Details leave out the written-from-record narrative (the groups above cover it)", async ({ page }) => {
  const d = { ...fixture.deals.find(x => x.id === IDS.individualUcc), summary: null,
    ucc_narrative: "Likely refinancing: the borrower had an earlier loan from a different lender." };
  await page.route(/deals\.json/, route => route.fulfill({
    json: { ...fixture, deals: fixture.deals.map(x => x.id === d.id ? d : x) } }));
  await page.goto("./?tab=financing");
  await card(page, d.id).getByRole("button", { name: "Details" }).click();
  const details = page.locator(`#details-${d.id}`);
  await expect(details).toBeVisible();
  await expect(details).not.toContainText(d.ucc_narrative);
  await expect(details).not.toContainText("Narrative context");
});

test("(m) UCC card logic: names, why-now lines, duplicates, batches", () => {
  // names: one repeated name is hidden, a second entity is not
  expect(sameName("Alpine Manor OpCo LLC", "ALPINE MANOR NURSING CENTER")).toBe(true);
  expect(sameName("X Realty LLC; Alpine Manor OpCo LLC", "Alpine Manor Nursing Center")).toBe(false);
  expect(nameOverlap("Sunrise Holdings LLC", "Bayview Care Center")).toBe(0);

  // why now: a CMS fact first, the reading second, nothing invented
  const sale = { acquisition_date: "2026-04-15", cms_sale: { date: "2026-01-01", buyer: "B", seller: "S" },
    ucc_context: { label: "Likely purchase financing" }, ccns: ["1"] };
  expect(uccWhyNow(sale)).toEqual([{ tag: "Per CMS", text: "Filed 3 months after a sale CMS recorded to B (from S), effective 2026-01-01." }]);
  expect(uccWhyNow({ ...sale, cms_sale: { ...sale.cms_sale, date: "2026-04-25" } })[0].text).toMatch(/^Filed 10 days before/);
  expect(uccWhyNow({ acquisition_date: "2026-04-15", ucc_context: { owner_since: "2015-07-20", label: "Likely refinancing with a new lender" }, ccns: ["1"] }))
    .toEqual([{ tag: "Per CMS", text: "CMS lists the home's current owner since 2015-07-20." },
              { tag: "Inferred", text: "Likely refinancing with a new lender." }]);
  expect(uccWhyNow({ acquisition_date: "2026-04-15", ucc_context: { owner_since: "2015-07-20" }, ccns: ["1", "2"] })).toEqual([]);
  expect(uccWhyNow({ acquisition_date: "2026-04-15" })).toEqual([]);

  // duplicates merge on lender + day + first CCN; batches need 3+; unknown (NJ) lenders never group
  const f = (id, lender, ccn, day = "2026-10-27") => ({ id, source_type: "ucc", lender, published_at: day, ccns: ccn ? [ccn] : [] });
  const merged = mergeUccDuplicates([f("a", "HUD", "1"), f("b", "HUD", "1"), f("c", "HUD", "2"), f("d", "HUD", null)]);
  expect(merged.map(d => d.id)).toEqual(["a", "c", "d"]);
  expect(merged[0].merged.map(d => d.id)).toEqual(["a", "b"]);
  const nj = "Not available — NJ UCC search doesn't return lender names";
  const items = groupUccBatches([f("n1", nj, "7"), f("n2", nj, "8"), f("n3", nj, "9"), ...merged, f("x", "Bank", "5")]);
  expect(items.map(i => i.batch ? i.batch.map(d => d.id).join("+") : i.id)).toEqual(["n1", "n2", "n3", "a+c+d", "x"]);

  // the status note never claims the filing is still active
  expect(statusMeaning({ source_type: "ucc" })).toBe("Recorded with the state; we have not checked whether it has since lapsed or been terminated.");
});

test("(z) the CCN-matched filter is not read as a home page, old ?ccn=matched links included", async ({ page }) => {
  for (const q of ["match=matched", "ccn=matched"]) {
    await open(page, `scope=1&${q}`);
    const cards = page.locator('article[id^="record-"]');
    expect(await cards.count(), q).toBeGreaterThan(0);
    await expect(page.getByRole("combobox", { name: "CCN status" }), q).toHaveValue("matched");
  }
});

test("(week) This week lists the records found Monday-Sunday, with counts and the biggest deals linked", async ({ page }) => {
  // fixture records found Oct 8 2026 (a Thursday) fall in the week of Oct 5
  await page.route(/deals\.json/, route => route.fulfill({ json: fixture }));
  await page.goto("./?view=week&w=2026-10-05");
  await expect(page.getByRole("heading", { name: /This week: Oct 5 – Oct 11/ })).toBeVisible();
  await expect(page.getByText(/ownership changes? and \d+ financing record/)).toBeVisible();
  const links = page.locator("article a[href^='?id=']");
  expect(await links.count()).toBeGreaterThan(0);
  await page.getByRole("button", { name: "← Previous week" }).click();
  await expect(page.getByRole("heading", { name: /This week: Sep 28 – Oct 4/ })).toBeVisible();
});

test("(portfolio) one buyer group's homes fold under one card that expands to each home's link", async ({ page }) => {
  const deals = fixture.deals.map(d => ({ ...d }));
  const [lead, other] = [deals.find(d => d.id === IDS.cmsSale), deals.find(d => d.id === IDS.oldCon)];
  lead.portfolio = { buyer: "TEST CARE GROUP", home_count: 2, states: ["PA"], first: "2026-12-01", last: "2026-12-09",
    homes: [{ id: lead.id, facility: "HOME ONE", states: ["PA"], date: "2026-12-01", homes: 1 },
            { id: other.id, facility: "HOME TWO", states: ["PA"], date: "2026-12-09", homes: 1 }] };
  other.portfolio_of = lead.id;
  await page.route(/deals\.json/, route => route.fulfill({ json: { ...fixture, deals } }));
  await page.goto("./");
  await page.locator('article[id^="record-"]').first().waitFor();
  await expect(card(page, other.id)).toHaveCount(0);
  const band = card(page, lead.id);
  await expect(band.getByText(/Test Care Group/)).toBeVisible();
  await band.getByRole("button", { name: /2 records/ }).click();
  await expect(band.locator(`a[href="?id=${other.id}"]`)).toBeVisible();
  await page.goto(`./?id=${other.id}`);
  await expect(page.getByRole("link", { name: "See them all" })).toHaveAttribute("href", `?id=${lead.id}`);
});

// Indiana UCC lender search, run inside the person's own Chrome tab on
// https://inbiz.in.gov/ucc-browse (Claude in Chrome). INBiz has an invisible
// reCAPTCHA on every search, so this only clicks the page's own buttons and
// never replays its API.
//
// Two steps, pasted one after the other:
//   1. Set window.IN_CUTOFF ('YYYYMMDD', the day after the last run's cutoff)
//      and paste this file. It defines window.__inLenders() and
//      window.__inDebtors() and starts step 1: for each lender, a Secured
//      Party "Starts With" Organization search, 100 rows a page, keeping
//      filing numbers >= IN_CUTOFF (IN numbers start with the filing date; the
//      site's own date filter is broken). Poll window.__in.
//   2. When window.__in.status is 'finished', run window.__inDebtors(): opens
//      each kept filing's details page and reads its DEBTOR INFORMATION tab,
//      4 s apart (the site refuses after ~30 quick loads). Poll window.__ind;
//      the rows go to Downloads as in_rows_<timestamp>.txt, and stay in
//      window.__ind.lines (read them from there if the download doesn't land).
// Then: venv/bin/python3 scripts/ingest_lender_rows.py IN ~/Downloads/in_rows_*.txt
//
// INBiz returns a lender's results in an unstable order, so one pass through
// the pages repeats some rows and misses others (2026-12-21: 14 lenders read
// partly, Greystone 105 of 206). Each lender is paged through again, from
// page 1, until every row has been seen or PASSES passes are done; lenders
// still short are listed in window.__in.partial. (The repeat passes were
// added 2026-12-22 and haven't run yet: check partial after the next run.)
{
const CUTOFF = window.IN_CUTOFF;
if (!/^\d{8}$/.test(CUTOFF || '')) throw new Error("set window.IN_CUTOFF = 'YYYYMMDD' first");
const PASSES = 4;
const LENDERS = window.IN_LENDERS || ["SECRETARY OF HOUSING AND URBAN DEVELOPMENT","UNITED STATES DEPARTMENT OF HOUSING","GREYSTONE","LUMENT","NEWPOINT","BERKADIA","LANCASTER POLLARD","ORIX REAL ESTATE CAPITAL","DWIGHT CAPITAL","MONTICELLO","GMCC","CAPITAL FUNDING","CAPITAL FINANCE","MIDCAP","WHITE OAK HEALTHCARE","OXFORD FINANCE","CIBC","BANKWELL","METROPOLITAN COMMERCIAL BANK","OMEGA HEALTHCARE","SABRA","CTW INVESTMENT","CARETRUST","NATIONAL HEALTH INVESTORS","LTC PROPERTIES","WELLTOWER","VENTAS","SECRETARY OF U.S. DEPARTMENT OF HOUSING","FORBRIGHT","VALLEY NATIONAL BANK","VNB NEW YORK","EAST WEST BANK","IKARIA","VIUM CAPITAL","TEXAS CAPITAL BANK","POPULAR BANK","BANK HAPOALIM","ONB DHF","DMT SPE","ECAPITAL","MERCHANTS BANK OF INDIANA","BOKF","ISRAEL DISCOUNT BANK","DIME COMMUNITY BANK","CONNECTONE","YAKAR","DBF SPE"];
const sleep = ms => new Promise(r => setTimeout(r, ms));
const btn = t => [...document.querySelectorAll('button, a, span, li')].find(b => b.textContent.trim() === t && b.offsetParent !== null);
const waitFor = async (fn, ms = 90000) => { const t0 = Date.now(); while (Date.now() - t0 < ms) { const v = fn(); if (v) return v; await sleep(500); } return null; };
const rowsNow = () => [...document.querySelectorAll('tr')].map(tr => [...tr.cells].map(td => td.textContent.trim())).filter(c => /^\d{15}$/.test(c[0] || ''));
// "(1 - 100 of 206)": first row number, last row number, total
const info = () => ((document.querySelector('main')?.textContent || '').match(/\((\d+) - (\d+) of (\d+)\)/) || []);

// Back to page 1 of the current results: the "1" page button if shown, else
// Previous until the first row number is 1
const toFirstPage = async () => {
  if (info()[1] === '1') return true;
  const one = btn('1');
  if (one) { one.click(); if (await waitFor(() => info()[1] === '1' && rowsNow().length, 90000)) { await sleep(2000); return true; } }
  for (let i = 0; i < 60 && info()[1] !== '1'; i++) {
    const pv = btn('Previous') || btn('Prev'); if (!pv) return false;
    const before = info()[1]; pv.click();
    if (!await waitFor(() => info()[1] && info()[1] !== before && rowsNow().length, 90000)) return false;
    await sleep(2000);
  }
  return info()[1] === '1';
};

window.__inLenders = () => {
  window.__in = {status: 'running', done: 0, lender: null, kept: [], total: 0, noresult: [], errors: [], partial: [], extraPasses: 0, stop: false};
  window.__inRun = (async () => {
    for (const lender of LENDERS) {
      if (window.__in.stop) break;
      window.__in.lender = lender;
      try {
        if (!location.pathname.endsWith('/ucc-browse')) { btn('Return to Search')?.click(); await waitFor(() => location.pathname.endsWith('/ucc-browse') && btn('Secured Party Name')); await sleep(1500); }
        btn('Secured Party Name').click(); await sleep(800);
        btn('Starts With').click(); btn('Organization').click(); await sleep(500);
        const inp = await waitFor(() => document.querySelector('input[placeholder="Enter Organization Name..."]'), 10000);
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(inp, lender);
        inp.dispatchEvent(new Event('input', {bubbles: true})); inp.dispatchEvent(new Event('change', {bubbles: true}));
        await sleep(500);
        btn('Search').click();
        const res = await waitFor(() => (location.pathname.includes('search-results') && rowsNow().length) ? 'rows' : (/no (records|results)/i.test(document.querySelector('main')?.textContent || '') ? 'none' : null));
        if (res !== 'rows') { window.__in.noresult.push(lender + ':' + res); window.__in.done++; await sleep(2500); continue; }
        // The page-size control is a <select>: clicking its "100" text does nothing
        const sel = document.querySelector('main select');
        if (sel && info()[3] && +info()[3] > 10) { sel.value = '100'; sel.dispatchEvent(new Event('change', {bubbles: true})); await waitFor(() => rowsNow().length > 10, 90000); await sleep(1500); }
        const seen = new Set(); const totalN = +(info()[3] || 0);
        const take = () => { for (const r of rowsNow()) { if (seen.has(r[0])) continue; seen.add(r[0]); window.__in.total++; if (r[0].slice(0, 8) >= CUTOFF) window.__in.kept.push({n: r[0], sp: r[2], lender}); } };
        for (let pass = 0; pass < PASSES && seen.size < totalN; pass++) {
          if (pass > 0) { window.__in.extraPasses++; if (!await toFirstPage()) break; }
          for (let p = 0; p < 60; p++) {
            take();
            if (seen.size >= totalN) break;
            const nx = btn('Next'); if (!nx) break;
            const before = info()[1]; nx.click();
            if (!await waitFor(() => info()[1] && info()[1] !== before && rowsNow().length, 90000)) break;
            await sleep(2000);
          }
        }
        if (seen.size < totalN) window.__in.partial.push(`${lender}: ${seen.size}/${totalN}`);
      } catch (e) { window.__in.errors.push(lender + ': ' + e.message); }
      window.__in.done++;
      await sleep(3000);
    }
    window.__in.status = 'finished';
  })();
  return LENDERS.length + ' lenders, cutoff ' + CUTOFF;
};

window.__inDebtors = () => {
  const by = {}; for (const k of window.__in.kept) if (!by[k.n]) by[k.n] = k;
  window.__ind = {status: 'running', done: 0, total: Object.keys(by).length, lines: [], fails: []};
  window.__indRun = (async () => {
    for (const n of Object.keys(by).sort()) {
      try {
        // The details page is an in-app route: push it and let the app route
        history.pushState({}, '', '/ucc-browse/details/' + n); dispatchEvent(new PopStateEvent('popstate', {state: {}}));
        const tab = () => [...document.querySelectorAll('button, a, [role=tab]')].find(b => b.textContent.trim() === 'DEBTOR INFORMATION');
        if (!await waitFor(() => tab() && document.querySelector('main').textContent.includes(n), 20000)) throw new Error('no details page');
        tab().click();
        const rows = await waitFor(() => { const r = [...document.querySelectorAll('tr')].map(tr => [...tr.cells].map(td => td.textContent.trim())).filter(c => c.length >= 4 && c[c.length - 1] === n); return r.length ? r : null; }, 20000);
        if (!rows) throw new Error('no debtor rows');
        const d = n.slice(0, 4) + '-' + n.slice(4, 6) + '-' + n.slice(6, 8);
        window.__ind.lines.push([n, d, by[n].sp, rows.map(r => r[0]).join(' ; ')].map(s => s.replace(/\|/g, '/')).join(' | '));
      } catch (e) { window.__ind.fails.push(n + ': ' + e.message); }
      window.__ind.done++;
      await sleep(4000);
    }
    window.__ind.status = 'finished';
    const a = document.createElement('a'); a.href = URL.createObjectURL(new Blob([window.__ind.lines.join('\n') + '\n'], {type: 'text/plain'}));
    a.download = 'in_rows_' + new Date().toISOString().replace(/[:.]/g, '-') + '.txt';
    document.body.appendChild(a); a.click(); a.remove();
  })();
  return window.__ind.total + ' filings to look up';
};

window.__inLenders();
}

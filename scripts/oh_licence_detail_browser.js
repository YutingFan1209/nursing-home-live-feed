// Ohio nursing home licence list from ODH's per-home detail pages, run inside
// the person's own Chrome tab on
// https://publicapps.odh.ohio.gov/eid/Provider_Search.aspx (Claude in Chrome).
//
// Replaces scripts/oh_licence_browser.js while ODH's FACILITY LISTING report
// leaves its owner columns (OWNCOMP ...) blank, which it has since its
// 2026-12-09 software release. Each home's "State of Ohio License Information"
// page still names its Operator, the same value OWNCOMP held (FHS HICKORY
// RIDGE, INC. both ways, checked 2026-12-22).
//
// It searches the page's own form (Nursing Home, State of Ohio License,
// ACTIVE, all counties), walks the result pages (10 a page, ~93 pages), opens
// each home's detail page, GAP_MS apart (~35-40 min in all), and saves a CSV
// in the old report's column names to Downloads as oh_licence_<timestamp>.json,
// so `scripts/licence_browser.py ingest` reads it unchanged. FACID is "OHL-"
// plus ODH's State ID (the detail page doesn't show the OHL number); the diff
// matches homes to CMS by name and address, not by FACID.
// Homes whose page shows the Operator as N/A (about 1 in 4) are left out.
// window.OHD_MAX_PAGES = 2 reads only the first pages (a test); window.OHD_DRY
// = true keeps the CSV in window.__ohd.csv instead of downloading it. Poll
// window.__ohd; window.__ohd.stop = true ends it early (what it has is saved,
// and the ingest refuses a read with too few homes).
(async () => {
  const GAP_MS = window.OHD_GAP_MS || 2000, MAX_PAGES = window.OHD_MAX_PAGES || 200;
  const P = '_ctl0:EidContentPlaceHolder:';
  const SEARCH = '/eid/Provider_Search.aspx', RESULTS = '/eid/Search_Results.aspx';
  window.__ohd = {status: 'running', page: 0, done: 0, rows: [], fails: [], error: null, stop: false};
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const parse = html => new DOMParser().parseFromString(html, 'text/html');
  const post = async (url, fd) => {
    const r = await fetch(url, {method: 'POST', body: new URLSearchParams(fd), credentials: 'include'});
    if (!r.ok) throw new Error(`HTTP ${r.status} at ${url}`);
    return parse(await r.text());
  };
  const postBack = (doc, target) => {
    const fd = new FormData(doc.forms[0]);
    fd.set('__EVENTTARGET', target); fd.set('__EVENTARGUMENT', '');
    return fd;
  };
  const target = a => ((a.getAttribute('href') || '').match(/__doPostBack\('([^']+)'/) || [])[1];
  // A label's value is the next non-empty line of the page text
  const after = (lines, label) => { const i = lines.indexOf(label); return i >= 0 ? (lines[i + 1] || '') : ''; };
  const q = s => '"' + String(s || '').replace(/"/g, '""') + '"';
  try {
    // 1. The search form: choosing the provider type is itself a postback
    let doc = parse(await (await fetch(SEARCH, {credentials: 'include'})).text());
    const type = doc.forms[0].elements[P + 'ddlFacType'];
    const nh = [...type.options].find(o => o.text === 'Nursing Home').value;
    let fd = new FormData(doc.forms[0]);
    fd.set(P + 'ddlFacType', nh); fd.set('__EVENTTARGET', '_ctl0$EidContentPlaceHolder$ddlFacType'); fd.set('__EVENTARGUMENT', '');
    doc = await post(SEARCH, fd);
    await sleep(GAP_MS);
    const form = doc.forms[0];
    fd = new FormData(form);
    fd.set(P + 'ddlFacType', nh); fd.set(P + 'rbltype', 'L'); fd.set('__EVENTTARGET', ''); fd.set('__EVENTARGUMENT', '');
    const status = [...form.elements].find(e => e.tagName === 'SELECT' && [...e.options].some(o => o.text === 'ACTIVE'));
    fd.set(status.name, [...status.options].find(o => o.text === 'ACTIVE').value);
    const counties = [...form.elements].find(e => e.tagName === 'SELECT' && [...e.options].some(o => o.text === 'ADAMS'));
    fd.set(counties.name, counties.options[0].value);
    fd.append(P + 'btnSubmit', 'Submit');
    let page = await post(SEARCH, fd);
    // 2. Each result page: its homes' detail pages, then the next page
    for (let n = 1; n <= MAX_PAGES; n++) {
      if (window.__ohd.stop) throw new Error('stopped by hand');
      window.__ohd.page = n;
      const homes = [...page.querySelectorAll('a')].filter(a => /DataGrid1\$_ctl\d+\$_ctl0'/.test(a.getAttribute('href') || '')
        && !/^(Provider Name|City|County|Status|\d+|\.\.\.)$/.test(a.textContent.trim()));
      if (!homes.length) throw new Error(`no homes on result page ${n}`);
      for (const a of homes) {
        if (window.__ohd.stop) throw new Error('stopped by hand');
        await sleep(GAP_MS);
        const name = a.textContent.trim();
        try {
          const det = await post(RESULTS, postBack(page, target(a)));
          const lines = det.body.innerText.split('\n').map(s => s.trim()).filter(Boolean);
          const stateId = after(lines, 'State ID:');
          // "N/A" for about a quarter of homes (2026-12-22), many of which had an
          // owner in the old report: left blank, so the diff skips them rather
          // than reading a change
          const operator = after(lines, 'Operator:').replace(/^N\/A$/i, '');
          const i = lines.indexOf('Address:');
          const street = i >= 0 ? lines[i + 1] : '';
          const city = ((i >= 0 ? lines[i + 2] : '') || '').split(',')[0];
          if (!stateId) throw new Error('no State ID on the page');
          window.__ohd.rows.push({name: after(lines, 'Nursing Home Program Page') || name, stateId, street, city,
                                  status: lines.includes('ACTIVE') ? 'ACTIVE' : '', operator});
        } catch (e) { window.__ohd.fails.push(`${name}: ${e.message}`); }
        window.__ohd.done++;
      }
      // The pager: the link for page n+1, or "..." after the last number shown
      const links = [...page.querySelectorAll('a')].filter(a => /DataGrid1\$_ctl\d+\$_ctl\d+'/.test(a.getAttribute('href') || ''));
      const next = links.find(a => a.textContent.trim() === String(n + 1))
        || links.filter(a => a.textContent.trim() === '...').pop();
      if (!next || (next.textContent.trim() === '...' && n % 10 !== 0)) break;
      await sleep(GAP_MS);
      page = await post(RESULTS, postBack(page, target(next)));
    }
    window.__ohd.status = 'done';
  } catch (e) {
    window.__ohd.status = 'stopped';
    window.__ohd.error = String(e && e.message || e);
  }
  const csv = ['"NAME","FACID","STATEID","ADDRESS","FAC_CITY","OPERSTDESC","OWNCOMP"']
    .concat(window.__ohd.rows.map(r => [r.name, 'OHL-' + r.stateId, r.stateId, r.street, r.city, r.status, r.operator].map(q).join(',')))
    .join('\r');
  window.__ohd.csv = csv;
  if (window.OHD_DRY) return;
  const blob = new Blob([JSON.stringify({state: 'OH', fetched_at: new Date().toISOString(), source: 'detail pages',
                                         stopped: window.__ohd.error, csv})], {type: 'application/json'});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'oh_licence_' + new Date().toISOString().replace(/[:.]/g, '-') + '.json';
  document.body.appendChild(a); a.click(); a.remove();
})();

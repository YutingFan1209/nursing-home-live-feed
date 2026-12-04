# agent/ -- UCC filing resolver

One UCC-1 filing in; a verified verdict and a full execution trace out.
Separate from the production pipeline (nothing in `main.py` imports it). One finding moved the
other way: the exact legal-name rule is now in `matcher/ownership.py` (see "Holdout" below).

## The request journey (what to walk through)

1. **Input**: one row from `ucc_filings` (debtor, secured party, date).
2. **Loop** (`loop.py`): Claude is offered the tools below plus `submit_verdict`,
   and a system prompt with the domain rules. It picks a tool, we run it, the
   result goes back with a `step_id`. Repeat until `submit_verdict` or `max_steps`.
3. **Tools** (`tools.py`, read-only): `search_cms_facilities`, `search_cms_owners`,
   `search_chow_records`, `search_cms_by_address`, `get_facility_ownership`,
   `get_related_ucc_filings`, `search_deals`, `classify_lender`, `lookup_property_owner`.
   Dates are never left to the model: `get_facility_ownership` runs the same
   `_cms_signal()` rule `scripts/export_deals.py` uses. `lookup_property_owner`
   (`property_records.py`) reads the recorded owner of a home's parcel from public
   assessor data: the Colorado statewide parcel composite and the South Kingstown, RI
   assessor only. Every record carries its source URL; everywhere else it returns nothing,
   and an empty result is not evidence either way.
4. **Verify** (`verify.py`, no model): names/CCN must appear in the filing or a tool
   result (reuses `pipeline/grounding.py`); evidence must cite real steps; a
   timing category must agree with the deterministic rule. Failures blank the
   field, lower confidence, and force `needs_human_review`. A property-company debtor
   may be tied to a home only by a rule: either a matching propco/opco name pair, or an
   assessor record (from `lookup_property_owner`, for that CCN, city matching) whose
   owner equals the debtor's name. The second is cited with its parcel and URL and is
   capped at medium confidence.
5. **Audit** (`audit.py`, opt-in `--audit`): a second, fresh-context model call sees only
   the filing, the category and each evidence claim next to the exact output of the step
   it cites, and answers per claim. Code then gates the result: an unsupported claim lowers
   confidence and forces review; an incomplete audit is itself a reason for review.
6. **Trace** (`trace.py`): every thought, call, result and timing, saved to
   `agent/traces/<state>_<filing>.json`.

## Design choices (be ready to defend)

- **Own loop, not a framework**: every decision point is visible in ~100 lines.
- **Model proposes, rules decide**: the LLM does the fuzzy entity work the
  matcher couldn't (operator names are often PE personnel, not legal entities);
  date math and grounding stay deterministic.
- **"I can't tell" is a first-class answer** (`unresolved`): the feed's readers
  are scholars and senators, so accuracy beats volume (the reviewer's call).
- **Read-only DB connection** (`set_session(readonly=True)`); the agent cannot write.
- **Null timing != refinancing**: CMS owner data lags sales by months, so absence
  of an owner change is not evidence of a refinancing.

## Measuring it (`score.py`)

`agent.run` writes `agent/traces/sample_summary.csv`; `agent.score` reads it. Labels come from:
- `--sample N`: unresolved UCC-only deals. **You label them** (`human_ccn` = 6-char CCN or `NONE`).
  These are the cases the agent exists for, so these are the numbers to show.
- `--known N`: filings the existing matcher already tied to one facility. Auto-labeled, but
  they are the *easy* cases (the matcher found them by name), so treat as a floor / regression check.

It reports accuracy, coverage, precision, **accuracy by confidence** (is "high" really right more
often than "low"?), the share the feed could **accept without review** and how often those are
right, and any **confident-wrong** filing. Tokens, not dollars.

## Same tools as an MCP server (`mcp_server.py`)

The resolver's tools, served read-only over MCP so a researcher can ask the same questions from
Claude Desktop or any MCP client. The agent and a person see identical tool results; the difference
is who owns the loop (here, the client), so there is no trace or verification step.
`pip install -r agent/requirements.txt`.

| What | Detail |
|---|---|
| 10 tools | the agent's nine + `get_ucc_filing`; all read-only (`lookup_property_owner` is marked open-world: it reads assessor sites) |
| Typed results | every tool has an `outputSchema` and returns validated `structuredContent` (`mcp_models.py`, `extra="forbid"`) |
| 2 prompts | `resolve_ucc_filing(state, filing_number)`: the agent's own system prompt (`prompts.py`) minus its two agent-only lines, plus the filing; `ownership_history(ccn)` |
| Resources | `methodology`, `how-it-works`, and templates `nursing-home://facility/{ccn}`, `nursing-home://ucc/{state}/{filing_number}` |
| Transports | stdio (default); `--http` serves Streamable HTTP at `http://127.0.0.1:8765/mcp`. No auth, so loopback only: other hosts are refused, and a forged `Host` header gets 421 (DNS-rebinding check) |

```bash
venv/bin/python3 -m agent.mcp_server                    # stdio
venv/bin/python3 -m agent.mcp_server --http             # Streamable HTTP on 127.0.0.1:8765
venv/bin/python3 -m pytest agent/tests/test_mcp_parity.py   # needs the DB; no model calls
```

**Parity, free:** `test_mcp_parity.py` replays every distinct tool call in the frozen holdout
traces (149 calls + each filing's `get_ucc_filing`) through a real MCP session and checks each typed
result equals the direct `ToolBox` answer; a second test does the same over a stdio subprocess.
`agent.mcpb.build` won't pack unless it passes (`MCP_PARITY_REQUIRED=1` turns a skip into a
failure). `lookup_property_owner` isn't replayed (it reads outside sites); its typed output is
checked offline on the saved Colorado and South Kingstown pages in `test_agent_extras.py`.

**The agent over MCP, paid:** `agent.run ... --via-mcp` swaps `ToolBox` for `MCPToolBox`
(`mcp_toolbox.py`): the server runs as a stdio subprocess, the agent is offered the tools as MCP
lists them, and every call crosses the protocol. `--mcp-bundle <unpacked .mcpb>` runs the built
bundle with uv instead, as Desktop does.

**As a Claude Desktop extension:** `venv/bin/python3 -m agent.mcpb.build` packs
`agent/mcpb/dist/nursing-home-ownership.mcpb` (manifest v0.4, uv runtime, icon from `mcpb/icon.py`;
needs Node for `npx`). Double-click it to install; Desktop asks for the database URL (kept in the
keychain, never in the bundle) and installs the Python packages itself, so no venv or Python is
needed on that machine. It still needs a reachable tracker database: on this Mac that means
`nh-test-db` running. Rebuild after changing any file the server imports (the list is `FILES` in
`agent/mcpb/build.py`). Unsigned: see the note in `build.py` (mcpb 2.1.2 can't verify signatures).

## Holdout: reproducing every number in the report

The frozen holdout (seed 20261022, 50 draws) lives in `agent/traces/holdout/` (git-ignored:
debtor names and labels). Batch 1 is the 24 labeled filings behind every rate; the two
property companies (#5, #28) were labeled later (`label_additions`, batch 2 in
`manifest.json`) and are reported as filings, not a rate. Never tune on any of them.

### Reproduce every number

No model calls unless marked. Checked 2026-10-23.

| Number in the report | Command | What to look at |
|---|---|---|
| 184 tests pass (41 agent, 143 pipeline) | `venv/bin/python3 -m pytest agent/tests tests -q` | last line |
| 23/24, CIs, coverage, 0 wrong; both rules 14/24 (name sim 4 wrong) | `venv/bin/python3 -m agent.holdout_eval --cost-ratio 10` | `systems` |
| 9-0, p = 0.004 vs each rule; CHOW off 3-0, p = 0.25; audit/link rule off 0-0 | same | `paired` |
| 20/20 recall, 19/20 ranking | same | `error_split` |
| calibration table (2/2, 12/12, 5/5, 4 of 5 abstentions) | same | `calibration` |
| review-policy costs (0.50 current vs 1.00 review everything) | same | `policies` |
| re-verify reproduces all 24 saved verdicts | same | `reverify_reproduces_saved` |
| ~437k input / 28k output tokens per run | same | `tokens` |
| 21/24 strict | `venv/bin/python3 -c "import csv; r=list(csv.DictReader(open('agent/traces/holdout/per_filing.csv'))); print(sum(x['agent_right']=='True' and not (x['truth']=='NONE' and x['agent_category']!='not_a_nursing_home_deal') for x in r))"` | run after `holdout_eval` (it writes `per_filing.csv`) |
| #5 abstained, #28 right with the assessor tool; ~33k / 2.7k tokens | `cat agent/traces/holdout/run_batch2_deed/sample_summary.csv` | `category`, `ccn`, token columns |
| 87 proposed, 84 applied legal-name links | `venv/bin/python3 -m agent.legal_name_dryrun` | read-only; finds 0 now that the 84 are applied |
| MCP: 10 read-only tools, 2 resources | `venv/bin/python3 -m pytest agent/tests -q -k mcp` | offline; stdio: `venv/bin/python3 -m agent.mcp_server` from any MCP client |

Not reproducible from a repo command: the Florida tax-roll search for #9 (county NAL files from the
[Florida DOR data portal](https://floridarevenue.com/property/dataportal/Pages/default.aspx),
searched by hand for the owner name), and the dollar cost (the eval reports tokens, not dollars).

**Do not re-run `agent.holdout_baselines`** (it has no `--help`; any call runs it). It re-reads
`cms_matches` for the "existing matcher" column, and since the 84 legal-name links were applied
that column is no longer the frozen 2026-10-22 baseline: re-run on 2026-10-23 the matcher showed
13/24 instead of 4/24. The frozen values are in `agent/traces/holdout/matcher_rerun_2026-10-22.json`.

```bash
venv/bin/python3 -m agent.holdout --n 50 --seed 20261022     # the freeze (already done; re-running overwrites)
# costs API money (about 33k input / 2.7k output tokens): #5 and #28 with the assessor tool
venv/bin/python3 -m agent.run --filings agent/traces/holdout/batch2_both.csv --audit \
    --model claude-sonnet-5-5 --out agent/traces/holdout/run_batch2_deed
```

The batch-1 traces (`run_full_a`, `run_full_b`, `run_nochow`) were made before
`lookup_property_owner` existed; `holdout_eval` re-scores those saved traces and does not
re-run the model, so its numbers are unaffected by the new tool.

`lookup_property_owner` covers Colorado (state parcel composite, every county) and South
Kingstown, RI only. Its tests use saved responses; there is no live test. Colorado records cite
the parcel query URL, South Kingstown records the parcel page.

## Run

```bash
venv/bin/python3 -m agent.run --selftest                       # every tool once, read-only
venv/bin/python3 -m agent.run --state PA --filing-number <n>   # one filing
venv/bin/python3 -m agent.run --sample 5 --state PA            # 5 UCC-only deals CMS never matched (label by hand)
venv/bin/python3 -m agent.run --known 20 --state PA --audit    # auto-labeled easy cases, with the audit pass
venv/bin/python3 -m agent.score agent/traces/sample_summary.csv
venv/bin/python3 -m pytest agent/tests                         # offline, no DB or API key
```

## Backlog: widen CCN matching beyond UCC (added 2026-10-27)

The resolver only sees UCC filings, and only on demand; the pipeline links
CCNs with `matcher/ownership.py` (fuzzy name match + the exact legal-name
rule). Records with no CCN, not dismissed, 2026-10-27:

| Source | No CCN | Of |
|---|---|---|
| UCC filings | 582 | 3,679 (NY 120, FL 97, OH 96, PA 90, CA 39, MD 34, WI 17) |
| News (Claude extraction) | 208 | 251 |
| State notices (CON, licence lists) | 98 | 237 |
| CMS CHOW / owner changes | 0 | 746 |

1. **UCC leftovers:** run the resolver on the unmatched UCC deals, state by
   state, starting with WI (17) and MO once loaded. Accepted answers go
   through `verify.py`. Paid: ~$0.02–0.05 a filing, ask first.
2. **News:** the biggest gap by share (83% unlinked). Needs an entry point
   that takes a deal's buyer/seller/facility names and state instead of a
   filing; the tools (CMS name, legal name, address, CHOW buyer/seller)
   already fit. Label ~20 first; news extraction was the weakest source in
   the accuracy audit.
3. **State notices:** most name the home and town, so try a deterministic
   name + city match against `cms_facilities` before any agent.
4. **Propcos:** all methods abstain. Needs a deed/assessor lookup
   (`property_records.py` covers a few counties); widen county coverage.
5. **In the pipeline:** once 1–2 hold up on labels, call the resolver from
   the pipeline for new unmatched deals only, with a per-run spend cap.

**Step 2 started 2026-10-28: deal mode (`deals.py`).** Same loop and tools; input is a deal
(buyer, seller, named homes, states, date, summary); the verdict lists every home the deal covers,
each tied by `named_in_deal` (the CMS name is in the deal text) or `party_is_owner` (a named party is
the CMS owner, licensed company or CHOW buyer/seller), checked by rule; anything else is
`name_similarity` for a person. CCNs outside the deal's states or missing from tool results are
dropped. No audit pass yet. `venv/bin/python3 -m agent.run --deals 10 --source rss` writes
`deal_summary.csv` (fill `human_ccns` by hand). Not yet run against the model.

Measure each step on frozen labels (holdout style), not on the simulator:
simulator scores are stress tests only.

## Next: make the prompt the experiment (OPRO-style), once there are labels

`SYSTEM_PROMPT` in `loop.py` is the editable artifact. With ~30+ hand-labeled filings frozen as
the eval set: propose prompt variants, run each on the same filings, score with `agent.score`
(accuracy and accepted-precision), keep the best, and check the winner on filings the optimizer
never saw. Keep `tools.py`, `verify.py`, `audit.py` and the labels outside what it may edit, and
freeze the evidence snapshot so scores stay comparable. Not built: it is only meaningful with labels.

Tests use a scripted fake model. The live DB and model were exercised by the holdout runs
(`agent/traces/holdout/run_*`); the MCP server was checked over stdio on 2026-10-23
(real call: CCN 215197).

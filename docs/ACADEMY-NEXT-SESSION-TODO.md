# Academy → Arena Learning Loop: Next-Session TODO

**Status:** Planning note based on the current code review. The Academy does not currently provide a verified improvement loop for Arena contestants. Do not describe a contestant as trained, certified, or improved until the checks below pass on real, traceable data.

## P0 — Make the current UI truthful

- [ ] Remove hard-coded drill cards, pass scores, certification labels, and fallback Evolution/Bootstrap/Shadow metrics.
- [ ] Render only results actually returned by the backend. Show `blocked`, `failed`, `passed`, and `not run` distinctly; missing or unavailable data must never become a passing score.
- [ ] Make the five-drill claim match the executable drill catalog. At present, the UI describes five drills, while the backend defines four.
- [ ] Send the selected strategy/contestant and explicit drill ID. Reject missing or unknown IDs instead of silently defaulting to `drill-01`.
- [ ] Fix result-contract mismatches: the drill response returns `score`/`status`, while the UI reads `total_score` and can therefore fall back to a green 90.
- [ ] Fix Academy Registry/Career Book contracts. The API currently lists drills and returns a transient `history` entry; the UI expects strategies and persistent `career_entries`.
- [ ] Label unavailable exchange/candle feeds prominently. Do not imply that live data was used when a run was blocked or used stale data.

**Exit check:** with no candles available, the UI shows an honest blocked/offline state and no certification; with a real result, the rendered score and status exactly match the server response.

## P1 — Define and persist what the Academy learns

- [ ] Specify a versioned `AcademyFinding` record: contestant/strategy ID, immutable strategy version and parameters, source trade/drill IDs, timestamp, data source, observed evidence, proposed change, confidence/limitations, and validation status.
- [ ] Persist findings and drill runs in DuckDB. Make them queryable by contestant and show their provenance in the Academy.
- [ ] Make post-mortem analysis produce evidence-linked findings, not only aggregate trade statistics. If it cannot support a recommendation, return “no actionable finding.”
- [ ] Preserve original trades and findings; never rewrite historical evidence when a contestant is changed.

**Exit check:** a finding survives server restart and can be traced back to the precise trades/data and contestant version that produced it.

## P1 — Build a safe, measurable contestant-improvement loop

- [ ] Bind Evolution and Shadow Racing to a selected Arena contestant. The current Evolution request can run a generic optimizer and is not connected to the selected contestant; Shadow Racing currently has static display values and no result handler.
- [ ] Create immutable challenger versions from Academy findings; never mutate the current champion in place.
- [ ] Compare champion and challenger on identical, time-separated OOS candles and the same fee, spread, and slippage assumptions. Keep a truly untouched final holdout.
- [ ] Record sample count and compare net expectancy/R, drawdown, daily-rule violations, and stability. Include uncertainty intervals; do not promote on a single favorable score.
- [ ] Start challengers in server-side paper/shadow mode only. Define explicit minimum evidence and promotion/rollback rules before enabling automated promotion.
- [ ] Attribute every Arena outcome to an exact strategy version so improvement or regression can be measured over time.

**Exit check:** a reproducible report shows champion vs. challenger on the same OOS period, with costs and uncertainty; an insufficient sample or failed gate prevents promotion.

## P2 — Replace the “Bootstrap” label with real statistical validation

- [ ] Replace the current `/api/quant/validation/bootstrap` health-check behavior with an actual statistical procedure, or rename that tab/endpoint so it does not claim to calculate a bootstrap, DSR, p-value, trial count, or block length.
- [ ] Use real, eligible OOS returns and explicitly report the resampling method, sample size, seed policy, costs, assumptions, and limitations.
- [ ] Test edge cases: insufficient trades, zero variance, correlated trials, missing candles, and unavailable market data.
- [ ] Never show prefilled sample statistics as if they were the current strategy’s results.

**Exit check:** numerical labels in the UI are computed by the endpoint from the selected contestant’s identified dataset and are covered by deterministic tests.

## P2 — Add regression and integration tests

- [ ] API tests: drill ID is required; blocked data cannot certify; response schema matches UI types; no hidden default pass score.
- [ ] Persistence tests: findings, drill history, and strategy versions survive DuckDB close/reopen.
- [ ] Learning-loop tests: findings create a challenger; challenger is isolated from the champion; promotion requires every declared gate; failed challenger can be rolled back.
- [ ] UI tests: empty, loading, blocked, failed, and passed states; no demo/fallback metrics; keyboard and reduced-motion behavior.
- [ ] Run the full Python suite, `npm run lint`, and `npm run build`; inspect the page with both unavailable and real-data fixtures.

## Known constraints to resolve before claiming effectiveness

- The current sandbox’s Kraken WebSocket/candle feed was unavailable in the prior session. Real-data Academy results could not be verified there; the correct behavior is to block or show unavailable, not substitute invented results.
- There is no measured before/after evidence that Academy activity improves Arena performance. Establish a baseline and a prospective evaluation window before making that claim.
- A statistical pass or paper result is not evidence of live profitability. Keep all initial contestant changes isolated to paper/shadow execution.

# Projekt:Alpha — Kraken Pro Execution System (v2.0)

A live-trading orchestration stack for **Kraken Spot** and **Kraken Futures (Pro)**:
real strategy execution, real quant analytics, a real genetic optimizer and a
real DuckDB data lake — with a single iron rule:

> **Zero-Dummy Guarantee.** No endpoint, panel or engine returns fabricated
> data. When a source (Kraken feed, credentials, candles) is unavailable the
> system reports an explicit `offline / not_configured / insufficient data`
> state (HTTP 424/503 or an empty payload) instead of inventing numbers.

---

## What is real here

| Subsystem | Implementation | Verification |
|---|---|---|
| Kraken Spot REST | `app/kraken/spot_client.py` — official `API-Sign` = base64(HMAC-SHA512(base64_decode(secret), path + SHA256(nonce + post_data))) | bit-exact vs. Kraken's published worked example (`tests/test_kraken_clients.py`) |
| Kraken Futures v3 | `app/kraken/futures_client.py` — official `Authent` (auth flow of 2024-02-20) = base64(HMAC-SHA512(base64_decode(secret), SHA256(postData + nonce + endpointPath))), `endpointPath` without `/derivatives` | bit-exact vs. an independent transcription of the 5 documented steps |
| Live market feed | `app/kraken/ws_service.py` — `wss://ws.kraken.com/v2`, ticker + ohlc-v1, heartbeat pings, exponential reconnect | SSE `/api/kraken/stream` |
| Trading engine | `app/execution/trading_engine.py` — per-instance loops: strategy → M8 gate → churn guard + fee hurdle → leverage sizing → fill → autopsy → vault | integration tests (`tests/test_trading_engine.py`) |
| M8 state machine | `app/execution/M8StateEngine.py` — ACTIVE/THROTTLED/QUARANTINED, budget multiplier, post-trade update | unit tests |
| Backtester | `app/backtest/engine.py` — next-bar-open fills, maker/taker fees, slippage, funding (perps), MFE/MAE, intra-bar stops | no-lookahead prefix-consistency test |
| Metrics | `app/backtest/metrics.py` — Sharpe, Sortino, Calmar, max-DD, profit factor, **Deflated Sharpe Ratio** (Bailey & López de Pedraza) | golden tests |
| Genetic optimizer | `app/optimizer/genetic.py` — elitism, tournament, blend crossover, Gaussian mutation, Pareto front, walk-forward IS/OOS, deterministic seeds | determinism + OOS tests |
| Quant math | `app/quant/*` — DFA Hurst (Kantelhardt), ADX/ATR/RSI (Wilder), regime Ampel, cross-correlation lead-lag, funding-based sentiment | property/golden tests |
| Data lake | `app/storage/lake.py` — DuckDB (candles, trades, instances, vault ledger, M8 state, events) + atomic Parquet export | round-trip tests |
| WebAuthn | `app/crypto/webauthn.py` — real FIDO2: COSE keys, challenge/origin checks, `none`/`packed` attestation, ES256/RS256 assertion verification, signCount anti-clone | spec-compliant simulated-browser round-trip |
| Sessions | `app/auth/session.py` — HMAC-SHA256 signed tokens, revocation, TTL | round-trip/expiry tests |
| API | `app/api/routes.py` + `app/main.py` — FastAPI, all ~50 UI endpoints, SSE telemetry, passkey-gated mutations | live smoke tests |
| UI | React dashboard — all data comes from the real backend; explicit offline/error states, no mock fallbacks | `npx tsc --noEmit` |
| MCP Server | `mcp-server/` — TypeScript MCP server (v2 SDK, 2026-07-28 spec), 59 tools + 8 resources + 4 prompts over stdio/HTTP | `npm run type-check:mcp` |

**What is NOT here (honestly):** there is no LLM/"AI model" — every panel
labeled "AI" runs deterministic statistical diagnostics (sensitivity re-runs,
IS/OOS overfit checks, genome aggregation). Live trading requires your own
Kraken API keys; without keys the engine runs in **paper mode** with real
market data (or idles with an explicit "waiting for market data" state).

---

## Quick start (local)

Prerequisites: Python 3.10+, Node 20+.

```bash
# 1. Backend
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env          # optional: add real Kraken API keys

# 2. Run both (backend :8000, frontend :3000 with /api proxy)
./bin/run.sh

# 3. Control the engine
python3 bin/m8-ctl status
python3 bin/m8-ctl sync       # pull real Kraken candles into the lake
python3 bin/m8-ctl logs 30
```

Open **http://localhost:3000**. Register a passkey in the UI (or via the
`/api/v1/auth/passkey/*` endpoints); the session token then gates live-mode
switch, `cancel-all`, state overrides and history reset.

## Quick start (Docker)

```bash
cp .env.example .env          # add real keys if you have them
docker compose up --build
# frontend: http://localhost:3000   backend: http://localhost:8000   MCP: http://localhost:4100/mcp
```

## Tests

```bash
.venv/bin/python -m pytest tests/ -q      # 181 tests, all deterministic
npx tsc --noEmit                          # frontend type check
bin/forge-smoke                           # Agent Forge end-to-end (needs API + dev server)
npm run type-check                        # React UI gate (root tsconfig, src/ only)
npm run type-check:mcp                    # MCP server gate (mcp-server/tsconfig.json)
npm run type-check:all                    # both
```

The root `tsconfig.json` deliberately covers **only** the React UI (`src/`,
`vite.config.ts`); `mcp-server/` is a separate package with its own tsconfig and
dependencies, so it is type-checked by `type-check:mcp`.

Test notes:
- Kraken is not reachable from all CI/sandbox environments; the signing
  schemes are verified against the documented spec (independent reference
  implementations), and every network layer has explicit offline paths.
- Backtest/optimizer tests use deterministic synthetic candles **as fixtures**
  (standard practice) — the engines themselves only ever consume whatever
  candles they are given, and in production that means real Kraken OHLC.
- `tests/test_paper_execution.py` runs the whole paper cycle (signal → ticket →
  fill → exit → lake → M8 → vault) and proves the outbound Kraken request is
  well-formed and correctly signed without sending anything. See
  [Verifying the paper path without an exchange](#verifying-the-paper-path-without-an-exchange).

## MCP Server (LLM Integration)

The `mcp-server/` directory contains a [Model Context Protocol](https://modelcontextprotocol.io) server built on the official [`@modelcontextprotocol/server`](https://github.com/modelcontextprotocol/typescript-sdk) v2 SDK. It exposes all of Projekt:Alpha's capabilities — Kraken trading, quant analytics, backtesting, genetic optimization, and strategy orchestration — to LLM clients like Claude Desktop.

```bash
# stdio mode (for Claude Desktop / MCP Inspector)
cd mcp-server && npm install && npx tsx src/index.ts

# HTTP mode (Streamable HTTP on :4100)
cd mcp-server && npx tsx src/http-server.ts

# MCP Inspector (interactive testing)
cd mcp-server && npm run inspect
```

**59 tools**, **8 resources** (`kraken://positions`, `kraken://status`, `m8://state`, `lake://candles/{symbol}`, `alpha://system/status`, `alpha://system/health`, `alpha://strategies/active`, `alpha://workers/active`), and **4 prompts** (`analyze-market`, `backtest-strategy`, `optimize-deploy`, `system-diagnostics`) covering:
- Dashboard & system status (health, credentials, logs, queue matrices)
- Market data (OHLC, ledgers, futures positions, symbols)
- Strategy management (create, update, archive, restore, P&L)
- Quantitative analytics (Hurst DFA, regime, sentiment, M8 judge, watchdog)
- Backtesting & genetic optimization (run, analyze, optimize, deploy)
- Worker bot swarm (list, spawn from history, toggle, delete)

See [`mcp-server/README.md`](mcp-server/README.md) for full details and Claude Desktop configuration.

## Battle Arena overlay

The default view is the **Battle Arena**: a broadcast-style overlay that maps
the six-bot trading-battle layout onto real Alpha telemetry. Every registered
strategy instance is a **candidate agent** — there are no pre-seeded or fake bots.

- **Leaderboard** shows **active agents only, top 10**. Archived, stopped, paused
  and error rows are not entries: a retired worker or a replay diagnostic can
  never outrank a running agent. Ranking is realized R from closed DuckDB ledger
  trades, then USD P&L, then win rate, then trade count — the cut to ten happens
  *after* ranking, so #1..#10 are genuinely the best active agents. The same rule
  is enforced in two places, so neither can drift:
  - frontend: `leaderboardAgents()` / `LEADERBOARD_LIMIT` in
    `src/components/arena/arenaData.ts`;
  - backend: `GET /api/leaderboard` (`limit` defaults to 10;
    `truncated` says whether the cut was applied, `GET /api/leaderboard/debug`
    explains any exclusion).
  The full roster stays reachable via `GET /api/strategies`, so nothing is hidden
  — it is simply not on the board. Click an agent to inspect it.

### How an agent is evaluated

Ranking is not raw R. The score is documented, deterministic and shared
(`app/arena/leaderboard.py`):

```
score = realizedR * confidence          # confidence = trades / (trades + 5)
      + 0.15 * log1p(profitFactor)      # bounded, 0 if undefined
      - 0.50 * maxDrawdownPercent       # the ride counts
```

Agents that never traded score `null` and always rank **below every agent that
has traded**; they are listed but cannot win an empty board. Ties break on
realized R, then net PnL *relative to the agent's own budget*, then win rate,
then sample size, then id. Full `evaluation` (trades, win rate, profit factor,
drawdown in USD and %, expectancy, sample) ships with every row.

### Names are earned

On its **first** leaderboard appearance an agent is named, once, from its own
characteristics (`app/arena/naming.py`): style flavour + prefix + core noun, with
a title tier driven by its real R. The name is persisted (`instances.ranked_name`)
and never re-rolled — a restart or a re-rank cannot rename a competitor. Two
agents on the same board never share a name, and the raw strategy name stays
visible next to the title.

An agent with **no closed trade gets no name**: it is shown under its strategy
name with an `unproven` marker, and is named the moment it qualifies. (A
`POST /api/leaderboard/names/revoke-unearned` repair endpoint exists for names
minted before this rule; the board also self-heals on read.)
- **Chart** draws authentic Kraken OHLC candles (SSE-updated) with the selected
  agent's real stop / target / entry levels and floating R derived from the
  open paper position's initial risk.
- **Live Intelligence** shows the real regime classifier, Hurst DFA, funding
  sentiment, RSI/ATR computed from the same candles, open positions and the
  24h ticker range.
- **Academy** explains the selected agent's actual registry rules and replays
  its latest real fill; **Ask any bot** runs Alpha's deterministic parameter
  sensitivity copilot against that agent's genome (no LLM fiction).
- **Recent trades** and the header stats come from the real paper/live queues.

Use the `ALPHA VIEWS` selector in the overlay footer (or the Battle Arena tab
on the classic header views) to reach the original Alpha panels. If a feed is
unavailable the overlay shows `—` / an explicit offline state instead of
inventing values.

## Agent Forge & Agent Twins

The overlay has an **Agent Forge** (button in the broadcast banner, and
*Recruit a twin* under the leaderboard) for creating Battle Arena agents — by
hand, or as a **Twin** of an inspected source.

A twin is a **persona layer over one of the three real registry strategies**
(`EMA_TREND_RSI`, `MEAN_REVERSION_ZSCORE`, `DONCHIAN_BREAKOUT`). It is not
generated code and not a parallel strategy system: deploying a twin starts a
real strategy instance, and every number on the leaderboard still comes from
the DuckDB ledger.

### What "copying the logic" means here

`POST /api/agents/extract?repo=owner/repo` walks the repository (GitHub contents
API, ≤60 candidate files, ≤120 KB each) and produces two things:

**1. Evidence (vocabulary)** — indicators, mechanisms and numeric defaults, each
with a `path:line` locator. Anything not found is reported in `gaps`.

**2. A compiled rule program (real logic)** — see below. This is what the twin
actually executes.

### Compiled logic: the source's own conditions

`app/agents/rules.py` parses the strategy code itself, not just its words:

```python
# source (freqtrade/freqtrade-strategies → Bandtastic.py)
if self.sell_mfi_enabled.value:
    conditions.append(dataframe['mfi'] > self.sell_mfi.value)
if self.sell_trigger.value == 'sell-bb_upper2':
    conditions.append(dataframe["close"] > dataframe['bb_upperband2'])
conditions.append(dataframe['volume'] > 0)
dataframe.loc[reduce(lambda x, y: x & y, conditions), 'exit_long'] = 1
```

```text
compiled exit_long: (mfi > sell_mfi and close > bb_upperband2 and volume > 0)
  mfi            = mfi(14)                                   Bandtastic.py:88
  bb_upperband2  = bollinger_upper(20, price=typical, ×2.0)   Bandtastic.py:106
  sell_mfi       = 46 (IntParameter default)                  Bandtastic.py:60
  stop           = pct(0.345)  (stoploss attribute)           Bandtastic.py:35
  take_profit    = pct(0.162)  (minimal_roi)                  Bandtastic.py:27
```

How it works:

| Stage | Module | What it does |
| --- | --- | --- |
| Parse | `app/agents/expr.py` | recursive-descent parser for the condition grammar shared by Python/pandas, Pine and JS: comparisons, `and`/`or`/`not`, arithmetic, `**`, `.shift(k)`, `.between(a,b)`, `crossed_above/below` |
| Compile | `app/agents/rules.py` | finds `populate_entry_trend` / `populate_exit_trend`, `.loc[...]` writes and `if` blocks; normalises `dataframe["rsi"]`, `self.x.value`, f-string columns; resolves indicator windows, `stdev` multipliers and price sources; evaluates hyperopt **guards** against the shipped defaults (a condition behind `buy_rsi_enabled=False` is *not* executed and is reported as such); emits a JSON AST program |
| Evaluate | `app/agents/evaluator.py` | total AST interpreter over real indicator series — no `eval`/`exec`, no filesystem or network access; crossovers are computed against the previous bar, not approximated |
| Execute | `app/agents/compiled.py` | `CompiledTwin(Strategy)` runs the program inside the real trading engine and the real backtester |
| Verify | `app/agents/dryrun.py` | before deploy, the program is run over cached real candles and rejected with the exact error if a series is missing |

Guarantees, all covered by tests:

- **One strategy per twin.** A repository normally holds many strategies; mixing
  their conditions would produce a program that exists nowhere, so exactly one
  file is compiled. The chosen file, the ranking of all compilable files and the
  reason are returned in `source.files` / `source.candidates`.
- **No parameter bleed.** If two strategies declare the same hyperopt name
  (`sell_mfi = 46` vs `sell_mfi = 92`), the file that owns the rules wins, and
  `param_sources` records where every number came from.
- **Unsupported is visible.** Fragments outside the grammar are returned in
  `compiled.unsupported` with file, line and reason, and are never executed.
  Repositories with no compilable entry rule fall back to a registry strategy and
  say so — that path is labelled evidence-only.
- **The listing is generated from the AST that runs** (`program_to_python`), so
  the code shown in the UI cannot drift from behaviour.

Live end-to-end on `freqtrade/freqtrade-strategies` (60 files scanned, 10
compilable): chose `Bandtastic.py`, compiled 2 rules, risk `pct(0.345)` /
`pct(0.162)`, 0 unsupported fragments; created `bandtastic-twin`, deployed it,
and the engine runs a `CompiledTwin` that closes positions with `RULE_EXIT`.

### Lifecycle### Lifecycle

| Step | Endpoint | Notes |
| --- | --- | --- |
| Inspect | `POST /api/agents/extract?repo=` | ~5–15 s; read-only, stores nothing |
| Create | `POST /api/agents` | persona + program + provenance, persisted in DuckDB |
| Edit | `PUT /api/agents/{id}` | persona fields only |
| Deploy | `POST /api/agents/{id}/deploy` | `{pair, interval}` → dry-runs the program on real candles, then starts a real instance |
| Archive | `DELETE /api/agents/{id}` | stops its instances with `AGENT_ARCHIVED` |

**Twin logic and provenance are immutable.** A `PUT` that tries to change
`strategyType` / `strategyParams` / `program` / `sourceRef` / `sourceCommit` is rejected with
`ignoredFields` explaining that changing logic requires a new `agent_id`. This
keeps every twin reproducible against the commit it was read from.

### Persona vs. numbers

Persona (name, avatar label, colour, glyph, backstory, voice, personality
sliders) is editable and presentation-only — it styles narration in the
Academy panel and never touches risk. Roster joins happen on exact instance ids,
so a persona can never smear its name/colour onto an unrelated strategy.

### Verifying it live

```bash
.venv/bin/python -m pytest tests/test_agent_twins.py -q      # evidence extraction
.venv/bin/python -m pytest tests/test_compiled_twins.py -q   # compiler + evaluator + backtest
.venv/bin/python -m pytest tests/test_compiled_twin_api.py -q  # create/deploy/backtest/immutability
bin/forge-smoke                                          # real UI against the real backend
```

`bin/forge-smoke` mounts `src/components/arena/AgentForge.tsx` in jsdom, points
`fetch` at the running Vite dev server (which proxies `/api`), and drives the
whole flow — inspect `Finnlayy/Architect`, check that evidence/gaps render,
create an agent, deploy it, assert the persona joins onto the correct
leaderboard instance and that unrelated agents are untouched, verify the
immutability guard, then archive and stop the smoke instance. It needs the API
on `:8000`, `npm run dev` on `:3000`, and `npm install --no-save jsdom`.

**Not implemented yet:** YouTube ingest (GitHub only). A future streaming deck /
prop-firm validation layer is not built; see *Battle Arena overlay*.

## Multi-source market data

Candle acquisition walks a provider cascade (ported from **The Architect**,
`src/server/terminalEngine.ts`) instead of depending on a single venue:

```
KRAKEN → MEXC → PIONEX → BINANCE
```

`app/data/routing.py` tries each provider in order and stops at the first one
that returns real bars, caching the result in the DuckDB lake. `GET
/api/backtest/ohlc` returns a `providerTrace` array listing every attempt with
its status, latency and reason, so the UI can show *which* source served the
chart and why the others did not.

> **Divergence from The Architect (intentional).** Architect's
> `buildCalibratedProviderCandles()` fills a failed provider slot with a seeded
> statistical price series anchored to one live ticker and reports it as
> `SUCCESS`. Alpha does **not** port that behaviour: a provider that cannot
> serve real bars is reported as `OFFLINE` / `EMPTY` and contributes nothing.
> Seeded series are reserved for backtest/simulation surfaces, never for the
> live chart or an agent's P&L.

### Importing captured candles

When the backend host cannot reach market-data APIs (restricted egress,
sandboxed CI, air-gapped review), real bars can be imported from a captured
provider response:

```bash
./bin/import-ohlc --pair BTC/USD --interval 60 --file ohlc.json
curl -s ".../OHLC?pair=XBTUSD&interval=60" | ./bin/import-ohlc --pair BTC/USD --interval 60 --stdin
```

Or against a running server: `POST /api/lake/import` with
`{pair, interval, replace, candles[]}` (a raw Kraken envelope also works).
`replace: true` clears the existing pair/interval first so a captured segment
is never spliced onto disjoint older rows — which would render as fake gaps.
The importer writes only rows present in the input and reports exact counts.

## Execution model

```
Kraken WS v2 / REST OHLC ──► candles (DuckDB lake + WS cache)
        │
        ▼
per-instance loop (real strategy code, app/strategies/registry.py,
                   or a compiled twin, app/agents/compiled.py)
        │
        ├─ M8 state gate (budget multiplier, quarantine)
        ├─ TradeChurnGuard (cooldown, daily cap, fee hurdle)
        ├─ LeverageEngine (sizing, max-leverage caps)
        ▼
OrderTicket (app/execution/order_ticket.py)  ◄── identical for paper and live
   ├─ pair metadata from /0/public/AssetPairs (fallback: last captured spec)
   ├─ volume truncated to lot_decimals · price snapped to tick_size
   ├─ ordermin / costmin / pair-status checks · userref (int32) · post-only
   └─ BLOCKED tickets are never "filled": paper refuses what Kraken would refuse
        │
PAPER: fill at live mark ± 2bp slippage, fee = notional × settings.fee_rate
       ticket + wire payload stored in `order_tickets` (auditable, replayable)
LIVE:  the SAME ticket goes to the signed Kraken client (spot AddOrder or
       futures sendorder); open and close are both wired
        │
        ▼
close → AutopsyProcessor (zones, R-multiple, MFE/MAE capture)
      → M8 budget update → profit sweep → vault_ledger
      → events → SSE telemetry → UI
```

### Verifying the paper path without an exchange

A sandbox or CI box cannot reach Kraken, so "the paper run worked" needs proof
that the order *would* have been accepted. Three checks provide it, all offline:

| check | what it proves | endpoint / test |
|---|---|---|
| **marshalling + signing** | the urlencoded body is byte-identical to what `add_order` builds, and it signs with the documented Kraken algorithm (vector verified) | `GET /api/execution/paper/validate` |
| **transport capture** | the production `_place_live_order` is executed with `_request` replaced by a recorder — the captured `AddOrder` params and `PF_XBTUSD` futures payload are validated against real pair rules | same endpoint, `transport` key |
| **candle replay** | fixture bars are fed through the real `_tick` loop bar by bar: signal → sizing → churn guard → ticket → fill → MFE/MAE → stop/TP/rule exit → lake → M8 → vault | `POST /api/execution/paper/replay` |

The validator is checked in both directions: it accepts orderable sizes and
**rejects** what Kraken rejects (below `ordermin`, below `costmin`, zero volume),
so a green run is not a pass-through.

Replay never writes fixture bars into the shared candle table — the bars are
served through `rt.candle_override`, which is the only substitution for live
candles; everything after it is production code. It is documented as such in the
response (`candleSource`).

Every order the engine builds — paper and live, accepted or blocked — is stored
with its exact wire payload:

```
GET /api/execution/order-tickets?instanceId=…   →  tickets, wireParams, errors, warnings
```

Known, deliberate differences between paper and live:

* **Fee rate** is one account-level setting (`ALPHA_FEE_RATE`, default `0.0016`
  maker) used by both modes. It is not a per-mode constant, so paper PnL matches
  the live account's current Kraken tier instead of flattering it.
* **Fill model** is deterministic: 2 bp slippage and an immediate fill. Live
  post-only orders can rest unfilled, so live execution adds timing risk that
  paper does not model.
* **Live is fail-closed**: the backend boots into paper mode on every restart. Real orders require `ALPHA_LIVE_TRADING_ENABLED=true`, an explicit passkey-authenticated mode switch, authenticated Spot balance + Futures account checks, and both key pairs. REST order/cancel routes, resumed live instances, the engine serializer and MCP order tools all enforce the same guard. Key checks confirm authenticated account access; Kraken still remains the authority on order-specific permissions.

## Prop-firm validation and isolated paper challenges

The **Prop-Firm Autotest** tab runs a server-side, chronological 70/30 in-sample/out-of-sample backtest on real candle history. The Monte-Carlo stage bootstraps UTC-day blocks from OOS trades and applies user-supplied spread, slippage and commission costs, per-trade MAE, daily-loss and static/trailing drawdown limits. It records the Wilson lower bound, 95th-percentile drawdown, daily breach probability and (when multiple parameter sets are provided) server-recomputed DSR/PBO. A Robust badge is impossible without 30 runs, 100 OOS trades and all gates passing. Results, rules and tested parameters are stored in DuckDB.

Only a server-persisted Robust setup can start a paper challenge. It launches a paper-mode strategy instance, while a server watchdog persists challenge equity/rules/open position and checks daily loss at UTC midnight, trailing/static drawdown, profit target and trading days. It is isolated from the exchange order path; challenges resume from DuckDB after process restart. Market-feed gaps remain visible as a data availability limitation rather than synthetic prices.

To allow a later real-mode switch, an operator must set `ALPHA_LIVE_TRADING_ENABLED=true` in the backend environment and restart; the process nevertheless starts in paper and requires the explicit authenticated verification flow each time.

## Repository layout

```
app/
  main.py               FastAPI entrypoint (uvicorn app.main:app)
  config.py             env-driven settings (no hardcoded secrets)
  kraken/               real Spot + Futures v3 clients, WS v2 feed
  quant/                DFA Hurst, indicators, regime, lead-lag, sentiment
  backtest/             event-driven backtester + real metrics (DSR)
  optimizer/            genetic walk-forward optimizer + fitness guardrails
  strategies/           real strategy implementations + gene spaces
  execution/            M8 state, leverage, fees, churn guard, autopsy,
                        StorageUtils, QuantOrchestrator, TradingEngine
  agents/               Agent Twin extraction (GitHub inspect → evidence + gaps),
                        rule compiler (expr/rules), AST evaluator, CompiledTwin,
                        pre-deploy dry run
  storage/              DuckDB lake (candles, trades, vault, state, events, agents)
  crypto/               real WebAuthn (COSE, attestation, assertions)
  auth/                 HMAC session tokens
  api/                  routes (~50 endpoints the UI consumes) + app state
  telegram/             real Bot API HTTP client (optional notifications)
  security/             real .env manager (SettingsEnvManager)
  mcp/                  Python MCP bridge wired to the real clients
mcp-server/
  src/index.ts          stdio transport entry point
  src/http-server.ts    Streamable HTTP transport entry point (:4100)
  src/server.ts         McpServer factory (59 tools + 8 resources + 4 prompts)
  src/alphaClient.ts    HTTP client proxying to the FastAPI backend
  src/tools/            tool registrations (dashboard, market, trading, quant, backtest, workers)
  src/resources.ts      MCP resources, each wired to one named backend route
  src/prompts.ts        MCP prompts (market analysis, backtest, diagnostics, optimize)
bin/
  run.sh                local runner (venv + uvicorn + vite + mcp)
  m8-ctl                control CLI (status/halt/resume/cancel-all/sync/logs)
  forge-smoke           live Agent Forge end-to-end smoke (jsdom + real API)
tests/                  pytest suite (deterministic)
tests/ui/               jsdom UI smoke tests (run by bin/forge-smoke)
src/                    React dashboard (all data from the real backend)
```

## Operating notes

- **Mode switch to live** requires a verified passkey session and configured
  Kraken credentials; the switch is refused otherwise (HTTP 401/412).
- **Funding & liquidation** figures for perps come from the live futures API
  when credentials exist; otherwise the UI shows `unconfigured` — never
  placeholder numbers.
- **Credentials** are read from `.env` (`cp .env.example .env`). Every
   variable is optional: with none set, the UI shows `not_configured` and the
   private endpoints answer 412/424 — no key preview or balance is ever
   invented.
- **Lake data** lives in `data/` (gitignored). `bin/m8-ctl sync` ingests real
  candles; `/api/lake/compact` checkpoints DuckDB; Parquet export is atomic.
- `setup_alpha.py` is the **frozen legacy v1.6.4 skeleton bootstrap**. Its
   barrier is the first executable statement in the script, so nothing is
   written before it decides: it refuses by default, refuses to target the
   repository (or any parent of it), and refuses any target that already
   contains v2.0 production code (`app/main.py`, `app/kraken/spot_client.py`,
   `app/storage/lake.py`, `.git`). The only permitted use is writing the
   historical scaffold to a fresh non-repository path with the explicit
   `--i-understand-this-is-the-frozen-v1.6.4-skeleton` flag. Enforced by
   `tests/test_legacy_barrier.py`.

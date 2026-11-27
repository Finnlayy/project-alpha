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
| Kraken Spot REST | `app/kraken/spot_client.py` — API-2 HMAC-SHA512 signing (nonce → hex → base64) | signature vectors vs. the spec (`tests/test_kraken_clients.py`) |
| Kraken Futures v3 | `app/kraken/futures_client.py` — HMAC-SHA256(timestamp+method+path+body) | signature vectors vs. the spec |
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
| MCP Server | `mcp-server/` — TypeScript MCP server (v2 SDK, 2026-07-28 spec), 35 tools + 5 resources + 4 prompts over stdio/HTTP | `cd mcp-server && npx tsc --noEmit` |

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
.venv/bin/python -m pytest tests/ -q      # 108 tests, all deterministic
npx tsc --noEmit                          # frontend type check
bin/forge-smoke                           # Agent Forge end-to-end (needs API + dev server)
```

Test notes:
- Kraken is not reachable from all CI/sandbox environments; the signing
  schemes are verified against the documented spec (independent reference
  implementations), and every network layer has explicit offline paths.
- Backtest/optimizer tests use deterministic synthetic candles **as fixtures**
  (standard practice) — the engines themselves only ever consume whatever
  candles they are given, and in production that means real Kraken OHLC.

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

**35 tools**, **5 resources**, and **4 prompts** covering:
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
strategy instance is one **agent** — there are no pre-seeded or fake bots.

- **Leaderboard** ranks agents by realized R from closed DuckDB ledger trades
  (with USD P&L, win rate and M8 state). Click an agent to inspect it.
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

`POST /api/agents/extract?repo=owner/repo` walks the repository (GitHub
contents API, ≤60 candidate files, ≤120 KB each) and extracts:

- **indicators** — `atr`, `ema`, `sma`, `rsi`, `stochastic`, `vwap`, `zscore`, …
- **mechanisms** — `stop_loss`, `take_profit`, `trailing_stop`, `position_sizing`,
  `drawdown`, `breakout`, `mean_reversion`, `validation`, …
- **numeric defaults** — e.g. `atr_stop_mult: 1.6`
- **strategy match** — a scored match against the three registry strategies

Every mechanism carries a **file + line + excerpt** locator. Anything the
extractor cannot find is returned in **`gaps`** and rendered as a gap in the UI —
it is never invented. A repository with no trading vocabulary (e.g.
`octocat/Hello-World`) returns a profile with zero evidence, a `notes` line
saying the logic is unverified, and an `unverified fallback` badge instead of a
"matched" badge.

The honest limitation: the twin maps discovered *vocabulary* onto a registry
strategy. Two different sources can therefore collapse onto the same
`strategyType` with different parameters. The response includes
`strategyMatchScore` and `notes` so this is visible rather than overstated.

### Lifecycle

| Step | Endpoint | Notes |
| --- | --- | --- |
| Inspect | `POST /api/agents/extract?repo=` | ~5–15 s; read-only, stores nothing |
| Create | `POST /api/agents` | persona + logic + provenance, persisted in DuckDB |
| Edit | `PUT /api/agents/{id}` | persona fields only |
| Deploy | `POST /api/agents/{id}/deploy` | `{pair, interval}` → starts a real instance |
| Archive | `DELETE /api/agents/{id}` | stops its instances with `AGENT_ARCHIVED` |

**Twin logic and provenance are immutable.** A `PUT` that tries to change
`strategyType` / `strategyParams` / `sourceRef` / `sourceCommit` is rejected with
`ignoredFields` explaining that changing logic requires a new `agent_id`. This
keeps every twin reproducible against the commit it was read from.

### Persona vs. numbers

Persona (name, avatar label, colour, glyph, backstory, voice, personality
sliders) is editable and presentation-only — it styles narration in the
Academy panel and never touches risk. Roster joins happen on exact instance ids,
so a persona can never smear its name/colour onto an unrelated strategy.

### Verifying it live

```bash
.venv/bin/python -m pytest tests/test_agent_twins.py -q   # extractor + API contract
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
per-instance loop (real strategy code, app/strategies/registry.py)
        │
        ├─ M8 state gate (budget multiplier, quarantine)
        ├─ TradeChurnGuard (cooldown, daily cap, fee hurdle)
        ├─ LeverageEngine (sizing, max-leverage caps)
        ▼
PAPER: deterministic fill at live mark ± slippage, ledger in DuckDB
LIVE:  real Kraken order via the signed clients (passkey-gated mode switch)
        │
        ▼
close → AutopsyProcessor (zones, R-multiple, MFE/MAE capture)
      → M8 budget update → profit sweep → vault_ledger
      → events → SSE telemetry → UI
```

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
  agents/               Agent Twin extraction (GitHub inspect → evidence + gaps)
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
  src/server.ts         McpServer factory (35 tools + 5 resources + 4 prompts)
  src/alphaClient.ts    HTTP client proxying to the FastAPI backend
  src/tools/            tool registrations (dashboard, market, trading, quant, backtest, workers)
  src/resources.ts      MCP resources (system status, strategies, workers, kraken)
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
- **Lake data** lives in `data/` (gitignored). `bin/m8-ctl sync` ingests real
  candles; `/api/lake/compact` checkpoints DuckDB; Parquet export is atomic.
- `setup_alpha.py` is the **legacy v1.6.4 skeleton bootstrap**; it refuses to
  run against this repository (it would overwrite production code).

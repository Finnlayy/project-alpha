/**
 * Battle Arena data adapter.
 *
 * Every value displayed by the overlay is derived from a real Projekt:Alpha
 * backend response. Missing feeds stay missing (`null` / `unavailable`) — the
 * Zero-Dummy Guarantee applies to the overlay as much as to the rest of the UI.
 */
import {
  DashboardInitResponse,
  KrakenStatusResponse,
  normalizeQueueMatrix,
  safeFetchJson,
  safeMutation,
} from "../../lib/api";
import {
  ExecutionLog,
  MarketTicker,
  QueueMatrixData,
  TradeOrder,
  TradingStrategy,
} from "../../types";

export interface ArenaCandle {
  time: number;
  timestamp: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

export interface ArenaOpenPosition {
  id?: string;
  side: string;
  entryPrice: number;
  stopPrice: number | null;
  takeProfitPrice: number | null;
  amount: number;
  notionalUSD: number;
  entryTime: string;
  riskUSD: number | null;
}

export interface ArenaWorker {
  id: string;
  name: string;
  strategy: string;
  pair: string;
  mode: string;
  status: string;
  direction: string;
  leverage: number;
  unrealizedPnL: { value: number; percentage: number };
  realizedProfit: number;
  totalProfit: number;
  roi: number;
  closedTrades: number;
  openTrades: number;
  entryPrice: number;
  currentPrice: number;
  m8State?: string;
  openPosition?: ArenaOpenPosition | null;
  genome?: Record<string, any>;
}

export interface ArenaRegime {
  state: string;
  signal: string;
  trendScore: number;
  meanReversionScore: number;
  volatilityScore: number;
  details?: Record<string, any>;
}

export interface ArenaSentiment {
  score: number | null;
  sentiment: string;
  label?: string;
  note?: string;
  confidence: number | null;
  fundingSamples?: number;
}

export interface ArenaTrade extends TradeOrder {
  entry_time?: string;
  exit_time?: string;
  net_pnl?: number;
  r_multiple?: number | null;
  exit_reason?: string;
  instance_id?: string;
  strategy_id?: string;
  entry_price?: number;
  exit_price?: number;
  side?: string;
  ts_open?: number;
  ts_close?: number;
}

/** Persona record from the Agent Forge (/api/agents) — a presentation layer
 *  over a real registry strategy, optionally a Twin of an inspected source. */
export interface AgentPersona {
  id: string;
  name: string;
  title: string;
  strategy_type: string;
  strategy_params: Record<string, number>;
  avatar_label: string;
  color: string;
  symbol: string;
  backstory: string;
  voice: string;
  personality: Record<string, number>;
  source_kind: string;
  source_ref: string;
  source_commit: string;
  extraction: Record<string, any>;
  program?: Record<string, any> | null;
  programType?: string;
  instances: { id: string; status: string | null; pair: string | null; interval: number | null; trades: number }[];
  realizedR: number | null;
  closedTrades: number;
  live: boolean;
}

/** Only running agents compete. Archived/stopped/paused rows are not entries. */
export function isLeaderboardEligible(agent: ArenaAgent): boolean {
  if (agent.status !== 'active') return false;
  if (agent.state === 'PAUSED' || agent.state === 'ARCHIVED') return false;
  return true;
}

/** How many agents the arena shows. Everything beyond this is not on the board. */
export const LEADERBOARD_LIMIT = 10;

/**
 * The leaderboard: active agents only, best first, top 10.
 *
 * `buildAgents` returns the whole roster (it also feeds the chart, the exposure
 * list and the worker selection), so the cut happens here instead of in the view
 * — one rule, one place, and it can be tested without mounting React.
 */
export function leaderboardAgents(agents: ArenaAgent[], limit = LEADERBOARD_LIMIT): ArenaAgent[] {
  return agents
    .filter(isLeaderboardEligible)
    .sort(compareForLeaderboard)
    .slice(0, Math.max(0, limit));
}

/**
 * Ranking score, mirroring `app/arena/leaderboard.py:score_of` exactly.
 *
 * Realized R alone was the previous key; it is size-blind and a two-trade
 * fluke beat a sixty-trade grind. Score = R shrunk by sample confidence
 * + a bounded profit-factor bonus - a drawdown penalty. Agents that never
 * traded score -Infinity: they are listed, never allowed to win.
 */
export function leaderboardScore(a: ArenaAgent): number {
  const trades = a.totalTrades || 0;
  const r = typeof a.realizedR === 'number' && Number.isFinite(a.realizedR) ? a.realizedR : null;
  if (!trades || r === null) return -Infinity;
  const confidence = trades / (trades + 5);
  const pf = typeof a.profitFactor === 'number' && Number.isFinite(a.profitFactor)
    ? Math.min(Math.max(a.profitFactor, 0), 10)
    : null;
  const pfBonus = pf === null ? 0 : 0.15 * Math.log1p(pf);
  const ddPenalty = 0.5 * Math.min(a.maxDrawdownPercent ?? 0, 100);
  return r * confidence + pfBonus - ddPenalty;
}

/** Total order: traded first, then score, R, PnL per budget, win rate, sample. */
export function compareForLeaderboard(a: ArenaAgent, b: ArenaAgent): number {
  const aTraded = (a.totalTrades || 0) > 0 && typeof a.realizedR === 'number';
  const bTraded = (b.totalTrades || 0) > 0 && typeof b.realizedR === 'number';
  if (aTraded !== bTraded) return aTraded ? -1 : 1;
  const as = leaderboardScore(a);
  const bs = leaderboardScore(b);
  if (bs !== as) return bs - as;
  const ar = typeof a.realizedR === 'number' ? a.realizedR : -Infinity;
  const br = typeof b.realizedR === 'number' ? b.realizedR : -Infinity;
  if (br !== ar) return br - ar;
  if (b.totalPnL !== a.totalPnL) return b.totalPnL - a.totalPnL;
  if (b.winRate !== a.winRate) return b.winRate - a.winRate;
  if (b.totalTrades !== a.totalTrades) return b.totalTrades - a.totalTrades;
  return a.id.localeCompare(b.id);
}

export interface ArenaAgent {
  id: string;
  name: string;
  strategyType: string;
  description: string;
  avatarLabel: string;
  color: string;
  style: string;
  styleDetail: string;
  pair: string;
  interval: number;
  mode: 'paper' | 'live';
  status: 'active' | 'inactive' | 'archived' | 'error';
  state: 'IN TRADE' | 'SCANNING' | 'WAITING FOR SETUP' | 'PAUSED' | 'ARCHIVED';
  signal: 'BUY' | 'SELL' | 'FLAT';
  realizedR: number | null;
  floatingR: number | null;
  realizedPnL: number;
  unrealizedPnL: number;
  totalPnL: number;
  winRate: number;
  totalTrades: number;
  wins: number;
  losses: number;
  profitFactor: number;
  openPosition: ArenaOpenPosition | null;
  trades: ArenaTrade[];
  parameters: Record<string, any>;
  createdAt?: string;
  m8State?: string;
  /** present when this agent runs a Forge persona (twin provenance + story) */
  persona?: AgentPersona;
  /** shounen name minted on first leaderboard entry (permanent, from the API) */
  rankedName?: string | null;
  /** what the board shows: ranked name when minted, else the strategy name */
  displayName?: string;
  /** drawdown is reported by the backend; it used to be a hardcoded zero */
  maxDrawdownPercent?: number;
  /** true when the agent has not closed a trade yet (no minted name) */
  unproven?: boolean;
}

const AGENT_STYLES: Record<string, { label: string; detail: string; color: string; avatar: string }> = {
  EMA_TREND_RSI: {
    label: 'Trend · EMA + RSI',
    detail: 'EMA fast/slow cross, RSI gate and ATR stop. Enters with trend, stands down when momentum fades.',
    color: '#8b6cf6',
    avatar: 'ET',
  },
  MEAN_REVERSION_ZSCORE: {
    label: 'Mean Reversion · Z-Score',
    detail: 'Fades statistically extreme closes back toward the rolling mean, with an ATR stop and mean target.',
    color: '#25c9c0',
    avatar: 'MR',
  },
  DONCHIAN_BREAKOUT: {
    label: 'Breakout · Donchian',
    detail: 'Trades closes beyond the N-bar channel with an ATR trailing stop and momentum confirmation.',
    color: '#f2a33c',
    avatar: 'DB',
  },
};

function styleFor(type: string) {
  return AGENT_STYLES[type] || {
    label: type.replace(/_/g, ' ').toLowerCase(),
    detail: 'Rule-based strategy from the Alpha registry. See strategy logic for the exact parameters.',
    color: '#6b7280',
    avatar: (type || 'AG').replace(/[^A-Z]/g, '').slice(0, 2) || 'AG',
  };
}

function num(v: unknown, fallback = 0): number {
  const n = Number(v);
  return Number.isFinite(n) ? n : fallback;
}

export function formatR(value: number | null | undefined, digits = 2): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  return `${value >= 0 ? '+' : ''}${value.toFixed(digits)}R`;
}

export function formatUSD(value: number | null | undefined, digits = 2): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  return `$${value.toLocaleString(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits })}`;
}

export function formatClock(input?: string | number | Date | null, withSeconds = false): string {
  if (!input) return '—';
  const d = new Date(input);
  if (Number.isNaN(d.getTime())) return '—';
  return d.toLocaleTimeString('en-GB', {
    hour: '2-digit',
    minute: '2-digit',
    ...(withSeconds ? { second: '2-digit' } : {}),
    hour12: false,
    timeZone: 'UTC',
  });
}

function floatingR(worker: ArenaWorker | undefined): number | null {
  if (!worker?.openPosition) return null;
  const risk = num(worker.openPosition.riskUSD, NaN);
  if (!(risk > 0)) return null;
  return num(worker.unrealizedPnL?.value) / risk;
}

export function buildAgents(
  strategies: TradingStrategy[],
  matrices: { paper: QueueMatrixData; live: QueueMatrixData } | null,
  workers: ArenaWorker[],
  trades: ArenaTrade[],
  personas: AgentPersona[] = [],
): ArenaAgent[] {
  const strategyById = new Map(strategies.map((s) => [s.id, s]));
  // Persona lookup: by strategy id and by the instance ids that strategy spawned.
  const personaByKey = new Map<string, AgentPersona>();
  for (const p of personas) {
    personaByKey.set(p.id, p);
    // Exact instance ids only. Prefix matching would smear one persona across
    // every strategy that happens to share the same slug.
    for (const inst of p.instances || []) {
      if (inst.id) personaByKey.set(inst.id, p);
    }
  }
  const queueById = new Map<string, ReturnType<typeof normalizeQueueMatrix>['strategies'][number]>();
  for (const q of [matrices?.paper, matrices?.live]) {
    for (const row of q?.strategies || []) {
      if (!queueById.has(row.strategyId)) queueById.set(row.strategyId, row);
    }
  }
  const workerById = new Map(workers.map((w) => [w.id, w]));
  const ids = new Set<string>([
    ...strategies.map((s) => s.id),
    ...queueById.keys(),
    ...workers.map((w) => w.id),
  ]);

  const agents: ArenaAgent[] = [...ids].map((id) => {
    const strategy = strategyById.get(id);
    const persona = personaByKey.get(id);
    const queue = queueById.get(id);
    const worker = workerById.get(id);
    const ownTrades = trades.filter((t) => t.instance_id === id || t.strategy_id === id);
    const rValues = ownTrades.map((t) => t.r_multiple).filter((r): r is number => typeof r === 'number' && Number.isFinite(r));
    const style = styleFor(strategy?.strategyType || worker?.strategy || queue?.strategyType || 'UNKNOWN');
    const direction = (worker?.direction || 'FLAT').toUpperCase();
    const status = strategy?.status || queue?.status || (worker?.status === 'active' ? 'active' : 'inactive');
    const isRunning = worker?.status === 'active' || status === 'active';
    const openPosition = worker?.openPosition || null;
    const wins = queue?.winningTrades ?? ownTrades.filter((t) => num(t.net_pnl) > 0).length;
    const losses = queue?.losingTrades ?? ownTrades.filter((t) => num(t.net_pnl) <= 0).length;

    // A Forge persona overrides the presentation layer only (name, avatar, colour,
    // story). Numbers stay ledger-derived — the twin never owns its own P&L.
    return {
      id,
      // `name` stays the raw identity; `displayName` is what the board shows
      name: persona?.name || strategy?.name || queue?.strategyName || worker?.name || id,
      rankedName: (strategy as any)?.rankedName ?? null,
      displayName: (strategy as any)?.rankedName || persona?.name || strategy?.name || id,
      unproven: Boolean((strategy as any)?.unproven),
      maxDrawdownPercent: num((strategy as any)?.maxDrawdown, 0),
      strategyType: strategy?.strategyType || worker?.strategy || queue?.strategyType || 'UNKNOWN',
      description: strategy?.description || style.detail,
      avatarLabel: persona?.avatar_label || style.avatar,
      color: persona?.color || style.color,
      style: style.label,
      styleDetail: style.detail,
      pair: strategy?.assetPair || worker?.pair || queue?.assetPair || 'BTC/USD',
      interval: strategy?.interval || 60,
      mode: (strategy?.executionMode || worker?.mode || queue?.executionMode || 'paper') as 'paper' | 'live',
      status: status as ArenaAgent['status'],
      state: status === 'archived' ? 'ARCHIVED'
        : !isRunning ? 'PAUSED'
        : openPosition ? 'IN TRADE'
        : worker?.status === 'paused' ? 'WAITING FOR SETUP'
        : 'SCANNING',
      signal: direction === 'LONG' || direction === 'BUY' ? 'BUY' : direction === 'SHORT' || direction === 'SELL' ? 'SELL' : 'FLAT',
      realizedR: rValues.length ? rValues.reduce((a, b) => a + b, 0) : ownTrades.length ? null : 0,
      floatingR: floatingR(worker),
      realizedPnL: num(queue?.realizedPnL, worker?.realizedProfit || 0),
      unrealizedPnL: num(worker?.unrealizedPnL?.value),
      totalPnL: num(queue?.totalPnL, worker?.totalProfit || 0),
      winRate: num(queue?.winRate, ownTrades.length ? (100 * wins) / ownTrades.length : 0),
      totalTrades: num(queue?.totalTrades, ownTrades.length),
      wins,
      losses,
      profitFactor: num(queue?.profitFactor),
      openPosition,
      trades: ownTrades,
      parameters: (strategy?.parameters || worker?.genome || {}) as Record<string, any>,
      createdAt: strategy?.createdAt,
      m8State: worker?.m8State,
      persona,
    };
  });

  // Whole roster, ranked. The leaderboard itself is cut by leaderboardAgents().
  return agents.sort(compareForLeaderboard);
}

export interface ArenaSnapshot {
  strategies: TradingStrategy[];
  agents: ArenaAgent[];
  selectedId: string | null;
  tickers: MarketTicker[];
  candles: ArenaCandle[];
  candleSource: string | null;
  candleError: string | null;
  workers: ArenaWorker[];
  trades: ArenaTrade[];
  logs: ExecutionLog[];
  metrics: Record<string, any> | null;
  init: DashboardInitResponse | null;
  kraken: KrakenStatusResponse | null;
  regime: ArenaRegime | null;
  sentiment: ArenaSentiment | null;
  hurst: number | null;
  queue: { paper: QueueMatrixData; live: QueueMatrixData } | null;
  personas: AgentPersona[];
  lastUpdate: number;
  connected: boolean;
}

export async function fetchArenaCore(): Promise<Partial<ArenaSnapshot>> {
  const [strategies, queueRaw, workersRaw, logsRaw, init, kraken, personas] = await Promise.all([
    safeFetchJson<TradingStrategy[]>('/api/strategies'),
    safeFetchJson<{ paper: QueueMatrixData; live: QueueMatrixData }>('/api/queue-matrices'),
    safeFetchJson<{ workers?: ArenaWorker[] }>('/api/quant/workers'),
    safeFetchJson<{ logs: ExecutionLog[]; metrics: Record<string, any>; orders: TradeOrder[] }>('/api/logs'),
    safeFetchJson<DashboardInitResponse>('/api/dashboard/init'),
    safeFetchJson<KrakenStatusResponse>('/api/kraken/status'),
    safeFetchJson<AgentPersona[]>('/api/agents'),
  ]);

  const queue = queueRaw
    ? { paper: normalizeQueueMatrix(queueRaw.paper, 'paper'), live: normalizeQueueMatrix(queueRaw.live, 'live') }
    : null;
  const workers = Array.isArray(workersRaw?.workers) ? workersRaw.workers : [];
  const trades = [
    ...((queue?.paper.allTimeTrades || []) as ArenaTrade[]),
    ...((queue?.live.allTimeTrades || []) as ArenaTrade[]),
  ].sort((a, b) => num(b.ts_close, new Date(b.exit_time || b.timestamp || 0).getTime()) - num(a.ts_close, new Date(a.exit_time || a.timestamp || 0).getTime()));

  return {
    ...(strategies ? { strategies } : {}),
    queue,
    workers,
    trades,
    logs: logsRaw?.logs || [],
    metrics: logsRaw?.metrics || null,
    init,
    kraken,
    personas: Array.isArray(personas) ? personas : [],
    connected: !!kraken && (kraken.ohlcStreamConnected ?? kraken.connected ?? false),
    lastUpdate: Date.now(),
  };
}

export async function fetchArenaMarket(pair: string, interval: number): Promise<Partial<ArenaSnapshot>> {
  const [market, ohlc] = await Promise.all([
    safeFetchJson<MarketTicker[]>(`/api/market-data?pair=${encodeURIComponent(pair)}`),
    safeFetchJson<{
      pair: string;
      interval: number;
      candles: ArenaCandle[];
      source: string;
    }>(`/api/backtest/ohlc?pair=${encodeURIComponent(pair)}&interval=${interval}&count=120`, undefined, 9000),
  ]);
  return {
    ...(Array.isArray(market) ? { tickers: market } : {}),
    candles: ohlc?.candles || [],
    candleSource: ohlc?.source || null,
    candleError: ohlc?.candles?.length ? null : 'No authentic OHLC candles for this pair/timeframe.',
  };
}

export async function fetchArenaQuant(symbol: string): Promise<Partial<ArenaSnapshot>> {
  const [regime, sentiment, hurst] = await Promise.all([
    safeFetchJson<ArenaRegime>(`/api/quant/regime/ampel?symbol=${encodeURIComponent(symbol)}`),
    safeFetchJson<ArenaSentiment>(`/api/quant/sentiment/score?symbol=${encodeURIComponent(symbol)}`),
    safeFetchJson<{ hurstExponent?: number }>(`/api/quant/dfa/hurst?symbol=${encodeURIComponent(symbol)}`),
  ]);
  return {
    regime: regime || null,
    sentiment: sentiment || null,
    hurst: typeof hurst?.hurstExponent === 'number' ? hurst.hurstExponent : null,
  };
}

export interface ArenaAnswer {
  question: string;
  answer: string;
  agentId: string;
  timestamp: number;
  ok: boolean;
}

/** Real copilot call: deterministic sensitivity re-runs on the agent's own genome. */
export async function askAgent(agent: ArenaAgent, question: string): Promise<ArenaAnswer> {
  const q = question.trim();
  const base = { question: q, agentId: agent.id, timestamp: Date.now() };
  if (!q) return { ...base, answer: 'Type a question first.', ok: false };

  const match = /why|signal|buy|sell|entry|trade/i.exec(q);
  if (match && agent.trades.length) {
    const last = agent.trades[0];
    const reason = (last.exit_reason || 'CLOSED').replace(/_/g, ' ').toLowerCase();
    return {
      ...base,
      ok: true,
      answer: `${agent.name} is ${agent.state.toLowerCase()} on ${agent.pair}. Latest real fill: ${String(last.side || '').toUpperCase()} @ ${num(last.price ?? last.entry_price).toLocaleString()}, closed via ${reason} at ${formatR(last.r_multiple)}. Rule: ${agent.styleDetail}`,
    };
  }

  const result = await safeMutation<{
    success: boolean;
    suggestions: Array<{ parameter: string; currentValue: string; deltaPlus10pctUSD: number | null }>;
    method?: string;
  }>('/api/ai/suggest', 'POST', {
    strategyId: agent.id,
    strategyType: agent.strategyType,
    assetPair: agent.pair,
    interval: agent.interval,
    parameters: agent.parameters,
  }, 12000);

  if (!result.ok || !result.data?.suggestions?.length) {
    return {
      ...base,
      ok: false,
      answer: result.error || 'Sensitivity engine returned no suggestion — no invented answer will be shown.',
    };
  }
  const best = [...result.data.suggestions]
    .filter((s) => typeof s.deltaPlus10pctUSD === 'number')
    .sort((a, b) => (b.deltaPlus10pctUSD || 0) - (a.deltaPlus10pctUSD || 0))[0];
  return {
    ...base,
    ok: true,
    answer: best
      ? `${agent.name}: on the real backtest window, ${best.parameter} = ${best.currentValue} has the best +10% sensitivity (${formatUSD(best.deltaPlus10pctUSD)} PnL delta). ${result.data.method || ''}`
      : `${agent.name}: sensitivity re-run completed with no measurable PnL delta.`,
  };
}

/** Derives a real "fastest TP" figure from closed ledger trades. */
export function fastestTakeProfit(trades: ArenaTrade[]): { ms: number; agent: string } | null {
  let best: { ms: number; agent: string } | null = null;
  for (const t of trades) {
    if (!/TAKE_PROFIT|TP/i.test(t.exit_reason || '')) continue;
    const duration = num(t.ts_close) - num(t.ts_open);
    if (!(duration > 0)) continue;
    if (!best || duration < best.ms) best = { ms: duration, agent: t.strategyName || t.strategy_id || 'agent' };
  }
  return best;
}

export function sessionLabel(date = new Date()): string {
  const h = date.getUTCHours();
  if (h >= 13 && h < 22) return 'NEW YORK';
  if (h >= 8 && h < 13) return 'LONDON';
  if (h >= 0 && h < 8) return 'ASIA';
  return 'SYDNEY';
}

export function asianOpenCountdown(date = new Date()): string {
  // Kraken's "Asia open" reference in the reference overlay is 00:00 UTC.
  const end = new Date(date);
  end.setUTCHours(24, 0, 0, 0);
  const diff = Math.max(0, end.getTime() - date.getTime());
  const h = Math.floor(diff / 3600000);
  const m = Math.floor((diff % 3600000) / 60000);
  const s = Math.floor((diff % 60000) / 1000);
  return [h, m, s].map((v) => String(v).padStart(2, '0')).join(':');
}

export interface TradingStrategy {
  id: string;
  name: string;
  description: string;
  code: string;
  strategyType?: string;
  status: 'active' | 'inactive' | 'archived' | 'error';
  assetPair: string;
  interval: number; // in minutes (Kraken OHLC timeframe: 1, 5, 15, 30, 60, 240, 1440, etc.)
  executionMode?: 'paper' | 'live'; // Strategy-specific independent execution queue
  parameters: Record<string, number | string | boolean>;
  hardStopEnabled?: boolean;
  hardStopPercent?: number;
  createdAt: string;
  seededFromId?: string;
  seededFromName?: string;
  version?: number;
  archivedAt?: string;
  evolutionGeneration?: number;
  evolutionFitness?: number;
}

/**
 * Formats a strategy interval / timeframe into standard Kraken format (e.g., 1m, 5m, 15m, 1h, 4h, 1d)
 */
export function formatTimeframe(intervalMinutesOrSecs?: number | null): string {
  if (!intervalMinutesOrSecs && intervalMinutesOrSecs !== 0) return "5m";
  const num = Number(intervalMinutesOrSecs);
  if (num === 1) return "1m";
  if (num === 5) return "5m";
  if (num === 15) return "15m";
  if (num === 30) return "30m";
  if (num === 60) return "1h";
  if (num === 240) return "4h";
  if (num === 720) return "12h";
  if (num === 1440) return "1d";
  if (num === 10080) return "1w";
  if (num === 21600) return "15d";
  if (num >= 60 && num % 60 === 0) return `${num / 60}h`;
  return `${num}m`;
}

/** Every top-level view the shell can render. Single source of truth for nav. */
export type AlphaPage =
  | "show"
  | 'arena' | 'overview' | 'health' | 'regime' | 'execution' | 'academy'
  | 'orchestrator' | 'swarm' | 'backtesting' | 'genetic' | 'queues'
  | 'ledgers' | 'datalake' | 'propfirm';

export interface MarketTicker {
  pair: string;
  price: number;
  symbol?: string;
  lastPrice?: number;
  change24h: number;
  high: number;
  low: number;
  volume: number;
  timestamp: string;
}

export interface ExecutionLog {
  id: string;
  timestamp: string;
  level: 'info' | 'warn' | 'error' | 'trade';
  message: string;
  strategyId?: string;
}

export interface TradeOrder {
  id: string;
  strategyId: string;
  strategyName: string;
  timestamp: string;
  type: 'buy' | 'sell';
  price: number;
  amount: number;
  total: number;
  pair: string;
  status: 'filled' | 'pending';
  executionMode?: 'paper' | 'live';
  pnl?: number;
  /** Raw ledger fields passed through by /api/logs and /api/queue-matrices. */
  instance_id?: string;
  strategy_id?: string;
  net_pnl?: number;
  r_multiple?: number | null;
  exit_reason?: string;
  entry_price?: number;
  exit_price?: number;
  side?: string;
  ts_open?: number;
  ts_close?: number;
  mfe_pct?: number;
  mae_pct?: number;
}

export interface StrategyPnL {
  strategyId: string;
  strategyName: string;
  realizedPnL: number;
  unrealizedPnL: number;
  totalPnL: number;
  totalTrades: number;
  winningTrades: number;
  losingTrades: number;
  winRate: number;
  volumeTradedUSD: number;
  executionMode?: 'paper' | 'live';
}

export interface DailyPnLDay {
  date: string; // "YYYY-MM-DD"
  formattedDate: string; // "Aug 14, 2026"
  dayOfWeek: number; // 0 = Sunday, 1 = Monday, ..., 6 = Saturday
  dayLabel: string; // "Sun", "Mon", etc.
  dayOfMonth: number; // 1-31
  monthLabel: string; // "Aug"
  pnl: number; // Net USD P&L
  realizedPnL: number;
  unrealizedPnL?: number;
  tradesCount: number;
  wins: number;
  losses: number;
  winRate: number;
  volumeUSD: number;
  isToday: boolean;
  isFuture?: boolean;
  machineState?: {
    automationLevel: number;
    executionMode: 'paper' | 'live';
    engineStatus: 'active' | 'idle' | 'halted' | 'standby';
    activeWorkersCount: number;
    daemonHealth: string;
  };
}

export interface DailyPnLHeatmapData {
  strategyId: string;
  strategyName: string;
  assetPair: string;
  year?: number;
  month?: number;
  monthLabel?: string;
  days: DailyPnLDay[];
  total30DPnL: number;
  totalMonthPnL?: number;
  greenDays: number;
  redDays: number;
  flatDays: number;
  bestDay: { date: string; formattedDate: string; pnl: number };
  worstDay: { date: string; formattedDate: string; pnl: number };
  winRatePercent: number; // % of profitable days
  avgDailyPnL: number;
  profitFactor: number;
}

export interface StrategyQueueMatrix {
  strategyType?: string;
  strategyId: string;
  strategyName: string;
  assetPair: string;
  status: 'active' | 'inactive' | 'error';
  interval: number;
  executionMode: 'paper' | 'live';
  parameters?: Record<string, any>;
  realizedPnL: number;
  unrealizedPnL: number;
  totalPnL: number;
  totalTrades: number;
  winningTrades: number;
  losingTrades: number;
  winRate: number;
  volumeTradedUSD: number;
  profitFactor: number;
  maxDrawdown: number;
  avgTradeReturn: number;
  bestTrade: number;
  worstTrade: number;
  trades: TradeOrder[];
}

export interface QueueMatrixData {
  queue: 'paper' | 'live';
  queueLabel: string;
  automationLevel: number;
  totalRealizedPnL: number;
  totalUnrealizedPnL: number;
  totalPnL: number;
  cumulativeReturnPercent: number;
  totalClosedTrades: number;
  totalAllTrades: number;
  winningTrades: number;
  losingTrades: number;
  winRate: number;
  volumeTradedUSD: number;
  profitFactor: number;
  sharpeRatio: number;
  sortinoRatio: number;
  maxDrawdownPercent: number;
  averageTradeReturn: number;
  bestTradeUSD: number;
  worstTradeUSD: number;
  activeWorkers: number;
  strategies: StrategyQueueMatrix[];
  allTimeTrades: TradeOrder[];
  pnlTrajectory: Array<{
    tradeIndex: number;
    time: string;
    tradePnL: number;
    cumPnL: number;
    pair: string;
    type: 'buy' | 'sell';
    strategyName: string;
  }>;
  assetBreakdown: Array<{
    pair: string;
    volumeUSD: number;
    tradesCount: number;
    netPnL: number;
    winRate: number;
  }>;
}

export interface KrakenSpotPosition {
  asset: string;
  name: string;
  amount: number;
  available: number;
  inOrders: number;
  unitPriceUSD: number;
  totalValueUSD: number;
  portfolioPercentage: number;
  change24h: number;
  type: 'fiat' | 'crypto' | 'stablecoin';
}

export interface KrakenProPosition {
  id: string;
  pair: string;
  type: 'long' | 'short';
  contractType: 'perpetual' | 'margin' | 'futures';
  size: number;
  notionalValueUSD: number;
  leverage: number;
  entryPrice: number;
  markPrice: number;
  liquidationPrice: number;
  collateralUSD: number;
  marginRequirementUSD: number;
  unrealizedPnLUSD: number;
  unrealizedPnLPercent: number;
  fundingRate?: number;
  status: 'open' | 'closed';
}

export interface KrakenCredentialDetails {
  configured: boolean;
  keyPreview?: string;
  /** 'env' = a real key loaded from the environment.
   *  'not_configured' = no key present. The backend never reports a
   *  fabricated/synthetic credential state (Zero-Dummy Guarantee). */
  source?: 'env' | 'not_configured';
  apiDomain: string; // 'api.kraken.com' (Spot) vs 'futures.kraken.com' (Futures)
  displayName: string;
  description: string;
  permissions?: string[];
  lastValidated?: string;
}

export interface KrakenDualCredentialsStatus {
  hasSpotCredentials: boolean;
  hasFuturesCredentials: boolean;
  bothConfigured: boolean;
  anyConfigured: boolean;
  spot: KrakenCredentialDetails;
  futures: KrakenCredentialDetails;
}

export interface KrakenAccountLedgers {
  mode: 'paper' | 'live';
  hasCredentials: boolean;
  hasSpotCredentials?: boolean;
  hasFuturesCredentials?: boolean;
  credentialsStatus?: KrakenDualCredentialsStatus;
  lastSync: string;
  spot: {
    totalValueUSD: number;
    freeCashUSD: number;
    cryptoValueUSD: number;
    change24hUSD: number;
    change24hPercent: number;
    assets: KrakenSpotPosition[];
  };
  pro: {
    totalCollateralUSD: number;
    freeMarginUSD: number;
    usedMarginUSD: number;
    marginLevelPercent: number;
    totalUnrealizedPnL: number;
    unrealizedPnLPercent: number;
    effectiveLeverage: number;
    positions: KrakenProPosition[];
  };
}

export interface FuturesRiskTelemetry {
  total_unrealized_pnl_usd: number;
  unrealized_pnl_percent: number;
  total_collateral_usd: number;
  free_margin_usd: number;
  used_margin_usd: number;
  margin_level_percent: number;
  effective_leverage: number;
  open_positions_count: number;
  nearest_liquidation_distance_percent: number;
  daily_funding_fee_est_usd?: number;
  m8_gate_status?: string;
}

export interface SpotVaultTelemetry {
  total_value_usd: number;
  free_cash_usd: number;
  crypto_value_usd: number;
  change_24h_usd: number;
  change_24h_percent: number;
  assets_count: number;
  leverage: number;
  liquidation_risk: string;
}

export interface RunnerMetrics {
  cpuUsage: number;
  memoryUsage: number;
  latencyMs: number;
  activeWorkers: number;
  paperWorkers?: number;
  liveWorkers?: number;
  totalTrades: number;
  profitLossPercentage: number;
  balanceUSD: number;
  balanceBTC: number;
  portfolioUSD?: number;
  baselineUSD?: number;
  initialPaperBalanceUSD?: number;
  automationLevel?: 2 | 4;
  automationLevelLabel?: string;
  activeLedgerMode?: 'paper' | 'live';
  paperBalances?: Record<string, number>;
  liveKrakenBalances?: Record<string, number>;
  hasCredentials?: boolean;
  hasSpotCredentials?: boolean;
  hasFuturesCredentials?: boolean;
  credentialsStatus?: KrakenDualCredentialsStatus;
}

export interface StrategyManifest {
  schemaVersion: string;
  manifestId: string;
  updatedAt: string;
  totalStrategies: number;
  activeCount: number;
  environment: string;
  strategies: TradingStrategy[];
  persistedPath?: string;
}

export interface AuditReport {
  status: 'clean' | 'warning' | 'error';
  summary: string;
  issues: string[];
  recommendations: string;
  riskScore?: number;
  codeSmells?: string[];
  manifestLearnedInsights?: string;
}

export interface TweakedStrategyResult {
  name: string;
  description: string;
  assetPair: string;
  interval: number;
  parameters: Record<string, number | string | boolean>;
  code: string;
  tweaksApplied: string[];
  reasoning: string;
  expectedImprovement: string;
}

export interface KrakenSymbolInfo {
  symbol: string;
  wsname: string;
  altname: string;
  base: string;
  quote: string;
  status: string;
  lotDecimals: number;
  pairDecimals: number;
  costDecimals?: number;
  ordermin?: string;
  costmin?: string;
  hasLeverage?: boolean;
  leverageBuy?: number[];
  leverageSell?: number[];
}

export interface KrakenAssetPairsResponse {
  total: number;
  symbols: KrakenSymbolInfo[];
  quotes: string[];
  popularSymbols: string[];
}

export interface BacktestConfig {
  strategyId: string;
  assetPair: string;
  interval: number; // Kraken interval: 1, 5, 15, 30, 60, 240, 1440
  candleCount: number; // e.g. 100, 250, 500, 720
  initialBalance: number; // e.g. 10000 USD
  feePercent: number; // e.g. 0.26%
  slippagePercent: number; // e.g. 0.05%
  hardStopEnabled: boolean;
  hardStopPercent: number;
  customParameters?: Record<string, any>;
  customCode?: string;
}

export interface BacktestTrade {
  id: string;
  type: 'buy' | 'sell';
  entryTime: string;
  exitTime?: string;
  entryPrice: number;
  exitPrice?: number;
  amount: number;
  totalValue: number;
  fee: number;
  pnl: number;
  pnlPercent: number;
  reason: string;
  status: 'closed' | 'open';
}

export interface BacktestEquityPoint {
  timestamp: string;
  time: string;
  price: number;
  equity: number;
  benchmarkEquity: number;
  drawdown: number;
  cash: number;
  assetHoldings: number;
  action?: 'buy' | 'sell' | 'stop-loss';
  tradePrice?: number;
}

export interface BacktestSummary {
  initialBalance: number;
  finalBalance: number;
  totalReturnUSD: number;
  totalReturnPercent: number;
  benchmarkReturnPercent: number;
  alpha: number;
  maxDrawdownPercent: number;
  maxDrawdownUSD: number;
  sharpeRatio: number;
  sortinoRatio: number;
  profitFactor: number;
  winRate: number;
  totalTrades: number;
  winningTrades: number;
  losingTrades: number;
  averageTradeReturn: number;
  bestTradeUSD: number;
  worstTradeUSD: number;
  avgHoldCandles: number;
  totalFeesPaid: number;
}

export interface BacktestAITweakItem {
  parameter?: string;
  currentValue?: string | number;
  suggestedValue?: string | number;
  rationale?: string;
  description?: string;
}

export interface BacktestAIAnalysis {
  score?: number;
  verdict?: 'Exceptional' | 'Viable' | 'Needs Optimization' | 'High Risk' | string;
  confidenceScore?: number;
  executiveSummary: string;
  overallAssessment?: string;
  regimePerformance: {
    trendingUp: string;
    trendingDown: string;
    choppyRange?: string;
    choppyVolatile?: string;
  };
  drawdownDiagnosis?: string;
  recommendedTweaks: Array<string | BacktestAITweakItem>;
  riskWarnings?: string[];
  suggestedParameters?: Record<string, any>;
}

export interface BacktestResult {
  id: string;
  strategyId: string;
  strategyName: string;
  assetPair: string;
  interval: number;
  periodLabel: string;
  startTime: string;
  endTime: string;
  totalCandles: number;
  summary: BacktestSummary;
  equityCurve: BacktestEquityPoint[];
  trades: BacktestTrade[];
  aiAnalysis?: BacktestAIAnalysis;
}

// GENETIC WALK-FORWARD STRATEGY OPTIMIZER TYPES
export interface GeneticChromosome {
  // 1. ATR Dynamic Stop / Take-Profit Genes
  atrPeriod: number; // 7 - 30
  atrStopMultiplier: number; // 1.0 - 4.5
  atrTakeProfitMultiplier: number; // 1.5 - 8.0
  useTrailingAtr: boolean;
  trailingAtrStep: number; // 0.2 - 2.0

  // 2. Volume Filters
  useVolumeFilter: boolean;
  rvolThreshold: number; // 1.0 - 3.5 (Relative Volume compared to 20-SMA)
  useObvTrend: boolean; // On-Balance Volume slope confirmation

  // 3. Trend Filters
  useTrendFilter: boolean;
  trendFastEma: number; // 5 - 35
  trendSlowEma: number; // 35 - 200
  adxFilterEnabled: boolean;
  adxThreshold: number; // 15 - 35

  // 4. Fair Value Gap (FVG) Imbalance Filters
  useFvgFilter: boolean;
  fvgMinGapPercent: number; // 0.05% - 1.0%
  fvgMitigationStrict: boolean; // Require price to retest FVG imbalance before entry

  // 5. Change In State of Delivery (CISD) & SMC Structure Filters
  useCisdFilter: boolean;
  cisdLookback: number; // 5 - 25 candles
  cisdDisplacementMult: number; // 1.1 - 2.5x average body range

  // 6. Multi-Timeframe (MTF) Alignment
  useMtfFilter: boolean;
  mtfMultiplier: number; // 3 - 12 (e.g. 5m -> 15m/1h macro trend)
  mtfTrendEma: number; // 20 - 100 on higher timeframe

  // 7. Sizing & Risk
  riskPerTradePercent: number; // 0.5% - 5.0%
}

export interface WfoDsrGateResult {
  passed: boolean;
  dsrThreshold?: number;
  isDsr: number;
  oosDsr: number;
  isTrades: number;
  oosTrades: number;
  isReturnPercent?: number;
  oosReturnPercent?: number;
  oosSharpeRatio?: number;
  reasons: string[];
}

export interface CounterfactualReplayResult {
  ok?: boolean;
  candlesUsed?: number;
  baselineSummary: BacktestSummary;
  candidateSummary: BacktestSummary;
  baselineZones?: Record<string, number>;
  candidateZones?: Record<string, number>;
  deltas: {
    returnDeltaPercent: number;
    netPnlDeltaUSD?: number;
    sharpeDelta: number;
    dsrDelta?: number;
    drawdownDeltaPercent: number;
    winRateDelta: number;
    profitFactorDelta?: number;
    tradesDelta: number;
  };
  ledgerComparison?: {
    windowStartMs: number;
    windowEndMs: number;
    realTradesInWindow: number;
    realNetPnlUSD: number;
    realWinRate: number;
    counterfactualNetPnlUSD: number;
    counterfactualVsRealDeltaUSD: number;
  } | null;
}

export interface GeneticIndividual {
  id: string;
  generation: number;
  genes: GeneticChromosome;
  fitness: number;
  inSampleSummary: BacktestSummary;
  outOfSampleSummary: BacktestSummary;
  overallReturn: number;
  overallDrawdown: number;
  sharpeRatio: number;
  winRate: number;
  tradesCount: number;
  robustnessIndex: number; // (OOS Sharpe / IS Sharpe) * 100 or stability rating
  rank: number;
  isSurvivor: boolean;
  isBaselineSeed?: boolean;
  wfoGate?: WfoDsrGateResult;
}

export interface GeneticConfig {
  populationSize: number; // 30 individuals
  maxGenerations: number; // 50 generations
  survivorsCount: number; // 3 survivors
  mutationRate: number; // e.g. 0.18
  crossoverRate: number; // e.g. 0.80
  walkForwardSplitPercent: number; // e.g. 70 (70% In-Sample Train / 30% Out-of-Sample Test)
  assetPair: string;
  interval: number;
  candleCount: number;
  initialBalance: number;
  feePercent: number;
  slippagePercent: number;
  baselineStrategyId?: string; // Optional: seed initial population with an existing strategy
  baselineStrategyName?: string;
  seedGenes?: Partial<GeneticChromosome>;
}

export interface GenerationHistoryPoint {
  generation: number;
  bestFitness: number;
  avgFitness: number;
  bestReturn: number;
  bestSharpe: number;
  bestDrawdown: number;
  bestIndividualId: string;
}

export interface GeneticOptimizationResult {
  id: string;
  assetPair: string;
  interval: number;
  totalGenerationsCompleted: number;
  populationSize: number;
  survivorCount: number;
  bestIndividual: GeneticIndividual;
  topSurvivors: GeneticIndividual[];
  population: GeneticIndividual[];
  history: GenerationHistoryPoint[];
  inSampleCandles: number;
  outOfSampleCandles: number;
  generatedCode: string;
  baselineStrategyId?: string;
  baselineStrategyName?: string;
  baselineIndividual?: GeneticIndividual;
  wfoGate?: WfoDsrGateResult;
  counterfactualReplay?: CounterfactualReplayResult;
  baselineComparison?: {
    returnDelta: number;
    sharpeDelta: number;
    winRateDelta: number;
    drawdownDelta: number;
    baselineFitness: number;
    evolvedFitness: number;
    improvementPercent: number;
    isBetter: boolean;
  };
}

export interface WatchdogBufferedEvent {
  id: string;
  timestamp: number;
  timeFormatted: string;
  module: string;
  type: 'HEARTBEAT_ACK' | 'FRAME_BUFFER_TICK' | 'LATENCY_PROBE' | 'QUEUE_DRAIN' | 'STREAM_KEEPALIVE' | 'CIRCUIT_BREAKER_CHECK' | 'MEMORY_SYNC';
  severity: 'OK' | 'INFO' | 'WARN' | 'DEBUG';
  latency_ms: number;
  details: string;
  source: string;
  payload_bytes?: number;
}

export * from './types/trading';

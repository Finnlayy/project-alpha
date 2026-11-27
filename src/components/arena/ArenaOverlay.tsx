import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Activity, AlertCircle, ArrowUpRight, Bot, CircleDot, Clock3, Cpu,
  Flame, LineChart, MessageSquare, Radio, Send, ShieldCheck, Sparkles, TrendingDown,
  TrendingUp, Trophy, Zap,
} from 'lucide-react';
import { safeMutation } from '../../lib/api';
import {
  ArenaAgent, ArenaAnswer, ArenaSnapshot, ArenaTrade, askAgent, asianOpenCountdown,
  LEADERBOARD_LIMIT, buildAgents, fastestTakeProfit, fetchArenaCore, fetchArenaMarket, fetchArenaQuant,
  formatClock, isLeaderboardEligible, leaderboardAgents,
  formatR, formatUSD, sessionLabel,
} from './arenaData';
import ArenaChart from './ArenaChart';
import AgentForge from './AgentForge';
import './arena.css';

interface Props {
  onOpenOrchestrator: () => void;
  onNavigate: (page: string) => void;
}

const ALPHA_VIEWS = [
  ['overview', 'Overview'],
  ['health', 'System Health'],
  ['regime', 'Regimes & DFA'],
  ['execution', 'M8 Execution'],
  ['academy', 'Academy & Drills'],
  ['orchestrator', 'Orchestrator'],
  ['swarm', 'Worker Swarm'],
  ['backtesting', 'Backtesting'],
  ['genetic', 'Genetic Optimizer'],
  ['queues', 'Queue Matrices'],
  ['ledgers', 'Kraken Ledgers'],
  ['datalake', 'Data Lake'],
];

const EMPTY: ArenaSnapshot = {
  strategies: [],
  agents: [],
  selectedId: null,
  tickers: [],
  candles: [],
  candleSource: null,
  candleError: null,
  workers: [],
  trades: [],
  logs: [],
  metrics: null,
  init: null,
  kraken: null,
  regime: null,
  sentiment: null,
  hurst: null,
  queue: null,
  personas: [],
  lastUpdate: 0,
  connected: false,
};

function rsi(values: number[], period = 14): number | null {
  if (values.length <= period) return null;
  let gains = 0;
  let losses = 0;
  for (let i = values.length - period; i < values.length; i++) {
    const diff = values[i] - values[i - 1];
    if (diff >= 0) gains += diff; else losses -= diff;
  }
  if (losses === 0) return 100;
  const rs = gains / losses;
  return 100 - 100 / (1 + rs);
}

function atr(candles: ArenaSnapshot['candles'], period = 14): number | null {
  if (candles.length <= period) return null;
  let sum = 0;
  for (let i = candles.length - period; i < candles.length; i++) {
    const c = candles[i];
    const prev = candles[i - 1];
    if (!prev) continue;
    sum += Math.max(c.high - c.low, Math.abs(c.high - prev.close), Math.abs(c.low - prev.close));
  }
  return sum / period;
}

function relativeAge(iso?: string): string {
  if (!iso) return '—';
  const ms = Date.now() - new Date(iso).getTime();
  if (!Number.isFinite(ms) || ms < 0) return '—';
  const d = Math.floor(ms / 86400000);
  if (d >= 1) return `${d}d`;
  return `${Math.floor(ms / 3600000)}h`;
}

function exitLabel(reason = ''): string {
  if (/TAKE_PROFIT|TP/i.test(reason)) return 'TAKE PROFIT';
  if (/STOP_LOSS|STOP/i.test(reason)) return 'STOPPED';
  if (/BREAKEVEN|BE/i.test(reason)) return 'BREAK EVEN';
  return reason.replace(/_/g, ' ').toUpperCase() || 'CLOSED';
}

function MiniReplay({ agent, candles }: { agent: ArenaAgent | null; candles: ArenaSnapshot['candles'] }) {
  const trade = agent?.trades?.[0];
  const points = useMemo(() => candles.slice(-50).map((c) => c.close), [candles]);
  if (!trade || points.length < 2) {
    return (
      <div className="arena-replay-empty">
        <LineChart size={18} />
        <span>No closed trade replay available for this agent.</span>
      </div>
    );
  }
  const min = Math.min(...points, Number(trade.entry_price), Number(trade.exit_price));
  const max = Math.max(...points, Number(trade.entry_price), Number(trade.exit_price));
  const span = max - min || 1;
  const path = points.map((p, i) => `${(i / (points.length - 1)) * 100},${44 - ((p - min) / span) * 38}`).join(' ');
  const lineY = (p: number) => 44 - ((p - min) / span) * 38;
  return (
    <div className="arena-replay">
      <svg viewBox="0 0 100 48" preserveAspectRatio="none" aria-label="Real trade replay price path">
        <line x1="0" x2="100" y1="24" y2="24" stroke="#272c34" strokeDasharray="2 2" />
        <polyline points={path} fill="none" stroke="#21d17b" strokeWidth="0.7" vectorEffect="non-scaling-stroke" />
        <line x1="0" x2="100" y1={lineY(Number(trade.entry_price))} y2={lineY(Number(trade.entry_price))} stroke="#dbe4ee" strokeDasharray="3 2" strokeWidth="0.6" />
        <line x1="0" x2="100" y1={lineY(Number(trade.exit_price))} y2={lineY(Number(trade.exit_price))} stroke={Number(trade.net_pnl) >= 0 ? '#38e0a0' : '#ff5c74'} strokeDasharray="3 2" strokeWidth="0.6" />
      </svg>
      <div className="arena-replay-labels">
        <span>ENTRY {formatUSD(Number(trade.entry_price))}</span>
        <span>{exitLabel(trade.exit_reason)} {formatUSD(Number(trade.exit_price))}</span>
        <span className={Number(trade.r_multiple || 0) >= 0 ? 'text-emerald-400' : 'text-rose-400'}>{formatR(trade.r_multiple)}</span>
      </div>
    </div>
  );
}

export default function ArenaOverlay({ onOpenOrchestrator, onNavigate }: Props) {
  const [snapshot, setSnapshot] = useState<ArenaSnapshot>(EMPTY);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [intervalOverride, setIntervalOverride] = useState<number | null>(null);
  const [now, setNow] = useState(new Date());
  const [chatOpen, setChatOpen] = useState(false);
  const [question, setQuestion] = useState('');
  const [answers, setAnswers] = useState<ArenaAnswer[]>([]);
  const [asking, setAsking] = useState(false);
  const [academyTab, setAcademyTab] = useState<'TRADE' | 'LOGIC'>('TRADE');
  const [agentAction, setAgentAction] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [forgeOpen, setForgeOpen] = useState(false);
  const strategiesRef = useRef<ArenaSnapshot['strategies']>([]);

  useEffect(() => {
    const id = window.setInterval(() => setNow(new Date()), 1000);
    return () => window.clearInterval(id);
  }, []);

  const loadCore = useCallback(async () => {
    const next = await fetchArenaCore();
    if (next.strategies) strategiesRef.current = next.strategies;
    setSnapshot((prev) => ({
      ...prev,
      ...next,
      strategies: next.strategies || strategiesRef.current,
    }));
  }, []);

  useEffect(() => {
    loadCore();
    const id = window.setInterval(loadCore, 6000);
    return () => window.clearInterval(id);
  }, [loadCore]);

  // Agents are recomputed whenever a core feed lands.
  useEffect(() => {
    setSnapshot((prev) => ({
      ...prev,
      agents: buildAgents(prev.strategies, prev.queue, prev.workers, prev.trades, prev.personas),
    }));
  }, [snapshot.strategies, snapshot.queue, snapshot.workers, snapshot.trades, snapshot.personas]);

  // `agents` is the whole running roster; `board` is what the leaderboard shows:
  // active entries only, best first, top 10. Non-eligible agents still exist for
  // the chart/exposure views, they just do not compete on the board.
  const agents = snapshot.agents;
  const board = useMemo(() => leaderboardAgents(agents), [agents]);
  // three different things, kept apart: how many are competing, how many were
  // cut by the top-10 rule, and how many are simply not running
  const competing = useMemo(() => agents.filter(isLeaderboardEligible).length, [agents]);
  const belowTheCut = Math.max(0, competing - board.length);
  const notRunning = agents.length - competing;

  useEffect(() => {
    if (!agents.length) return;
    // selection follows the board so the chart opens on the #1 agent
    const pool = board.length ? board : agents;
    if (!selectedId || !pool.some((a) => a.id === selectedId)) setSelectedId(pool[0].id);
  }, [agents, board, selectedId]);

  const selected = agents.find((a) => a.id === selectedId) || agents[0] || null;
  const pair = selected?.pair || snapshot.tickers[0]?.pair || snapshot.init?.symbols?.[0] || 'BTC/USD';
  const interval = Number(intervalOverride ?? selected?.interval ?? snapshot.init?.default_timeframe ?? 60) || 60;

  const loadMarket = useCallback(async () => {
    const next = await fetchArenaMarket(pair, interval);
    setSnapshot((prev) => ({ ...prev, ...next }));
  }, [pair, interval]);

  useEffect(() => {
    loadMarket();
    const id = window.setInterval(loadMarket, 15000);
    return () => window.clearInterval(id);
  }, [loadMarket]);

  useEffect(() => {
    const q = selected?.pair || pair;
    let cancelled = false;
    fetchArenaQuant(q).then((next) => { if (!cancelled) setSnapshot((prev) => ({ ...prev, ...next })); });
    const id = window.setInterval(() => {
      fetchArenaQuant(q).then((next) => { if (!cancelled) setSnapshot((prev) => ({ ...prev, ...next })); });
    }, 30000);
    return () => { cancelled = true; window.clearInterval(id); };
  }, [pair, selected?.pair]);

  // Live Kraken SSE: ticker + newest candle, no polling lag for the price strip.
  useEffect(() => {
    let es: EventSource | null = null;
    let retry: number | undefined;
    const connect = () => {
      es = new EventSource('/api/kraken/stream');
      es.onopen = () => setSnapshot((prev) => ({ ...prev, connected: true }));
      es.onerror = () => {
        setSnapshot((prev) => ({ ...prev, connected: false }));
        es?.close();
        retry = window.setTimeout(connect, 5000);
      };
      es.onmessage = (event) => {
        try {
          const payload = JSON.parse(event.data);
          if ((payload.type === 'ticker' || payload.type === 'snapshot') && Array.isArray(payload.tickers)) {
            setSnapshot((prev) => ({ ...prev, tickers: payload.tickers }));
          }
          if (payload.type === 'ohlc_bar' && payload.bar) {
            const bar = payload.bar;
            const barPair = String(bar.pair || bar.symbol || '').replace('XBT', 'BTC');
            const barInterval = Number(bar.interval || 0);
            if (barPair !== pair || (barInterval && barInterval !== interval)) return;
            const barTime = Number(bar.time || Math.floor(Number(bar.timestamp || Date.now()) / 1000));
            setSnapshot((prev) => {
              if (!prev.candles.length) return prev;
              const last = prev.candles[prev.candles.length - 1];
              const nextBar: ArenaSnapshot['candles'][number] = {
                time: barTime,
                timestamp: new Date(barTime * 1000).toISOString(),
                open: Number(bar.open), high: Number(bar.high), low: Number(bar.low), close: Number(bar.close), volume: Number(bar.volume || 0),
              };
              if (barTime > last.time) return { ...prev, candles: [...prev.candles.slice(-119), nextBar] };
              if (barTime === last.time) return { ...prev, candles: [...prev.candles.slice(0, -1), { ...last, ...nextBar }] };
              return prev;
            });
          }
        } catch { /* ignore malformed frame */ }
      };
    };
    connect();
    return () => { es?.close(); if (retry) window.clearTimeout(retry); };
  }, [pair, interval]);

  const ticker = snapshot.tickers.find((t) => t.pair === pair) || snapshot.tickers[0] || null;
  const realizedR = useMemo(() => {
    const values = agents.map((a) => a.realizedR).filter((v): v is number => typeof v === 'number');
    return values.length ? values.reduce((a, b) => a + b, 0) : null;
  }, [agents]);
  const floatingR = useMemo(() => {
    const values = agents.map((a) => a.floatingR).filter((v): v is number => typeof v === 'number');
    return values.length ? values.reduce((a, b) => a + b, 0) : null;
  }, [agents]);
  const closedTrades = (snapshot.queue?.paper.totalClosedTrades || 0) + (snapshot.queue?.live.totalClosedTrades || 0);
  const wins = (snapshot.queue?.paper.winningTrades || 0) + (snapshot.queue?.live.winningTrades || 0);
  const winRate = closedTrades ? (100 * wins) / closedTrades : null;
  const inTrade = agents.filter((a) => a.openPosition).length;
  const fastest = useMemo(() => fastestTakeProfit(snapshot.trades), [snapshot.trades]);
  const bullish = agents.filter((a) => a.signal === 'BUY').length;
  const bearish = agents.filter((a) => a.signal === 'SELL').length;
  const rsi14 = rsi(snapshot.candles.map((c) => c.close));
  const atr14 = atr(snapshot.candles);
  const age = agents.map((a) => a.createdAt).filter(Boolean).sort()[0];
  const oldestDays = age ? Math.max(0, Math.floor((Date.now() - new Date(age).getTime()) / 86400000)) : null;
  const rangePct = ticker && ticker.high > ticker.low ? ((ticker.high - ticker.low) / ticker.low) * 100 : null;
  const positionInRange = ticker && ticker.high > ticker.low ? Math.min(100, Math.max(0, ((ticker.price - ticker.low) / (ticker.high - ticker.low)) * 100)) : 0;
  const identityCount = snapshot.init?.totalStrategiesCount ?? agents.length;

  const toggleAgent = async (agent: ArenaAgent) => {
    setAgentAction(agent.id);
    setActionError(null);
    const result = await safeMutation<{ success: boolean }>('/api/run', 'POST', {
      id: agent.id,
      action: agent.status === 'active' ? 'stop' : 'start',
      mode: agent.mode,
    });
    if (!result.ok) setActionError(result.error || 'Engine rejected the command.');
    await loadCore();
    setAgentAction(null);
  };

  const submitQuestion = async (text: string) => {
    if (!selected || asking) return;
    const q = text.trim();
    if (!q) return;
    setQuestion('');
    setAsking(true);
    const answer = await askAgent(selected, q);
    setAnswers((prev) => [answer, ...prev].slice(0, 8));
    setAsking(false);
  };

  return (
    <div className="arena-shell">
      {/* ── broadcast banner ─────────────────────────────────────────────── */}
      <div className="arena-banner">
        <div className="arena-banner-ghost" aria-hidden="true">
          TRADING PSYCHOLOGY · HOW AN AI THINKS · NO ONE SHOULD TRADE EVERYTHING AT ONCE
        </div>
        <div className="arena-banner-left">
          <div className="arena-live-pill"><span /> LIVE</div>
          <div className="arena-ask-wrap">
            <button className="arena-ask-button" onClick={() => setChatOpen((v) => !v)}>
              <MessageSquare size={12} /> Ask any bot in chat
            </button>
            <span className="arena-ask-sub">Bot only · never advice.</span>
            <button className="arena-forge-button" onClick={() => setForgeOpen(true)}>
              <Sparkles size={12} /> Agent Forge
            </button>
            {chatOpen && (
              <div className="arena-chat">
                <div className="arena-chat-head">
                  <Bot size={13} /> {selected ? `Ask ${selected.name}` : 'No agent online'}
                  <button onClick={() => setChatOpen(false)} aria-label="Close chat">×</button>
                </div>
                <div className="arena-chat-log">
                  {answers.length === 0 && (
                    <div className="arena-chat-empty">
                      Questions run against the agent's real strategy logic and a real backtest re-run.
                    </div>
                  )}
                  {answers.map((a, i) => (
                    <div key={`${a.timestamp}-${i}`} className={`arena-chat-answer ${a.ok ? '' : 'is-error'}`}>
                      <span className="arena-chat-q">{a.question}</span>
                      <span>{a.answer}</span>
                    </div>
                  ))}
                </div>
                <form onSubmit={(e) => { e.preventDefault(); submitQuestion(question); }} className="arena-chat-form">
                  <input
                    value={question}
                    onChange={(e) => setQuestion(e.target.value)}
                    placeholder={selected ? `Why ${selected.signal === 'SELL' ? 'SELL' : 'BUY'}? / Tune a gene?` : 'No agents…'}
                    disabled={!selected || asking}
                  />
                  <button type="submit" disabled={!selected || asking} aria-label="Send question">
                    {asking ? <CircleDot size={13} className="animate-spin" /> : <Send size={13} />}
                  </button>
                </form>
                <div className="arena-chat-chips">
                  {['Why this signal?', 'Tune a gene'].map((c) => (
                    <button key={c} onClick={() => submitQuestion(c)} disabled={!selected || asking}>{c}</button>
                  ))}
                </div>
              </div>
            )}
          </div>
        </div>
        <div className="arena-sim-badge">
          <div className="arena-sim-title">SIMULATED</div>
          <div>{identityCount} BOTS · {identityCount} STRATEGIES</div>
          <div className="arena-sim-note">{snapshot.init?.isPaperTrading === false ? 'LIVE QUEUE · REAL KEYS' : 'paper execution · no real orders'} · not advice</div>
        </div>
      </div>

      {/* ── stat strip ───────────────────────────────────────────────────── */}
      <div className="arena-stats">
        <div className="arena-stat arena-stat-symbol">
          <div className="arena-stat-kicker"><Radio size={10} /> {pair} · REAL PRICE</div>
          <div className="arena-stat-value">{ticker ? formatUSD(ticker.price) : '—'}</div>
          <div className="arena-stat-sub">
            {ticker ? `${ticker.change24h >= 0 ? '▲' : '▼'} ${Math.abs(ticker.change24h).toFixed(2)}% · USD ${ticker.volume?.toFixed(0) || '—'}` : 'market feed offline'}
          </div>
        </div>
        <div className="arena-stat">
          <div className="arena-stat-kicker">SESSION</div>
          <div className="arena-stat-value text-sky-400">{sessionLabel(now)}</div>
          <div className="arena-stat-sub">Kraken 24/7</div>
        </div>
        <div className="arena-stat">
          <div className="arena-stat-kicker">ASIA OPEN IN</div>
          <div className="arena-stat-value">{asianOpenCountdown(now)}</div>
          <div className="arena-stat-sub">00:00 UTC reference</div>
        </div>
        <div className="arena-stat">
          <div className="arena-stat-kicker">UTC</div>
          <div className="arena-stat-value">{formatClock(now, true)}</div>
          <div className="arena-stat-sub">{now.toISOString().slice(0, 10)}</div>
        </div>
        <div className="arena-stat">
          <div className="arena-stat-kicker">REALIZED R</div>
          <div className="arena-stat-value text-emerald-400">{formatR(realizedR)}</div>
          <div className="arena-stat-sub">closed ledger trades</div>
        </div>
        <div className="arena-stat">
          <div className="arena-stat-kicker">FLOATING R</div>
          <div className="arena-stat-value" style={{ color: (floatingR ?? 0) >= 0 ? '#34d399' : '#fb7185' }}>{formatR(floatingR)}</div>
          <div className="arena-stat-sub">open exposure vs stop</div>
        </div>
        <div className="arena-stat">
          <div className="arena-stat-kicker">WIN RATE</div>
          <div className="arena-stat-value">{winRate !== null ? `${winRate.toFixed(0)}%` : '—'}</div>
          <div className="arena-stat-sub">{oldestDays !== null ? `After ${oldestDays} days` : 'since engine start'}</div>
        </div>
        <div className="arena-stat">
          <div className="arena-stat-kicker">CLOSED TRADES</div>
          <div className="arena-stat-value">{closedTrades || '—'}</div>
          <div className="arena-stat-sub">paper + live ledger</div>
        </div>
        <div className="arena-stat">
          <div className="arena-stat-kicker">BOTS IN A TRADE</div>
          <div className="arena-stat-value">{agents.length ? `${inTrade} / ${agents.length}` : '—'}</div>
          <div className="arena-stat-sub">{bullish} long · {bearish} short</div>
        </div>
      </div>

      {/* ── upper three-column battle grid ──────────────────────────────── */}
      <div className="arena-main-grid">
        <section className="arena-panel arena-leaderboard">
          <div className="arena-panel-title">
            <Trophy size={14} className="text-amber-400" />
            <span>LEADERBOARD</span>
            <span className="arena-title-note">{oldestDays !== null ? `After ${oldestDays} days` : 'Since launch'}</span>
          </div>
          <div className="arena-leader-list">
            {board.map((agent, i) => (
              <button
                key={agent.id}
                className={`arena-agent-row ${selected?.id === agent.id ? 'is-selected' : ''}`}
                onClick={() => setSelectedId(agent.id)}
                style={{ ['--agent-color' as string]: agent.color }}
              >
                <div className="arena-rank">{i + 1}</div>
                <div className="arena-avatar" aria-hidden="true"><span>{agent.avatarLabel}</span><Bot size={15} /></div>
                <div className="arena-agent-meta">
                  <div className="arena-agent-line">
                    <span className="arena-agent-name" title={agent.rankedName ? `ranked name for ${agent.name}` : agent.name}>
                      {agent.displayName || agent.name}
                    </span>
                    <span className={`arena-agent-r ${(agent.realizedR ?? 0) >= 0 ? 'up' : 'down'}`}>{formatR(agent.realizedR)}</span>
                  </div>
                  <div className="arena-agent-line arena-agent-detail">
                    {/* the raw strategy name survives next to the minted title */}
                    {agent.rankedName && (
                      <span className="arena-agent-origin">{agent.name}</span>
                    )}
                    <span>{agent.totalTrades} trades · {agent.wins}W · {agent.losses}L · {agent.winRate.toFixed(0)}%</span>
                    {agent.unproven && <span className="arena-agent-unproven">· unproven</span>}
                  </div>
                  {agent.persona?.backstory && (
                    <div className="arena-agent-line arena-agent-story">{agent.persona.backstory}</div>
                  )}
                  <div className="arena-agent-line arena-agent-footer">
                    <span className="arena-agent-style">Style: {agent.style}</span>
                    <span className={`arena-state-chip ${agent.state === 'IN TRADE' ? 'trade' : agent.state === 'SCANNING' ? 'scan' : 'wait'}`}>
                      {agent.state === 'SCANNING' && <i />}{agent.state}
                    </span>
                  </div>
                </div>
              </button>
            ))}
            {!board.length && (
              <div className="arena-empty">
                <AlertCircle size={18} />
                <p>{agents.length ? 'No agent is running right now — the board only ranks active agents.' : 'No strategy agents are registered yet.'}</p>
                <button onClick={onOpenOrchestrator}>Open Orchestrator <ArrowUpRight size={12} /></button>
              </div>
            )}
          </div>
          <div className="arena-leader-foot">
            <Cpu size={10} /> top {Math.min(board.length, LEADERBOARD_LIMIT)} of {competing} active
            {belowTheCut > 0 ? ` · ${belowTheCut} below the cut` : ''}
            {notRunning > 0 ? ` · ${notRunning} not running` : ''} · {snapshot.init?.lake_status || 'lake unknown'}
            <button className="arena-recruit" onClick={() => setForgeOpen(true)}>
              <Sparkles size={10} /> Recruit a twin
            </button>
          </div>
        </section>

        <section className="arena-panel arena-chart-panel">
          <div className="arena-chart-head">
            <div className="flex items-center gap-2 min-w-0">
              <span className="text-[12px] font-bold text-zinc-100">{pair}</span>
              <button
                className="arena-chip hover:border-zinc-500"
                title="Cycle chart timeframe"
                onClick={() => {
                  const options = [5, 15, 60, 240];
                  const idx = options.indexOf(interval);
                  setIntervalOverride(options[(idx + 1) % options.length]);
                }}
              >{interval}m</button>
              <span className="text-[10px] text-zinc-400 truncate">
                {selected ? <>{selected.displayName || selected.name} · <b className={selected.signal === 'SELL' ? 'text-rose-400' : 'text-emerald-400'}>{selected.signal !== 'FLAT' ? selected.signal : 'FLAT'}</b> · {selected.openPosition ? '1 of 1 open' : 'no open exposure'}</> : 'select an agent'}
              </span>
            </div>
            <div className="text-[9px] text-zinc-500 whitespace-nowrap">
              {fastest ? `Fastest TP: ${fastest.agent} · ${(fastest.ms / 60000).toFixed(0)}m` : 'Fastest TP: no real TP fill yet'}
            </div>
          </div>
          <div className="arena-chart-body">
            <ArenaChart
              candles={snapshot.candles}
              pair={pair}
              interval={interval}
              agentName={selected?.name || '—'}
              signal={selected?.signal || 'FLAT'}
              openPosition={selected?.openPosition || null}
              floatingR={selected?.floatingR ?? null}
              livePrice={ticker?.price ?? null}
              source={snapshot.candleSource}
              error={snapshot.candleError}
            />
          </div>
        </section>

        <section className="arena-panel arena-right">
          <div className="arena-panel-title">
            <Zap size={13} className="text-emerald-400" />
            <span>LIVE INTELLIGENCE</span>
            <span className="arena-title-note">Market pulse</span>
          </div>
          <div className="arena-intelligence-grid">
            <IntelTile label={`REGIME ${interval}m`} value={snapshot.regime?.state || '—'} tone={snapshot.regime?.state === 'GREEN' ? 'up' : snapshot.regime?.state === 'RED' ? 'down' : 'neutral'} />
            <IntelTile label="REGIME SIGNAL" value={(snapshot.regime?.signal || '—').replace(/_/g, ' ')} tone="neutral" small />
            <IntelTile label={`RSI ${interval}m`} value={rsi14 !== null ? rsi14.toFixed(1) : '—'} tone={rsi14 !== null && rsi14 < 30 ? 'up' : rsi14 !== null && rsi14 > 70 ? 'down' : 'neutral'} />
            <IntelTile label={`ATR ${interval}m`} value={atr14 !== null ? atr14.toFixed(2) : '—'} tone="neutral" />
            <IntelTile label="HURST DFA" value={snapshot.hurst !== null ? snapshot.hurst.toFixed(3) : '—'} tone={snapshot.hurst !== null && snapshot.hurst > 0.5 ? 'up' : 'neutral'} />
            <IntelTile label="SENTIMENT" value={snapshot.sentiment?.label || '—'} tone={snapshot.sentiment?.label === 'BULLISH' ? 'up' : snapshot.sentiment?.label === 'BEARISH' ? 'down' : 'neutral'} small />
          </div>
          <div className="arena-insight">
            <span className="arena-insight-label">Alignment: {bullish + bearish ? `${Math.round((100 * Math.max(bullish, bearish)) / (bullish + bearish))}% ${bullish >= bearish ? 'bullish' : 'bearish'}` : 'no directional agents'}</span>
            <p>
              {snapshot.regime
                ? `${snapshot.regime.state} regime · ADX ${snapshot.regime.details?.adx14 ?? '—'} · Hurst ${snapshot.regime.details?.hurst ?? '—'}. ${snapshot.sentiment?.note || ''}`
                : 'Regime engine is unavailable — no inferred market pulse is shown.'}
            </p>
          </div>

          <div className="arena-subhead">
            <Flame size={12} className="text-amber-400" /> ACTIVE TRADES
            <span className="arena-title-note">{inTrade} open</span>
          </div>
          <div className="arena-active-list">
            {agents.filter((a) => a.openPosition).map((a) => (
              <button key={a.id} className="arena-active-row" onClick={() => setSelectedId(a.id)}>
                <span className="arena-active-name">{a.name}</span>
                <span className={`arena-dir ${a.signal === 'BUY' ? 'up' : 'down'}`}>{a.signal}</span>
                <span className="arena-active-r">{formatR(a.floatingR)}</span>
                <span className="arena-active-levels">
                  SL {a.openPosition?.stopPrice?.toLocaleString() ?? '—'} · TP {a.openPosition?.takeProfitPrice?.toLocaleString() ?? '—'}
                </span>
                <span className="arena-active-time">{formatClock(a.openPosition?.entryTime, true)} UTC</span>
              </button>
            ))}
            {!inTrade && <div className="arena-mini-empty">No agent currently has open exposure.</div>}
          </div>

          <div className="arena-subhead">
            <Activity size={12} className="text-emerald-400" /> 24H MARKET MAP
          </div>
          <div className="arena-market-map">
            <div className="arena-map-line">
              <div><span>24H LOW</span><b>{ticker ? formatUSD(ticker.low) : '—'}</b></div>
              <div className="text-center"><span>RANGE POS.</span><b>{ticker ? `${positionInRange.toFixed(0)}%` : '—'}</b></div>
              <div className="text-right"><span>24H HIGH</span><b>{ticker ? formatUSD(ticker.high) : '—'}</b></div>
            </div>
            <div className="arena-map-track"><span style={{ width: `${positionInRange}%` }} /></div>
            <div className="arena-map-footer">24H RANGE <b>{rangePct !== null ? `${rangePct.toFixed(2)}%` : '—'}</b> · {pair} · source: {ticker ? 'Kraken ticker' : 'offline'}</div>
          </div>
        </section>
      </div>

      {/* ── lower academy + trade tape ───────────────────────────────────── */}
      <div className="arena-bottom-grid">
        <section className="arena-panel arena-academy">
          <div className="arena-academy-head">
            <div className="flex items-center gap-2">
              <Sparkles size={13} className="text-fuchsia-400" />
              <span className="arena-panel-title-static">AI TRADING ACADEMY</span>
              <span className="arena-live-tag"><i /> LIVE TRADE</span>
              <span className="arena-academy-title truncate">{selected ? `Why ${selected.name} is in a ${selected.signal === 'FLAT' ? 'wait' : selected.signal}` : 'Select an agent'}</span>
            </div>
            <div className="flex items-center gap-2">
              {(['TRADE', 'LOGIC'] as const).map((tab) => (
                <button key={tab} className={`arena-tab ${academyTab === tab ? 'active' : ''}`} onClick={() => setAcademyTab(tab)}>{tab}</button>
              ))}
              <span className="arena-disclaimer-tag">EDUCATIONAL · SIMULATED · NOT FINANCIAL ADVICE</span>
            </div>
          </div>
          <div className="arena-academy-body">
            <div className="arena-academy-agent">
              <div className="arena-academy-avatar" style={{ ['--agent-color' as string]: selected?.color || '#8b6cf6' }}>
                <Bot size={44} />
                <span className="arena-academy-ring" />
              </div>
              <div className="arena-academy-name">{selected?.name || '—'}</div>
              <div className={`arena-academy-signal ${selected?.signal === 'BUY' ? 'up' : 'down'}`}>{selected?.signal || '—'}</div>
              <div className="arena-academy-state">{selected?.state || '—'}{selected?.openPosition ? ` · ${relativeAge(selected.openPosition.entryTime)}` : ''}</div>
              <button
                className="arena-agent-action"
                disabled={!selected || agentAction === selected.id}
                onClick={() => selected && toggleAgent(selected)}
              >
                {agentAction === selected?.id ? '…' : selected?.status === 'active' ? 'STOP AGENT' : 'START AGENT'}
              </button>
              {actionError && <div className="arena-action-error" title={actionError}>{actionError}</div>}
            </div>
            <div className="arena-academy-copy">
              {academyTab === 'TRADE' ? (
                <>
                  <h4>
                    {selected?.trades?.[0]
                      ? `Why ${selected.name} closed its last ${String(selected.trades[0].side || 'trade').toLowerCase()}`
                      : `Why ${selected?.name || 'this agent'} is waiting`}
                  </h4>
                  <p>
                    {selected?.trades?.[0]
                      ? `OPENED ${formatClock(selected.trades[0].entry_time || selected.trades[0].ts_open, true)} UTC — from the real fill at ${formatUSD(Number(selected.trades[0].entry_price ?? selected.trades[0].price))}. Rule: ${selected.styleDetail}`
                      : selected
                        ? `ENTRY RULE: ${selected.styleDetail} No closed paper trade is available yet, so no outcome is claimed.`
                        : 'No agent selected. The academy explains the actual rule behind each real strategy — nothing is fabricated.'}
                  </p>
                  <p>
                    {selected?.trades?.[0]
                      ? `REAL OUTCOME: ${exitLabel(selected.trades[0].exit_reason)} for ${formatR(selected.trades[0].r_multiple)} net. ${selected.openPosition ? `NEXT: stop ${formatUSD(selected.openPosition.stopPrice || 0)} / target ${formatUSD(selected.openPosition.takeProfitPrice || 0)} on the live paper position.` : 'NEXT: waiting for the next valid rule-based setup.'}`
                      : selected?.openPosition
                        ? `NEXT: stop ${formatUSD(selected.openPosition.stopPrice || 0)} / target ${formatUSD(selected.openPosition.takeProfitPrice || 0)} — these are the real levels registered by the execution engine.`
                        : 'NEXT: the agent stands down until its own indicator conditions are met.'}
                  </p>
                </>
              ) : (
                <>
                  <h4>{selected?.style || 'Strategy logic'}</h4>
                  <p>{selected?.description || 'Select an agent to inspect its deterministic entry and exit rules.'}</p>
                  <div className="arena-gene-grid">
                    {Object.entries(selected?.parameters || {}).slice(0, 8).map(([k, v]) => (
                      <div key={k}><span>{k.replace(/_/g, ' ')}</span><b>{String(v)}</b></div>
                    ))}
                    {!selected || !Object.keys(selected.parameters).length ? <div className="col-span-2 text-zinc-500">No genome recorded for this agent.</div> : null}
                  </div>
                  <p className="arena-gene-note">M8 STATE: {selected?.m8State || '—'} · PAIR: {selected?.pair || '—'} · {selected?.interval || '—'}m · {selected?.mode?.toUpperCase() || '—'} QUEUE</p>
                  {selected?.persona && <TwinProvenance persona={selected.persona} />}
                </>
              )}
            </div>
            <div className="arena-academy-replay">
              <div className="arena-replay-head"><span>LIVE · REAL FILL REPLAY</span><span>{selected?.pair || '—'}</span></div>
              <MiniReplay agent={selected} candles={snapshot.candles} />
              <div className="arena-replay-caption">source: DuckDB trade ledger + Kraken OHLC · no simulated candles</div>
            </div>
          </div>
        </section>

        <section className="arena-panel arena-recent">
          <div className="arena-panel-title">
            <Clock3 size={13} className="text-rose-400" />
            <span>RECENT TRADES</span>
            <span className="arena-title-note">times in UTC</span>
          </div>
          <div className="arena-recent-list">
            {snapshot.trades.slice(0, 20).map((t: ArenaTrade, i) => (
              <div key={`${t.id || t.instance_id}-${i}`} className="arena-recent-row">
                <span className="arena-recent-time">{formatClock(t.exit_time || t.ts_close)}</span>
                <span className="arena-recent-agent truncate">{t.strategyName || t.strategy_id || 'agent'}</span>
                <span className={`arena-recent-exit ${(t.r_multiple ?? 0) >= 0 ? 'up' : 'down'}`}>{exitLabel(t.exit_reason)}</span>
                <span className={`arena-recent-r ${(t.r_multiple ?? 0) >= 0 ? 'up' : 'down'}`}>{formatR(t.r_multiple)}</span>
              </div>
            ))}
            {!snapshot.trades.length && (
              <div className="arena-mini-empty">No closed trades in the ledger yet — the tape stays empty rather than inventing fills.</div>
            )}
          </div>
          <div className="arena-recent-foot">
            SIMULATED PAPER TRADES · NOT ADVICE · all results are live ledger results from this engine, never backtests
          </div>
        </section>
      </div>

      <div className="arena-footer">
        <span><ShieldCheck size={11} /> ZERO-DUMMY DATA PATH · authenticated: {snapshot.kraken?.hasCredentials ? 'Kraken keys configured' : 'paper mode / no keys'}</span>
        <span><Activity size={11} /> WS {snapshot.connected ? 'STREAMING' : 'OFFLINE'} · OHLC source: {snapshot.candleSource || 'unavailable'}</span>
        <span><TrendingUp size={11} /> {realizedR !== null ? `${formatR(realizedR)} realized` : 'no realized R yet'} · <TrendingDown size={11} /> {floatingR !== null ? `${formatR(floatingR)} floating` : 'no open R'}</span>
        <span><Clock3 size={11} /> last sync {snapshot.lastUpdate ? formatClock(snapshot.lastUpdate, true) : '—'} UTC</span>
        <label className="arena-view-switch">
          ALPHA VIEWS
          <select value="arena" onChange={(e) => onNavigate(e.target.value)} aria-label="Switch Alpha view">
            <option value="arena">Battle Arena</option>
            {ALPHA_VIEWS.map(([id, label]) => <option key={id} value={id}>{label}</option>)}
          </select>
        </label>
      </div>

      {forgeOpen && (
        <AgentForge
          onClose={() => setForgeOpen(false)}
          onCreated={() => { void loadCore(); }}
        />
      )}
    </div>
  );
}

function TwinProvenance({ persona }: { persona: NonNullable<ArenaAgent['persona']> }) {
  const ev = (persona.extraction?.evidence || []) as { label: string; path: string; line: number }[];
  const gaps = (persona.extraction?.gaps || []) as string[];
  const indicators = (persona.extraction?.indicators || []) as string[];
  const program = persona.program as
    | { rules?: Record<string, { text: string; path: string; line: number }>;
        source?: { files?: string[]; ref?: string };
        risk?: { stop?: { kind: string; value: number } } }
    | null
    | undefined;
  const compiledRules = program?.rules ? Object.entries(program.rules) : [];
  return (
    <div className="arena-twin">
      <div className="arena-twin-head">
        <Bot size={12} />
        <span>TWIN · {persona.source_kind === 'repo' ? persona.source_ref : 'manual persona'}</span>
        {persona.source_commit && <span className="arena-twin-sha mono">@{persona.source_commit.slice(0, 10)}</span>}
      </div>
      {persona.title && <div className="arena-twin-title">{persona.title}</div>}
      {compiledRules.length > 0 ? (
        <div className="arena-twin-rules">
          <div className="arena-twin-row">
            <span>executes</span>
            <b>{compiledRules.length} compiled rule{compiledRules.length === 1 ? '' : 's'} from {program?.source?.files?.[0]?.split('/').pop() || 'source'}</b>
          </div>
          <ul>
            {compiledRules.map(([side, rule]) => (
              <li key={side}>
                <span className="side">{side.replace('_', ' ')}</span>
                <code>{rule.text}</code>
              </li>
            ))}
          </ul>
        </div>
      ) : (
        <div className="arena-twin-row muted"><span>executes</span><b>registry strategy (evidence-only twin)</b></div>
      )}
      {indicators.length > 0 && (
        <div className="arena-twin-row">
          <span>inherited indicators</span>
          <b>{indicators.join(' · ')}</b>
        </div>
      )}
      {ev.length > 0 ? (
        <details className="arena-twin-details">
          <summary>{ev.length} evidence locator{ev.length === 1 ? '' : 's'}</summary>
          <ul>
            {ev.slice(0, 8).map((e, i) => (
              <li key={`${e.path}-${e.line}-${i}`}>
                <span>{e.label}</span><code>{e.path}:{e.line}</code>
              </li>
            ))}
          </ul>
        </details>
      ) : (
        <div className="arena-twin-row muted"><span>evidence</span><b>none recorded</b></div>
      )}
      {gaps.length > 0 && (
        <details className="arena-twin-details gaps">
          <summary>{gaps.length} declared gap{gaps.length === 1 ? '' : 's'}</summary>
          <ul>{gaps.map((g, i) => <li key={i}><span>{g}</span></li>)}</ul>
        </details>
      )}
    </div>
  );
}

function IntelTile({ label, value, tone, small }: { label: string; value: string; tone: 'up' | 'down' | 'neutral'; small?: boolean }) {
  return (
    <div className={`arena-intel-tile ${small ? 'is-small' : ''}`}>
      <span>{label}</span>
      <b className={tone === 'up' ? 'up' : tone === 'down' ? 'down' : ''}>{value}</b>
    </div>
  );
}

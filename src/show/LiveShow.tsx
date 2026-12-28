import { useEffect, useState } from 'react';
import { Activity, AudioLines, GraduationCap, Radio, VolumeX } from 'lucide-react';
import roster from '../../public/show/roster.json';
import './show.css';

type Line = { id: number; speaker: string; text: string; source: string; author?: string; state: string; timestamp: number };
type Position = {tradeId: string; botId: string; asset: string; direction: string; entryPrice: number; stopLoss: number | null; takeProfit: number | null; leverage: number | null; unrealizedPnl: number | null; triggerIndicators: string[]};
type Candle = {time: number; open: number; high: number; low: number; close: number};
type Lesson = {questionId: string; academyPrompt: string; inquisitorVerdict: string; evaluationScore: number; subsequentTradeOutcomePnl: number | null};
type JournalTrade = {pair: string; entry_price: number; exit_price: number; leverage?: number | null; net_pnl: number; durationSeconds?: number};
type Storytime = {agentId: string; isoWeek: string; entry: {agentId: string; agentName: string; weeklyPnl: number | null; tradeCount: number; bestTrade: JournalTrade | null; worstTrade: JournalTrade | null; dnaComplianceScore: number | null; narrated: boolean}; monologue: string; inquisitorId: string; verdict: string; startedAt: number};
type Snapshot = { positions: Position[]; dialogue: Line[]; lessons: Lesson[]; candles: Candle[]; chartAsset: string | null; chartInterval: number; storytime?: Storytime | null };
const fresh = (line: Line) => Date.now() / 1000 - line.timestamp < (line.source === 'trade' ? 65 : 180);
export const nextLine = (lines: Line[], seen: number[]) => {
  const pending = lines.filter(line => !seen.includes(line.id) && fresh(line));
  const priority = pending.find(line => line.source !== 'trade');
  return priority ?? pending.slice(-9)[0];
};
const fmt = (v?: number | null) => v == null ? '–' : new Intl.NumberFormat('de-DE', {maximumFractionDigits: 6}).format(v);

function Chart({candles}: {candles: Candle[]}) {
  if (!candles.length) return <div className="show-empty"><Activity size={26}/><b>Warte auf gespeicherte Marktdaten</b><span>Der Chart zeigt nur tatsächlich erfasste Kerzen.</span></div>;
  const low = Math.min(...candles.map(c => c.low)), high = Math.max(...candles.map(c => c.high));
  const y = (price: number) => 174 - (price - low) / (high - low || 1) * 150;
  const dx = 560 / candles.length;
  return <svg viewBox="0 0 640 196" role="img" aria-label="Gespeicherte OHLC-Kerzen" className="show-chart">
    {[0, 1, 2, 3, 4].map(i => <g key={i}><line x1="0" x2="565" y1={24+i*37.5} y2={24+i*37.5} stroke="#26364c"/><text x="575" y={28+i*37.5} fill="#9ab0cb" fontSize="11">{fmt(high-(high-low)*i/4)}</text></g>)}
    {candles.map((c, i) => { const x = i*dx+dx/2, col = c.close >= c.open ? '#32e6ab' : '#f762ae'; return <g key={c.time} fill={col} stroke={col}><line x1={x} x2={x} y1={y(c.high)} y2={y(c.low)}/><rect x={x-dx*.26} y={Math.min(y(c.open),y(c.close))} width={dx*.52} height={Math.max(1,Math.abs(y(c.open)-y(c.close)))}/></g>; })}
  </svg>;
}

function StorytimeCardOverlay({story}: {story: Storytime}) {
  const {entry} = story;
  const emote = (entry.weeklyPnl ?? 0) > 0 ? 'PROFIT_EUPHORIA' : (entry.weeklyPnl ?? 0) < 0 ? 'DRAWDOWN_SWEAT' : 'SIGNATURE_FLEX';
  const tradeLine = (trade: JournalTrade | null) => trade
    ? `${trade.pair} · ${fmt(trade.entry_price)} → ${fmt(trade.exit_price)} · ${fmt(trade.net_pnl)} USD · ${trade.leverage == null ? 'Hebel nicht telemetriert' : `${fmt(trade.leverage)}×`} · ${trade.durationSeconds == null ? 'Dauer nicht telemetriert' : `${Math.round(trade.durationSeconds / 60)} min`}`
    : 'Kein abgeschlossener Trade im Wochenjournal';
  return <section className="show-storytime" aria-label="Sunday Storytime Wochenrückblick">
    <div className="show-storytime-banner"><span>✦ SUNDAY STORYTIME</span><small>{story.isoWeek} · WOCHENKAPITEL</small></div>
    <div className="show-storytime-content">
      <img src={`/show/${story.agentId}.jpg`} alt={`${entry.agentName} Porträt`} />
      <div className="show-storytime-copy">
        <div className="show-storytime-emote">{emote}</div>
        <h2>{entry.agentName} blickt zurück</h2>
        <p className="show-storytime-monologue">“{story.monologue}”</p>
        <div className="show-storytime-stats">
          <span><small>WOCHEN-PNL</small><b>{entry.weeklyPnl == null ? 'Keine Trades' : `${fmt(entry.weeklyPnl)} USD`}</b></span>
          <span><small>BESTER TRADE</small><b>{tradeLine(entry.bestTrade)}</b></span>
          <span><small>SCHLIMMSTER REKT</small><b>{tradeLine(entry.worstTrade)}</b></span>
          <span><small>DNA-TREUE</small><b>{entry.dnaComplianceScore == null ? 'Nicht telemetriert' : `${Math.round(entry.dnaComplianceScore * 100)}%`}</b></span>
        </div>
        <div className="show-storytime-verdict"><b>LIVE-KREUZVERHÖR · {roster.find(row => row[0] === story.inquisitorId)?.[1] ?? story.inquisitorId}</b><p>{story.verdict}</p></div>
      </div>
    </div>
  </section>;
}

export default function LiveShow() {
  const [snapshot, setSnapshot] = useState<Snapshot>();
  const [offline, setOffline] = useState(false);
  const [active, setActive] = useState<Line>();
  const [seen, setSeen] = useState<number[]>([]);
  const [history, setHistory] = useState<Line[]>([]);
  const [audio, setAudio] = useState(false);
  useEffect(() => {
    const abort = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      try {
        const response = await fetch('/api/show', {signal: abort.signal, cache: 'no-store'});
        if (!response.ok) throw new Error('Show offline');
        const next = await response.json();
        if (!Array.isArray(next.dialogue)) throw new Error('Invalid snapshot');
        setSnapshot(next); setOffline(false);
      } catch { if (!abort.signal.aborted) setOffline(true); }
      if (!abort.signal.aborted) timer = setTimeout(poll, 4000);
    }
    void poll();
    return () => { abort.abort(); clearTimeout(timer); };
  }, []);
  useEffect(() => {
    if (!active) {
      const line = nextLine(snapshot?.dialogue ?? [], seen);
      if (line) { setActive(line); setSeen(ids => [...ids.slice(-127), line.id]); setHistory(log => [...log.slice(-19), line]); }
    }
  }, [active, snapshot, seen]);
  useEffect(() => {
    if (!active) return;
    const timer = setTimeout(() => setActive(undefined), Math.max(4200, active.text.length * 85));
    return () => clearTimeout(timer);
  }, [active]);
  useEffect(() => {
    if (!active || !audio || !('speechSynthesis' in window)) return;
    const speech = new SpeechSynthesisUtterance(active.text);
    speech.lang = 'de-DE';
    const index = roster.findIndex(row => row[0] === active.speaker);
    speech.pitch = index >= 12 ? 1.13 + (index - 12) * .1 : .76 + (index % 6) * .085;
    window.speechSynthesis.speak(speech);
    return () => window.speechSynthesis.cancel();
  }, [active, audio]);
  const positions = snapshot?.positions ?? [];
  const renderCard = ([id, name, role]: string[]) => {
    const speaking = active?.speaker === id ? active : undefined;
    const count = positions.filter(p => p.botId === id).length;
    return <article key={id} className={`show-character ${speaking ? 'speaking' : ''}`}>
      <img src={`/show/${id}.jpg`} alt="" loading="lazy"/>
      <div className="show-character-label"><small>{speaking ? '● SPRICHT' : count ? `${count} PAPER ${count === 1 ? 'TRADE' : 'TRADES'}` : role === 'inquisitor' ? 'STANDBY' : 'SCANNING'}</small><b>{name}</b></div>
      {speaking && <div className="show-bubble" key={speaking.id}><small>{speaking.author ? `YOUTUBE · @${speaking.author}` : speaking.source === 'academy' ? 'ACADEMY' : name}</small><p>{speaking.text}</p></div>}
    </article>;
  };
  return <div className="show-arena">
    <header className="show-title"><div><div className="show-kicker"><Radio size={15}/> PROJECT ALPHA / BROADCAST</div><h1>Live Trading <em>Show</em></h1><p>Paper-Trades, offene Fragen und ein Tribunal, das nachhakt.</p></div><div className="show-controls"><span className="show-live">● {offline ? 'OFFLINE' : snapshot ? 'LIVE · PAPER' : 'VERBINDEN'}</span><button type="button" aria-pressed={audio} onClick={() => setAudio(!audio)}>{audio ? <AudioLines size={16}/> : <VolumeX size={16}/>} Ton {audio ? 'an' : 'aus'}</button></div></header>
    {snapshot?.storytime && <StorytimeCardOverlay story={snapshot.storytime}/>}
    <div className="show-columns">
      <div className="show-stack">
        <section className="show-panel"><div className="show-heading"><h2><Activity size={17}/> Trading Desk</h2><span>{snapshot?.chartAsset ?? 'MARKTDATEN'} · {snapshot?.chartInterval ?? 5} MIN</span></div><Chart candles={snapshot?.candles ?? []}/><div className="show-positions">{!positions.length ? <p>Keine offenen Paper-Positionen.</p> : positions.map(p => <div key={p.tradeId}><strong>{p.asset} · {p.direction}</strong><span>Entry {fmt(p.entryPrice)} · SL {fmt(p.stopLoss)} · TP {fmt(p.takeProfit)} · Hebel {fmt(p.leverage)} · PnL {fmt(p.unrealizedPnl)}</span><small>Entry-Signal: {p.triggerIndicators.join(', ') || 'nicht dokumentiert'}</small></div>)}</div></section>
        <section className="show-panel"><div className="show-heading"><h2>Die Trader-Bots</h2><span>12 PERSONAS</span></div><div className="show-roster">{roster.filter(row => row[2] === 'trader').map(renderCard)}</div></section>
      </div>
      <div className="show-stack">
        <section className="show-panel"><div className="show-heading"><h2>Das Inquisitor-Trio</h2><span>KREUZVERHÖR</span></div><div className="show-hosts">{roster.filter(row => row[2] === 'inquisitor').map(renderCard)}</div><div className="show-transcript" role="log" aria-label="Arenafunk"><h3>Arenafunk</h3>{!history.length ? <p>Der Funkkanal wartet auf den nächsten Beitrag.</p> : history.slice(-5).map(line => <p key={line.id}><b>{roster.find(row => row[0] === line.speaker)?.[1]}{line.author ? ` · YouTube @${line.author}` : ''}</b> {line.text}</p>)}</div></section>
        <section className="show-panel"><div className="show-heading"><h2><GraduationCap size={19}/> Academy Loop</h2><span>FRAGE → ANTWORT → REVIEW</span></div><div className="show-lessons">{!snapshot?.lessons.length ? <p>Die Academy wartet auf ein belegbares Paper-Setup.</p> : snapshot.lessons.slice(0,3).map(lesson => <div key={lesson.questionId}><b>{lesson.academyPrompt}</b><p>{lesson.inquisitorVerdict}</p><small>Telemetrie-Score: {lesson.evaluationScore}/1 · Ergebnis: {fmt(lesson.subsequentTradeOutcomePnl)}</small></div>)}</div></section>
      </div>
    </div>
  </div>;
}

"""Read-only paper-show observer. No callbacks or waits in the execution loop."""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import time
import uuid

ROSTER = json.loads((Path(__file__).resolve().parents[2] / 'public/show/roster.json').read_text())
TRADERS = [row[0] for row in ROSTER if row[2] == 'trader']
HOSTS = ['sharp', 'psych', 'queen']
NAMES = {row[0]: row[1] for row in ROSTER}
CHALLENGES = {
    'lucky': 'Bro, was würde deinem Bauchgefühl hier eindeutig widersprechen?',
    'casual': 'Erklär mir beim Kaffee kurz: Welches Level macht deinen Plan ungültig?',
    'quant': 'Welche Stichprobe stützt den Erwartungswert nach Kosten?',
    'professor': 'Welche Regimeannahme trägt diesen Einstieg, und was würde sie widerlegen?',
    'news': 'Moment! Welche bestätigte Makromeldung könnte deine Annahme kippen?',
    'markus': 'Applaus später. Ist das ein Setup oder nur königliches Bühnenlicht?',
    'perp': 'Was bleibt nach Funding und Gebühren übrig? Mein Puls zählt nicht.',
    'trend': 'Welche Struktur bestätigt den Breakout, statt ihn nur hübsch aussehen zu lassen?',
    'delta': 'Wo ist das gemessene Volumendelta? Eine leuchtende Kerze reicht nicht.',
    'blacky': 'Ihr Retail-Genies: Was würde ausschließen, dass euer Breakout ein Fake-out ist?',
    'salem': 'Cousengs, erst Fakten: Wo ist die Originalquelle zum angeblichen Signal?',
    'olaf': 'Ahoi! Wo liegt deine belegte Ausstiegsroute, wenn das Schiff Wasser nimmt?',
}
RIVALS = {'lucky': 'quant', 'trend': 'blacky', 'salem': 'news', 'olaf': 'professor', 'markus': 'casual'}


@dataclass(frozen=True)
class TradeContextPayload:
    tradeId: str
    instanceId: str
    botId: str
    asset: str
    direction: str
    entryPrice: float
    stopLoss: float | None = None
    takeProfit: float | None = None
    leverage: float | None = None
    triggerIndicators: tuple[str, ...] = ()
    confidenceScore: float | None = None
    unrealizedPnl: float | None = None
    dailyDrawdownPct: float | None = None
    fundingUsd: float | None = None


def persona(instance_id):
    return TRADERS[int(hashlib.sha256(instance_id.encode()).hexdigest()[:8], 16) % len(TRADERS)]


def observe(engine):
    for iid, rt in engine.instances.copy().items():
        p, mark = rt.position, rt.last_mark
        if not p or rt.spec['mode'] != 'paper' or rt.spec['status'] != 'active':
            continue
        sign = 1 if p['side'] == 'long' else -1
        yield TradeContextPayload(p['id'], iid, persona(iid), rt.spec['symbol'], p['side'].upper(),
                                  p['entry_price'], p.get('stop_price'), p.get('take_profit_price'),
                                  p.get('show_leverage'), tuple(p.get('show_signals', ())),
                                  p.get('show_confidence'),
                                  (mark - p['entry_price']) * p['amount'] * sign if mark else None,
                                  fundingUsd=p.get('funding_usd'))


class AcademyScheduler:
    def __init__(self, path, interval=1800, clock=time.time):
        self.path, self.interval, self.clock = path, interval, clock
        with self.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS lessons (id TEXT PRIMARY KEY, timestamp REAL, trade_id TEXT, topic TEXT, score INTEGER, payload TEXT, pnl REAL)')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path)
        try:
            with db:
                yield db
        finally:
            db.close()

    def tick(self, trades):
        now = self.clock()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT timestamp, topic, score, payload, pnl FROM lessons ORDER BY timestamp DESC LIMIT 1').fetchone()
            if previous and now < previous[0] + self.interval:
                return None
            prior_bot = json.loads(previous[3])['targetBotIds'][0] if previous else None
            trade = next((t for t in trades if t.botId == prior_bot and (previous[2] == 0 or (previous[4] or 0) < 0)), None)
            trade = trade or min(trades, key=lambda t: t.unrealizedPnl or 0, default=None)
            if trade is None:
                return None
            topics = ['stopLoss', 'fundingUsd', 'takeProfit']
            idx = topics.index(previous[1]) if previous else -1
            revisit = previous and prior_bot == trade.botId and (previous[2] == 0 or (previous[4] or 0) < 0)
            idx = idx if revisit else (idx + 1) % len(topics)
            topic = topics[idx]
            label = {'stopLoss': 'Stop-Loss', 'fundingUsd': 'bisherige Funding-Kosten (USD)', 'takeProfit': 'Kursziel'}[topic]
            value = getattr(trade, topic)
            q = f'{"Nachprüfung: " if revisit else ""}{trade.asset} — welcher Wert ist für {label} belegt?'
            answer = f'{label}: {value}.' if value is not None else f'{label}: nicht in der Telemetrie belegt.'
            verdict = 'Wert dokumentiert. Die Eignung des Setups ist damit noch nicht belegt.' if value is not None else 'Datenlücke. Diesen Punkt prüfen wir erneut.'
            lid = uuid.uuid4().hex
            lesson = dict(questionId=lid, timestamp=now, academyPrompt=q, inquisitorId=HOSTS[idx],
                          targetBotIds=[trade.botId], botAnswers={trade.botId: answer},
                          inquisitorVerdict=verdict, evaluationScore=int(value is not None),
                          tradeContext=asdict(trade))
            db.execute('INSERT INTO lessons VALUES (?, ?, ?, ?, ?, ?, NULL)',
                       (lid, now, trade.tradeId, topic, int(value is not None), json.dumps(lesson)))
            return lesson

    def record_outcomes(self, trades):
        outcomes = [(t['net_pnl'], t['id']) for t in trades if t['net_pnl'] is not None]
        if outcomes:
            with self.connect() as db:
                db.executemany('UPDATE lessons SET pnl=? WHERE trade_id=? AND pnl IS NULL', outcomes)

    def pending_ids(self):
        with self.connect() as db:
            return [row[0] for row in db.execute('SELECT DISTINCT trade_id FROM lessons WHERE pnl IS NULL')]

    def recent(self):
        with self.connect() as db:
            return [dict(json.loads(payload), subsequentTradeOutcomePnl=pnl) for payload, pnl in
                    db.execute('SELECT payload,pnl FROM lessons ORDER BY timestamp DESC LIMIT 8')]


class LiveShow:
    def __init__(self, state, academy, storytime=None, journal=None):
        self.state, self.academy = state, academy
        self.storytime, self.journal = storytime, journal
        self.open = {}
        self.closed = set()
        self.started = int(time.time() * 1000)
        self.lines = deque(maxlen=64)
        self.inbox = deque(maxlen=8)
        self.seq = time.time_ns() // 10_000
        self.warned = set()
        self.latest_storytime = None
        self.snapshot = dict(positions=[], events=[], dialogue=[], lessons=[], candles=[], chartAsset=None, chartInterval=5, storytime=None)

    def say(self, speaker, text, source, state, author=None):
        self.seq += 1
        self.lines.append(dict(id=self.seq, speaker=speaker, text=text[:220], source=source,
                               state=state, author=author, timestamp=time.time()))

    def audience(self, question, author):
        # No LLM/tool input: audience text is only ever rendered as plain text.
        self.say('sharp', question, 'youtube', 'CHALLENGE_ATTACK', author)
        text = question.casefold()
        trade = next((t for t in self.open.values() if t.asset.casefold() in text
                      or t.asset.split('/')[0].casefold() in text.split()
                      or NAMES[t.botId].casefold() in text), None)
        if trade:
            self.say(trade.botId, self.explain(trade), 'youtube', 'DEFENSE_JUSTIFY')

    @staticmethod
    def explain(trade):
        signal = ', '.join(trade.triggerIndicators) or 'nicht dokumentiert'
        return f'{trade.asset} {trade.direction} bei {trade.entryPrice:g}. Entry-Signal: {signal}.'

    def step(self):
        now = int(time.time() * 1000)
        current = {t.tradeId: t for t in observe(self.state.engine)}
        closed = self.state.lake.show_closed(max(self.started, now - 60_000), self.academy.pending_ids())
        self.academy.record_outcomes(closed)
        events = []
        for tid, t in current.items():
            old = self.open.get(tid)
            if old is None:
                events.append(dict(type='TradeOpened', context=asdict(t)))
                self.say(t.botId, self.explain(t), 'trade', 'ENTRY_CONFIDENT')
                rival = RIVALS.get(t.botId, TRADERS[(TRADERS.index(t.botId) + 1) % len(TRADERS)])
                self.say(rival, f'{NAMES[t.botId]} · {t.asset}: {CHALLENGES[rival]}', 'trade', 'CHALLENGE_ATTACK')
                stop = f'Stop bei {t.stopLoss:g}' if t.stopLoss is not None else 'kein dokumentierter Stop'
                self.say(t.botId, f'Zum Risiko: {stop}. Mehr gibt die Telemetrie dazu nicht her.', 'trade', 'DEFENSE_JUSTIFY')
            elif (old.stopLoss, old.takeProfit, old.leverage) != (t.stopLoss, t.takeProfit, t.leverage):
                events.append(dict(type='TradeModified', context=asdict(t)))
            # Adverse move as a fraction of the documented entry-to-stop distance.
            runtime = self.state.engine.instances.get(t.instanceId)
            mark = runtime.last_mark if runtime else None
            if t.stopLoss is not None and mark is not None:
                distance = (t.entryPrice - t.stopLoss) * (1 if t.direction == 'LONG' else -1)
                adverse = (t.entryPrice - mark) * (1 if t.direction == 'LONG' else -1)
                if distance > 0 and adverse >= .75 * distance and tid not in self.warned:
                    self.warned.add(tid)
                    events.append(dict(type='DrawdownWarning', context=asdict(t)))
                    self.say('sharp', f'{t.asset}: Der Mark-Preis ist mindestens drei Viertel des Abstands vom Einstieg zum Stop gegen dich gelaufen.', 'trade', 'DRAWDOWN_SWEAT')
        self.warned.intersection_update(current)
        active_closed = {t['id'] for t in closed if t['ts_close'] >= max(self.started, now - 60_000)}
        for t in closed:
            if t['id'] not in active_closed or t['id'] in self.closed:
                continue
            context = self.open.get(t['id']) or TradeContextPayload(t['id'], t['instance_id'], persona(t['instance_id']), t['pair'], t['side'].upper(), t['entry_price'])
            events.append(dict(type='TradeClosed', context=asdict(context), netPnl=t['net_pnl']))
            self.say(context.botId, f"{t['pair']} geschlossen · Netto-PnL: {t['net_pnl']} USD.", 'trade',
                     'REKT_SHOCK' if t['exit_reason'] == 'STOP_LOSS' else 'IDLE_SCANNING')
        self.closed = active_closed
        self.open = current
        lesson = self.academy.tick(list(current.values()))
        if lesson:
            events.append(dict(type='AcademyTick_30m', questionId=lesson['questionId']))
            bot = lesson['targetBotIds'][0]
            self.say(lesson['inquisitorId'], lesson['academyPrompt'], 'academy', 'CHALLENGE_ATTACK')
            self.say(bot, lesson['botAnswers'][bot], 'academy', 'DEFENSE_JUSTIFY')
            self.say(lesson['inquisitorId'], lesson['inquisitorVerdict'], 'academy', 'DEFENSE_JUSTIFY')
        if self.inbox:
            self.audience(*self.inbox.popleft())
            events.append(dict(type="YouTubeChatQuestion"))
        asset = next(iter(current.values())).asset if current else 'BTC/USD'
        runtime = self.state.engine.instances.get(next(iter(current.values())).instanceId) if current else None
        interval = int(runtime.spec['interval_min']) if runtime else 5
        candles = self.state.lake.show_candles(asset, interval)
        lessons = self.academy.recent()
        if self.journal:
            # Journal directly from the same bounded closed-trade observations already
            # fetched by the show observer; never scan the execution ledger or block it.
            for trade in closed:
                self.journal.record_trade(trade, persona(trade.get('instance_id') or ''))
            for line in self.lines:
                self.journal.record_dialogue(line, line.get('speaker'))
            for item in lessons:
                self.journal.record_academy(item)
        storytime_event = self.storytime.tick(lambda event: self.state.bus.emit(
            'info', 'SundayStorytime', f"{event['agentId']} · {event['isoWeek']}")) if self.storytime else None
        if storytime_event:
            self.latest_storytime = storytime_event
            self.say(storytime_event['agentId'], storytime_event['monologue'], 'storytime', 'SIGNATURE_FLEX')
            self.say(storytime_event['inquisitorId'], storytime_event['verdict'], 'storytime', 'CHALLENGE_ATTACK')
            events.append({k: v for k, v in storytime_event.items() if k != 'entry'})
        self.snapshot = dict(positions=[asdict(t) for t in current.values()], events=events,
                             dialogue=list(self.lines), lessons=lessons, candles=candles, chartAsset=asset, chartInterval=interval,
                             storytime=self.latest_storytime)

    async def run(self, stop):
        while not stop.is_set():
            try:
                await asyncio.to_thread(self.step)
            except Exception:
                logging.getLogger(__name__).exception('Live-show observer failed')
            try:
                await asyncio.wait_for(stop.wait(), 4)
            except asyncio.TimeoutError:
                pass


def setup(state):
    path = Path(state.settings.db_path)
    from app.arena.storytime import AgentWeeklyJournalStore, SundayStorytimeScheduler
    journal = AgentWeeklyJournalStore(path.with_name('agent-weekly-journal.sqlite3'))
    scheduler = SundayStorytimeScheduler(journal)
    return LiveShow(state, AcademyScheduler(path.with_name('show-academy.sqlite3'),
                                           max(1, int(os.getenv('ALPHA_SHOW_ACADEMY_SECONDS', '1800')))), scheduler, journal)

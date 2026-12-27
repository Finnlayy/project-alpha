"""Sunday Storytime: isolated, telemetry-grounded weekly journals and scheduler.

This module only reads completed telemetry and emits show events. It has no
trading-engine callbacks, awaits, or order/risk dependencies.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any

from app.arena.show import HOSTS, NAMES, ROSTER, TRADERS

PERSONA_LINES = {
    "olaf": ("Ahoi, {body}", "The sea keeps its receipts: {body}"),
    "blacky": ("Euch Dummen, die Woche steht schwarz auf weiß: {body}", "Wyckoff-Fallen sind teuer. Hier sind die belegten Zahlen: {body}"),
    "professor": ("Meine Vorlesung über das Wochenregime beginnt mit den belegten Daten: {body}", "Einordnung, nicht Bauchgefühl: {body}"),
    "lucky": ("Ich bleibe optimistisch, und diesmal zeigen die Aufzeichnungen: {body}", "Glück ist schön; die echten Zahlen dieser Woche sind: {body}"),
    "markus": ("Ein aristokratischer Rückblick, gestützt auf echte Paper-Daten: {body}", "Meine Woche spricht für sich — soweit die Aufzeichnungen reichen: {body}"),
    "salem": ("Cousengs, nur verifizierte Signale kommen ins Journal: {body}", "Kein Gerücht, nur protokollierte Einträge: {body}"),
}


def iso_week(timestamp: float | None = None) -> str:
    dt = datetime.fromtimestamp(timestamp or time.time(), timezone.utc)
    year, week, _ = dt.isocalendar()
    return f"{year}-W{week:02d}"


class AgentWeeklyJournalStore:
    def __init__(self, path: str | Path, clock=time.time):
        self.path, self.clock = str(path), clock
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS journal_events (event_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, iso_week TEXT NOT NULL, kind TEXT NOT NULL, occurred_at REAL NOT NULL, payload TEXT NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS journal_agent_week ON journal_events(agent_id, iso_week, kind)")
            db.execute("CREATE TABLE IF NOT EXISTS narrated_chapters (agent_id TEXT NOT NULL, iso_week TEXT NOT NULL, narrated_at REAL NOT NULL, reflection TEXT NOT NULL, verdict TEXT NOT NULL, PRIMARY KEY(agent_id, iso_week))")
            db.execute("CREATE TABLE IF NOT EXISTS academy_weekly_focus (agent_id TEXT NOT NULL, iso_week TEXT NOT NULL, focus TEXT NOT NULL, questions_json TEXT NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY(agent_id, iso_week))")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def record(self, event_id: str, agent_id: str, kind: str, occurred_at: float, payload: dict[str, Any]) -> bool:
        if agent_id not in TRADERS:
            return False
        week = iso_week(occurred_at)
        with self.connect() as db:
            cur = db.execute("INSERT OR IGNORE INTO journal_events VALUES (?, ?, ?, ?, ?, ?)",
                             (event_id, agent_id, week, kind, occurred_at, json.dumps(payload, ensure_ascii=False)))
            return cur.rowcount > 0

    def record_trade(self, trade: dict[str, Any], agent_id: str, leverage: float | None = None) -> bool:
        ts = float(trade.get("ts_close") or 0) / 1000
        if not ts:
            return False
        payload = {k: trade.get(k) for k in ("id", "pair", "side", "entry_price", "exit_price", "net_pnl", "ts_open", "ts_close", "exit_reason")}
        payload["leverage"] = leverage
        payload["durationSeconds"] = max(0, (int(trade.get("ts_close") or 0) - int(trade.get("ts_open") or 0)) / 1000)
        return self.record(f"trade:{trade.get('id')}", agent_id, "trade", ts, payload)

    def record_dialogue(self, line: dict[str, Any], agent_id: str) -> bool:
        ts = float(line.get("timestamp") or self.clock())
        return self.record(f"dialogue:{line.get('id')}", agent_id, "dialogue", ts,
                           {"speaker": line.get("speaker"), "text": str(line.get("text", ""))[:220], "source": line.get("source")})

    def record_academy(self, lesson: dict[str, Any]) -> None:
        ts = float(lesson.get("timestamp") or self.clock())
        context = lesson.get("tradeContext") or {}
        bot = (lesson.get("targetBotIds") or [None])[0]
        if bot in TRADERS:
            self.record(f"academy:{lesson.get('questionId')}", bot, "academy", ts,
                        {"prompt": lesson.get("academyPrompt"), "verdict": lesson.get("inquisitorVerdict"), "score": lesson.get("evaluationScore"), "tradeId": context.get("tradeId")})

    def entry(self, agent_id: str, week: str | None = None) -> dict[str, Any]:
        week = week or iso_week(self.clock())
        with self.connect() as db:
            rows = db.execute("SELECT kind, occurred_at, payload FROM journal_events WHERE agent_id=? AND iso_week=? ORDER BY occurred_at", (agent_id, week)).fetchall()
            narrated = db.execute("SELECT narrated_at, reflection, verdict FROM narrated_chapters WHERE agent_id=? AND iso_week=?", (agent_id, week)).fetchone()
            academy = db.execute("SELECT focus, questions_json FROM academy_weekly_focus WHERE agent_id=? AND iso_week=?", (agent_id, week)).fetchone()
        records = [(kind, ts, json.loads(payload)) for kind, ts, payload in rows]
        trades = [p for kind, _, p in records if kind == "trade"]
        dialogues = [(ts, p) for kind, ts, p in records if kind == "dialogue"]
        lessons = [p for kind, _, p in records if kind == "academy"]
        pnl = [float(t["net_pnl"]) for t in trades if t.get("net_pnl") is not None]
        best = max((t for t in trades if t.get("net_pnl") is not None), key=lambda t: t["net_pnl"], default=None)
        worst = min((t for t in trades if t.get("net_pnl") is not None), key=lambda t: t["net_pnl"], default=None)
        clash = None
        for _, line in dialogues:
            if line.get("source") in {"trade", "academy", "youtube"} and line.get("speaker") != agent_id:
                clash = line
        return {"agentId": agent_id, "agentName": NAMES.get(agent_id, agent_id), "isoWeek": week,
                "weeklyPnl": sum(pnl) if pnl else None, "tradeCount": len(trades), "bestTrade": best,
                "worstTrade": worst, "dnaComplianceScore": None, "memorableClash": clash,
                "academyVerdictSummary": lessons[-1] if lessons else None, "eventCount": len(records),
                "narrated": narrated is not None, "chapter": ({"timestamp": narrated[0], "reflection": narrated[1], "verdict": narrated[2]} if narrated else None),
                "academyFocus": ({"focus": academy[0], "questions": json.loads(academy[1])} if academy else None)}

    def entries(self, week: str | None = None) -> list[dict[str, Any]]:
        return [self.entry(agent, week) for agent in TRADERS]

    def unnarrated(self, week: str) -> list[str]:
        with self.connect() as db:
            done = {r[0] for r in db.execute("SELECT agent_id FROM narrated_chapters WHERE iso_week=?", (week,))}
        return [agent for agent in TRADERS if agent not in done]

    def last_narrated_at(self) -> float | None:
        with self.connect() as db:
            row = db.execute("SELECT MAX(narrated_at) FROM narrated_chapters").fetchone()
        return row[0] if row and row[0] is not None else None

    def mark_narrated(self, agent_id: str, week: str, reflection: str, verdict: str, now: float | None = None) -> bool:
        with self.connect() as db:
            cur = db.execute("INSERT OR IGNORE INTO narrated_chapters VALUES (?, ?, ?, ?, ?)",
                             (agent_id, week, now or self.clock(), reflection, verdict))
            return cur.rowcount > 0

    def save_academy_followup(self, agent_id: str, week: str, reflection: str, verdict: str) -> None:
        focus = "Review weekly reflection and inquisitor verdict; prioritize the documented risk or evidence gap."
        questions = [f"Which recorded event supports this reflection: {reflection[:120]}?", f"How will you address the inquisitor's finding: {verdict[:120]}?"]
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO academy_weekly_focus VALUES (?, ?, ?, ?, ?)", (agent_id, week, focus, json.dumps(questions), self.clock()))


class SundayStorytimeScheduler:
    """UTC-clocked, idempotent and non-blocking show scheduler."""
    def __init__(self, store: AgentWeeklyJournalStore, interval_seconds: int | None = None,
                 start_hour: int | None = None, end_hour: int | None = None, clock=time.time):
        self.store, self.clock = store, clock
        self.interval_seconds = interval_seconds or int(os.getenv("ALPHA_STORYTIME_INTERVAL_SECONDS", "2700"))
        self.start_hour = start_hour if start_hour is not None else int(os.getenv("ALPHA_STORYTIME_START_HOUR_UTC", "14"))
        self.end_hour = end_hour if end_hour is not None else int(os.getenv("ALPHA_STORYTIME_END_HOUR_UTC", "22"))
        self.last_segment_at = 0.0

    def tick(self, emit) -> dict[str, Any] | None:
        now = self.clock()
        dt = datetime.fromtimestamp(now, timezone.utc)
        if dt.weekday() != 6 or not self.start_hour <= dt.hour < self.end_hour:
            return None
        last = max(self.last_segment_at, self.store.last_narrated_at() or 0.0)
        if last and now - last < self.interval_seconds:
            return None
        week = iso_week(now)
        candidates = self.store.unnarrated(week)
        if not candidates:
            return None
        agent_id = candidates[0]
        entry = self.store.entry(agent_id, week)
        if entry["tradeCount"]:
            pnl = entry["weeklyPnl"]
            body = f"{entry['tradeCount']} abgeschlossene Trades; realisierter Wochen-PnL {pnl:+.2f} USD."
            if entry["bestTrade"]:
                body += f" Bester: {entry['bestTrade']['pair']} {entry['bestTrade']['net_pnl']:+.2f} USD."
            if entry["worstTrade"]:
                body += f" Schwächster: {entry['worstTrade']['pair']} {entry['worstTrade']['net_pnl']:+.2f} USD."
        else:
            body = "Für diese ISO-Woche liegt noch kein abgeschlossener Trade im Journal; ich erfinde keine Ergebnisse."
        template = PERSONA_LINES.get(agent_id, ("Mein belegter Wochenrückblick: {body}",))[0]
        monologue = template.format(body=body)
        clash = entry["memorableClash"]
        inquisitor = clash["speaker"] if clash and clash.get("speaker") in HOSTS else HOSTS[(TRADERS.index(agent_id) % len(HOSTS))]
        verdict = (f"{NAMES.get(inquisitor, inquisitor)}: Das Journal belegt {clash['text']}" if clash else
                   "Kreuzverhör: Im Journal ist kein belegter Zwischenruf dieser Woche gespeichert.")
        reflection = f"{NAMES[agent_id]} reflektierte {entry['tradeCount']} protokollierte Trades in {week}."
        if not self.store.mark_narrated(agent_id, week, reflection, verdict, now):
            return None
        self.store.save_academy_followup(agent_id, week, reflection, verdict)
        entry["narrated"] = True
        entry["chapter"] = {"timestamp": now, "reflection": reflection, "verdict": verdict}
        event = {"type": "SundayStorytime", "agentId": agent_id, "isoWeek": week, "entry": entry,
                 "monologue": monologue, "inquisitorId": inquisitor, "verdict": verdict, "startedAt": now}
        emit(event)
        self.last_segment_at = now
        return event

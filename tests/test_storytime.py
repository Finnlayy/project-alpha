from datetime import datetime, timezone

from app.arena.storytime import AgentWeeklyJournalStore, SundayStorytimeScheduler, iso_week


def test_journal_is_iso_week_scoped_and_deduplicates(tmp_path):
    store = AgentWeeklyJournalStore(tmp_path / "journal.sqlite", clock=lambda: 1796032800)
    monday = datetime(2026, 11, 23, 12, tzinfo=timezone.utc).timestamp()
    trade = {"id": "t-1", "pair": "BTC/USD", "side": "long", "entry_price": 100,
             "exit_price": 110, "net_pnl": 12.5, "ts_open": int((monday - 3600) * 1000),
             "ts_close": int(monday * 1000)}
    assert store.record_trade(trade, "olaf")
    assert not store.record_trade(trade, "olaf")
    entry = store.entry("olaf", iso_week(monday))
    assert entry["tradeCount"] == 1
    assert entry["weeklyPnl"] == 12.5
    assert entry["bestTrade"]["pair"] == "BTC/USD"
    assert entry["dnaComplianceScore"] is None
    assert store.entry("olaf", "2026-W47")["tradeCount"] == 0


def test_scheduler_only_runs_sunday_window_and_chapter_once(tmp_path):
    sunday = datetime(2026, 11, 29, 15, tzinfo=timezone.utc).timestamp()
    store = AgentWeeklyJournalStore(tmp_path / "journal.sqlite", clock=lambda: sunday)
    scheduler = SundayStorytimeScheduler(store, interval_seconds=2700, start_hour=14, end_hour=22,
                                         clock=lambda: sunday)
    emitted = []
    event = scheduler.tick(emitted.append)
    assert event and event["agentId"] == "lucky"
    assert event["entry"]["tradeCount"] == 0
    assert "erfinde keine Ergebnisse" in event["monologue"]
    assert scheduler.tick(emitted.append) is None
    restarted = SundayStorytimeScheduler(store, interval_seconds=2700, start_hour=14, end_hour=22,
                                        clock=lambda: sunday)
    assert restarted.tick(emitted.append) is None
    assert len(emitted) == 1
    saved = store.entry("lucky", event["isoWeek"])
    assert saved["narrated"]
    assert saved["academyFocus"]["questions"]
    assert event["entry"]["narrated"]


def test_scheduler_does_not_run_outside_sunday_hours(tmp_path):
    monday = datetime(2026, 11, 30, 16, tzinfo=timezone.utc).timestamp()
    store = AgentWeeklyJournalStore(tmp_path / "journal.sqlite", clock=lambda: monday)
    scheduler = SundayStorytimeScheduler(store, clock=lambda: monday)
    assert scheduler.tick(lambda event: None) is None

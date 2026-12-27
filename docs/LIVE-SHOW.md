# Live Trading Show

Aufruf: **Live Trading Show** in der Navigation oder `/?view=show`. Der Ton ist aus, bis ihn ein Zuschauer aktiviert; die Stimmen werden lokal über Browser-Sprachsynthese erzeugt. Ohne Paper-Worker oder gespeicherte Kerzen zeigt die Arena einen Leerzustand, keine Demo-Ausführung.

## Phase 1 — Repo-Anbindung

- Das FastAPI-Lifespan in `app/main.py` startet einen separaten Show-Observer. Execution bleibt in `app/execution/trading_engine.py`. Die eingebauten Strategien in `app/strategies/registry.py` liefern jetzt zusätzliche Entry-Indikator-Metadaten; Entry/Exit-Regeln und Order-Routing bleiben unverändert.
- Der Observer nimmt in `app/arena/show.py` alle vier Sekunden einen Paper-Snapshot, vergleicht offene Positionen und liest die jüngsten Abschlüsse aus `app/storage/lake.py`. Kein Show-Callback, Netzwerkaufruf oder Academy-Write läuft auf dem Orderpfad. Die kurzen DuckDB-Leseabfragen verwenden das bestehende DB-Lock; das ist keine Garantie gegen jegliche Storage-Contention.
- Das vorhandene `AcademyRegistryPanel` und die bestehende Arena bleiben unverändert. Show-Trainingsdaten sind eine separate SQLite-Datei `show-academy.sqlite3` neben der Lake-Datei.

## Phase 2 — Modelle und Dienste

- `TradeContextPayload`: Paper-Trade-ID, Worker-ID, stabile visuelle Persona-Zuordnung, Asset, Richtung, Einstieg, Stop, Ziel, Sizing-Hebel, Entry-Indikatoren, unrealisiertes PnL und Funding-Kosten. Nicht belegte Daten sind `null` oder leer (z. B. Konfidenz, täglicher Drawdown und individuelle Entry-Indikatoren für nicht instrumentierte Strategien). Der Drawdown-Hinweis bezieht sich auf die Position relativ zum dokumentierten Stop, nicht auf ein Tageslimit.
- `GET /api/show` stellt Snapshots, letzte beobachtete Ereignisse und einen begrenzten Dialogpuffer bereit. Die Show beobachtet keine Live-Orders. Die 12 Personas sind Rollen für bestehende Paper-Worker, keine neuen Strategien und keine zusätzliche Execution. Snapshot-Diffs sind keine verlustfreie Event-Historie: Zwischen zwei Polls eröffnete und bereits geschlossene Positionen sind nur als persistierter Close sichtbar.
- Dialogobjekt: `id`, `timestamp`, `speaker`, `text`, `source`, `state`, `author`. Maximal drei Zeilen pro Eröffnungsdialog à 220 Zeichen; Closed-, Risiko- und Zuschauerereignisse sind separate Einträge. Es werden deterministische Texte und Fragen verwendet statt eines LLM. Der Persona-Katalog enthält System-Prompt-Vorlagen für spätere Nutzung.
- Academy-SQLite: `id`, `timestamp`, `trade_id`, `topic`, `score`, `payload`, `pnl`. Der Tick ist transaktional, auch über Neustarts. Die erste Frage erscheint beim ersten verfügbaren Trade, danach höchstens eine alle 1.800 Sekunden (`ALPHA_SHOW_ACADEMY_SECONDS`). Der Loop prüft Stop, bisherige Funding-Kosten und Kursziel. Datenlücken oder ein gespeicherter Verlust können beim selben Bot eine Nachprüfung auslösen; Outcomes werden per exakter Trade-ID nachgetragen. Der Score bewertet belegte Telemetrie, nicht die Qualität der Handelsstrategie.
- Sunday Storytime (`app/arena/storytime.py`) schreibt beobachtete Paper-Trade-Closes sowie Show-/Academy-Dialoge in `agent-weekly-journal.sqlite3`. Der Store trennt Daten per ISO-Woche und Agent, dedupliziert Events und speichert Kapitel-Idempotenz (`agentId` + `isoWeek`). Die Show-Scheduler-Defaults sind Sonntag 14:00–22:00 UTC und 45 Minuten (`ALPHA_STORYTIME_START_HOUR_UTC`, `ALPHA_STORYTIME_END_HOUR_UTC`, `ALPHA_STORYTIME_INTERVAL_SECONDS`). Sie emittiert den Start auf dem Event-Bus aus dem Observer-Thread und ändert keine Trading-/Risk-Checks. `GET /api/show/storytime?week=YYYY-Www` liefert Journal und gespeicherte Academy-Folgefragen. Nicht verfügbare Telemetrie wie DNA-Compliance oder Hebel bleibt explizit `null`/„nicht telemetriert“ statt geschätzt.
- YouTube (`app/arena/show_youtube.py`): `YOUTUBE_LIVE_VIDEO_ID` und `YOUTUBE_API_KEY` müssen beide gesetzt sein. Warteschlange: normalisiertes `(question, author)`, max. acht Einträge, höchstens eine ausgewählte Frage je Poll. Chat-Polling mit Pagination, Duplikatfilter, Wartezeit und Fehler-Backoff. Publikumstext ist nur Anzeigeinhalt und wird nie an ein Modell oder einen Order-Endpoint weitergereicht. Ohne Konfiguration startet kein Poller. Ein echter YouTube-Stream wurde für die Abnahme nicht verbunden.

## Phase 3 — Oberfläche und Assets

`src/show/LiveShow.tsx` ist per Lazy Import eingebunden. OHLC-Kerzen kommen aus dem Lake. Die Queue hat eine aktive Sprechblase, priorisiert Academy- und Chat-Beiträge und überspringt veraltete Marktkommentare. Der Arenafunk protokolliert die tatsächlich angezeigte Reihenfolge. Die Animation respektiert `prefers-reduced-motion`.

- `public/show/`: 15 statische Portraits; 14 Ausschnitte aus den bereitgestellten Referenzbildern und ein separates Olaf-Porträt mit Augenklappe.
- [`SHOW-SPRITE-PROMPTS.md`](SHOW-SPRITE-PROMPTS.md): 15 separat kopierbare 4×2-Produktionsprompts.
- `src/show/agentTemplates.ts`: 120 Zustands-Prompts, 300 individuelle Sprüche, stabile Sprite-Indizes und System-Prompt-Vorlagen. Der Katalog ist ein Produktionsartefakt, die Laufzeit nutzt noch keine gerenderten Emote-Sheets.

## Phase 4 — Prüfen

```sh
python -m pytest -q tests/test_live_show.py tests/test_trading_engine.py tests/test_paper_execution.py
npm ci
npm run lint && npm run build
npm install --no-save --package-lock=false jsdom
bin/show-smoke
```

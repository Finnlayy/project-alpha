"""Offline OHLC importer — persist real provider rows into the lake.

Used when the host running Alpha cannot reach market-data APIs (sandboxed CI,
restricted egress, air-gapped review) but a captured provider response exists.

This tool NEVER invents data: it persists only rows present in the input and
reports exactly how many it wrote. See README "no synthetic data".

Run via:  ./bin/import-ohlc --pair BTC/USD --interval 60 --file ohlc.json
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sys
from typing import Any, Dict, List

if __package__ in (None, ""):
    sys.path.insert(0, os.getcwd())

from app.config import Settings
from app.storage.lake import DataLake


def rows_from_kraken_array(arr: List[Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for r in arr:
        if not isinstance(r, (list, tuple)) or len(r) < 5:
            continue
        try:
            out.append(
                {
                    "time": int(float(r[0])),
                    "open": float(r[1]),
                    "high": float(r[2]),
                    "low": float(r[3]),
                    "close": float(r[4]),
                    "volume": float(r[6]) if len(r) > 6 else 0.0,
                }
            )
        except (TypeError, ValueError):
            continue
    return out


def parse_payload(raw: str) -> List[Dict[str, Any]]:
    text = raw.strip()
    if not text:
        return []
    if text[0] in "{[":
        doc = json.loads(text)
        if isinstance(doc, dict):
            if "result" in doc:  # Kraken envelope
                for key, value in (doc.get("result") or {}).items():
                    if key != "last" and isinstance(value, list) and value:
                        return rows_from_kraken_array(value)
                return []
            if isinstance(doc.get("candles"), list):  # already-normalised
                return rows_from_kraken_array(
                    [
                        [c["time"], c["open"], c["high"], c["low"], c["close"], 0, c.get("volume", 0), 0]
                        for c in doc["candles"]
                    ]
                )
            if isinstance(doc.get("data"), dict) and isinstance(doc["data"].get("klines"), list):  # Pionex
                return [
                    {
                        "time": int(int(k["time"]) / 1000),
                        "open": float(k["open"]),
                        "high": float(k["high"]),
                        "low": float(k["low"]),
                        "close": float(k["close"]),
                        "volume": float(k.get("volume") or 0.0),
                    }
                    for k in doc["data"]["klines"]
                ]
            return []
        if isinstance(doc, list):
            return rows_from_kraken_array(doc)
        return []

    reader = csv.DictReader(io.StringIO(text))
    out = []
    for row in reader:
        try:
            out.append(
                {
                    "time": int(float(row["time"])),
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": float(row.get("volume") or 0.0),
                }
            )
        except (KeyError, TypeError, ValueError):
            continue
    return out


def validate(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    clean = [r for r in rows if r["high"] >= r["low"] > 0 and r["open"] > 0 and r["close"] > 0]
    clean.sort(key=lambda r: r["time"])
    return clean


def main() -> int:
    p = argparse.ArgumentParser(prog="import-ohlc", description="Import real OHLC rows into the lake")
    p.add_argument("--pair", required=True)
    p.add_argument("--interval", required=True, type=int)
    p.add_argument("--file")
    p.add_argument("--stdin", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    if not args.file and not args.stdin:
        print("error: pass --file PATH or --stdin", file=sys.stderr)
        return 2
    raw = sys.stdin.read() if args.stdin else open(args.file, "r", encoding="utf-8").read()

    rows = validate(parse_payload(raw))
    if not rows:
        print("error: no usable OHLC rows found in input (nothing written)", file=sys.stderr)
        return 1

    lake = DataLake(Settings().db_path)
    try:
        before = len(lake.fetch_candles(args.pair, args.interval, limit=10**6))
        written = 0 if args.dry_run else lake.upsert_candles(args.pair, args.interval, rows)
        after = len(lake.fetch_candles(args.pair, args.interval, limit=10**6))
        print(
            json.dumps(
                {
                    "pair": args.pair,
                    "interval": args.interval,
                    "parsed": len(rows),
                    "written": written,
                    "dryRun": args.dry_run,
                    "firstBar": rows[0]["time"],
                    "lastBar": rows[-1]["time"],
                    "lakeRowsBefore": before,
                    "lakeRowsAfter": after,
                },
                indent=2,
            )
        )
    finally:
        lake.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

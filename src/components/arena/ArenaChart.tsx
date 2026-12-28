import { useEffect, useMemo, useRef, useState } from 'react';
import { AlertTriangle, CandlestickChart } from 'lucide-react';
import { ArenaCandle, ArenaOpenPosition, formatR } from './arenaData';

interface Props {
  candles: ArenaCandle[];
  pair: string;
  interval: number;
  agentName: string;
  signal: 'BUY' | 'SELL' | 'FLAT';
  openPosition: ArenaOpenPosition | null;
  floatingR: number | null;
  livePrice: number | null;
  source: string | null;
  error: string | null;
}

type Level = { label: string; price: number; color: string; dash?: string };

function ema(values: number[], period: number): (number | null)[] {
  const out: (number | null)[] = new Array(values.length).fill(null);
  if (values.length < period) return out;
  const k = 2 / (period + 1);
  let seed = 0;
  for (let i = 0; i < period; i++) seed += values[i];
  let prev = seed / period;
  out[period - 1] = prev;
  for (let i = period; i < values.length; i++) {
    prev = values[i] * k + prev * (1 - k);
    out[i] = prev;
  }
  return out;
}

function priceLabel(v: number): string {
  if (v >= 10000) return v.toLocaleString(undefined, { maximumFractionDigits: 0 });
  if (v >= 100) return v.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return v.toLocaleString(undefined, { minimumFractionDigits: 4, maximumFractionDigits: 4 });
}

export default function ArenaChart({
  candles,
  pair,
  interval,
  agentName,
  signal,
  openPosition,
  floatingR,
  livePrice,
  source,
  error,
}: Props) {
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const [size, setSize] = useState({ w: 900, h: 340 });
  const [hover, setHover] = useState<number | null>(null);

  useEffect(() => {
    if (!wrapRef.current) return;
    const el = wrapRef.current;
    const ro = new ResizeObserver(([entry]) => {
      const w = Math.max(320, Math.floor(entry.contentRect.width));
      const h = Math.max(220, Math.floor(entry.contentRect.height));
      setSize({ w, h });
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const model = useMemo(() => {
    const bars = candles.slice(-80);
    if (!bars.length) return null;
    const allCloses = candles.map((c) => c.close);
    const ema20 = ema(allCloses, 20);
    const ema50 = ema(allCloses, 50);
    const offset = candles.length - bars.length;
    const prices = bars.flatMap((c) => [c.high, c.low]);
    const levels: Level[] = [];
    if (openPosition) {
      if (openPosition.stopPrice) levels.push({ label: `SL ${priceLabel(openPosition.stopPrice)}`, price: openPosition.stopPrice, color: '#ff5c74' });
      if (openPosition.takeProfitPrice) levels.push({ label: `TP ${priceLabel(openPosition.takeProfitPrice)}`, price: openPosition.takeProfitPrice, color: '#38e0a0' });
      if (openPosition.entryPrice) levels.push({ label: `ENTRY ${priceLabel(openPosition.entryPrice)}`, price: openPosition.entryPrice, color: '#dbe4ee', dash: '3 3' });
    }
    prices.push(...levels.map((l) => l.price));
    if (livePrice && Number.isFinite(livePrice)) prices.push(livePrice);
    let lo = Math.min(...prices);
    let hi = Math.max(...prices);
    const pad = Math.max((hi - lo) * 0.12, hi * 0.0004);
    lo -= pad;
    hi += pad;

    const left = 8;
    const right = size.w - 62;
    const top = 10;
    const bottom = size.h - 24;
    const plotW = Math.max(10, right - left);
    const plotH = Math.max(10, bottom - top);
    const x = (i: number) => left + (i + 0.5) * (plotW / bars.length);
    const y = (price: number) => bottom - ((price - lo) / (hi - lo)) * plotH;
    const volBase = bottom;
    const volTop = bottom - plotH * 0.14;
    const maxVol = Math.max(...bars.map((c) => c.volume || 0), 1e-9);
    return { bars, ema20, ema50, offset, levels, lo, hi, left, right, top, bottom, plotW, plotH, x, y, volTop, volBase, maxVol };
  }, [candles, livePrice, openPosition, size]);

  const polyline = (getter: (i: number) => number | null) => {
    if (!model) return '';
    return model.bars.map((_, i) => {
      const value = getter(i + model.offset);
      return value === null || !Number.isFinite(value) ? '' : `${model.x(i)},${model.y(value)}`;
    }).filter(Boolean).join(' ');
  };

  if (!model) {
    return (
      <div className="arena-chart-empty">
        <AlertTriangle size={22} />
        <div className="font-bold text-zinc-200">No authentic candles for {pair}</div>
        <div className="text-zinc-500 text-[11px] max-w-md text-center">
          {error || 'The Kraken OHLC feed is offline and the lake has no cached bars. No synthetic chart is drawn.'}
        </div>
      </div>
    );
  }

  const { bars, levels, left, right, top, bottom, plotW, x, y, lo, hi, volTop, maxVol } = model;
  const gridPrices = Array.from({ length: 6 }, (_, i) => lo + ((hi - lo) * i) / 5);
  const barW = Math.max(1.5, (plotW / bars.length) * 0.62);
  const hovered = hover !== null && hover >= 0 && hover < bars.length ? bars[hover] : null;
  const hoverX = hover !== null ? x(hover) : 0;

  return (
    <div className="arena-chart" ref={wrapRef} onMouseLeave={() => setHover(null)}>
      <svg width="100%" height="100%" viewBox={`0 0 ${size.w} ${size.h}`} role="img" aria-label={`${pair} real candlestick chart`}>
        <defs>
          <linearGradient id="arena-volume" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#38e0a0" stopOpacity="0.28" />
            <stop offset="100%" stopColor="#38e0a0" stopOpacity="0.02" />
          </linearGradient>
        </defs>

        {gridPrices.map((p, i) => (
          <g key={`grid-${i}`}>
            <line x1={left} x2={right} y1={y(p)} y2={y(p)} stroke="#262c33" strokeWidth="1" strokeDasharray="2 4" />
            <text x={right + 5} y={y(p) + 3} fill="#7c8794" fontSize="9" fontFamily="JetBrains Mono, monospace">{priceLabel(p)}</text>
          </g>
        ))}

        {bars.map((c, i) => {
          const up = c.close >= c.open;
          const color = up ? '#21d17b' : '#ff5c74';
          const cx = x(i);
          const highY = y(c.high);
          const lowY = y(c.low);
          const bodyTop = y(Math.max(c.open, c.close));
          const bodyBottom = y(Math.min(c.open, c.close));
          const volHeight = Math.max(1, ((c.volume || 0) / maxVol) * (bottom - volTop));
          return (
            <g key={`candle-${c.time}-${i}`}>
              <rect x={cx - barW / 2} y={bottom - volHeight} width={barW} height={volHeight} fill={up ? 'url(#arena-volume)' : '#ff5c7420'} />
              <line x1={cx} x2={cx} y1={highY} y2={lowY} stroke={color} strokeWidth="1" opacity="0.85" />
              <rect x={cx - barW / 2} y={bodyTop} width={barW} height={Math.max(1.2, bodyBottom - bodyTop)} fill={color} opacity="0.92" />
              <rect
                x={cx - (plotW / bars.length) / 2}
                y={top}
                width={plotW / bars.length}
                height={bottom - top}
                fill="transparent"
                onMouseEnter={() => setHover(i)}
              />
            </g>
          );
        })}

        <polyline points={polyline((i) => ema20Safe(model!.ema20, i))} fill="none" stroke="#38a9f5" strokeWidth="1.4" opacity="0.9" />
        <polyline points={polyline((i) => ema20Safe(model!.ema50, i))} fill="none" stroke="#e8b34a" strokeWidth="1.2" opacity="0.75" />

        {levels.map((l, i) => (
          <g key={`level-${i}`}>
            <line x1={left} x2={right} y1={y(l.price)} y2={y(l.price)} stroke={l.color} strokeWidth="1" strokeDasharray={l.dash || '5 4'} opacity="0.9" />
            <rect x={right - 74} y={y(l.price) - 8} width="74" height="15" rx="2" fill="#0c0f13" stroke={l.color} strokeOpacity="0.45" />
            <text x={right - 70} y={y(l.price) + 3} fill={l.color} fontSize="9" fontFamily="JetBrains Mono, monospace">{l.label}</text>
          </g>
        ))}

        {livePrice && Number.isFinite(livePrice) && (
          <g>
            <line x1={left} x2={right} y1={y(livePrice)} y2={y(livePrice)} stroke="#7dd3fc" strokeWidth="0.8" strokeDasharray="2 3" opacity="0.55" />
            <rect x={right} y={y(livePrice) - 9} width="60" height="18" rx="2" fill="#12374a" stroke="#38bdf8" />
            <text x={right + 4} y={y(livePrice) + 4} fill="#bae6fd" fontSize="9" fontFamily="JetBrains Mono, monospace">{priceLabel(livePrice)}</text>
          </g>
        )}

        {hover !== null && hovered && (
          <g>
            <line x1={hoverX} x2={hoverX} y1={top} y2={bottom} stroke="#64748b" strokeWidth="0.7" strokeDasharray="3 3" />
            <rect x={Math.min(right - 170, hoverX + 8)} y={top + 4} width="164" height="58" rx="4" fill="#0d1116" stroke="#3d4652" />
            <text x={Math.min(right - 164, hoverX + 16)} y={top + 19} fill="#cbd5e1" fontSize="9" fontFamily="JetBrains Mono, monospace">
              {new Date(hovered.timestamp || hovered.time * 1000).toISOString().slice(11, 16)} UTC · O {priceLabel(hovered.open)}
            </text>
            <text x={Math.min(right - 164, hoverX + 16)} y={top + 33} fill="#94a3b8" fontSize="9" fontFamily="JetBrains Mono, monospace">
              H {priceLabel(hovered.high)} · L {priceLabel(hovered.low)}
            </text>
            <text x={Math.min(right - 164, hoverX + 16)} y={top + 47} fill="#e2e8f0" fontSize="9" fontFamily="JetBrains Mono, monospace">
              C {priceLabel(hovered.close)} · V {hovered.volume.toFixed(2)}
            </text>
          </g>
        )}

        {[0, Math.floor(bars.length / 3), Math.floor((2 * bars.length) / 3), bars.length - 1].map((idx) => (
          <text key={`t-${idx}`} x={x(idx)} y={size.h - 7} fill="#6f7a88" fontSize="9" textAnchor="middle" fontFamily="JetBrains Mono, monospace">
            {new Date(bars[idx].timestamp || bars[idx].time * 1000).toISOString().slice(11, 16)}
          </text>
        ))}
      </svg>

      <div className="arena-chart-hud">
        <div className="flex items-center gap-2">
          <CandlestickChart size={13} className="text-emerald-400" />
          <span className="text-[11px] font-bold text-zinc-100">{pair}</span>
          <span className="arena-chip">{interval}m</span>
          <span className="text-[10px] text-zinc-400">{agentName}</span>
        </div>
        <div className="flex items-center gap-2 mt-1">
          <span className={`text-[10px] font-bold ${signal === 'BUY' ? 'text-emerald-400' : signal === 'SELL' ? 'text-rose-400' : 'text-zinc-400'}`}>
            {signal !== 'FLAT' ? `${signal} · ${openPosition ? '1 of 1 open' : 'flat'}` : 'NO SIGNAL'}
          </span>
          {floatingR !== null && (
            <span className={`text-[10px] font-bold ${floatingR >= 0 ? 'text-emerald-400' : 'text-rose-400'}`}>
              {formatR(floatingR)}
            </span>
          )}
        </div>
      </div>

      <div className="arena-chart-legend">
        <span><i className="bg-[#38a9f5]" />EMA 20</span>
        <span><i className="bg-[#e8b34a]" />EMA 50</span>
        <span className="text-zinc-500">{source || 'source unavailable'}</span>
      </div>
    </div>
  );
}

function ema20Safe(values: (number | null)[], index: number): number | null {
  return values[index] ?? null;
}

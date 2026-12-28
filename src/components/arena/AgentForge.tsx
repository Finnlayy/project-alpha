import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertTriangle, ArrowRight, Check, CircleSlash, Github, Loader2, Play, Save, ShieldQuestion, Sparkles, X,
} from 'lucide-react';
import { safeFetchJson, safeMutation } from '../../lib/api';

/* ────────────────────────────────────────────────────────────────────────────
   Agent Forge — create Battle Arena personas, optionally as Twins of an
   external GitHub repo. Everything the AI "copies" is shown as evidence
   (file + line). Nothing is invented: gaps are rendered as gaps.
   ──────────────────────────────────────────────────────────────────────────── */

export interface AgentRecord {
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
  extraction: ExtractionReport;
  instances: { id: string; status: string | null; pair: string | null; interval: number | null; trades: number }[];
  realizedR: number | null;
  closedTrades: number;
  live: boolean;
}

interface Evidence {
  mechanism: string;
  label: string;
  path: string;
  line: number;
  excerpt: string;
}

export interface CompiledRule {
  text: string;
  path: string;
  line: number;
  combines?: number;
  ast?: Record<string, any>;
}

export interface CompiledProgram {
  version: number;
  kind: string;
  source: { ref: string; commit: string; files?: string[]; candidates?: { path: string; rules: number; score: number }[] };
  direction: 'both' | 'long_only';
  indicators: Record<string, { fn: string; period: number; price?: string; mult?: number }>;
  param_values: Record<string, number>;
  param_sources?: Record<string, { path: string; line: number; kind: string }>;
  rules: Partial<Record<'entry_long' | 'entry_short' | 'exit_long' | 'exit_short', CompiledRule>>;
  risk: {
    stop?: { kind: string; value: number; source?: string; path?: string; line?: number };
    take_profit?: { kind: string; value: number; source?: string; path?: string; line?: number };
    trailing?: { enabled: boolean; path?: string; line?: number };
  };
  risk_evidence?: { what: string; path: string; line: number; excerpt: string }[];
}

export interface CompiledReport {
  compiled: boolean;
  program: CompiledProgram | null;
  unsupported: { path: string; line: string; condition: string; reason: string }[];
  notes: string[];
  gaps: string[];
}

export interface ExtractionReport {
  sourceRef?: string;
  sourceCommit?: string;
  filesScanned?: number;
  filesScannedPaths?: string[];
  indicators?: string[];
  mechanisms?: string[];
  params?: Record<string, number>;
  strategyType?: string;
  strategyMatchScore?: Record<string, number>;
  evidence?: Evidence[];
  gaps?: string[];
  notes?: string[];
  compiled?: CompiledReport;
}

interface Props {
  onClose: () => void;
  onCreated?: (agent: AgentRecord) => void;
}

const PALETTE = ['#38bdf8', '#a78bfa', '#fbbf24', '#2dd4bf', '#f472b6', '#fb7185', '#34d399', '#f59e0b'];
const SYMBOLS = ['◇', '✦', '▲', '⬢', '◉', '⌁', '⟡', '◈'];
const STRATEGIES = ['EMA_TREND_RSI', 'MEAN_REVERSION_ZSCORE', 'DONCHIAN_BREAKOUT'];
const STRATEGY_BLURB: Record<string, string> = {
  EMA_TREND_RSI: 'Trend bias + RSI gate + ATR stop/target',
  MEAN_REVERSION_ZSCORE: 'Deviation fade back to the mean + ATR risk',
  DONCHIAN_BREAKOUT: 'Channel breakout with ATR risk',
};

const slug = (s: string) =>
  s.toLowerCase().trim().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 32);

export default function AgentForge({ onClose, onCreated }: Props) {
  const [repo, setRepo] = useState('');
  const [extraction, setExtraction] = useState<ExtractionReport | null>(null);
  const [extracting, setExtracting] = useState(false);
  const [extractError, setExtractError] = useState<string | null>(null);

  const [name, setName] = useState('');
  const [title, setTitle] = useState('');
  const [backstory, setBackstory] = useState('');
  const [voice, setVoice] = useState('');
  const [strategyType, setStrategyType] = useState('EMA_TREND_RSI');
  const [program, setProgram] = useState<CompiledProgram | null>(null);
  const [params, setParams] = useState<Record<string, number>>({});
  const [avatarLabel, setAvatarLabel] = useState('AG');
  const [color, setColor] = useState(PALETTE[0]);
  const [symbol, setSymbol] = useState(SYMBOLS[0]);
  const [personality, setPersonality] = useState<Record<string, number>>({ caution: 5, curiosity: 5, patience: 5 });

  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [saved, setSaved] = useState<AgentRecord | null>(null);
  const [deploying, setDeploying] = useState(false);

  const [agents, setAgents] = useState<AgentRecord[]>([]);

  const loadAgents = useCallback(async () => {
    const rows = await safeFetchJson<AgentRecord[]>('/api/agents', undefined, 6000);
    if (Array.isArray(rows)) setAgents(rows);
  }, []);

  useEffect(() => {
    void loadAgents();
  }, [loadAgents]);

  const agentId = useMemo(() => slug(name) || 'agent', [name]);

  const runExtract = async () => {
    const ref = repo.trim();
    if (!ref) return;
    setExtracting(true);
    setExtractError(null);
    setExtraction(null);
    const result = await safeFetchJson<ExtractionReport>(
      `/api/agents/extract?repo=${encodeURIComponent(ref)}`,
      { method: 'POST' },
      45000
    );
    setExtracting(false);
    if (!result) {
      setExtractError('Inspection failed — the repository could not be read. No profile was guessed.');
      return;
    }
    setExtraction(result);
    // prefill ONLY with what the source actually declared
    const compiledProgram = result.compiled?.program ?? null;
    setProgram(compiledProgram);
    if (compiledProgram) {
      setStrategyType('COMPILED_TWIN');
    } else if (result.strategyType && STRATEGIES.includes(result.strategyType)) {
      // only a real registry strategy may be preselected; COMPILED_TWIN without
      // a program would be an empty promise
      setStrategyType(result.strategyType);
    }
    setParams(result.params || {});
    if (!name) {
      const guess = (result.sourceRef || ref).split('/').pop() || 'Twin';
      setName(guess.replace(/[-_]/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase()));
    }
    if (!avatarLabel || avatarLabel === 'AG') setAvatarLabel((name || ref).slice(0, 2).toUpperCase());
  };

  const save = async () => {
    if (!name.trim()) {
      setSaveError('A name is required for the leaderboard.');
      return;
    }
    setSaving(true);
    setSaveError(null);
    const body = {
      id: agentId,
      name: name.trim(),
      title: title.trim(),
      strategyType: program ? 'COMPILED_TWIN' : strategyType,
      strategyParams: params,
      program: program ?? undefined,
      avatarLabel: avatarLabel.trim().toUpperCase() || 'AG',
      color,
      symbol,
      backstory: backstory.trim(),
      voice: voice.trim(),
      personality,
      sourceKind: extraction ? 'repo' : 'manual',
      sourceRef: extraction?.sourceRef || '',
      sourceCommit: extraction?.sourceCommit || '',
      extraction: extraction || {},
    };
    const res = await safeMutation<AgentRecord>('/api/agents', 'POST', body, 15000);
    setSaving(false);
    if (!res.ok || !res.data) {
      setSaveError(res.error || 'Could not save the agent.');
      return;
    }
    setSaved(res.data);
    onCreated?.(res.data);
    void loadAgents();
  };

  const deploy = async () => {
    if (!saved) return;
    setDeploying(true);
    const res = await safeMutation<{ success: boolean; agent: AgentRecord }>(
      `/api/agents/${saved.id}/deploy`,
      'POST',
      { pair: 'BTC/USD', interval: 60 },
      20000
    );
    setDeploying(false);
    if (res.ok && res.data) {
      setSaved(res.data.agent);
      void loadAgents();
    } else {
      setSaveError(res.error || 'Deploy rejected by the engine.');
    }
  };

  const evidence = extraction?.evidence || [];
  const gaps = extraction?.gaps || [];
  const paramKeys = Object.keys(params);

  return (
    <div className="forge-backdrop" role="dialog" aria-modal="true" aria-label="Agent Forge">
      <div className="forge-panel">
        <header className="forge-head">
          <div>
            <div className="forge-kicker"><Sparkles size={13} /> AGENT FORGE</div>
            <h2>Create a Battle Arena agent</h2>
            <p>
              Build a persona by hand, or clone the <em>observed</em> trading logic of a GitHub repo.
              Cloned mechanisms always carry file + line evidence — nothing is invented.
            </p>
          </div>
          <button className="forge-close" onClick={onClose} aria-label="Close"><X size={18} /></button>
        </header>

        <div className="forge-body">
          {/* ── source ─────────────────────────────────────────────── */}
          <section className="forge-section">
            <h3><Github size={15} /> 1 · Source (optional)</h3>
            <div className="forge-row">
              <input
                value={repo}
                onChange={(e) => setRepo(e.target.value)}
                placeholder="owner/repo  or  https://github.com/owner/repo"
                aria-label="GitHub repository"
                onKeyDown={(e) => e.key === 'Enter' && void runExtract()}
              />
              <button className="forge-btn primary" onClick={() => void runExtract()} disabled={extracting || !repo.trim()}>
                {extracting ? <Loader2 size={14} className="spin" /> : <Sparkles size={14} />}
                {extracting ? 'Inspecting…' : 'Inspect repo'}
              </button>
            </div>
            {extractError && <div className="forge-alert warn"><AlertTriangle size={14} /> {extractError}</div>}

            {extraction && (
              <div className="forge-extract">
                <div className="forge-extract-top">
                  <span className="pill ok"><Check size={12} /> {extraction.sourceRef}</span>
                  <span className="pill">{extraction.filesScanned ?? 0} files scanned</span>
                  {extraction.sourceCommit && <span className="pill mono">@{extraction.sourceCommit.slice(0, 10)}</span>}
                </div>

                <div className="forge-grid2">
                  <div>
                    <h4>Indicators found</h4>
                    <div className="forge-tags">
                      {(extraction.indicators || []).length
                        ? extraction.indicators!.map((i) => <span key={i} className="tag">{i}</span>)
                        : <span className="tag muted">none detected</span>}
                    </div>
                  </div>
                  <div>
                    <h4>Mechanisms found</h4>
                    <div className="forge-tags">
                      {(extraction.mechanisms || []).length
                        ? extraction.mechanisms!.map((m) => <span key={m} className="tag">{m.replace(/_/g, ' ')}</span>)
                        : <span className="tag muted">none detected</span>}
                    </div>
                  </div>
                </div>

                {evidence.length > 0 && (
                  <details className="forge-evidence" open>
                    <summary>Evidence — {evidence.length} locator{evidence.length === 1 ? '' : 's'}</summary>
                    <ul>
                      {evidence.slice(0, 10).map((e, i) => (
                        <li key={`${e.path}-${e.line}-${i}`}>
                          <span className="ev-label">{e.label}</span>
                          <code>{e.path}:{e.line}</code>
                          <span className="ev-excerpt">{e.excerpt}</span>
                        </li>
                      ))}
                    </ul>
                  </details>
                )}

                {!!extraction.notes?.length && (
                  <ul className="forge-notes">
                    {extraction.notes.map((n, i) => <li key={i}>{n}</li>)}
                  </ul>
                )}

                {gaps.length > 0 && (
                  <details className="forge-gaps" open>
                    <summary><ShieldQuestion size={13} /> Gaps — what the twin does <em>not</em> inherit</summary>
                    <ul>{gaps.map((g, i) => <li key={i}>{g}</li>)}</ul>
                  </details>
                )}
              </div>
            )}
          </section>

          {/* ── persona ────────────────────────────────────────────── */}
          <section className="forge-section">
            <h3><Sparkles size={15} /> 2 · Persona</h3>
            <div className="forge-grid2">
              <label>
                <span>Name</span>
                <input value={name} onChange={(e) => setName(e.target.value)} placeholder="The Architect" />
                <small className="mono">id: {agentId}</small>
              </label>
              <label>
                <span>Title</span>
                <input value={title} onChange={(e) => setTitle(e.target.value)} placeholder="Mirror of the Reference Repo" />
              </label>
            </div>
            <label>
              <span>Backstory</span>
              <textarea
                value={backstory}
                onChange={(e) => setBackstory(e.target.value)}
                rows={3}
                placeholder="Where does this agent come from, and what is it trying to prove?"
              />
            </label>
            <label>
              <span>Voice / expression</span>
              <input value={voice} onChange={(e) => setVoice(e.target.value)} placeholder="analytical, terse, never hypes" />
            </label>

            <div className="forge-grid2">
              <div>
                <span className="forge-lbl">Avatar label</span>
                <div className="forge-avatar-row">
                  <div className="forge-avatar" style={{ borderColor: color, color }}>{symbol}</div>
                  <input
                    value={avatarLabel}
                    maxLength={3}
                    onChange={(e) => setAvatarLabel(e.target.value.toUpperCase())}
                    aria-label="Avatar label"
                  />
                </div>
                <div className="forge-swatches">
                  {PALETTE.map((c) => (
                    <button
                      key={c}
                      className={`swatch ${c === color ? 'on' : ''}`}
                      style={{ background: c }}
                      onClick={() => setColor(c)}
                      aria-label={`colour ${c}`}
                    />
                  ))}
                </div>
                <div className="forge-swatches">
                  {SYMBOLS.map((s) => (
                    <button
                      key={s}
                      className={`swatch glyph ${s === symbol ? 'on' : ''}`}
                      onClick={() => setSymbol(s)}
                      aria-label={`symbol ${s}`}
                    >{s}</button>
                  ))}
                </div>
              </div>
              <div>
                <span className="forge-lbl">Personality</span>
                {Object.entries(personality).map(([k, v]) => (
                  <div className="forge-slider" key={k}>
                    <label htmlFor={`p-${k}`}>{k}</label>
                    <input
                      id={`p-${k}`}
                      type="range"
                      min={0}
                      max={10}
                      value={v}
                      onChange={(e) => setPersonality({ ...personality, [k]: Number(e.target.value) })}
                    />
                    <b>{v}</b>
                  </div>
                ))}
                <small className="forge-note">Personality styles the agent's narration. It never changes risk limits.</small>
              </div>
            </div>
          </section>

          {/* ── logic ──────────────────────────────────────────────── */}
          <section className="forge-section">
            <h3><Play size={15} /> 3 · Trading logic</h3>
            {program ? (
              <div className="forge-compiled">
                <div className="forge-compiled-head">
                  <span className="pill ok"><Check size={12} /> COMPILED LOGIC</span>
                  <span className="pill xs">{program.direction === 'both' ? 'long + short' : 'long only'}</span>
                  {program.source.files?.map((f) => (
                    <span key={f} className="pill mono xs" title={f}>{f.split('/').pop()}</span>
                  ))}
                </div>
                <table className="forge-rules">
                  <tbody>
                    {(['entry_long', 'entry_short', 'exit_long', 'exit_short'] as const).map((side) => {
                      const rule = program.rules[side];
                      if (!rule) return null;
                      return (
                        <tr key={side}>
                          <th>{side === 'entry_long' ? 'LONG ENTRY' : side === 'entry_short' ? 'SHORT ENTRY' : side === 'exit_long' ? 'LONG EXIT' : 'SHORT EXIT'}</th>
                          <td><code>{rule.text}</code></td>
                          <td className="src mono" title={rule.path}>{rule.path.split('/').pop()}:{rule.line}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
                <div className="forge-compiled-meta">
                  <div>
                    <span>indicators</span>
                    {Object.entries(program.indicators).map(([name, spec]) => (
                      <code key={name} title={`${spec.fn}(${spec.period})`}>
                        {name}={spec.fn}({spec.period}{spec.mult ? `,×${spec.mult}` : ''}{spec.price && spec.price !== 'close' ? `,${spec.price}` : ''})
                      </code>
                    ))}
                  </div>
                  {Object.keys(program.param_values).length > 0 && (
                    <div>
                      <span>source parameters</span>
                      {Object.entries(program.param_values).map(([k, v]) => {
                        const src = program.param_sources?.[k];
                        return (
                          <code key={k} title={src ? `${src.path}:${src.line} (${src.kind})` : undefined}>
                            {k}={String(v)}
                            {src && <span className="src-inline"> · {src.path.split('/').pop()}:{src.line}</span>}
                          </code>
                        );
                      })}
                    </div>
                  )}
                  <div>
                    <span>risk from source</span>
                    {program.risk.stop ? (
                      <code>stop={program.risk.stop.kind}({program.risk.stop.value})</code>
                    ) : (
                      <code className="warn">stop=engine default 3%</code>
                    )}
                    {program.risk.take_profit ? (
                      <code>target={program.risk.take_profit.kind}({program.risk.take_profit.value})</code>
                    ) : (
                      <code className="warn">target=1R of stop</code>
                    )}
                    {program.risk.trailing?.enabled && <code>trailing in source (not yet executed)</code>}
                  </div>
                </div>

                {!!extraction?.compiled?.notes?.filter((n) => n.startsWith('skipped line')).length && (
                  <details className="forge-notes-block">
                    <summary>
                      {extraction.compiled.notes.filter((n) => n.startsWith('skipped line')).length} condition(s)
                      disabled by the source's shipped defaults
                    </summary>
                    <ul>
                      {extraction.compiled.notes
                        .filter((n) => n.startsWith('skipped line'))
                        .slice(0, 12)
                        .map((n, i) => <li key={i}>{n.replace('skipped line', 'line')}</li>)}
                    </ul>
                  </details>
                )}

                {!!extraction?.compiled?.unsupported?.length && (
                  <details className="forge-notes-block warn">
                    <summary>
                      {extraction.compiled.unsupported.length} source condition(s) NOT executed
                    </summary>
                    <ul>
                      {extraction.compiled.unsupported.slice(0, 12).map((u, i) => (
                        <li key={i}>
                          <code>{u.path.split('/').pop()}:{u.line}</code> {u.reason}
                        </li>
                      ))}
                    </ul>
                  </details>
                )}
              </div>
            ) : (
              <>
                <div className="forge-strategies">
                  {STRATEGIES.map((s) => (
                    <button
                      key={s}
                      className={`forge-strategy ${s === strategyType ? 'on' : ''}`}
                      onClick={() => setStrategyType(s)}
                    >
                      <b>{s}</b>
                      <small>{STRATEGY_BLURB[s]}</small>
                      {extraction?.strategyType === s && (extraction.strategyMatchScore?.[s] ?? 0) > 0 && (
                        <span className="pill xs">matched from source · score {extraction.strategyMatchScore?.[s]}</span>
                      )}
                      {extraction?.strategyType === s && (extraction.strategyMatchScore?.[s] ?? 0) === 0 && (
                        <span className="pill xs warn">unverified fallback</span>
                      )}
                    </button>
                  ))}
                </div>
                {paramKeys.length > 0 ? (
                  <div className="forge-params">
                    {paramKeys.map((k) => (
                      <label key={k}>
                        <span>{k}</span>
                        <input
                          type="number"
                          step="any"
                          value={params[k]}
                          onChange={(e) => setParams({ ...params, [k]: Number(e.target.value) })}
                        />
                        <small className={extraction?.params?.[k] !== undefined ? 'from-source' : ''}>
                          {extraction?.params?.[k] !== undefined ? 'from source' : 'your value'}
                        </small>
                      </label>
                    ))}
                  </div>
                ) : (
                  <p className="forge-note">
                    <CircleSlash size={13} /> No numeric defaults were found in the source, so registry defaults apply.
                    Any value you add here is <b>your</b> choice and is labelled as such.
                  </p>
                )}
                {extraction && (
                  <p className="forge-note">
                    <ShieldQuestion size={13} /> No entry/exit condition could be compiled from this source, so the twin
                    runs a registry strategy. That is a vocabulary match, not the source's logic — using a source that
                    contains real strategy code gives you a compiled twin instead.
                  </p>
                )}
              </>
            )}
          </section>

          {/* ── roster ─────────────────────────────────────────────── */}
          {agents.length > 0 && (
            <section className="forge-section">
              <h3><Sparkles size={15} /> Roster</h3>
              <ul className="forge-roster">
                {agents.map((a) => (
                  <li key={a.id}>
                    <span className="forge-chip" style={{ borderColor: a.color, color: a.color }}>{a.avatar_label}</span>
                    <div>
                      <b>{a.name}</b>
                      <small>{a.strategy_type} · {a.source_ref || 'manual persona'}</small>
                    </div>
                    <span className={`pill ${a.live ? 'ok' : ''}`}>{a.live ? 'LIVE' : 'IDLE'}</span>
                  </li>
                ))}
              </ul>
            </section>
          )}
        </div>

        <footer className="forge-foot">
          {saveError && <div className="forge-alert err"><AlertTriangle size={14} /> {saveError}</div>}
          {saved && (
            <div className="forge-alert ok">
              <Check size={14} /> Saved as <b>{saved.id}</b>
              {!saved.live && ' — not competing yet.'}
            </div>
          )}
          <div className="forge-actions">
            <button className="forge-btn" onClick={onClose}>Cancel</button>
            {saved && !saved.live && (
              <button className="forge-btn" onClick={() => void deploy()} disabled={deploying}>
                {deploying ? <Loader2 size={14} className="spin" /> : <Play size={14} />} Deploy to Arena
              </button>
            )}
            <button className="forge-btn primary" onClick={() => void save()} disabled={saving || !name.trim()}>
              {saving ? <Loader2 size={14} className="spin" /> : <Save size={14} />}
              {saved ? 'Save changes' : 'Create agent'}
            </button>
          </div>
        </footer>
      </div>
    </div>
  );
}

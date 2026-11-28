/**
 * Live UI smoke test for the Agent Forge (tests/ui/agent-forge-smoke.tsx).
 *
 * Run with `bin/forge-smoke` (needs the backend on :8000 and Vite on :3000).
 *
 * There is no headless browser in this sandbox, so we mount the REAL component
 * tree in jsdom, point fetch at the REAL backend through the real API helpers,
 * and drive it like a user: inspect a repo -> fill persona -> create -> deploy.
 * Any failed check sets a non-zero exit code, so a silent "looks fine" pass is
 * impossible.
 */
import { JSDOM } from 'jsdom';

const dom = new JSDOM('<!doctype html><html><body><div id="root"></div></body></html>', {
  url: 'http://127.0.0.1:3000/',
  pretendToBeVisual: true,
});

const g = globalThis as any;
g.window = dom.window;
g.document = dom.window.document;
g.navigator = dom.window.navigator;
g.HTMLElement = dom.window.HTMLElement;
g.Node = dom.window.Node;
g.Element = dom.window.Element;
g.Event = dom.window.Event;
g.MouseEvent = dom.window.MouseEvent;
g.KeyboardEvent = dom.window.KeyboardEvent;
g.getComputedStyle = dom.window.getComputedStyle;
g.requestAnimationFrame = (cb: any) => setTimeout(() => cb(Date.now()), 0);
g.cancelAnimationFrame = (id: any) => clearTimeout(id);
g.IS_REACT_ACT_ENVIRONMENT = true;

const realFetch = fetch;
let apiCalls: string[] = [];
g.fetch = async (url: any, init?: any) => {
  const u = String(url);
  if (!u.startsWith('/api')) throw new Error(`jsdom tried to reach a non-proxied URL: ${u}`);
  apiCalls.push(`${init?.method || 'GET'} ${u}`);
  // relative URL -> real Vite dev server -> proxied to the FastAPI backend
  return realFetch(`http://127.0.0.1:3000${u}`, init);
};
(dom.window as any).fetch = g.fetch;

async function main() {
  const React = await import('react');
  const { createRoot } = await import('react-dom/client');
  const { act } = await import('react');
  const AgentForge = (await import('../../src/components/arena/AgentForge')).default;
  const { buildAgents } = await import('../../src/components/arena/arenaData');

  const root = createRoot(document.getElementById('root')!);
  const created: any[] = [];

  await act(async () => {
    root.render(React.createElement(AgentForge, {
      onClose: () => console.log('onClose fired'),
      onCreated: (a: any) => created.push(a),
    }));
  });
  await act(async () => { await new Promise((r) => setTimeout(r, 400)); });

  const $ = (sel: string) => document.querySelector(sel) as any;
  const text = () => document.body.textContent || '';
  const byText = (tag: string, label: string) =>
    Array.from(document.querySelectorAll(tag)).find((el) => (el.textContent || '').includes(label)) as any;

  const check = (name: string, cond: boolean, extra = '') => {
    console.log(`${cond ? 'PASS' : 'FAIL'}  ${name}${extra ? ' — ' + extra : ''}`);
    if (!cond) process.exitCode = 1;
  };

  check('forge modal is mounted and labelled', !!$('[aria-label="Agent Forge"]'));
  check('source step present', text().includes('1 · Source'));
  check('persona step present', text().includes('2 · Persona'));

  // already-created roster from the live backend must be visible
  check('live roster loaded from /api/agents', text().includes('The Architect MkII'), text().match(/Roster[\s\S]{0,80}/)?.[0] || '');

  // ── 1. inspect a real repo ────────────────────────────────────────────────
  const repoInput = $('input[aria-label="GitHub repository"]');
  check('repo input exists', !!repoInput);
  await act(async () => {
    const setter = Object.getOwnPropertyDescriptor(dom.window.HTMLInputElement.prototype, 'value')!.set!;
    // a repo with real freqtrade strategy code, so the compiled path is exercised
    setter.call(repoInput, 'freqtrade/freqtrade-strategies');
    repoInput.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
  });
  await act(async () => { byText('button', 'Inspect repo')?.click(); });
  await act(async () => {
    for (let i = 0; i < 240 && !text().includes('files scanned'); i++) {
      await new Promise((r) => setTimeout(r, 250));
    }
  });

  // The inspected repo lives upstream and changes; assert a real, non-zero
  // file count was rendered rather than pinning today's number.
  const scanned = text().match(/(\d+) files scanned/);
  check('extraction rendered a real file count', !!scanned && Number(scanned[1]) > 0, scanned?.[1] || 'none');
  check('extraction rendered evidence locators', /Evidence — \d+ locator/.test(text()));
  const indicatorsBlock = text().match(/Indicators found([\s\S]{0,200})/)?.[1] || '';
  check(
    'extraction rendered indicators',
    ['rsi', 'ema', 'sma', 'atr', 'bollinger'].some((ind) => indicatorsBlock.includes(ind)),
    indicatorsBlock.slice(0, 60).replace(/\s+/g, ' ')
  );
  // ── compiled logic, not vocabulary ─────────────────────────────────────────
  check('compiled logic block rendered', text().includes('COMPILED LOGIC'));
  check('compiled rules shown with source locators', /LONG ENTRY/.test(text()) && /:\d+/.test(text()));
  check('compiled indicator windows shown', /bollinger_lower\(\d+/.test(text()));
  check('risk from source labelled', /stop=pct\(/.test(text()));

  // ── 2. fill in the persona ────────────────────────────────────────────────
  const setInput = async (el: any, value: string) => {
    await act(async () => {
      const proto = el.tagName === 'TEXTAREA' ? dom.window.HTMLTextAreaElement.prototype : dom.window.HTMLInputElement.prototype;
      Object.getOwnPropertyDescriptor(proto, 'value')!.set!.call(el, value);
      el.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
    });
  };
  const inputs = Array.from(document.querySelectorAll('input')) as any[];
  const nameInput = inputs.find((i) => i.placeholder === 'The Architect');
  const titleInput = inputs.find((i) => i.placeholder === 'Mirror of the Reference Repo');
  const backstory = document.querySelector('textarea') as any;

  await setInput(nameInput, `Forge Smoke ${Date.now() % 100000}`);
  await setInput(titleInput, 'Live jsdom twin of freqtrade/freqtrade-strategies');
  await setInput(backstory, 'Created by the automated Agent Forge smoke test against the real backend.');
  await setInput(inputs.find((i) => i.getAttribute('aria-label') === 'Avatar label'), 'SM');

  check('derived agent id shown in UI', /id: forge-smoke-\d+/.test(text()));

  // ── 3. create ─────────────────────────────────────────────────────────────
  await act(async () => { byText('button', 'Create agent')?.click(); });
  await act(async () => {
    for (let i = 0; i < 40 && !created.length; i++) await new Promise((r) => setTimeout(r, 150));
  });

  check('POST /api/agents called', apiCalls.some((c) => c.startsWith('POST /api/agents') && !c.includes('extract')));
  check('onCreated fired with a real agent record', created.length === 1 && !!created[0]?.id, created[0]?.id || 'none');
  const agent = created[0];
  if (agent) {
    check('agent id persisted by backend', /^forge-smoke-\d+$/.test(agent.id), agent.id);
    check('provenance stored', agent.source_ref === 'freqtrade/freqtrade-strategies', String(agent.source_ref));
    check('evidence stored with the agent', Array.isArray(agent.extraction?.evidence) && agent.extraction.evidence.length > 0,
      `${agent.extraction?.evidence?.length || 0} locators`);
    check('persona fields stored', agent.title.includes('jsdom twin') && agent.avatar_label === 'SM', `${agent.title} / ${agent.avatar_label}`);
    check('not live before deploy', agent.live === false);
    check('create payload carried a compiled program', agent.strategy_type === 'COMPILED_TWIN', String(agent.strategy_type));
    check('program persisted with the agent', !!agent.program?.rules?.entry_long?.text, agent.program?.rules?.entry_long?.text);
    check('program provenance recorded', (agent.program?.source?.files || []).length === 1, String(agent.program?.source?.files));
    check('deploy button now offered', !!byText('button', 'Deploy to Arena'));

    // ── 4. deploy ───────────────────────────────────────────────────────────
    await act(async () => { byText('button', 'Deploy to Arena')?.click(); });
    await act(async () => {
      for (let i = 0; i < 60 && !text().includes('LIVE'); i++) await new Promise((r) => setTimeout(r, 250));
    });
    check('deploy reported via POST /api/agents/{id}/deploy', apiCalls.some((c) => c.includes('/deploy')));
    check('UI shows LIVE after deploy', text().includes('LIVE'));
  }

  // ── 5. persona joins onto the leaderboard agent list ──────────────────────
  const strategies = await (await realFetch('http://127.0.0.1:3000/api/strategies')).json();
  const personas = await (await realFetch('http://127.0.0.1:3000/api/agents')).json();

  const agents = buildAgents(strategies, null, [], [], personas);
  const freshPersona = (personas.find((p: any) => p.id === agent?.id) || {}) as any;
  const instanceId = freshPersona.instances?.[0]?.id;
  check('backend linked the twin to a real instance', !!instanceId, String(instanceId));
  const twinAgent = agents.find((a: any) => a.id === instanceId);
  check('deployed twin appears in leaderboard data', !!twinAgent, twinAgent?.id || 'missing');
  check('leaderboard shows the persona name, not the raw strategy', twinAgent?.name === agent?.name, twinAgent?.name);
  check('leaderboard carries twin provenance', twinAgent?.persona?.source_ref === 'freqtrade/freqtrade-strategies');
  check(
    'leaderboard twin shows its compiled rule',
    JSON.stringify(twinAgent?.persona?.program || {}).includes('entry_long'),
    Object.keys((twinAgent?.persona?.program || {}).rules || {}).join(',')
  );
  const untouched = agents.filter((a: any) => a.persona === undefined);
  check('persona does not leak to unrelated agents', untouched.length >= 2, `${untouched.length} unrelated agents`);

  // ── 6. edit guard: twin logic is immutable ───────────────────────────────
  const put = await realFetch(`http://127.0.0.1:3000/api/agents/${agent.id}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name: 'Forge Smoke MkII', strategyType: 'DONCHIAN_BREAKOUT' }),
  });
  const putBody = await put.json();
  check('PUT accepted persona rename', putBody.name === 'Forge Smoke MkII', putBody.name);
  check('PUT refused strategy swap', putBody.strategy_type === agent.strategy_type && !!putBody.ignoredFields,
    JSON.stringify(putBody.ignoredFields || null));

  // ── cleanup: archive the smoke agent so the roster stays honest ───────────
  const del = await realFetch(`http://127.0.0.1:3000/api/agents/${agent.id}`, { method: 'DELETE' });
  check('smoke agent archived for cleanup', del.ok, `HTTP ${del.status}`);
  // stop the paper instance it spawned, so repeated smoke runs don't pile up
  // competing workers on the shared engine.
  const stopped = await realFetch('http://127.0.0.1:3000/api/run', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action: 'stop', id: instanceId }),
  });
  check('smoke instance stopped for cleanup', stopped.ok, `HTTP ${stopped.status}`);

  console.log(`\napi calls: ${apiCalls.length}`);
  apiCalls.forEach((c) => console.log('  ', c));
  await act(async () => { root.unmount(); });
  process.exit(process.exitCode || 0);
}

main().catch((e) => { console.error('SMOKE CRASHED', e); process.exit(1); });

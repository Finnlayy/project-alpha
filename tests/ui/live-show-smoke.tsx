import assert from 'node:assert/strict';
import { JSDOM } from 'jsdom';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import LiveShow from '../../src/show/LiveShow';
import { agentTemplates, states } from '../../src/show/agentTemplates';

async function main() {
  const dom = new JSDOM('<div id="root"></div>', {url: 'http://localhost'});
  Object.assign(globalThis, {window: dom.window, document: dom.window.document, IS_REACT_ACT_ENVIRONMENT: true});
  assert.equal(Object.keys(agentTemplates).length, 15);
  const quotes = new Set<string>();
  for (const set of Object.values(agentTemplates)) {
    assert.equal(Object.keys(set).length, 8);
    for (const [[stateId], i] of states.map((state, i) => [state, i] as const)) {
      const state = set[stateId];
      assert.equal(state.spriteIndex, i);
      for (const quote of state.naturalQuotes) {
        assert.ok(quote.length <= 180 && !quotes.has(quote));
        quotes.add(quote);
      }
    }
  }
  assert.equal(quotes.size, 300);
  assert.match(agentTemplates.olaf.ENTRY_CONFIDENT.imagePrompt, /Augenklappe/);
  const timestamp = Date.now() / 1000;
  globalThis.fetch = async () => new Response(JSON.stringify({positions: [], lessons: [], candles: [], chartInterval: 5, dialogue: [
    {id: 1, speaker: 'sharp', text: 'Welche Slippage?', source: 'youtube', author: 'User77', timestamp},
    {id: 2, speaker: 'psych', text: 'Plan oder Publikum?', source: 'academy', timestamp},
    {id: 3, speaker: 'queen', text: 'Wo ist der Profit Factor?', source: 'academy', timestamp},
  ]}));
  const timers: (() => void)[] = [];
  const nativeTimeout = globalThis.setTimeout;
  globalThis.setTimeout = ((fn: () => void, ms: number, ...args: unknown[]) => {
    if (ms >= 4200) { timers.push(fn); return 0; }
    return (nativeTimeout as Function)(fn, ms, ...args);
  }) as typeof setTimeout;
  const root = createRoot(document.getElementById('root')!);
  try {
    await act(async () => { root.render(<LiveShow/>); });
    assert.equal(document.querySelectorAll('.show-character img').length, 15);
    for (const speaker of ['Sharp Skeptic', 'Psychology Boss', 'Performance Queen']) {
      assert.equal(document.querySelectorAll('.show-bubble').length, 1);
      assert.equal(document.querySelector('.speaking .show-character-label b')?.textContent, speaker);
      if (speaker === 'Sharp Skeptic') assert.match(document.querySelector('.show-bubble')!.textContent!, /YouTube · @User77/i);
      await act(async () => { timers.shift()!(); });
    }
    assert.equal(document.querySelectorAll('.show-bubble').length, 0);
  } finally {
    await act(async () => { root.unmount(); });
    globalThis.setTimeout = nativeTimeout;
    dom.window.close();
  }
  console.log('Live Show UI: 15 portraits, exclusive speaker transitions, attribution, 300 unique quotes');
}
void main().then(() => process.exit(0), error => { console.error(error); process.exit(1); });

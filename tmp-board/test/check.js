
const { JSDOM } = require('jsdom');
const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://127.0.0.1:3000/', pretendToBeVisual: true });
global.window = dom.window; global.document = dom.window.document; global.navigator = dom.window.navigator;
global.EventSource = class { close() {} };
global.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
global.requestAnimationFrame = (cb) => setTimeout(cb, 16);
const { createRoot } = require('react-dom/client');
const React = require('react');
const ArenaOverlay = require('/home/user/project-alpha/src/components/arena/ArenaOverlay').default;

(async () => {
  const root = createRoot(document.body.appendChild(document.createElement('div')));
  root.render(React.createElement(ArenaOverlay, { onOpenOrchestrator: () => {}, onNavigate: () => {} }));
  await new Promise((r) => setTimeout(r, 9000));
  const rows = [...document.querySelectorAll('.arena-agent-row')];
  console.log(JSON.stringify(rows.map((r) => ({
    name: r.querySelector('.arena-agent-name')?.textContent?.trim(),
    origin: r.querySelector('.arena-agent-origin')?.textContent?.trim() || null,
    unproven: !!r.querySelector('.arena-agent-unproven'),
  }))));
  process.exit(0);
})();

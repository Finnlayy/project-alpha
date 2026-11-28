# UI drift vs the design schema (TD-UI-001)

**Status: documented, not fixed.** A restyle was explicitly declined; this file
records *what* differs so a designer or a later pass can close it without
re-deriving the analysis.

Sources compared:

* the supplied schema images `a_generate_ui_schemata.webp` / `b_generate_ui_schemata.webp`
  (`DOC: TD-UI-001 · "Trading Dashboard Interface"`)
* the running app — `src/components/arena/*` and `src/index.css`

The schema files themselves are **not in the repository**; only the two images
exist, in the upload stash. If this is meant to be a binding spec, the source
ought to be committed next to this note.

---

## 1. Why they differ

There is no design-token bridge between the schema and the implementation. The
Arena was written as hand-authored CSS in `arena.css` with no reference to
TD-UI-001 anywhere in the code (`grep -ri "schemata|blueprint|TD-UI-001"` over
`src/` matches nothing design-related). The Grid was reproduced from memory of
the reference; the *visual language* was not.

Consequence: the layout is close, the skin is not. It reads as "the same product
rendered by someone else".

---

## 2. Token-level differences

| token | schema (TD-UI-001) | app (measured) | file |
|---|---|---|---|
| Display type | slab / newspaper face, bold, large | `JetBrains Mono` @ **10px** base | `arena.css:23` |
| UI type | mono for data, strong hierarchy | `Inter` UI, `JetBrains Mono` data | `index.css:1,5` |
| Background | warm slate, cream margins | `#0b1320` near-black + purple/teal radial glows | `arena.css:18-22` |
| Primary accent | — | `#7dd3fc` (11 uses), `#2563eb` (7) | `arena.css` |
| Panel border | thin, warm grey | `#222932` cool grey | `arena.css` |
| Warm neutrals | present throughout (`#1a1a18`, `#f0ede4`) | **0 occurrences** | `arena.css` |

## 3. Layout

| region | schema | app | verdict |
|---|---|---|---|
| Left column | 25% | `minmax(250px, 22%)` | close |
| Center | 50% | `minmax(0, 2.35fr)` | close |
| Right column | 25% | `minmax(250px, 21%)` | close |
| KPI strip | 9 cells, above the 3-column grid | `1.35fr + 8×1fr` | matches |
| Bottom row | Academy (left) + Recent Trades (right) | `2.35fr + 290px` | matches |

So: **the grid is essentially right**; the divergence is colour and type.

## 4. Header

| element | schema | app | state |
|---|---|---|---|
| Persistent global nav | tab bar on every view | **added** — `src/components/NavBar.tsx`, rendered on all 13 pages incl. the Arena | ✅ closed |
| Brand block | centered title + tagline | left-aligned "LIVE" pill + ghost tagline | differs |
| Mascot (bull / bear) | both sides of the logo | **absent** (0 matches) | missing |
| LOGO placeholder | present | absent | missing |
| Timer/pill group | `30x · 15d 22h · 1d 19h` + SIMULATED | SIMULATED badge only | partial |

## 5. Content differences that are *not* drift

These look different because the schema mock is illustrative and ours is live:

| schema mock | app |
|---|---|
| `XAUUSD` gold, 3,551.30 | BTC/USD, ETH/USD, SOL/USD |
| `Gold Sentinel (Locked)` | absent — we never show an agent we can't evaluate |
| 6 named bots | 5 active; **4 show a raw strategy name** because a shounen name is *earned* on first trade |
| "TRADES EVERYTHING AT ONCE" | "NO ONE SHOULD TRADE EVERYTHING AT ONCE" — deliberate inversion, correct for the product |

Do not "fix" these to match the mock: the mock's numbers are invented, and
matching them would violate the Zero-Dummy rule.

## 6. What closing the gap would take

1. **Type**: add a slab display face (e.g. a bold condensed slab) for headings
   and the brand line; keep mono for data. ~1 rule + 1 `@import`.
2. **Palette**: replace `#0b1320`/`#222932` with warm slate, add cream margins
   where panels sit on the page background. Touches ~40 colour literals in
   `arena.css`.
3. **Header**: centre the brand block, add a mascot slot (bull/bear) and a LOGO
   placeholder, keep the nav bar added here.
4. **Column ratios**: `22% → 25%`, `21% → 25%` — two values.

Estimated: one contained pass over `arena.css` + the header JSX. No data, API or
evaluation change.

## 7. Verification limits

No pixel comparison exists. Chromium cannot be downloaded in this environment
(`npx playwright install chromium` fails on network), so visual parity cannot be
asserted from here — only the token-level claims above, which were read from the
code. A real before/after needs a browser.

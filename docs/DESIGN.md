# Plainsight design: an analyst's notebook

**Identity.** Calm, exact, charts first. Plainsight looks like a working analyst's desk: an ink-blue
workspace with paper cards laid on it, each card one finding with its chart on top and its proof
underneath. Every number the agent checked against a query is set in bold with a small green check, the way
an auditor ticks a figure on a printout: quiet, and it doesn't shout over the prose.

**No highlighter.** An earlier version wore a lime highlighter on checked numbers, the wordmark, focus rings
and card edges. It read as decoration, competed with the charts, and made the page look like a template. It
was removed everywhere: the palette is ink, paper, one blue and the three check states.

**Not the shared template.** Jhola and QuoteRunner use "dark band, big question, input on the band's edge".
Plainsight drops it. There is no hero band. The page *is* the workbench: a slim top bar, then three columns.
The question box lives at the bottom of the notebook column, like the next empty cell in a notebook.

## Layout

```
┌ topbar (48px, ink) ─ Plainsight · Ask  Upload  How it's built ───────── [Under the hood ○] ┐
├ data rail 264px ──┬ notebook (fluid, max 760px) ─────────────────┬ receipts 340px ──────────┤
│ Source name       │ Finding card                                  │ Query 1 · orders per day │
│ Tables (rows)     │   Fraunces title, chart, prose with           │   SQL (mono), rows, ms   │
│ Cleaning: 4 fixes │   checked numbers ✓, caveats                  │ Check · 3 of 3 numbers   │
│ Schema (collapse) │ Finding card (follow-up, threaded)            │ Python 1 · t-test        │
│ Use example data  │ [ Ask the next question …            ] [Ask] │                          │
└───────────────────┴───────────────────────────────────────────────┴──────────────────────────┘
```

- **≥1200px:** three columns as above. Rail and receipts scroll on their own; the notebook scrolls the page.
- **768–1199px:** rail collapses to a "Data" button in the topbar (slide-over); receipts become a drawer
  opened from any "Query n" chip.
- **<768px:** one column. Topbar: logo left, a single "Menu" button right (nav in a sheet, never beside the
  logo). The ask box is sticky at the bottom. Receipts open as a bottom sheet. No horizontal scroll at 375px.
- Content column max 760px; charts are full card width; tables scroll inside their card, never the page.
- Spacing scale (px): 4, 8, 12, 16, 24, 32, 48. Cards: 24px padding desktop, 16px phone. Radius 10px cards,
  6px chips and inputs.

## Tokens

| Token | Light | Dark | Use |
|---|---|---|---|
| `--desk` | `#16233f` | `#0d1526` | workspace behind the cards (topbar, rails' edges) |
| `--desk-2` | `#1e2f52` | `#14203a` | rail panels on the desk |
| `--on-desk` | `#e9eef8` | `#e9eef8` | text on the desk |
| `--on-desk-muted` | `#a9b6cf` | `#8d9ab3` | secondary text on the desk |
| `--paper` | `#fbfaf6` | `#1b2438` | cards |
| `--paper-2` | `#f2f0e8` | `#222d44` | sunk areas inside a card (tables, code) |
| `--ink` | `#17213a` | `#e6eaf2` | body text on paper |
| `--muted` | `#5c6479` | `#9aa3b8` | secondary text on paper |
| `--rule` | `#e3e0d6` | `#2e3a55` | hairlines |
| `--signal` | `#9db4f5` | `#9db4f5` | active tab, switch, focus ring and receipt flash on the desk |
| `--ok-on-desk` | `#5cc98f` | `#5cc98f` | the "cleaned" dot on the desk |
| `--accent` | `#2f5bd3` | `#7d9cf0` | links, focus, primary button |
| `--series-1..6` | `#2f5bd3 #d0682a #2a9d78 #9b4fc4 #c43d5a #7a8699` | lighter variants `#7d9cf0 #f0965c #5cc9a3 #c18ae0 #e87890 #a3adbd` | chart series |
| `--ok` / `--warn` / `--bad` | `#22744a` / `#8a5a0a` / `#a3302a` | `#5cc98f` / `#e6b45c` / `#f08a84` | check states |

Dark mode follows `prefers-color-scheme`. A checked number keeps the text colour and gets weight 600 plus a
`✓` in `--ok`, hidden from screen readers, which hear "(checked)" instead. Focus rings stay visible: 2px
`--accent` on paper, 2px `--signal` on the desk.

## Type

- **Fraunces** (600/700, opsz): the wordmark, page titles, and every finding title. Finding title 1.5rem/1.2;
  page title clamp(1.8rem, 3.4vw, 2.6rem). Never for body text or numbers.
- **IBM Plex Sans** (400/500/600): everything you read. Body 16px/1.6 (15px on phone), small 0.875rem.
- **IBM Plex Mono** (400/500): numbers in tables and KPIs, SQL, Python, query chip labels. Tabular figures
  everywhere a number sits in a column.
- Scale: 0.75 / 0.875 / 1 / 1.125 / 1.5 / 2 / 2.6 rem.

## Components

- **Finding card**: Fraunces title → chart (or KPI) → summary prose with checked numbers (`<mark class="checked">`: bold, `✓`, screen-reader text "(checked)") →
  "Assumptions" and "Caveats" as quiet lists → footer chips: `Query 2 · revenue by category`, `3 of 3 numbers
  checked`, `Download PNG`, `Follow up`. Follow-ups indent under their parent with a 2px rule on the left (the
  thread line).
- **Insight card** (first look after upload): same card, smaller title, one chart, one sentence, "Open thread".
- **Chart kit**: line, bar (sorted), scatter, histogram, stacked bar, KPI. Axis titles always; hover shows the
  exact value in Plex Mono; PNG download; bars/lines draw in over 450ms ease-out, skipped under
  `prefers-reduced-motion`.
- **Receipts drawer**: one entry per query, check, and Python step, named by purpose ("Query 3 · orders per
  day"), never "q3". SQL is visible here; prose never shows raw SQL.
- **Under the hood switch** (topbar): off by default. On shows model id, cost, token and tool counts, and SQL
  inline on cards. It is the only place model/cost details appear.
- **Demo ribbon**: one slim line under the topbar: "Demo: uploads are deleted after 24 hours."

## Motion

Calm and quick. 150ms for hover/focus, 250ms for drawers (transform only), 450ms chart draw-in, cards fade-up
8px over 200ms as they stream in. Step progress is a single line that updates in place ("Running query 2 of
up to 10…"), not a spinner wall. Everything honours `prefers-reduced-motion: reduce` (no transforms, no
draw-in; instant).

## Voice

Plain, specific, a little dry. Say what happened and what it means. Numbers carry units. Category codes become
words (`health_beauty` → "health & beauty"). No exclamation marks, no "AI magic", no apologising for being a
demo.

1. "Ask a question about your data. Every number in the answer is checked against the query that produced it."
2. "Looking at 3 tables, 112,650 rows…"
3. "Running Query 2 · revenue by category"
4. "3 of 3 numbers checked."
5. "1 number couldn't be matched to its query. It's marked, not hidden."
6. "Fixed 214 dates: 03/01/2026 → 3 Jan 2026."
7. "5 rows have a negative units sold (lowest: −5). Kept, but flagged."
8. "Late deliveries go with lower reviews: 2.6 vs 4.3 stars (Welch's t-test, p < 0.001). This shows a link, not a cause."
9. "Take it home: download a notebook that re-runs every step."
10. "Demo: uploads are deleted after 24 hours."

# Shopping Hub design rules

Read this before you change any template or `app.css`. It is short on purpose. If a change needs something this file does not cover, add the rule here first, then build it.

## Reference

**Octopart** (octopart.com, for example a part page such as `/part/stackpole-electronics/RMEF1210FT31R6`). It does the same job as Shopping Hub: one part, every seller's stock, minimum order and price in one table, plus a BOM tool and watches. Copy its feel, not its brand:

- Flat white panels with a plain header row. No shadows, no glow.
- Dense tables are the main content. Rows are short, numbers line up on the right.
- One blue for links and the main button. Everything else is grey.
- Text links do most of the work. Buttons are for actions that change something.

Second reference for the price table only: PCPartPicker's merchant table (Merchant, Base, Shipping, Total).

Do not copy Octopart's Inter webfont. This app loads nothing from outside the box (it runs on a LAN), so it uses the system fonts below.

## Colors

Two colors plus neutrals. Nothing else.

| Token | Light | Dark | Use |
|---|---|---|---|
| `--accent` | `#0b63c4` | `#4c9aff` | Links, the primary button, focus ring, selected state, the lowest-price row tint. |
| `--accent-ink` | `#ffffff` | `#0f1216` | Text on an accent background. Dark mode uses near-black because white on the lighter dark-mode blue is too faint. |
| `--warn-ink` / `--warn-bg` | `#8a4b00` / `#fff4e0` | `#f0b866` / `#33260e` | Anything that needs attention: forwarding agent needed, stale price, failed crawl, sold out. |
| `--ink` | `#1d2127` | `#e6e9ed` | Body text. |
| `--ink-soft` | `#5d6673` | `#9aa4b2` | Secondary text, counts, column headers. |
| `--line` | `#dde1e6` | `#2a3038` | Borders and row rules. |
| `--bg` | `#f3f4f6` | `#0f1216` | Page background. |
| `--panel` | `#ffffff` | `#171b21` | Panels and tables. |
| `--best` | `#eef5fd` | `#13243a` | Lowest-price row tint (a pale accent). |
| `--quiet-bg` / `--quiet-ink` | `#eef0f3` / `#5d6673` | `#1e242c` / `#9aa4b2` | Neutral tags and image placeholders. |
| `--head` | `#f7f8fa` | `#1c2129` | Panel header rows and table header rows. |

Rules:

- No green "OK" state. Normal is the default and gets no color and no badge.
- Failed states use the amber pair plus a word ("Failed", "Blocked"). There is no red.
- The `--ok-*` tokens still exist so old templates keep working, but they now map to neutral grey. Do not use them in new work.

## Fonts

One pair, both from the system:

- Text: `system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif`
- Code, SKUs, currency codes, CLI text: `ui-monospace, "Cascadia Mono", "SF Mono", Consolas, monospace`

Sizes: 11 (tags only), 12, 13, 14 (body), 16, 20 (page title), 28 (the one big price on a product page). Weights: 400 and 600 only; `b` and `strong` render at 600. Prices and counts use `font-variant-numeric: tabular-nums`.

## Spacing and shape

- Spacing scale (px): 4, 8, 12, 16, 24, 32, 48. Use only these, plus 2 and 6 inside small inline parts (tags, compact list rows).
- Radius: 4px on panels, inputs and buttons. Images in tables: 3px. No pills except the small text tags below.
- No box shadows except on open popovers (the Categories menu).
- Page width: 1280px max. Side gutters 16px.

## Panels

- A panel is a section of the page: header row (14px, 600 weight, `--head` background, bottom border) and a body.
- A panel holds a table or a list. Never put a panel inside a panel, and never wrap single items (one product, one category) in their own box.
- The home page uses a main column and a 320px side column. Below 900px wide they stack.
- Sign-in and first-login pages show only the brand in the top bar (no search, no nav: the visitor is not signed in) and one panel, 400px wide, centred. Errors use `.notice-bad`.

## Tables

- Header row: 12px, 600 weight, `--ink-soft`, normal case (no uppercase), `--head` background.
- Body rows: 13 to 14px text, 8px vertical padding, one 1px rule between rows, no zebra stripes.
- Numbers right-aligned with tabular figures. Prices show the currency once, in the header or as `$` in the cell.
- Row hover: faint `--head` background. A whole row may be a link target, but the title cell holds the real `<a>`.
- Thumbnails in tables: 40px square, `object-fit: contain`, 3px radius, 1px border.
- Image search is the one exception: its match table shows 64px photos, because the photo is what was matched and the user compares it by eye.
- Empty cells show an em dash in `--ink-soft`, not "N/A" or "not listed".
- A row with nothing in it yet (a source with 0 listings) shows its text in `--ink-soft` (`.row-off`). Do not use opacity; it drops contrast below WCAG AA. That is the only dimmed state.

## Forms and buttons

- Inputs: 32px tall (36px for the main search), 1px `--line` border, 4px radius, `--panel` background. Focus: 2px `--accent` outline.
- Primary button: `--accent` background, `--accent-ink` text. One per screen area.
- Secondary button: `--panel` background, `--line` border, `--ink` text.
- Labels above inputs, 12px, 600 weight, `--ink-soft`.
- Touch targets at least 32px on desktop, 44px on narrow screens. Small buttons (`.btn-sm`) are 32px tall too; only their text is smaller.

## Tags

- Small text tags (11px, 600 weight, 2px 6px padding, 3px radius) only for exceptions: "agent needed", "stale", "sold out", "pending review".
- Never show a tag that would be on almost every row. If most rows are "fine", tag the few that are not.

## Words in the UI

- Say what the thing is, not why it is great. "Newest listings", not "Fresh finds".
- Page titles are nouns. Button labels are the action ("Search", "Add watch", "Crawl now").
- Counts come from the data. Never hard-code a number like "17 marketplaces" in a template.

## Do not

- Purple, violet or indigo anywhere. No gradients of any kind.
- Glow blobs, blurred color shapes, glassmorphism, background patterns.
- Cards around everything. Lists of things go in a table or a plain list inside one panel.
- Big marketing hero on a working screen. The first thing on the home page is data.
- Stat tiles that only show a number. Put counts in one plain summary line.
- Emoji or decorative glyphs in the nav, brand, headings or favicon.
- Marketing verbs: "unlock", "supercharge", "seamless", "effortless", "powerful", "discover".
- Always-on "verified", "OK" or "ships directly" badges. Show only the exception.
- Dev notes in the UI: CLI commands, file names, "run X to populate", TODOs. Those go in the README or Admin help.
- Uppercase table headers, letter-spaced labels, or text under 11px.
- New colors, new fonts or new radius values without changing this file first.

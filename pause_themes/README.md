# Paused-page themes

A **page** (pausepages.PAGES) decides the words and the HTTP status. A **theme**
decides the look. Any page works with any theme. Each theme is one file here,
`<id>.html`, listed in `pausepages.THEMES`.

## The contract

A theme starts with `{% extends "base.html" %}` and fills these blocks:

| Block | What goes in it |
|---|---|
| `css` | The theme's CSS (inside the shared `<style>`). |
| `body` | Everything inside `<body>`. Must contain one `<main>` and one `<h1>{{ title }}</h1>`. |
| `scheme` | Optional. `light dark` (default), `dark` or `light`: what `color-scheme` says. |

`base.html` already provides the head (title, favicon, robots, the Moved page's
meta refresh), `--accent`, `--ease`, `--sans`, `--mono`, a `.sr-only` class, the
reduced-motion rule, the "no animation in previews" rule, and the script below.

### Variables

| Name | Meaning |
|---|---|
| `fqdn` | The site's hostname. |
| `page_id` | `paused`, `maintenance`, `coming-soon`, `updating`, `sleeping`, `private`, `moved`, `not-found`, `gone`. Also on `<body class="page-…">`. |
| `status` | HTTP status: 503, 403, 404 or 410. |
| `accent` | The page's accent colour (also `var(--accent)`). |
| `numeral` | `"404"`/`"410"` on those pages, else empty. |
| `title` | Headline. |
| `paragraphs` | List of message paragraphs. |
| `eta` | "Expected back" text, or empty. With a resume time and no custom text it is the time in UTC. |
| `until` | Resume time as an ISO UTC string, or empty. |
| `left` | Time left at render time: `left.d` (int), `left.h`, `left.m`, `left.s` (2-digit strings). |
| `link_url`, `link_text` | One optional button. `arrow` is a ready inline SVG arrow. |
| `forward` | Seconds before the Moved page forwards to `link_url`, or empty. |
| `animate` / `live` | False in the dashboard preview (no motion, no script). |
| `wake` | True on a page shown because the site fell asleep when idle. Render `#soon` (with `{{ soon_text }}` inside) when `until or wake`. |
| `soon_text` | Text for `#soon` before the script runs (the no-script message on a sleeping site), else empty. |

### Hooks the shared script fills (only when `until` or `forward` is set)

| Element | Effect |
|---|---|
| `<time id="until" datetime="{{ until }}">{{ eta }}</time>` | Rewritten to the visitor's local date and time. |
| `<p id="soon" aria-live="polite"></p>` | "That's in about 2 h 15 min." then "Should be back any moment…" |
| any `[data-cd="d|h|m|s"]` | Live days / hours / minutes / seconds (seeded from `left`). Ticks every second when present. |
| `html.is-due` | Added when the time has passed; the page then reloads itself. |
| `<p id="fwd" aria-live="polite">` | The Moved page's "Taking you there in 9 seconds." |
| `#soon` on a `wake` page | "Waking it up…", then the page reloads once the site answers. |

### Rules

- Self-contained: no external fonts, images, scripts or requests. Inline SVG and CSS only.
- Keep each theme under about 25 KB. No `<script>` of its own.
- All text through Jinja variables (autoescaped). Never `|safe` user text.
- Text contrast at least 4.5:1 (3:1 for 24px+). Visible `:focus-visible` on the button.
- Every animation must be decorative; the shared rules stop it in previews and for
  reduced motion, so the page must read fine with no motion at all.
- Readable from 320px wide up. No horizontal scroll.

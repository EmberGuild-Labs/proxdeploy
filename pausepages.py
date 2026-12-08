"""Pause pages: the library of pages a paused site can show.

Pausing a site swaps its nginx config for one that answers every request with
one of these pages. Each page has a fixed HTTP status (so search engines and
the health monitor read it correctly) and default copy, and every visible line
can be replaced per site: headline, message, an "expected back" note, one
link button and a "back at" time (`until`). With a back-at time the page shows
a live countdown in the visitor's own time zone and reloads itself once the
time has passed, and the controller resumes the site at that moment.

render() returns (status, html). The HTML is fully self-contained (inline CSS,
an inline SVG favicon, a few lines of optional inline script, no external
requests), because nginx serves it as a static file while the site's own app
is stopped. All user text is HTML-escaped by Jinja's autoescape; link URLs must
be plain http(s). The script only formats the countdown, reloads, or forwards
to the checked link; every page reads fine without it.
"""

import re
from datetime import datetime, timedelta, timezone
from jinja2 import Environment

# Display order is the order of this dict.
PAGES = {
    "paused": {
        "name": "Paused",
        "about": "The default. The site is switched off for now.",
        "status": 503,
        "accent": "#F59E0B",
        "title": "This site is paused",
        "message": "It's switched off for now. Check back soon.",
    },
    "maintenance": {
        "name": "Maintenance",
        "about": "Planned work. Pair it with an \"expected back\" note.",
        "status": 503,
        "accent": "#3B82F6",
        "title": "Back shortly",
        "message": "We're doing some maintenance and will be back online soon.",
    },
    "coming-soon": {
        "name": "Coming soon",
        "about": "For a site that isn't open yet.",
        "status": 503,
        "accent": "#8B5CF6",
        "title": "Coming soon",
        "message": "This site isn't open yet. Check back soon to see what's here.",
    },
    "updating": {
        "name": "Updating",
        "about": "A short update. With a back-at time it reloads itself when done.",
        "status": 503,
        "accent": "#14B8A6",
        "title": "Updating",
        "message": "We're putting a new version live. It should only take a few minutes.",
    },
    "sleeping": {
        "name": "Sleeping",
        "about": "Off for a season. Set a wake-up time to show a countdown.",
        "status": 503,
        "accent": "#6366F1",
        "title": "This site is asleep",
        "message": "It's resting for a while and will wake up again. Check back later.",
    },
    "private": {
        "name": "Private (403)",
        "about": "Closed to the public. Optionally point people somewhere else.",
        "status": 403,
        "accent": "#64748B",
        "title": "This site is private",
        "message": "It isn't open to the public right now.",
        "link_text": "Go somewhere else",
    },
    "moved": {
        "name": "Moved",
        "about": "Forwards visitors to a new address after 10 seconds. Needs a link.",
        "status": 410,
        "accent": "#0EA5E9",
        "title": "This site has moved",
        "message": "It has a new home. You'll be taken there in a moment.",
        "link_text": "Go to the new address",
        "needs_link": True,
        "forward": 10,
    },
    "not-found": {
        "name": "Not found (404)",
        "about": "Act as if nothing is here.",
        "status": 404,
        "accent": "#737373",
        "numeral": "404",
        "title": "Nothing here",
        "message": "There's no page at this address. It may have moved, or the link may be wrong.",
    },
    "gone": {
        "name": "Gone (410)",
        "about": "Closed for good, optionally with a link to where it went.",
        "status": 410,
        "accent": "#A3A3A3",
        "numeral": "410",
        "title": "This site has closed",
        "message": "It's been taken down for good. Thanks for stopping by.",
        "link_text": "Go to the new site",
    },
}
DEFAULT_PAGE = "paused"

LIMITS = {"title": 90, "message": 600, "eta": 60, "link_text": 40, "link_url": 300}
OPTION_KEYS = ("page", "title", "message", "eta", "link_url", "link_text", "until")
MAX_UNTIL_DAYS = 366

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_URL = re.compile(r"^https?://[^\s\"'<>\\`{}|^]+$", re.I)


def catalog():
    """The library, for the dashboard and CLI."""
    return [
        {"id": pid, "name": p["name"], "about": p["about"], "status": p["status"],
         "title": p["title"], "message": p["message"], "link_text": p.get("link_text", ""),
         "needs_link": bool(p.get("needs_link"))}
        for pid, p in PAGES.items()
    ]


def clean_options(data):
    """Validate the page options in a request body.

    Returns (options, error). Only keys that were given (and non-empty) are
    kept, so stored options stay minimal and defaults can still change later.
    """
    data = data or {}
    opts = {}
    page = (data.get("page") or DEFAULT_PAGE).strip().lower()
    if page not in PAGES:
        return None, f"Unknown page '{page}'. Choose one of: {', '.join(PAGES)}."
    opts["page"] = page
    for key in ("title", "message", "eta", "link_text", "link_url"):
        value = data.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            return None, f"{key} must be text."
        value = _CONTROL.sub("", value.replace("\r\n", "\n")).strip()
        if key != "message":
            value = " ".join(value.split())   # single line
        if not value:
            continue
        if len(value) > LIMITS[key]:
            return None, f"{key.replace('_', ' ').capitalize()} is too long (max {LIMITS[key]} characters)."
        opts[key] = value
    if "link_url" in opts:
        url = opts["link_url"]
        if not re.match(r"^https?://", url, re.I):
            if re.match(r"^[a-z][a-z0-9+.\-]*:", url, re.I):   # javascript:, data:, mailto: ...
                return None, "The link must be a plain http(s) address."
            url = "https://" + url
        if not _URL.match(url):
            return None, "The link must be a plain http(s) address."
        opts["link_url"] = url
    elif "link_text" in opts:
        return None, "Link text needs a link address too."
    if PAGES[page].get("needs_link") and "link_url" not in opts:
        return None, f"The {PAGES[page]['name']} page needs a link address."
    until = data.get("until")
    if until not in (None, ""):
        when, uerr = parse_until(until)
        if uerr:
            return None, uerr
        opts["until"] = when
    return opts, None


def parse_until(value, now=None):
    """A back-at time as an ISO 8601 string with a time zone (the CLI and the
    dashboard both send one). Returns ("YYYY-MM-DDTHH:MM:SSZ" in UTC, error)."""
    if not isinstance(value, str):
        return None, "The back-at time must be text."
    try:
        when = datetime.fromisoformat(value.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None, "The back-at time isn't a date and time I can read."
    if when.tzinfo is None:
        return None, "The back-at time needs a time zone."
    now = now or datetime.now(timezone.utc)
    when = when.astimezone(timezone.utc).replace(microsecond=0)
    if when <= now + timedelta(seconds=30):
        return None, "The back-at time has to be in the future."
    if when > now + timedelta(days=MAX_UNTIL_DAYS):
        return None, f"The back-at time can be at most {MAX_UNTIL_DAYS} days away."
    return when.strftime("%Y-%m-%dT%H:%M:%SZ"), None


def until_of(opts):
    """The back-at time of a paused site as an aware datetime, or None."""
    raw = (opts or {}).get("until")
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _until_label(when):
    """Fallback text for visitors without script, in UTC (the page can't know
    their zone). The script swaps in their local time."""
    return when.strftime("%a %-d %b, %H:%M UTC")


def has_page_options(data):
    """True if a request carries any page choice at all."""
    return any((data or {}).get(k) not in (None, "") for k in OPTION_KEYS)


def render(opts, fqdn, preview=False):
    """Render a page from cleaned options. Returns (status, html).

    preview=True is for the dashboard's live preview, which re-renders on
    every keystroke: no entrance fade, no reloading and no forwarding."""
    opts = opts or {}
    page = PAGES.get(opts.get("page"), PAGES[DEFAULT_PAGE])
    message = opts.get("message") or page["message"]
    until = until_of(opts)
    ctx = {
        "fqdn": fqdn,
        "accent": page["accent"],
        "numeral": page.get("numeral"),
        "title": opts.get("title") or page["title"],
        "paragraphs": [p.strip() for p in re.split(r"\n\s*\n", message) if p.strip()],
        "eta": opts.get("eta") or (_until_label(until) if until else None),
        "eta_given": bool(opts.get("eta")),
        "until": opts.get("until") if until else None,
        "link_url": opts.get("link_url"),
        "link_text": opts.get("link_text") or page.get("link_text") or "Continue",
        "forward": page.get("forward") if opts.get("link_url") else None,
        "animate": not preview,
        "live": not preview,
    }
    return page["status"], _TEMPLATE.render(**ctx)


def status_of(opts):
    """The HTTP status a site paused with these options answers with."""
    return PAGES.get((opts or {}).get("page"), PAGES[DEFAULT_PAGE])["status"]


# ── The page ─────────────────────────────────────────────────────────────────
# Visual system: one sans stack (Geist when installed, else the system UI font)
# plus a mono stack for the host label; sizes from the Tailwind scale
# (14/20, 18/28, 36/40, 48/48, 72/72, 96/96); spacing from 4/8/12/16/24/32/48;
# flat backgrounds (#FAFAFA light, #000000 dark); gradient only on headline text.
_TEMPLATE = Environment(autoescape=True, trim_blocks=True, lstrip_blocks=True).from_string("""\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="robots" content="noindex">
<title>{{ title }} · {{ fqdn }}</title>
{% if forward and live %}
<meta http-equiv="refresh" content="{{ forward }};url={{ link_url }}">
{% endif %}
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'%3E%3Ccircle cx='8' cy='8' r='6' fill='{{ accent | replace('#', '%23') }}'/%3E%3C/svg%3E">
<style>
:root {
  --bg: #FAFAFA; --fg: #0A0A0A; --mute: #5C5C5C; --line: #E5E5E5;
  --head-from: #000000; --head-to: #666666;
  --accent: {{ accent }};
  --ease: cubic-bezier(0.32, 0.72, 0, 1);
  --sans: "Geist", "Manrope", ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif;
  --mono: "Geist Mono", ui-monospace, "SF Mono", SFMono-Regular, Menlo, Consolas, monospace;
}
@media (prefers-color-scheme: dark) {
  :root { --bg: #000000; --fg: #F5F5F5; --mute: #9B9B9B; --line: #272727;
          --head-from: #FFFFFF; --head-to: #9B9B9B; }
}
* { box-sizing: border-box; }
html, body { height: 100%; }
body {
  margin: 0; display: grid; place-items: center; padding: 48px 24px;
  background: var(--bg); color: var(--fg);
  font: 400 18px/28px var(--sans);
  -webkit-font-smoothing: antialiased;
}
main { width: 100%; max-width: 680px; animation: rise 800ms var(--ease) both; }
.host {
  display: inline-flex; align-items: center; gap: 8px; margin: 0 0 32px;
  font: 400 14px/20px var(--mono); color: var(--mute);
  overflow-wrap: anywhere;
}
.dot {
  width: 8px; height: 8px; flex: none; border-radius: 9999px; background: var(--accent);
  box-shadow: 0 0 0 4px color-mix(in srgb, var(--accent) 22%, transparent);
}
.numeral, h1 {
  background: linear-gradient(90deg, var(--head-from), var(--head-to));
  -webkit-background-clip: text; background-clip: text; color: transparent;
}
.numeral {
  margin: 0 0 16px; font: 600 72px/72px var(--mono); letter-spacing: -0.04em;
}
h1 {
  margin: 0 0 16px; font-weight: 600; font-size: 36px; line-height: 40px;
  letter-spacing: -0.02em; text-wrap: balance; overflow-wrap: anywhere;
}
.msg { margin: 0; color: var(--mute); text-wrap: pretty; max-width: 36em; overflow-wrap: anywhere; }
.msg + .msg { margin-top: 16px; }
.eta {
  display: inline-flex; gap: 8px; align-items: baseline; margin: 24px 0 0;
  padding: 4px 12px; border: 1px solid var(--line); border-radius: 9999px;
  font-size: 14px; line-height: 20px;
}
.eta span { color: var(--mute); }
.eta time { font-variant-numeric: tabular-nums; }
.soon { margin: 8px 0 0; font-size: 14px; line-height: 20px; color: var(--mute); font-variant-numeric: tabular-nums; }
.soon:empty { display: none; }
.actions { margin: 32px 0 0; }
.btn {
  display: inline-flex; align-items: center; gap: 8px;
  padding: 8px 12px; border-radius: 8px;
  background: var(--fg); color: var(--bg); text-decoration: none;
  font: 600 16px/24px var(--sans);
  transition: transform 300ms var(--ease), opacity 300ms var(--ease);
}
.btn:hover { transform: translateY(-1px); opacity: 0.88; }
.btn:active { transform: scale(0.98); }
.btn:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.btn svg { width: 16px; height: 16px; }
@media (min-width: 640px) {
  h1 { font-size: 48px; line-height: 48px; }
  .numeral { font-size: 96px; line-height: 96px; }
}
@keyframes rise { from { opacity: 0; transform: translateY(16px); filter: blur(8px); } }
@media (prefers-reduced-motion: reduce) { main { animation: none; } .btn { transition: none; } }
{% if not animate %}
main { animation: none; }
{% endif %}
</style>
</head>
<body>
<main>
  <p class="host"><span class="dot" aria-hidden="true"></span>{{ fqdn }}</p>
{% if numeral %}
  <p class="numeral" aria-hidden="true">{{ numeral }}</p>
{% endif %}
  <h1>{{ title }}</h1>
{% for p in paragraphs %}
  <p class="msg">{{ p }}</p>
{% endfor %}
{% if eta %}
  <p class="eta"><span>Expected back</span>{% if until %}<time id="until" datetime="{{ until }}">{{ eta }}</time>{% else %}{{ eta }}{% endif %}</p>
{% endif %}
{% if until %}
  <p class="soon" id="soon" aria-live="polite"></p>
{% endif %}
{% if forward %}
  <p class="soon" id="fwd" aria-live="polite">Taking you there in {{ forward }} seconds.</p>
{% endif %}
{% if link_url %}
  <p class="actions"><a class="btn" href="{{ link_url }}" rel="noopener">{{ link_text }}<svg viewBox="0 0 256 256" aria-hidden="true"><path fill="currentColor" d="M221.66 133.66l-72 72a8 8 0 0 1-11.32-11.32L196.69 136H40a8 8 0 0 1 0-16h156.69l-58.35-58.34a8 8 0 0 1 11.32-11.32l72 72a8 8 0 0 1 0 11.32Z"/></svg></a></p>
{% endif %}
</main>
{% if live and (until or forward) %}
<script>
(function () {
{% if until %}
  var t = document.getElementById("until"), soon = document.getElementById("soon");
  var end = Date.parse(t.getAttribute("datetime")), tries = 0, timer;
{% if not eta_given %}
  try {
    t.textContent = new Intl.DateTimeFormat(undefined, {weekday: "short", day: "numeric", month: "short",
      hour: "numeric", minute: "2-digit"}).format(new Date(end));
  } catch (e) {}
{% endif %}
  function left(ms) {
    var m = Math.ceil(ms / 60000), d = Math.floor(m / 1440), h = Math.floor(m % 1440 / 60), r = m % 60;
    if (d) return d + (d === 1 ? " day" : " days") + (h ? " " + h + " h" : "");
    if (h) return h + " h" + (r ? " " + r + " min" : "");
    return m + " min";
  }
  function tick() {
    var ms = end - Date.now();
    if (ms > 0) { soon.textContent = "That's in about " + left(ms) + "."; return; }
    clearInterval(timer);
    soon.textContent = "Should be back any moment. This page will reload by itself.";
    if (tries++ < 20) setTimeout(function () { location.reload(); }, 15000 + Math.random() * 15000);
  }
  timer = setInterval(tick, 30000); tick();
{% endif %}
{% if forward %}
  var f = document.getElementById("fwd"), n = {{ forward }};
  var go = setInterval(function () {
    n -= 1;
    if (n <= 0) { clearInterval(go); f.textContent = "Taking you there now."; location.href = {{ link_url | tojson }}; return; }
    f.textContent = "Taking you there in " + n + (n === 1 ? " second." : " seconds.");
  }, 1000);
{% endif %}
})();
</script>
{% endif %}
</body>
</html>
""")

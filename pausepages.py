"""Pause pages: the library of pages a paused site can show.

Pausing a site swaps its nginx config for one that answers every request with
one of these pages. Each page has a fixed HTTP status (so search engines and
the health monitor read it correctly) and default copy, and every visible line
can be replaced per site: headline, message, an "expected back" note, one
link button and a "back at" time (`until`). With a back-at time the page shows
a live countdown in the visitor's own time zone and reloads itself once the
time has passed, and the controller resumes the site at that moment.

The look is a separate choice (`theme`, see THEMES and pause_themes/).

render() returns (status, html). The HTML is fully self-contained (inline CSS,
an inline SVG favicon, a few lines of optional inline script, no external
requests), because nginx serves it as a static file while the site's own app
is stopped. All user text is HTML-escaped by Jinja's autoescape; link URLs must
be plain http(s). The script only formats the countdown, reloads, or forwards
to the checked link; every page reads fine without it.
"""

import re
from datetime import datetime, timedelta, timezone
import os
from jinja2 import Environment, FileSystemLoader
from markupsafe import Markup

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
    # Not offered in the library: shown automatically when a site falls asleep
    # after no visits (see app.py idle sleep), with the wake script.
    "waking": {
        "name": "Asleep (wakes on visit)",
        "about": "Shown while a site is asleep. Opening it wakes it, and the page opens the site once it's ready.",
        "status": 503,
        "accent": "#6366F1",
        "title": "Getting things ready for you",
        "message": "This site was asleep to save power. It's starting up now and opens by itself in a few seconds.",
        "hidden": True,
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

# Looks, independent of the page (which decides the words and HTTP status).
# Each is pause_themes/<id>.html extending base.html. Display order = this order.
THEMES = {
    "classic":   {"name": "Classic",   "about": "The standard look. Light and dark."},
    "terminal":  {"name": "Terminal",  "about": "A shell session with a blinking cursor. Dark."},
    "night-sky": {"name": "Night sky", "about": "Stars, a moon, the odd shooting star. Dark."},
    "standby":   {"name": "Stand by",  "about": "A retro TV test card. Good for updates and maintenance."},
    "countdown": {"name": "Countdown", "about": "Big flip-clock digits. Best with a resume time."},
    "blueprint": {"name": "Blueprint", "about": "A technical drawing on a blue grid, stamped."},
    "glitch":    {"name": "Glitch",    "about": "A broken signal that settles. Good for 404 and 410."},
}
DEFAULT_THEME = "classic"
_ENV = Environment(loader=FileSystemLoader(os.path.join(os.path.dirname(os.path.abspath(__file__)), "pause_themes")),
                   autoescape=True, trim_blocks=True, lstrip_blocks=True)
_ARROW = Markup('<svg viewBox="0 0 256 256" aria-hidden="true"><path fill="currentColor" d="M221.66 133.66l-72 72a8 8 0 0 1-11.32-11.32L196.69 136H40a8 8 0 0 1 0-16h156.69l-58.35-58.34a8 8 0 0 1 11.32-11.32l72 72a8 8 0 0 1 0 11.32Z"/></svg>')

LIMITS = {"title": 90, "message": 600, "eta": 60, "link_text": 40, "link_url": 300}
OPTION_KEYS = ("page", "theme", "title", "message", "eta", "link_url", "link_text", "until")
MAX_UNTIL_DAYS = 366

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_URL = re.compile(r"^https?://[^\s\"'<>\\`{}|^]+$", re.I)


def themes():
    """The looks, for the dashboard and CLI."""
    return [{"id": tid, **t} for tid, t in THEMES.items()]


def catalog():
    """The library, for the dashboard and CLI."""
    return [
        {"id": pid, "name": p["name"], "about": p["about"], "status": p["status"],
         "title": p["title"], "message": p["message"], "link_text": p.get("link_text", ""),
         "needs_link": bool(p.get("needs_link"))}
        for pid, p in PAGES.items() if not p.get("hidden")
    ]


def clean_options(data, allow_hidden=False):
    """Validate the page options in a request body. allow_hidden: accept the
    pages ProxDeploy uses itself (the idle-sleep page), never from a request.

    Returns (options, error). Only keys that were given (and non-empty) are
    kept, so stored options stay minimal and defaults can still change later.
    """
    data = data or {}
    opts = {}
    page = (data.get("page") or DEFAULT_PAGE).strip().lower()
    if page not in PAGES or (PAGES[page].get("hidden") and not allow_hidden):
        return None, f"Unknown page '{page}'. Choose one of: {', '.join(p for p in PAGES if not PAGES[p].get('hidden'))}."
    opts["page"] = page
    theme = (data.get("theme") or DEFAULT_THEME)
    theme = theme.strip().lower() if isinstance(theme, str) else ""
    if theme not in THEMES:
        return None, f"Unknown theme '{theme}'. Choose one of: {', '.join(THEMES)}."
    if theme != DEFAULT_THEME:
        opts["theme"] = theme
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


def render(opts, fqdn, preview=False, wake_url=None):
    """Render a page from cleaned options. Returns (status, html).

    preview=True is for the dashboard's live preview, which re-renders on
    every keystroke: no entrance fade, no reloading and no forwarding.
    wake_url: for a site asleep after no visits, where the page asks
    ProxDeploy to start it again."""
    opts = opts or {}
    page = PAGES.get(opts.get("page"), PAGES[DEFAULT_PAGE])
    message = opts.get("message") or page["message"]
    until = until_of(opts)
    theme = opts.get("theme") if opts.get("theme") in THEMES else DEFAULT_THEME
    secs = max(0, int((until - datetime.now(timezone.utc)).total_seconds())) if until else 0
    ctx = {
        "page_id": opts.get("page") if opts.get("page") in PAGES else DEFAULT_PAGE,
        "theme": theme,
        "status": page["status"],
        "arrow": _ARROW,
        # Time left at render time, so pages without script (and the preview)
        # still show sensible numbers. The script keeps them current.
        "left": {"d": secs // 86400, "h": f"{secs % 86400 // 3600:02d}",
                 "m": f"{secs % 3600 // 60:02d}", "s": f"{secs % 60:02d}"},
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
        "wake": bool(wake_url),
        "wake_url": wake_url,
        "soon_text": ("If it doesn't open, turn on JavaScript and reload the page."
                      if wake_url else ""),
    }
    return page["status"], _ENV.get_template(f"{theme}.html").render(**ctx)


def status_of(opts):
    """The HTTP status a site paused with these options answers with."""
    return PAGES.get((opts or {}).get("page"), PAGES[DEFAULT_PAGE])["status"]

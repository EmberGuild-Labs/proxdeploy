import os
import re
import json
import secrets
import subprocess
import threading
import time
import requests
import bcrypt
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
from flask import Flask, render_template, request, jsonify, session, redirect, url_for
from functools import wraps
from werkzeug.middleware.proxy_fix import ProxyFix

import ratelimit
import monitor
import pausepages
import cfcache

app = Flask(__name__)
# Prefix-aware: when nginx mounts the dashboard under a path such as /deploy/
# it sends X-Forwarded-Prefix, and url_for/redirects pick it up automatically.
app.wsgi_app = ProxyFix(app.wsgi_app, x_prefix=1, x_proto=1)
# No fallback constant: a well-known default key would let anyone forge a
# logged-in session cookie. Without SECRET_KEY, sessions just don't survive a
# restart. setup.sh always writes one.
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)

# ── Config ────────────────────────────────────────────────────────────────────
CONFIG_FILE  = "config.json"
SERVICES_DIR = "services"
LOG_DIR      = "logs"
WWW_ROOT     = "/var/www"
NGINX_SITES  = "/etc/nginx/sites-available"
NGINX_ENABLED = "/etc/nginx/sites-enabled"
# Where paused sites' pages live. nginx (www-data) must be able to read it and
# this app must be able to write it: setup.sh creates it owned by the app user.
PAUSE_DIR    = os.environ.get("PAUSE_PAGES_DIR", "/var/www/_proxdeploy-paused")

# ProxDeploy's own directory — .env lives beside app.py and is rewritten in
# place when a domain is added, so the path has to be absolute (systemd sets
# WorkingDirectory, but a stray `cd` in a subprocess must not matter).
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(BASE_DIR, ".env")

# Cloudflare Tunnel ingress. Connecting a domain means routing two hostnames
# here (the apex and the wildcard). The file is root-owned, so the write goes
# through a small root helper rather than giving the app blanket sudo.
TUNNEL_CONFIG  = os.environ.get("CF_TUNNEL_CONFIG", "/etc/cloudflared/config.yml")
INGRESS_HELPER = "/usr/local/bin/proxdeploy-ingress"

# ── Domains ───────────────────────────────────────────────────────────────────
# Multi-domain support. DOMAIN stays the *default* — every service deployed
# before multi-domain support has no "domain" field and is assumed to be on it.
DOMAIN = os.environ.get("DOMAIN", "example.com")

CF_API_TOKEN = os.environ.get("CF_API_TOKEN", "YOUR_CLOUDFLARE_API_TOKEN")
CF_ZONE_ID   = os.environ.get("CF_ZONE_ID",   "YOUR_CLOUDFLARE_ZONE_ID")
CF_API_BASE  = "https://api.cloudflare.com/client/v4"

# Tunnel UUID — needed only for apex records (an apex CNAME can't point at
# itself, so it goes straight to <uuid>.cfargotunnel.com). Subdomains keep
# CNAME-ing to their apex, which is the arrangement already proven in prod.
CF_TUNNEL_ID = os.environ.get("CF_TUNNEL_ID", "")

def _parse_domains():
    """DOMAINS="example.com:zoneid,example.org:zoneid" → {domain: zone_id}.

    Deliberately not JSON: this is read by systemd's EnvironmentFile=, which
    does not handle quoting reliably. Falls back to the single-domain
    DOMAIN/CF_ZONE_ID pair so an un-migrated .env keeps working."""
    raw = os.environ.get("DOMAINS", "").strip()
    out = {}
    for pair in raw.split(","):
        pair = pair.strip()
        if not pair or ":" not in pair:
            continue
        name, _, zone = pair.partition(":")
        name, zone = name.strip().lower(), zone.strip()
        if name and zone:
            out[name] = zone
    out.setdefault(DOMAIN, CF_ZONE_ID)
    return out

DOMAINS = _parse_domains()

def zone_for(domain):
    return DOMAINS.get((domain or "").lower())

def valid_domain(domain):
    return (domain or "").lower() in DOMAINS

# A domain can live in a different Cloudflare ACCOUNT from the rest of the
# fleet. That needs two things no account-wide setting can supply:
#
#   DOMAIN_<DOMAIN>_TOKEN    an API token for that other account
#   DOMAIN_<DOMAIN>_TUNNEL   a tunnel created in that other account
#
# The tunnel is not optional there. A <uuid>.cfargotunnel.com CNAME only routes
# when the tunnel and the zone belong to the same account, so a cross-account
# domain cannot use the controller's tunnel or any node's — it needs one of its
# own, and that tunnel wins over the node's for every hostname on the domain.
#
# e.g. example.net -> DOMAIN_EXAMPLE_NET_TOKEN / DOMAIN_EXAMPLE_NET_TUNNEL
#
# Both are optional and both fall back to the account-wide value, so a domain
# that sets neither behaves exactly as it did before any of this existed.
def _domain_env(domain):
    return (domain or "").strip().lower().replace(".", "_").replace("-", "_").upper()

def domain_token(domain):
    key = _domain_env(domain)
    return (os.environ.get(f"DOMAIN_{key}_TOKEN", "").strip() if key else "") or CF_API_TOKEN

def domain_tunnel(domain):
    key = _domain_env(domain)
    return os.environ.get(f"DOMAIN_{key}_TUNNEL", "").strip() if key else ""

def make_fqdn(subdomain, domain):
    """'' or '@' means the apex (the bare domain itself)."""
    sub = (subdomain or "").strip().strip(".").lower()
    if sub in ("", "@"):
        return domain
    return f"{sub}.{domain}"

def service_key(subdomain, domain):
    """The config.json key / nginx filename for a site.

    Sites on the default domain keep their bare name so nothing existing has
    to be migrated; everything else is keyed by full FQDN, which also means a
    name can never collide across two domains."""
    if (domain or "").lower() == DOMAIN:
        # The default domain's own landing page has no subdomain, and an empty
        # key can't be looked up by any later route — key it by hostname.
        return (subdomain or "").strip().strip(".").lower() or DOMAIN
    return make_fqdn(subdomain, domain)

def svc_domain(svc):
    return (svc or {}).get("domain") or DOMAIN

def svc_fqdn(key, svc=None):
    """Full hostname for a service. Legacy records have neither field, so fall
    back to the pre-multi-domain assumption: <key>.<default domain>."""
    svc = svc or {}
    if svc.get("fqdn"):
        return svc["fqdn"]
    return make_fqdn(svc.get("subdomain", key), svc_domain(svc))

# ── Nodes ─────────────────────────────────────────────────────────────────────
# ProxDeploy runs on one machine (the controller) but can place a site on any
# machine listed here. The controller keeps the things there can only be one
# of — config.json, Cloudflare DNS, the domain list, the dashboard. A worker
# node runs the ProxDeploy agent and owns the per-machine things: the cloned repo,
# the nginx vhost, the site's systemd unit.
#
# "local" always exists and means this machine. Each *remote* node is named in
# NODES and needs three more variables:
#
#   NODES=worker1
#   NODE_WORKER1_URL=http://worker1.local:2097
#   NODE_WORKER1_KEY=<that agent's AGENT_API_KEY>
#   NODE_WORKER1_TUNNEL=<that node's own cloudflared tunnel UUID>
#
# The worker agent is not part of this release yet, so leave NODES empty and
# everything deploys to this machine.
#
# The tunnel UUID is what makes a remote node reachable from the internet. A
# site on the controller CNAMEs to its apex, which resolves to the controller's
# tunnel; a site on a worker has to point at *that worker's* tunnel instead, or
# the request lands on the controller where the site does not exist.
LOCAL_NODE   = "local"
NODE_NAME_RE = re.compile(r'^[a-z0-9][a-z0-9\-]*$')

def _parse_nodes():
    """NODES="worker1,worker2" plus NODE_<NAME>_{URL,KEY,TUNNEL} → {name: info}.

    A node with no URL is skipped rather than half-registered — a node the
    controller cannot reach is worse than one it does not know about, because
    the dashboard would offer it as a deploy target."""
    # LABEL / DASHBOARD are cosmetic: what the UI calls the machine ("Pi 2")
    # and where its own management page is mounted ("/worker1/").
    nodes = {LOCAL_NODE: {"name": LOCAL_NODE, "url": None, "key": None,
                          "tunnel_id": CF_TUNNEL_ID, "local": True,
                          "label": os.environ.get("LOCAL_LABEL", "").strip() or "This Pi",
                          "dashboard": os.environ.get("LOCAL_DASHBOARD", "").strip() or None}}
    for raw in os.environ.get("NODES", "").split(","):
        name = raw.strip().lower()
        if not name or name == LOCAL_NODE or not NODE_NAME_RE.match(name):
            continue
        env = name.upper().replace("-", "_")
        url = os.environ.get(f"NODE_{env}_URL", "").strip().rstrip("/")
        if not url:
            continue
        nodes[name] = {
            "name": name,
            "url": url,
            "key": os.environ.get(f"NODE_{env}_KEY", "").strip(),
            "tunnel_id": os.environ.get(f"NODE_{env}_TUNNEL", "").strip(),
            "local": False,
            "label": os.environ.get(f"NODE_{env}_LABEL", "").strip() or name,
            "dashboard": os.environ.get(f"NODE_{env}_DASHBOARD", "").strip() or None,
        }
    return nodes

NODES = _parse_nodes()

def valid_node(node):
    return (node or LOCAL_NODE).lower() in NODES

def svc_node(svc):
    """Which machine hosts this site. Every record written before nodes
    existed has no "node" field and is, correctly, local."""
    return ((svc or {}).get("node") or LOCAL_NODE).lower()

def is_remote(node):
    return node != LOCAL_NODE and node in NODES

def node_tunnel_id(node):
    """The tunnel a site on this node must be pointed at."""
    return NODES.get(node, {}).get("tunnel_id") or CF_TUNNEL_ID

API_KEY = os.environ.get("API_KEY", "")

# GitHub Personal Access Token — set in .env to deploy/update private repos.
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")

# Sites allowed to appear on the unauthenticated /api/public/status feed.
# Empty (the default) disables that endpoint entirely — the full service list
# is not public information, so this is opt-in per site rather than opt-out.
PUBLIC_STATUS = {
    s.strip().lower()
    for s in os.environ.get("PUBLIC_STATUS", "").split(",")
    if s.strip()
}

# Subdomains may be nested (api.site) — dots allowed between labels
SUBDOMAIN_RE = re.compile(r'^[a-z0-9\-]+(\.[a-z0-9\-]+)*$')
EXT_PATH_RE  = re.compile(r'^[a-z0-9\-]+$')
# A registrable domain (two labels or more) and a Cloudflare zone ID.
DOMAIN_RE    = re.compile(r'^(?!-)[a-z0-9\-]{1,63}(?<!-)(\.(?!-)[a-z0-9\-]{1,63}(?<!-))+$')
ZONE_ID_RE   = re.compile(r'^[0-9a-f]{32}$')
UNIT_RE      = re.compile(r'^[A-Za-z0-9@_.\-]+$')

# All reads/writes of config.json go through this lock so background deploy /
# update threads can't clobber each other's changes (previously each thread
# held a stale full copy of the config and saved it wholesale — services
# could vanish or get stuck).
config_lock = threading.RLock()

# ── Helpers ───────────────────────────────────────────────────────────────────
def load_config():
    with config_lock:
        if not os.path.exists(CONFIG_FILE):
            return {"password_hash": None, "services": {}}
        with open(CONFIG_FILE) as f:
            return json.load(f)

def save_config(cfg):
    # Atomic write: never leave a half-written config.json if we crash mid-save
    with config_lock:
        tmp = CONFIG_FILE + ".tmp"
        # Owner-only: config.json holds the dashboard's bcrypt password hash.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)   # O_CREAT's mode is ignored if tmp already existed
        with os.fdopen(fd, "w") as f:
            json.dump(cfg, f, indent=2)
        os.replace(tmp, CONFIG_FILE)

def update_service(subdomain, **fields):
    """Reload config, apply changes to one service, save. Thread-safe."""
    with config_lock:
        cfg = load_config()
        svc = cfg.get("services", {}).get(subdomain)
        if svc is None:
            return None
        svc.update(fields)
        save_config(cfg)
        return svc

def log(name, line, level="INFO"):
    os.makedirs(LOG_DIR, exist_ok=True)
    if GITHUB_TOKEN:
        # Git errors can echo the tokenised URL — never let the token hit a log file
        line = line.replace(GITHUB_TOKEN, "***")
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    entry = f"[{ts}] [{level}] {line}\n"
    with open(f"{LOG_DIR}/{name}.log", "a") as f:
        f.write(entry)

def read_log(name):
    path = f"{LOG_DIR}/{name}.log"
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return f.readlines()[-200:]  # last 200 lines

def run_cmd(cmd, cwd=None, name=None):
    """Run a shell command, log output, return (success, output)."""
    try:
        result = subprocess.run(
            cmd, shell=True, capture_output=True, text=True, cwd=cwd, timeout=120
        )
        out = result.stdout + result.stderr
        if name:
            level = "INFO" if result.returncode == 0 else "ERROR"
            for line in out.splitlines():
                log(name, line, level)
        return result.returncode == 0, out
    except subprocess.TimeoutExpired:
        if name:
            log(name, "Command timed out", "ERROR")
        return False, "Command timed out"

def git_cmd(args):
    """Build a sudo git command. If GITHUB_TOKEN is set, transparently
    authenticate any https://github.com/ URL (works for clone AND pull,
    without ever storing the token in the repo's .git/config).

    safe.directory=* because every clone is chowned to www-data but pulled
    by root via sudo — git calls that "dubious ownership" and refuses to pull
    unless root's gitconfig happens to whitelist the path. Passing it on the
    command line (a protected scope) makes updates independent of that."""
    base = "sudo git -c safe.directory=*"
    if GITHUB_TOKEN:
        rewrite = (f"-c url.https://x-access-token:{GITHUB_TOKEN}@github.com/"
                   f".insteadOf=https://github.com/")
        return f"{base} {rewrite} {args}"
    return f"{base} {args}"

def parse_port(raw):
    """Returns (ok, port_or_None_or_error). Empty means a static site."""
    if raw in (None, ""):
        return True, None
    try:
        port = int(str(raw).strip())
    except ValueError:
        return False, "Port must be a number."
    if not 1 <= port <= 65535:
        return False, "Port must be between 1 and 65535."
    return True, port

def remote_only_error(svc, action):
    """Extensions, conversions and renames rewrite nginx and files on *this*
    machine, so they can't be applied to a site that lives on a worker node —
    doing so used to write a vhost for it on the controller, where the site
    doesn't exist. Returns an error response, or None if the site is local."""
    node = svc_node(svc)
    if is_remote(node):
        return jsonify({"ok": False, "error":
            f"{action} isn't supported for sites on node '{node}' yet — only on the controller."})
    return None


# ── Talking to a worker node ──────────────────────────────────────────────────
def node_api(node, method, path, payload=None, timeout=30):
    """Call a worker node's agent. Returns (ok, data_or_error_string).

    Every failure mode here is a *soft* one for the caller to report: a node
    being down must never raise out of a background deploy thread, because
    that would leave the site wedged in "deploying" with nothing in the log."""
    info = NODES.get(node)
    if not info or info.get("local"):
        return False, f"'{node}' is not a remote node."
    if not info.get("key"):
        return False, f"No API key configured for node '{node}' — set NODE_{node.upper()}_KEY."
    try:
        r = requests.request(method, f"{info['url']}{path}",
                             headers={"X-API-Key": info["key"]},
                             json=payload, timeout=timeout)
    except requests.RequestException as e:
        return False, f"Node '{node}' unreachable: {e}"
    if r.status_code == 401:
        return False, f"Node '{node}' rejected the API key."
    try:
        data = r.json()
    except ValueError:
        return False, f"Node '{node}' returned a non-JSON response (HTTP {r.status_code})."
    if isinstance(data, dict) and data.get("ok") is False:
        return False, data.get("error", "Unknown error from node.")
    if method == "POST" and path in CONTENT_CHANGING and isinstance(payload, dict):
        purge_site_cache(payload.get("key") or "")
    return True, data

def mirror_log(name, line):
    """Append a node's log line verbatim.

    It already carries its own timestamp, level and [node] tag, so passing it
    through log() would stamp it twice. Writing it raw also keeps the [ERROR]
    and [WARN] markers intact, which is what the Logs panel filters on."""
    os.makedirs(LOG_DIR, exist_ok=True)
    with open(f"{LOG_DIR}/{name}.log", "a") as f:
        f.write(line if line.endswith("\n") else line + "\n")

def await_node(key, node, timeout=900, interval=5):
    """Follow a node's background deploy/update until it settles.

    The agent's HTTP reply only means "accepted" — it clones in a thread of its
    own, exactly as the controller does locally. So poll its log and its
    service record, copying progress across so the dashboard shows the real
    thing rather than a spinner. Returns True if the site ended up healthy."""
    seen = 0
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(interval)
        ok, data = node_api(node, "GET", f"/agent/logs/{key}")
        if ok:
            lines = data.get("all", [])
            for line in lines[seen:]:
                mirror_log(key, line)
            seen = len(lines)
        ok, svcs = node_api(node, "GET", "/agent/services")
        if not ok:
            continue
        status = (svcs.get(key) or {}).get("status")
        if status in ("online", "error", "paused"):
            update_service(key, status=status)
            return status != "error"
    log(key, f"Timed out waiting for node '{node}' to finish.", "ERROR")
    update_service(key, status="error")
    return False

def valid_subdomain(sub):
    return bool(sub) and bool(SUBDOMAIN_RE.match(sub))

def valid_site_name(sub):
    """Like valid_subdomain, but '' / '@' are allowed — they mean the apex."""
    sub = (sub or "").strip().strip(".").lower()
    return sub in ("", "@") or bool(SUBDOMAIN_RE.match(sub))

def valid_ext_path(p):
    return bool(p) and bool(EXT_PATH_RE.match(p))

def valid_unit(unit):
    return bool(unit) and bool(UNIT_RE.match(unit))

def get_service_or_error(data):
    """Common lookup for POST routes: returns (subdomain, svc, error_response)."""
    subdomain = (data.get("subdomain") or "").strip().lower()
    if not valid_subdomain(subdomain):
        return None, None, jsonify({"ok": False, "error": "Invalid subdomain."})
    svc = load_config().get("services", {}).get(subdomain)
    if not svc:
        return None, None, jsonify({"ok": False, "error": "Service not found."})
    return subdomain, svc, None

# ── Cloudflare DNS ────────────────────────────────────────────────────────────
def cf_headers(domain=None):
    """Auth for a Cloudflare call. `domain` selects that domain's own token when
    it has one; omitted, it is the account-wide token exactly as before."""
    return {
        "Authorization": f"Bearer {domain_token(domain)}",
        "Content-Type": "application/json"
    }

def cf_find_record(zone_id, name, domain=None):
    """Return an existing record's id for this hostname, or None."""
    try:
        r = requests.get(f"{CF_API_BASE}/zones/{zone_id}/dns_records",
                         headers=cf_headers(domain), params={"name": name}, timeout=10)
        results = r.json().get("result") or []
        return results[0]["id"] if results else None
    except Exception:
        return None

def cf_add_dns(subdomain, domain=None, tunnel_id=None):
    """Point a hostname at a tunnel.

    Subdomains CNAME to their apex; the apex itself CNAMEs to the tunnel
    directly (a record can't point at itself). Cloudflare's CNAME flattening
    makes an apex CNAME legal. Returns (ok, record_id_or_error).

    `tunnel_id` names which tunnel. Left None it means the controller's, and
    every call behaves exactly as it did before worker nodes existed. A site
    on a worker node passes that node's tunnel, which is the one thing that
    stops its hostname resolving to the controller instead."""
    domain  = (domain or DOMAIN).lower()
    zone_id = zone_for(domain)
    if not zone_id:
        return False, f"No Cloudflare zone ID configured for {domain}."

    name    = make_fqdn(subdomain, domain)
    is_apex = (name == domain)
    # The domain's own tunnel outranks the node's: if this zone is in another
    # account, the node's tunnel is in an account this zone cannot reference.
    tunnel  = (domain_tunnel(domain) or tunnel_id or CF_TUNNEL_ID or "").strip()
    if is_apex:
        if not tunnel:
            return False, ("No tunnel ID for this record — an apex must point "
                           "at <tunnel-id>.cfargotunnel.com. Set CF_TUNNEL_ID "
                           "in .env (or NODE_<NAME>_TUNNEL for a worker node).")
        content = f"{tunnel}.cfargotunnel.com"
    elif tunnel and tunnel != CF_TUNNEL_ID:
        # A site on a worker node: CNAME straight at that node's tunnel. The
        # usual CNAME-to-apex would resolve to the controller's tunnel, and the
        # request would arrive on a machine where the site does not exist.
        content = f"{tunnel}.cfargotunnel.com"
    else:
        content = domain

    url  = f"{CF_API_BASE}/zones/{zone_id}/dns_records"
    data = {"type": "CNAME", "name": name, "content": content,
            "proxied": True, "ttl": 1}
    try:
        r = requests.post(url, headers=cf_headers(domain), json=data, timeout=10)
        resp = r.json()
        if resp.get("success"):
            return True, resp["result"]["id"]

        # A parked/placeholder record already on this hostname (very common at
        # the apex of a freshly-registered domain) — take it over rather than
        # making the deploy fail.
        existing = cf_find_record(zone_id, name, domain)
        if existing:
            r2 = requests.put(f"{url}/{existing}", headers=cf_headers(domain),
                              json=data, timeout=10)
            if r2.json().get("success"):
                return True, existing
        return False, resp.get("errors", "Unknown error")
    except Exception as e:
        return False, str(e)

def cf_delete_dns(record_id, domain=None):
    domain  = (domain or DOMAIN).lower()
    zone_id = zone_for(domain)
    if not zone_id:
        return False
    url = f"{CF_API_BASE}/zones/{zone_id}/dns_records/{record_id}"
    try:
        r = requests.delete(url, headers=cf_headers(domain), timeout=10)
        return r.json().get("success", False)
    except:
        return False

# ── Connecting a domain ───────────────────────────────────────────────────────
# Adding a domain is three separate things, and all three have to hold for a
# site on it to load:
#
#   1. Cloudflare must have the zone, and the API token must be able to see it
#   2. the tunnel must route <domain> and *.<domain>
#   3. .env must remember the zone ID so it survives a reboot
#
# The one part this can't do for you is the token's Zone Resources — that's an
# account-level permission, and no zone-scoped token can widen its own scope.
# So the zone lookup runs first and its failure message names the exact
# dashboard setting to change.

def valid_new_domain(domain):
    """A registrable domain: at least two labels, no leading/trailing hyphen."""
    domain = (domain or "").strip().strip(".").lower()
    return bool(domain) and len(domain) <= 253 and bool(DOMAIN_RE.match(domain))

def cf_lookup_zone(domain):
    """Find a domain's Cloudflare zone using the configured token.

    Returns (zone_id, zone_status, error)."""
    try:
        r = requests.get(f"{CF_API_BASE}/zones", headers=cf_headers(domain),
                         params={"name": domain}, timeout=15)
        resp = r.json()
    except Exception as e:
        return None, None, f"Couldn't reach the Cloudflare API: {e}"

    if not resp.get("success"):
        msgs = "; ".join(str(e.get("message", e))
                         for e in (resp.get("errors") or [])) or "unknown error"
        return None, None, f"Cloudflare rejected the request: {msgs}"

    results = resp.get("result") or []
    if not results:
        # Two causes, indistinguishable from here, so name both.
        return None, None, (
            f"This API token can't see a zone called {domain}. Either the "
            f"domain hasn't been added to Cloudflare yet, or the token's Zone "
            f"Resources don't include it — setting them to 'All zones from an "
            f"account' makes this and every future domain work without "
            f"touching the token again.")
    return results[0].get("id"), results[0].get("status"), None

def cf_zone_check(zone_id, domain=None):
    """Read a zone by ID — used to confirm a hand-entered ID is the right one.

    Returns (zone_name, zone_status, error)."""
    try:
        r = requests.get(f"{CF_API_BASE}/zones/{zone_id}",
                         headers=cf_headers(domain), timeout=15)
        resp = r.json()
    except Exception as e:
        return None, None, f"Couldn't reach the Cloudflare API: {e}"
    if not resp.get("success"):
        return None, None, (f"Zone ID {zone_id} isn't readable with this API "
                            f"token — check the ID, and that the token covers it.")
    result = resp.get("result") or {}
    return result.get("name"), result.get("status"), None

def env_set(key, value):
    """Rewrite one KEY=value line in .env, leaving every other line untouched.

    Written to a temp file beside the original and renamed over it, so an
    interrupted write can't leave systemd with a truncated EnvironmentFile —
    that would take the whole dashboard down on the next boot. The original
    file's mode is carried over because .env holds the Cloudflare token."""
    try:
        with open(ENV_FILE) as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        lines = []

    replaced = False
    for i, existing in enumerate(lines):
        if existing.lstrip().startswith("#"):
            continue
        if existing.split("=", 1)[0].strip() == key:
            lines[i] = f"{key}={value}"
            replaced = True
            break
    if not replaced:
        lines.append(f"{key}={value}")

    mode = os.stat(ENV_FILE).st_mode & 0o777 if os.path.exists(ENV_FILE) else 0o600
    tmp  = f"{ENV_FILE}.tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(tmp, mode)
    os.replace(tmp, ENV_FILE)

def tunnel_hostnames():
    """Hostnames the cloudflared ingress currently routes, lowercased."""
    try:
        with open(TUNNEL_CONFIG) as f:
            body = f.read()
    except Exception:
        return set()
    return {h.strip().strip('"').strip("'").lower()
            for h in re.findall(r'^\s*-?\s*hostname:\s*(\S+)\s*$', body, re.M)}

def domain_in_tunnel(domain):
    """True only once BOTH the apex and the wildcard are routed — a domain
    with just the apex silently 404s every subdomain deployed under it."""
    routed = tunnel_hostnames()
    return domain in routed and f"*.{domain}" in routed

def tunnel_add_domain(domain, name=None):
    """Route <domain> and *.<domain> through the tunnel, then restart it.

    The helper runs as root, keeps a timestamped backup, and refuses to
    install a config cloudflared can't parse — a broken ingress list takes
    every site on the Pi offline, not just the new one. `domain` has already
    been through DOMAIN_RE (letters, digits, hyphens and dots only), so it is
    safe to interpolate into the command."""
    if domain_in_tunnel(domain):
        return True, "Tunnel already routes this domain."
    if not os.path.exists(INGRESS_HELPER):
        return False, (f"{INGRESS_HELPER} is not installed — add it and its "
                       f"sudoers rule, or add the ingress entries by hand.")
    ok, out = run_cmd(f"sudo {INGRESS_HELPER} add {domain}", name=name)
    if not ok:
        return False, (out.strip().splitlines() or ["Ingress helper failed."])[-1]
    ok, _ = restart_cf_tunnel(name)
    if not ok:
        return False, "Ingress updated, but restarting cloudflared failed."
    return True, "Tunnel ingress updated and cloudflared restarted."

def inspect_domain(domain, zone_id=None):
    """Everything the UI needs to tell you whether a domain is ready.

    Read-only — this changes nothing, so the Add-domain dialog can call it as
    you type without side effects."""
    info = {"domain": domain, "zone_id": zone_id, "zone_status": None,
            "configured": domain in DOMAINS, "in_tunnel": domain_in_tunnel(domain),
            "error": None}
    if zone_id:
        name, status, err = cf_zone_check(zone_id, domain)
        if err:
            info["error"] = err
        elif (name or "").lower() != domain:
            info["error"] = f"Zone {zone_id} belongs to {name}, not {domain}."
        else:
            info["zone_status"] = status
    else:
        found, status, err = cf_lookup_zone(domain)
        info["zone_id"], info["zone_status"], info["error"] = found, status, err
    return info

# ── Nginx config generator ────────────────────────────────────────────────────
def ext_web_root(subdomain, path):
    return f"{WWW_ROOT}/{subdomain}--{path}"

def _ext_location_blocks(extensions):
    """location blocks for path extensions (site.example.com/<path>)."""
    parts = []
    for path, ext in sorted((extensions or {}).items()):
        parts.append(f"""
    location = /{path} {{ return 301 /{path}/; }}""")
        if ext.get("port"):
            # X-Forwarded-Prefix lets prefix-aware apps (Flask ProxyFix with
            # x_prefix=1) generate correct /path/... URLs for assets/redirects
            parts.append(f"""
    location /{path}/ {{
        proxy_pass http://127.0.0.1:{ext["port"]}/;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Prefix /{path};
    }}""")
        else:
            parts.append(f"""
    location /{path}/ {{
        alias {ext["web_root"]}/;
        index index.html index.htm;
        try_files $uri $uri/ =404;
        add_header Cache-Control "{cfcache.CACHE_CONTROL}";
    }}""")
    return "".join(parts)

# Visit logs for idle sleep. The map and log format live in this file (setup.sh
# installs it); a vhost must not name them without it, or nginx -t fails.
VISITS_CONF = "/etc/nginx/conf.d/proxdeploy-visits.conf"
VISITS_DIR = "/var/log/nginx"

def visit_log_path(key):
    return os.path.join(VISITS_DIR, f"visits-{key}.log")

def visit_log_lines(key, track):
    if not track or not os.path.exists(VISITS_CONF):
        return ""
    # A server-level access_log replaces the inherited one, so name both.
    return (f"\n    access_log /var/log/nginx/access.log;"
            f"\n    access_log {visit_log_path(key)} pd_visit if=$pd_visit;\n")

def write_nginx_config(key, fqdn, web_root, port=None, extensions=None, track_visits=False):
    """
    Static sites: serve from web_root.
    Dynamic sites (port set): reverse-proxy to localhost:port.
    Extensions get their own location blocks (longest prefix wins in nginx,
    so /blog/ takes priority over the site's / handler either way).

    `key` names the config file, `fqdn` is the hostname served — they differ
    for any site that isn't on the default domain.
    """
    ext_blocks = _ext_location_blocks(extensions)
    visits = visit_log_lines(key, track_visits)
    if port:
        block = f"""server {{
    listen 80;
    server_name {fqdn};
{visits}{ext_blocks}

    location / {{
        proxy_pass http://127.0.0.1:{port};
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }}
}}
"""
    else:
        block = f"""server {{
    listen 80;
    server_name {fqdn};
{visits}
    root {web_root};
    # Hidden files such as .git are never served. .well-known is public by design.
    location ~ /\\.(?!well-known/) {{ return 404; }}

    index index.html index.htm;

    # nginx listens on plain :80 behind the tunnel, so it builds directory
    # redirects (/foo -> /foo/) as http://, downgrading the visitor's scheme.
    # Relative redirects keep whatever scheme the browser already used.
    absolute_redirect off;

    # Opt-in custom error page: a site that ships a /404.html gets it, and one
    # that doesn't falls through to nginx's built-in 404 exactly as before.
    error_page 404 /404.html;
    location = /404.html {{ internal; }}
{ext_blocks}

    location / {{
        try_files $uri $uri/ =404;
        add_header Cache-Control "{cfcache.CACHE_CONTROL}";
    }}

    # Allow file downloads
    location ~* \\.(zip|tar\\.gz|gz|dmg|exe|AppImage|deb|rpm|apk|pdf)$ {{
        add_header Content-Disposition "attachment";
    }}
}}
"""
    cfg_path = f"{NGINX_SITES}/{key}"
    with open(cfg_path, "w") as f:
        f.write(block)
    # Enable it (lexists so a dangling symlink is detected too)
    link = f"{NGINX_ENABLED}/{key}"
    if not os.path.lexists(link):
        os.symlink(cfg_path, link)
    return cfg_path

def write_redirect_config(key, fqdn, target, preserve_path=False):
    """A redirect 'site' is just a server block that 301s elsewhere."""
    suffix = "$request_uri" if preserve_path else ""
    block = f"""server {{
    listen 80;
    server_name {fqdn};

    return 301 {target}{suffix};
}}
"""
    cfg_path = f"{NGINX_SITES}/{key}"
    with open(cfg_path, "w") as f:
        f.write(block)
    link = f"{NGINX_ENABLED}/{key}"
    if not os.path.lexists(link):
        os.symlink(cfg_path, link)
    return cfg_path

def normalize_redirect_target(target):
    """Returns (ok, normalized_or_error). Keeps nginx config injection out."""
    target = (target or "").strip()
    if not target:
        return False, "Give a target URL."
    if not re.match(r'^https?://', target):
        target = "https://" + target
    # No whitespace, quotes, or nginx config syntax allowed in the URL
    if re.search(r'[\s;{}"\'\\$]', target):
        return False, "Target URL contains invalid characters."
    return True, target

def write_site_config(key, svc):
    """Regenerate a site's full nginx config from its stored metadata.
    Imported sites get their own original config back instead."""
    if svc.get("adopted"):
        return restore_adopted(key, svc)
    fqdn = svc_fqdn(key, svc)
    if svc.get("redirect_to"):
        return write_redirect_config(key, fqdn, svc["redirect_to"], svc.get("preserve_path"))
    return write_nginx_config(
        key,
        fqdn,
        svc.get("web_root", f"{WWW_ROOT}/{key}"),
        port=int(svc["port"]) if svc.get("port") else None,
        extensions=svc.get("extensions") or {},
        track_visits=bool(svc.get("idle_sleep_days")),
    )

def pause_page_path(key):
    return os.path.join(PAUSE_DIR, f"{key}.html")

def paused_vhost(fqdn, status, page_path, direct_port=None, direct_any=False):
    """nginx config for a paused site: every request gets `status` and the page.

    The page is a file (not an inline `return` string), so nothing a user types
    into the page can reach nginx's config syntax. direct_port: the site's tunnel
    rule skips nginx and goes straight to the app on this port, so nginx also
    answers there while the (stopped) app isn't using it."""
    retry = "\n        add_header Retry-After 3600 always;" if status == 503 else ""
    # direct_any: the port was nginx's own (an imported site's `listen 8083`).
    # nginx can't bind 127.0.0.1:P next to its existing *:P socket on reload
    # (the reload "succeeds" and keeps the old config), so reuse the same form.
    addr = "" if direct_any else "127.0.0.1:"
    direct = f"\n    listen {addr}{int(direct_port)};" if direct_port else ""
    return f"""server {{
    listen 80;{direct}
    server_name {fqdn};

    error_page {status} /__proxdeploy_paused.html;
    location = /__proxdeploy_paused.html {{
        internal;
        alias {page_path};
        default_type text/html;
        charset utf-8;
        add_header Cache-Control "no-store" always;
        add_header X-Robots-Tag "noindex" always;{retry}
    }}

    location / {{
        return {status};
    }}
}}
"""

def direct_tunnel_port(fqdn):
    """The local port a cloudflared ingress rule sends this exact hostname to,
    when that rule skips nginx (anything but port 80). Reads every tunnel
    config on this machine. None for sites that go through nginx."""
    paths = {TUNNEL_CONFIG} | {str(p) for p in Path("/etc").glob("cloudflared*/config.yml")}
    rule = re.compile(r'^\s*-\s*hostname:\s*["\']?([^"\'\s]+)["\']?\s*\n\s*service:\s*["\']?'
                      r'https?://(?:localhost|127\.0\.0\.1)(?::(\d+))?', re.M)
    for path in sorted(paths):
        try:
            text = Path(path).read_text()
        except OSError:
            continue
        for host, port in rule.findall(text):
            if host.lower() == fqdn.lower() and port and port != "80":
                return int(port)
    return None

def render_pause_page(opts, fqdn, preview=False):
    """pausepages.render, plus the wake address for a site asleep after no visits."""
    wake = None
    if (opts or {}).get("page") == IDLE_PAGE:
        base = public_url()
        wake = base + "api/public/wake" if base else None
    return pausepages.render(opts, fqdn, preview=preview, wake_url=wake)

def write_paused_config(key, fqdn, opts=None, direct_port=None, direct_any=False):
    """Swap the site's nginx config for its paused page (see pausepages.py)."""
    status, html = render_pause_page(opts, fqdn)
    try:
        os.makedirs(PAUSE_DIR, mode=0o755, exist_ok=True)
        path = pause_page_path(key)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            f.write(html)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except PermissionError:
        raise OSError(f"{PAUSE_DIR} is missing or not writable. Create it once with: "
                      f"sudo install -d -o $USER -m 755 {PAUSE_DIR}")
    cfg_path = f"{NGINX_SITES}/{key}"
    with open(cfg_path, "w") as f:
        f.write(paused_vhost(fqdn, status, path, direct_port, direct_any))
    link = f"{NGINX_ENABLED}/{key}"
    if not os.path.lexists(link):
        os.symlink(cfg_path, link)

def remove_pause_page(key):
    try:
        os.remove(pause_page_path(key))
    except OSError:
        pass

def remove_nginx_config(subdomain):
    # lexists (not exists) so dangling symlinks in sites-enabled are removed
    # too — a leftover broken symlink makes nginx -t fail for every site.
    for path in [f"{NGINX_ENABLED}/{subdomain}", f"{NGINX_SITES}/{subdomain}"]:
        if os.path.lexists(path):
            os.remove(path)
    remove_pause_page(subdomain)

def reload_nginx(name):
    ok, out = run_cmd("sudo nginx -t && sudo systemctl reload nginx", name=name)
    if ok:
        purge_site_cache(name)
    return ok, out

def restart_cf_tunnel(name):
    ok, out = run_cmd("sudo systemctl restart cloudflared", name=name)
    return ok, out

def systemctl_unit(action, unit, name):
    """start/stop/restart a site's own systemd service."""
    if not valid_unit(unit):
        log(name, f"Invalid systemd unit name: {unit!r}", "ERROR")
        return False
    if not unit.endswith(".service"):
        unit += ".service"
    ok, _ = run_cmd(f"sudo systemctl {action} {unit}", name=name)
    log(name, f"systemctl {action} {unit} {'succeeded' if ok else 'FAILED'}",
        "INFO" if ok else "ERROR")
    return ok

# ── Startup cleanup ───────────────────────────────────────────────────────────
def cleanup_stale_statuses():
    """If the app restarted mid-deploy/update, statuses stay stuck forever.
    Resolve them from what's actually on disk."""
    with config_lock:
        cfg = load_config()
        changed = False
        for name, svc in cfg.get("services", {}).items():
            if svc.get("status") in ("deploying", "updating"):
                enabled = os.path.lexists(f"{NGINX_ENABLED}/{name}")
                svc["status"] = "online" if enabled else "error"
                changed = True
        if changed:
            save_config(cfg)

# ── Auth ──────────────────────────────────────────────────────────────────────
def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        # API key auth: constant-time comparison prevents timing attacks.
        # A wrong key counts toward the same brute-force limit as the login.
        # The right key always works: it's high-entropy, so limiting it adds
        # nothing and could only lock the owner out.
        incoming = request.headers.get("X-API-Key", "")
        if incoming and API_KEY and secrets.compare_digest(incoming, API_KEY):
            return f(*args, **kwargs)
        # Session auth (browser dashboard)
        if session.get("logged_in"):
            return f(*args, **kwargs)
        if incoming:
            token, wait = ratelimit.acquire(request)   # counts this wrong key
            if not token:
                resp = jsonify({"ok": False, "error": f"Too many failed attempts. Try again in {ratelimit.fmt_wait(wait)}."})
                resp.headers["Retry-After"] = str(wait)
                return resp, 429
            log("_security", f"Rejected API key from {ratelimit.client_ip(request)} on {request.path}", "WARN")
        # Return JSON for /api/* so callers get a parseable error
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "Unauthorized"}), 401
        return redirect(url_for("login"))
    return decorated

# ── Routes ────────────────────────────────────────────────────────────────────
@app.route("/")
@login_required
def index():
    cfg = load_config()
    root = request.url_root
    if root.startswith("https://") and cfg.get("public_url") != root:
        cfg["public_url"] = root
        save_config(cfg)
    services = cfg.get("services", {})
    # Legacy records predate the domain/fqdn fields — fill them in for the
    # template so the UI never has to guess a hostname.
    fqdns = {key: svc_fqdn(key, svc) for key, svc in services.items()}
    return render_template(
        "index.html",
        services=services,
        domain=DOMAIN,
        domains=sorted(DOMAINS),
        fqdns=fqdns,
        nodes=sorted(NODES, key=lambda n: (n != LOCAL_NODE, n)),
        node_info=public_nodes(),
        local_node=LOCAL_NODE,
    )

def public_nodes():
    """Node metadata that's safe to hand to the browser — never the key."""
    return [{"name": n, "label": NODES[n]["label"], "local": NODES[n]["local"],
             "dashboard": NODES[n]["dashboard"]}
            for n in sorted(NODES, key=lambda n: (n != LOCAL_NODE, n))]

def safe_next(target):
    """Only same-site absolute paths — '/deploy/' yes, '//evil.com' or a full URL
    no — so ?next= can't be used to bounce a fresh login somewhere else."""
    target = (target or "").strip()
    if target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return None

@app.route("/login", methods=["GET", "POST"])
def login():
    cfg = load_config()
    error = None
    # nginx sends visitors of a mounted page here with ?next=/that/path/ so they land back there
    nxt = safe_next(request.values.get("next"))

    if request.method == "POST":
        token, wait = ratelimit.acquire(request)
        if not token:
            error = f"Too many failed attempts. Try again in {ratelimit.fmt_wait(wait)}."
            resp = app.make_response((render_template("login.html", error=error,
                                      first_time=False, next=nxt), 429))
            resp.headers["Retry-After"] = str(wait)
            return resp

        pw = request.form.get("password", "").encode()
        stored = cfg.get("password_hash")

        if not stored:
            if len(pw) < 12:
                error = "Use at least 12 characters."
            else:
                # First-time setup: set the password
                hashed = bcrypt.hashpw(pw, bcrypt.gensalt()).decode()
                cfg["password_hash"] = hashed
                save_config(cfg)
                ratelimit.success(token)
                session["logged_in"] = True
                return redirect(nxt or url_for("index"))
        else:
            with ratelimit.bcrypt_gate:   # at most 2 bcrypt checks at once
                good = bcrypt.checkpw(pw, stored.encode())
        if stored and good:
            ratelimit.success(token)
            session["logged_in"] = True
            return redirect(nxt or url_for("index"))
        elif stored:
            left = ratelimit.tries_left(request)
            log("_security", f"Failed login from {ratelimit.client_ip(request)} ({left} tries left)", "WARN")
            error = ("Incorrect password." if left else
                     f"Incorrect password. Too many failed attempts: try again in {ratelimit.fmt_wait(ratelimit.WINDOW)}.")

    first_time = not cfg.get("password_hash")
    return render_template("login.html", error=error, first_time=first_time, next=nxt)

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

# ── Deploy ────────────────────────────────────────────────────────────────────
@app.route("/api/deploy", methods=["POST"])
@login_required
def deploy():
    data = request.json
    repo_url  = data.get("repo_url", "").strip()
    subdomain = data.get("subdomain", "").strip().strip(".").lower()
    domain    = (data.get("domain") or DOMAIN).strip().lower()
    project   = (data.get("project") or "").strip()[:60]
    node      = (data.get("node") or LOCAL_NODE).strip().lower()
    unit      = (data.get("service_name") or "").strip()

    if not repo_url:
        return jsonify({"ok": False, "error": "Repo URL is required."})

    ok, port = parse_port(data.get("port"))  # optional, for dynamic apps
    if not ok:
        return jsonify({"ok": False, "error": port})

    # Without the unit name, Pause only swaps the nginx page and the app keeps
    # running — so take it at deploy time rather than hoping it gets set later.
    if unit and not valid_unit(unit):
        return jsonify({"ok": False, "error": "Invalid systemd service name."})

    if not valid_node(node):
        return jsonify({"ok": False, "error": f"Unknown node '{node}'. Configured: {', '.join(sorted(NODES))}."})

    if not valid_domain(domain):
        return jsonify({"ok": False, "error": f"Unknown domain '{domain}'. Configured: {', '.join(sorted(DOMAINS))}."})

    if not valid_site_name(subdomain):
        return jsonify({"ok": False, "error": "Subdomain can only contain lowercase letters, numbers, hyphens, and dots (for nested subdomains like api.mysite). Leave it empty for the domain root."})

    key  = service_key(subdomain, domain)
    fqdn = make_fqdn(subdomain, domain)

    cfg = load_config()
    if key in cfg.get("services", {}):
        return jsonify({"ok": False, "error": f"'{fqdn}' is already deployed. Use Update instead."})

    def do_deploy():
        web_root = f"{WWW_ROOT}/{key}"
        where = "" if node == LOCAL_NODE else f" on node '{node}'"
        log(key, f"Starting deploy of {repo_url} → {fqdn}{where}")

        if node == LOCAL_NODE:
            # Clone repo (git_cmd adds GitHub auth for private repos if configured)
            ok, out = run_cmd(git_cmd(f"clone {repo_url} {web_root}"), name=key)
            if not ok:
                log(key, "Git clone failed — aborting.", "ERROR")
                update_service(key, status="error")
                return

            # Set permissions
            run_cmd(f"sudo chown -R www-data:www-data {web_root}", name=key)

            # Write Nginx config
            try:
                write_nginx_config(key, fqdn, web_root, port=int(port) if port else None)
                log(key, "Nginx config written.")
            except Exception as e:
                log(key, f"Failed to write Nginx config: {e}", "ERROR")
                update_service(key, status="error")
                return

            # Reload Nginx
            ok, _ = reload_nginx(key)
            if not ok:
                log(key, "Nginx reload failed.", "ERROR")
                update_service(key, status="error")
                return
            log(key, "Nginx reloaded.")
        else:
            # The node does the clone, the vhost and the reload; we follow its
            # log so the dashboard shows the same detail as a local deploy.
            ok, res = node_api(node, "POST", "/agent/deploy", {
                "key": key, "fqdn": fqdn, "repo_url": repo_url, "port": port,
                "service_name": unit,
            })
            if not ok:
                log(key, f"Node '{node}' refused the deploy: {res}", "ERROR")
                update_service(key, status="error")
                return
            if not await_node(key, node):
                log(key, f"Deploy failed on node '{node}' — see the lines above.", "ERROR")
                return

        # Cloudflare DNS — always the controller's job, but pointed at whichever
        # tunnel actually fronts this site.
        ok, result = cf_add_dns(subdomain, domain, tunnel_id=node_tunnel_id(node))
        if ok:
            update_service(key, cf_record_id=result)
            log(key, f"Cloudflare DNS record created (ID: {result}).")
        else:
            log(key, f"Cloudflare DNS failed: {result} — add manually if needed.", "WARN")

        if node == LOCAL_NODE:
            # Restart Cloudflare tunnel
            ok, _ = restart_cf_tunnel(key)
            log(key, "Cloudflare tunnel restarted." if ok else "Tunnel restart failed — may need manual restart.", "INFO" if ok else "WARN")
        else:
            # A worker's tunnel routes its domains by wildcard, so a new
            # subdomain needs no ingress change and no restart over there.
            log(key, f"Node '{node}' fronts this site with its own tunnel — no restart needed.")

        update_service(key, status="online", deployed_at=datetime.now().isoformat())
        log(key, f"Deploy complete → https://{fqdn}")

    # Register service immediately so logs are trackable
    with config_lock:
        cfg = load_config()
        if "services" not in cfg:
            cfg["services"] = {}
        cfg["services"][key] = {
            "repo_url": repo_url,
            "subdomain": subdomain,
            "domain": domain,
            "fqdn": fqdn,
            "web_root": f"{WWW_ROOT}/{key}",
            "port": port,
            "node": node,
            "project": project,
            "service_name": unit,
            "extensions": {},
            "status": "deploying",
            "cf_record_id": None,
            "deployed_at": None
        }
        save_config(cfg)

    thread = threading.Thread(target=do_deploy, daemon=True)
    thread.start()

    where = "" if node == LOCAL_NODE else f" on {node}"
    return jsonify({"ok": True, "message": f"Deploying {fqdn}{where} — check logs for progress."})

# ── Update ────────────────────────────────────────────────────────────────────
@app.route("/api/update", methods=["POST"])
@login_required
def update():
    subdomain, svc, err = get_service_or_error(request.json)
    if err:
        return err
    aerr = adopted_error(svc, 'update it from GitHub')
    if aerr:
        return aerr
    if svc.get("redirect_to"):
        return jsonify({"ok": False, "error": "Redirects have no repo to update — edit the redirect instead."})

    node = svc_node(svc)
    if svc.get("status") in ("deploying", "updating"):
        return jsonify({"ok": False, "error": f"{subdomain} is busy ({svc['status']}) — wait for it to finish."})
    # An update pulls new code but must not un-pause a site: the nginx config
    # stays on the paused page, so marking it "online" would be a lie.
    was_paused = svc.get("status") == "paused"
    final = "paused" if was_paused else "online"

    def do_update():
        web_root = svc["web_root"]
        log(subdomain, f"Starting update for {svc_fqdn(subdomain, svc)}")
        update_service(subdomain, status="updating")

        if is_remote(node):
            ok, res = node_api(node, "POST", "/agent/update", {"key": subdomain})
            if not ok:
                log(subdomain, f"Node '{node}' refused the update: {res}", "ERROR")
                update_service(subdomain, status="error")
                return
            if await_node(subdomain, node):
                update_service(subdomain, status=final,
                               updated_at=datetime.now().isoformat())
                log(subdomain, "Update complete.")
            return

        ok, out = run_cmd(git_cmd("pull"), cwd=web_root, name=subdomain)
        if not ok:
            log(subdomain, "git pull failed.", "ERROR")
            update_service(subdomain, status="error")
            return

        run_cmd(f"sudo chown -R www-data:www-data {web_root}", name=subdomain)

        # A dynamic app only runs the new code once its process restarts.
        unit = svc.get("service_name") or ""
        if unit and not was_paused:
            systemctl_unit("restart", unit, subdomain)

        ok, _ = reload_nginx(subdomain)
        log(subdomain, "Nginx reloaded." if ok else "Nginx reload failed.", "INFO" if ok else "ERROR")

        update_service(subdomain, status=final, updated_at=datetime.now().isoformat())
        log(subdomain, "Update complete." + (" Site is still paused." if was_paused else ""))

    thread = threading.Thread(target=do_update, daemon=True)
    thread.start()
    return jsonify({"ok": True, "message": f"Updating {svc_fqdn(subdomain, svc)}…"})

# ── Delete ────────────────────────────────────────────────────────────────────
@app.route("/api/delete", methods=["POST"])
@login_required
def delete():
    subdomain, svc, err = get_service_or_error(request.json)
    if err:
        return err

    web_root  = svc.get("web_root", f"{WWW_ROOT}/{subdomain}")
    record_id = svc.get("cf_record_id")
    unit      = svc.get("service_name") or ""
    node      = svc_node(svc)

    if svc.get("adopted"):
        # Imported: never delete files, DNS or the app. Undo a pause, then forget it.
        if svc.get("status") == "paused":
            ok, msg = resume_site(subdomain)
            if not ok:
                return jsonify({"ok": False, "error": f"Resume it first: {msg}"})
        with config_lock:
            cfg = load_config()
            cfg.get("services", {}).pop(subdomain, None)
            save_config(cfg)
        log(subdomain, "Taken off the list. Its files, nginx config and DNS were left alone.")
        return jsonify({"ok": True, "message": f"{subdomain} is no longer listed. Nothing on the Pi was changed."})

    log(subdomain, f"Removing {svc_fqdn(subdomain, svc)}")

    if is_remote(node):
        # The node owns the files, the vhost and the unit; the controller still
        # owns the DNS record and config.json, so both halves run here.
        ok, res = node_api(node, "POST", "/agent/delete", {"key": subdomain})
        if not ok:
            log(subdomain, f"Node '{node}' could not remove the site: {res}", "ERROR")
            return jsonify({"ok": False, "error": f"Node '{node}' could not remove {subdomain}: {res}"})
        log(subdomain, f"Removed from node '{node}'.")

        if record_id:
            if cf_delete_dns(record_id, svc_domain(svc)):
                log(subdomain, "Cloudflare DNS record removed.")
            else:
                log(subdomain, "Failed to remove Cloudflare DNS record — delete it manually.", "WARN")

        with config_lock:
            cfg = load_config()
            cfg.get("services", {}).pop(subdomain, None)
            save_config(cfg)
        return jsonify({"ok": True, "message": f"{subdomain} removed from {node}."})

    # Stop the site's own systemd service so its process doesn't linger
    if unit:
        systemctl_unit("stop", unit, subdomain)

    # Remove files — only ever inside /var/www/<subdomain> (redirects have none)
    if svc.get("redirect_to"):
        pass
    elif re.match(rf'^{WWW_ROOT}/[a-z0-9.\-]+$', web_root):
        run_cmd(f"sudo rm -rf {web_root}", name=subdomain)
    else:
        log(subdomain, f"Refusing to delete suspicious path: {web_root}", "ERROR")

    # Remove any path-extension folders too (and stop their app services)
    for path, ext in (svc.get("extensions") or {}).items():
        if ext.get("service_name"):
            systemctl_unit("stop", ext["service_name"], subdomain)
        root = ext.get("web_root", "")
        if root != web_root and re.match(rf'^{WWW_ROOT}/[a-z0-9.\-]+(--[a-z0-9\-]+)?$', root):
            run_cmd(f"sudo rm -rf {root}", name=subdomain)

    # Remove Nginx config + symlink, then verify nginx is still happy
    remove_nginx_config(subdomain)
    ok, out = reload_nginx(subdomain)
    if not ok:
        log(subdomain, "Nginx reload failed after removal — other sites may be affected! Check config.", "ERROR")

    # Remove Cloudflare DNS
    if record_id:
        if cf_delete_dns(record_id, svc_domain(svc)):
            log(subdomain, "Cloudflare DNS record removed.")
        else:
            log(subdomain, "Failed to remove Cloudflare DNS record — delete it manually.", "WARN")

    with config_lock:
        cfg = load_config()
        cfg.get("services", {}).pop(subdomain, None)
        save_config(cfg)

    if not ok:
        return jsonify({"ok": False, "error": f"{subdomain} removed, but the Nginx reload failed — check its logs."})
    return jsonify({"ok": True, "message": f"{subdomain} removed."})

# ── Imported sites ────────────────────────────────────────────────────────────
# Sites set up by hand before ProxDeploy (or outside it) can be listed without
# ProxDeploy ever rewriting their nginx config. Importing keeps an exact copy of
# the config files involved in ADOPT_DIR. Pause and Sleep take the site's file
# out of sites-enabled and put the paused page in its place; Resume, and
# anything else that would regenerate the config, writes the originals back
# byte for byte. Removing an imported site only takes it off the list.
ADOPT_DIR = os.path.join(BASE_DIR, "adopted")
DASHBOARD_PORT = int(os.environ.get("PORT", "2096"))

def _server_blocks(text):
    """(server_names, listen_ports, root, proxy_port, is_default) per server block."""
    out = []
    for m in re.finditer(r'\bserver\s*\{', text):
        depth, i = 1, m.end()
        while depth and i < len(text):
            depth += {"{": 1, "}": -1}.get(text[i], 0); i += 1
        body = text[m.end():i - 1]
        names = [n.lower() for blk in re.findall(r'^\s*server_name\s+([^;]+);', body, re.M) for n in blk.split()]
        listens = re.findall(r'^\s*listen\s+([^;]+);', body, re.M)
        ports = []
        for l in listens:
            mm = re.match(r'(?:[\d.]+:|\[[^\]]*\]:)?(\d+)', l.strip())
            if mm:
                ports.append(int(mm.group(1)))
        root = (re.findall(r'^\s*root\s+([^;]+);', body, re.M) or [None])[0]
        proxy = re.findall(r'proxy_pass\s+https?://(?:127\.0\.0\.1|localhost):(\d+)', body)
        default = any("default_server" in l for l in listens) or names in ([], ["_"])
        out.append((names, ports or [80], root, int(proxy[0]) if proxy else None, default))
    return out

def import_candidates():
    """Hostnames this Pi serves (its tunnels and nginx) that ProxDeploy doesn't
    list, each with the nginx file that answers for it."""
    services = load_config().get("services", {})
    known = {svc_fqdn(k, s).lower() for k, s in services.items()}
    enabled = {}
    for f in sorted(Path(NGINX_ENABLED).iterdir()) if os.path.isdir(NGINX_ENABLED) else []:
        try:
            enabled[f.name] = (f.read_text(), f.is_symlink())
        except OSError:
            continue
    # What each tunnel rule sends where (hostname -> port), on this machine
    ingress = {}
    paths = {TUNNEL_CONFIG} | {str(p) for p in Path("/etc").glob("cloudflared*/config.yml")}
    rule = re.compile(r'^\s*-\s*hostname:\s*["\']?([^"\'\s]+)["\']?\s*\n\s*service:\s*["\']?'
                      r'https?://(?:localhost|127\.0\.0\.1)(?::(\d+))?', re.M)
    for path in sorted(paths):
        try:
            for host, port in rule.findall(Path(path).read_text()):
                ingress.setdefault(host.lower(), int(port or 80))
        except OSError:
            continue
    found = {}
    def add(host, fname, block, port):
        names, ports, root, proxy, _ = block
        if host in known or host in found or "*" in host or host in ("localhost", "_"):
            return
        if proxy == DASHBOARD_PORT or host == (urlparse(public_url()).hostname or ""):
            return          # ProxDeploy's own dashboard: never something to pause
        domain = next((d for d in sorted(DOMAINS, key=len, reverse=True)
                       if host == d or host.endswith("." + d)), None)
        found[host] = {"fqdn": host, "file": fname, "port": port, "domain": domain,
                       "root": root.strip() if root else None, "proxy_port": proxy,
                       "symlink": enabled[fname][1]}
    # 1. hosts named in an enabled server block on a port the tunnels reach
    for fname, (text, _) in enabled.items():
        for block in _server_blocks(text):
            for host in block[0]:
                tport = ingress.get(host)
                if tport is None and 80 not in block[1]:
                    continue        # nothing sends this host to that port
                if tport is not None and tport not in block[1]:
                    continue
                add(host, fname, block, tport or 80)
    # 2. tunnel hosts that land on a port's default server (no name match)
    for host, tport in ingress.items():
        if host in found or host in known or tport == 80:
            continue
        for fname, (text, _) in enabled.items():
            block = next((b for b in _server_blocks(text) if tport in b[1] and b[4]), None)
            if block:
                add(host, fname, block, tport)
                break
    return sorted(found.values(), key=lambda c: c["fqdn"])

def adopted_error(svc, action):
    if svc and svc.get("adopted"):
        return jsonify({"ok": False, "error": f"This site was imported, so ProxDeploy doesn't change its nginx "
                        f"config and can't {action}."})
    return None

def _write_root_file(path, data):
    """Write a config file that may belong to root (chown it to us first)."""
    if os.path.exists(path) and not os.access(path, os.W_OK):
        run_cmd(f"sudo chown {os.getuid()}:{os.getgid()} {path}")
    with open(path, "w") as f:
        f.write(data)

def adopted_take_down(key, svc):
    """Before the paused page goes in: switch off the site's own nginx file."""
    nf = svc.get("nginx_file")
    link = os.path.join(NGINX_ENABLED, nf or "")
    if nf and nf != key and os.path.islink(link):
        os.remove(link)

def restore_adopted(key, svc):
    """Put an imported site's original nginx files back exactly as they were."""
    files = svc.get("adopt_files") or {}
    for name, was in files.items():
        if not re.fullmatch(r'[A-Za-z0-9._\-]+', name):
            continue
        avail, link = os.path.join(NGINX_SITES, name), os.path.join(NGINX_ENABLED, name)
        saved = os.path.join(ADOPT_DIR, name)
        if was.get("existed") and os.path.exists(saved):
            original = Path(saved).read_text()
            if not os.path.exists(avail) or Path(avail).read_text() != original:
                _write_root_file(avail, original)
            if was.get("enabled") and not os.path.lexists(link):
                os.symlink(avail, link)
            elif not was.get("enabled") and os.path.islink(link):
                os.remove(link)
        elif not was.get("existed"):
            for path in (link, avail):
                if os.path.lexists(path):
                    os.remove(path)
    return os.path.join(NGINX_SITES, svc.get("nginx_file") or key)

@app.route("/api/import/candidates")
@login_required
def import_list():
    return jsonify({"ok": True, "sites": import_candidates()})

@app.route("/api/import", methods=["POST"])
@login_required
def import_site():
    """List an existing site in ProxDeploy without changing it."""
    data = request.json or {}
    fqdn = (data.get("fqdn") or "").strip().lower()
    cand = next((c for c in import_candidates() if c["fqdn"] == fqdn), None)
    if not cand:
        return jsonify({"ok": False, "error": f"{fqdn or 'That site'} isn't an unlisted site on this Pi."})
    if not cand["domain"]:
        return jsonify({"ok": False, "error": f"{fqdn} isn't on a domain ProxDeploy knows. Connect its domain first."})
    if not cand["symlink"]:
        return jsonify({"ok": False, "error": f"{fqdn} is served by {NGINX_ENABLED}/{cand['file']}, a plain file "
                        f"rather than a link to sites-available. Move it to sites-available and link it first."})
    domain = cand["domain"]
    label = fqdn[:-len(domain)].rstrip(".") if fqdn != domain else "@"
    key = service_key("" if label == "@" else label, domain)
    if not valid_subdomain(key) or key in load_config().get("services", {}):
        return jsonify({"ok": False, "error": f"The name {key!r} is already taken in ProxDeploy."})
    os.makedirs(ADOPT_DIR, mode=0o700, exist_ok=True)
    files = {}
    for name in {cand["file"], key}:
        avail = os.path.join(NGINX_SITES, name)
        existed = os.path.exists(avail)
        files[name] = {"existed": existed, "enabled": os.path.lexists(os.path.join(NGINX_ENABLED, name))}
        if existed:
            with open(avail) as f, open(os.path.join(ADOPT_DIR, name), "w") as out:
                out.write(f.read())
    # ProxDeploy must be able to swap in the paused page later
    for name in files:
        avail = os.path.join(NGINX_SITES, name)
        if os.path.exists(avail) and not os.access(avail, os.W_OK):
            run_cmd(f"sudo chown {os.getuid()}:{os.getgid()} {avail}", name=key)
    record = {
        "domain": domain, "fqdn": fqdn, "status": "online", "adopted": True,
        "nginx_file": cand["file"], "adopt_files": files, "project": "Imported",
        "deployed_at": datetime.now().isoformat(),
    }
    if cand["proxy_port"]:
        record["port"] = str(cand["proxy_port"])
    if cand["root"]:
        record["web_root"] = cand["root"]
    with config_lock:
        cfg = load_config()
        cfg.setdefault("services", {})[key] = record
        save_config(cfg)
    log(key, f"Imported {fqdn} (served by {cand['file']}). Its nginx config was saved and is never rewritten.")
    return jsonify({"ok": True, "key": key, "message": f"{fqdn} is now listed. ProxDeploy keeps its nginx config as it is."})

# ── Pause / Resume ────────────────────────────────────────────────────────────
def site_units(svc):
    """The site's own systemd unit plus its extensions' units."""
    units = [svc.get("service_name") or ""]
    units += [ext.get("service_name") or "" for ext in (svc.get("extensions") or {}).values()]
    return [u for u in units if u]

def unit_enabled(unit):
    if not valid_unit(unit):
        return False
    if not unit.endswith(".service"):
        unit += ".service"
    try:
        out = subprocess.run(["systemctl", "is-enabled", unit], capture_output=True, text=True, timeout=10)
        return out.stdout.strip() == "enabled"
    except Exception:
        return False

def stop_units_for_pause(svc, name):
    """Stop the site's apps, and switch off the ones that start at boot, so a
    reboot can't bring a paused app back. Returns the units it switched off,
    to switch back on at resume."""
    disabled = []
    for unit in site_units(svc):
        systemctl_unit("stop", unit, name)
        if unit_enabled(unit) and systemctl_unit("disable", unit, name):
            disabled.append(unit)
    return disabled

def start_units_after_pause(svc, name):
    """Undo stop_units_for_pause. Returns False if the main app failed to start."""
    for unit in svc.get("pause_disabled_units") or []:
        systemctl_unit("enable", unit, name)
    ok = True
    for i, unit in enumerate(site_units(svc)):
        started = systemctl_unit("start", unit, name)
        if i == 0 and svc.get("service_name"):
            ok = started
    return ok

IDLE_PAGE = "waking"

def idle_fields(svc, idle):
    """What a pause records about idle sleep. Asleep: remember the page the
    owner had picked, to offer again after waking. A pause by hand ends sleep."""
    if idle:
        prev = svc.get("pause_page") if svc.get("status") != "paused" else svc.get("idle_prev_page")
        return {"idle_slept": True, "idle_prev_page": prev}
    return {"idle_slept": None, "idle_prev_page": None}

def pause_message(subdomain, already, page_name, node=None, opts=None, direct=None, note=""):
    where = f" on {node}" if node else ""
    msg = f"{subdomain} {'page updated' if already else 'paused'}{where} ({page_name})."
    until = pausepages.until_of(opts)
    if until:
        msg += f" Resumes by itself at {until.strftime('%Y-%m-%d %H:%M UTC')}."
    if direct:
        msg += (f" Its tunnel goes straight to port {direct}, so nginx now answers on that port"
                " while the site is paused.")
    return msg + note

def check_direct_answer(port, fqdn, status):
    """After a reload, make sure nginx really took over the app's port. A
    reload is graceful, so old workers may answer for a moment: retry briefly."""
    for attempt in range(8):
        try:
            r = requests.get(f"http://127.0.0.1:{port}/", headers={"Host": fqdn}, timeout=5, allow_redirects=False)
            if r.status_code == status:
                return True
        except requests.RequestException:
            pass
        time.sleep(0.5)
    return False

@app.route("/api/pause", methods=["POST"])
@login_required
def pause():
    return jsonify(do_pause(request.json or {}))

def do_pause(data, idle=False):
    """Pause a site, or change the page of a site that is already paused.
    Returns {"ok": ..., "message"/"error": ...}. idle: ProxDeploy is putting
    the site to sleep after no visits (shows the wake page).

    Optional body keys choose the page (see pausepages.py): page, title,
    message, eta, link_url, link_text, until. Without them the default page is
    used, or, for an already paused site, nothing is changed. For an already
    paused site, a request without `page` changes only the keys it sends (so
    `until` alone moves the back-at time; an empty `until` clears it)."""
    subdomain, svc, err = get_service_or_error(data)
    if err:
        return err.get_json() if hasattr(err, "get_json") else {"ok": False, "error": "Unknown site."}
    already = svc.get("status") == "paused"
    if already and not pausepages.has_page_options(data) and "until" not in data:
        return {"ok": False, "error": f"{subdomain} is already paused. Pass page options to change its page."}
    if already and not data.get("page"):
        merged = dict(svc.get("pause_page") or {})
        if merged.get("page") == IDLE_PAGE and not idle:   # asleep: start from the owner's page
            merged = dict(svc.get("idle_prev_page") or {})
        if "until" not in data and pausepages.until_of(merged) and \
                pausepages.until_of(merged) <= datetime.now(timezone.utc):
            merged.pop("until")      # a back-at time that already passed
        merged.update({k: data[k] for k in pausepages.OPTION_KEYS if k in data})
        data = merged
    opts, perr = pausepages.clean_options(data, allow_hidden=idle)
    if perr:
        return {"ok": False, "error": perr}
    fqdn = svc_fqdn(subdomain, svc)
    page_name = pausepages.PAGES[opts["page"]]["name"]
    paused_at = svc.get("paused_at") if already else datetime.now().isoformat()

    log(subdomain, f"{'Changing the paused page of' if already else 'Pausing'} {fqdn} ({page_name})")

    node = svc_node(svc)
    if is_remote(node):
        status, html = render_pause_page(opts, fqdn)
        ok, res = node_api(node, "POST", "/agent/pause", {"key": subdomain, "status": status, "html": html})
        if not ok:
            log(subdomain, f"Node '{node}' could not pause the site: {res}", "ERROR")
            return {"ok": False, "error": res}
        update_service(subdomain, status="paused", paused_at=paused_at, pause_page=opts,
                       **idle_fields(svc, idle))
        res = res if isinstance(res, dict) else {}
        note = "" if res.get("page") else \
               f" Node '{node}' runs an older agent, so it shows its standard paused page."
        if res.get("warning"):
            note += " " + res["warning"]
        log(subdomain, f"Paused page set: {page_name}." + note)
        return {"ok": True, "message": pause_message(subdomain, already, page_name, node, opts,
                                                             res.get("direct_port"), note)}

    direct = direct_tunnel_port(fqdn)
    if svc.get("adopted") and not already:
        adopted_take_down(subdomain, svc)
    disabled = list(svc.get("pause_disabled_units") or []) if already else []
    if not already:
        # Stop the apps first: frees RAM/CPU, and frees the port for nginx when
        # the tunnel goes straight to the app.
        disabled = stop_units_for_pause(svc, subdomain)

    def roll_back():
        try:
            if already:      # put the previous page back
                write_paused_config(subdomain, fqdn, svc.get("pause_page"), direct, bool(svc.get("adopted")))
            else:
                write_site_config(subdomain, svc)
                remove_pause_page(subdomain)
            reload_nginx(subdomain)
            if not already:
                start_units_after_pause(dict(svc, pause_disabled_units=disabled), subdomain)
        except Exception as e:
            log(subdomain, f"Rollback failed: {e}", "ERROR")

    try:
        write_paused_config(subdomain, fqdn, opts, direct, bool(svc.get("adopted")))
    except Exception as e:
        log(subdomain, f"Failed to write paused config: {e}", "ERROR")
        roll_back()
        return {"ok": False, "error": f"Could not write the paused page: {e}"}

    ok, _ = reload_nginx(subdomain)
    if not ok:
        log(subdomain, "Nginx rejected paused config — rolling back.", "ERROR")
        roll_back()
        return {"ok": False, "error": "Nginx reload failed — pause rolled back."}

    note = ""
    if direct and not check_direct_answer(direct, fqdn, pausepages.status_of(opts)):
        note = (f" Nginx could not take over port {direct} (is something else still using it?),"
                " so visitors may see Cloudflare's error page instead.")
        log(subdomain, note.strip(), "WARN")
    update_service(subdomain, status="paused", paused_at=paused_at, pause_page=opts,
                   pause_disabled_units=disabled, pause_direct_port=direct, **idle_fields(svc, idle))
    log(subdomain, f"Paused page set: {page_name} — visitors now see it.")
    return {"ok": True, "message": pause_message(subdomain, already, page_name, None, opts, direct, note)}

@app.route("/api/pause/pages")
@login_required
def pause_pages():
    """The page library, with each page's defaults."""
    return jsonify({"ok": True, "pages": pausepages.catalog(), "themes": pausepages.themes(),
                    "limits": pausepages.LIMITS})

@app.route("/api/pause/preview", methods=["POST"])
@login_required
def pause_preview():
    """Render a page without pausing anything (for the dashboard preview)."""
    data = request.json or {}
    opts, perr = pausepages.clean_options(data)
    if perr:
        return jsonify({"ok": False, "error": perr})
    key = (data.get("subdomain") or "").strip().lower()
    svc = load_config().get("services", {}).get(key) if valid_subdomain(key) else None
    fqdn = svc_fqdn(key, svc) if svc else "example.com"
    status, html = pausepages.render(opts, fqdn, preview=True)
    return jsonify({"ok": True, "status": status, "html": html})

def resume_site(subdomain):
    """Resume a paused site. Returns (ok, message). Used by the API and by the
    back-at timer."""
    svc = load_config().get("services", {}).get(subdomain)
    if not svc:
        return False, f"{subdomain} doesn't exist."
    if svc.get("status") != "paused":
        return False, f"{subdomain} is not paused."

    log(subdomain, f"Resuming {svc_fqdn(subdomain, svc)}")
    # Keep the page choice for the next pause (the dashboard offers it again),
    # but not its back-at time, which only made sense for this pause.
    page = svc.get("idle_prev_page") if svc.get("idle_slept") else svc.get("pause_page")
    remembered = {k: v for k, v in (page or {}).items() if k != "until"} or None
    cleared = dict(status="online", paused_at=None, pause_page=remembered,
                   pause_disabled_units=None, pause_direct_port=None,
                   idle_slept=None, idle_prev_page=None)
    if svc.get("idle_sleep_days"):   # start the idle clock again
        cleared["last_visit"] = time.time()

    node = svc_node(svc)
    if is_remote(node):
        ok, res = node_api(node, "POST", "/agent/resume", {"key": subdomain})
        if not ok:
            log(subdomain, f"Node '{node}' could not resume the site: {res}", "ERROR")
            return False, res
        update_service(subdomain, **cleared)
        log(subdomain, "Site resumed.")
        return True, f"{subdomain} resumed on {node}."

    # Restore the real nginx config (including any path extensions)
    try:
        write_site_config(subdomain, svc)
    except Exception as e:
        log(subdomain, f"Failed to restore Nginx config: {e}", "ERROR")
        return False, "Could not restore Nginx config — check logs."

    # Reload first: if nginx was answering on the app's own port (tunnel-direct
    # sites), the app can only start once nginx lets go of it.
    ok, _ = reload_nginx(subdomain)
    unit_ok = start_units_after_pause(svc, subdomain)
    if not ok:
        log(subdomain, "Nginx reload failed on resume.", "ERROR")
        return False, "Nginx reload failed — check logs."

    remove_pause_page(subdomain)
    update_service(subdomain, **cleared)
    log(subdomain, "Site resumed.")
    if not unit_ok:
        return True, f"{subdomain} resumed, but its app service failed to start — check logs."
    return True, f"{subdomain} resumed."

@app.route("/api/resume", methods=["POST"])
@login_required
def resume():
    subdomain, svc, err = get_service_or_error(request.json)
    if err:
        return err
    ok, msg = resume_site(subdomain)
    return jsonify({"ok": True, "message": msg} if ok else {"ok": False, "error": msg})

# ── Cloudflare edge cache (see cfcache.py) ───────────────────────────────────
CACHE_ON = os.environ.get("CF_CACHE", "1").strip() not in ("0", "false", "off", "no")
CONTENT_CHANGING = {"/agent/deploy", "/agent/update", "/agent/delete", "/agent/pause", "/agent/resume"}
CACHE_SYNC_EVERY = 600

def cacheable(svc):
    """Static files only: no app, no redirect, and no app mounted at a path
    (the cache rule matches a whole hostname)."""
    if svc.get("port") or svc.get("redirect_to") or svc.get("adopted"):
        return False
    return not any(ext.get("port") for ext in (svc.get("extensions") or {}).values())

def cache_plan():
    """{zone_id: (token, [hostnames])} for every configured domain."""
    plan = {d: (z, domain_token(d), []) for d, z in DOMAINS.items()}
    for key, svc in load_config().get("services", {}).items():
        d = svc_domain(svc)
        if d in plan and cacheable(svc):
            plan[d][2].append(svc_fqdn(key, svc))
    return {z: (tok, hosts) for d, (z, tok, hosts) in plan.items() if z and tok}

def sync_cache_rules(force=False):
    if not CACHE_ON:
        return
    for zone, (token, hosts) in cache_plan().items():
        cfcache.sync_zone(zone, token, hosts, force=force)

def purge_site_cache(key):
    """Drop Cloudflare's copies of a site after it changed, in the background."""
    if not CACHE_ON:
        return
    svc = load_config().get("services", {}).get(key)
    if not svc or not cacheable(svc):
        return
    zone = DOMAINS.get(svc_domain(svc))
    st = cfcache.status().get(zone)
    if not zone or not st or not st.get("ok"):
        return          # no rule there, so Cloudflare holds no HTML copy to drop
    fqdn = svc_fqdn(key, svc)
    def run():
        ok, msg = cfcache.purge_host(zone, domain_token(svc_domain(svc)), fqdn)
        if not ok:
            log(key, f"Could not clear Cloudflare's cached copy: {msg}", "WARN")
    threading.Thread(target=run, daemon=True).start()

def site_cache_state(svc):
    """What the dashboard shows for a site: on, off, or why not."""
    if not cacheable(svc):
        return None
    if not CACHE_ON:
        return "off (CF_CACHE=0)"
    st = cfcache.status().get(DOMAINS.get(svc_domain(svc)))
    if not st:
        return "starting"
    return "on" if st["ok"] else st["error"]

@app.route("/api/cache/sync", methods=["POST"])
@login_required
def cache_sync_now():
    """Re-apply the cache rules now (e.g. right after giving the token the
    Cache Rules permission)."""
    sync_cache_rules(force=True)
    st = cfcache.status()
    bad = [s["error"] for s in st.values() if not s["ok"]]
    if bad:
        return jsonify({"ok": False, "error": bad[0]})
    return jsonify({"ok": True, "message": f"Cloudflare caches {sum(s['hosts'] for s in st.values())} static sites."})

# ── Back-at timer ─────────────────────────────────────────────────────────────
_retry_after = {}   # site -> monotonic time before which a failed resume isn't retried

def resume_due_sites(now=None):
    """Resume every paused site whose back-at time has passed."""
    now = now or datetime.now(timezone.utc)
    for key, svc in list(load_config().get("services", {}).items()):
        if svc.get("status") != "paused":
            continue
        until = pausepages.until_of(svc.get("pause_page"))
        if not until or until > now or _retry_after.get(key, 0) > time.monotonic():
            continue
        log(key, f"Back-at time {until.strftime('%Y-%m-%d %H:%M UTC')} reached — resuming.")
        try:
            ok, msg = resume_site(key)
        except Exception as e:
            ok, msg = False, str(e)
        if ok:
            _retry_after.pop(key, None)
        else:
            _retry_after[key] = time.monotonic() + 300
            log(key, f"Timed resume failed, retrying in 5 minutes: {msg}", "ERROR")

# ── Idle sleep ────────────────────────────────────────────────────────────────
# Off by default. A site with idle_sleep_days set logs real visits (browsers,
# not bots or the monitor; see VISITS_CONF). When none has come for that many
# days, it is paused with a "waking" page whose script asks
# /api/public/wake to start it again, and reloads once it answers.
IDLE_CHOICES = (1, 3, 7, 14, 30)
IDLE_CHECK_EVERY = 600
WAKE_THROTTLE = 30
_last_wake = {}

def public_url():
    """The controller's public address, which wake pages call. PUBLIC_URL in
    .env, else the address the dashboard was last opened at."""
    url = (os.environ.get("PUBLIC_URL") or load_config().get("public_url") or "").strip()
    if not url.startswith("https://"):
        return ""
    return url if url.endswith("/") else url + "/"

def _stat_visits(path):
    try:
        st = os.stat(path)
        return {"size": st.st_size, "mtime": st.st_mtime}
    except OSError:
        return None

def visit_times():
    """{site: {size, mtime}} for every site with idle sleep on, local and remote."""
    services = load_config().get("services", {})
    out, remote = {}, {}
    for key, svc in services.items():
        if not svc.get("idle_sleep_days"):
            continue
        node = svc_node(svc)
        if is_remote(node):
            remote.setdefault(node, []).append(key)
        else:
            out[key] = _stat_visits(visit_log_path(key))
    for node, keys in remote.items():
        ok, res = node_api(node, "GET", "/agent/visits", timeout=10)
        got = (res or {}).get("visits", {}) if ok and isinstance(res, dict) else {}
        for key in keys:
            out[key] = got.get(key)
    return out

def check_idle_sites(now=None):
    """Note new visits, and put to sleep sites that had none for long enough."""
    now = now or time.time()
    services = load_config().get("services", {})
    times = visit_times()
    for key, svc in services.items():
        days = svc.get("idle_sleep_days")
        if not days or svc.get("status") != "online":
            continue
        last = svc.get("last_visit") or now
        seen = times.get(key)
        # An empty file is one logrotate just made: it says nothing about visits.
        if seen and seen["size"] > 0 and seen["mtime"] > last:
            last = seen["mtime"]
            update_service(key, last_visit=last)
        elif not svc.get("last_visit"):
            update_service(key, last_visit=now)
        if now - last < days * 86400:
            continue
        if not public_url():
            continue          # nothing could wake it: stay up
        res = sleep_site(key, svc, f"No visits for {days} day{'s' if days != 1 else ''} — going to sleep until someone opens it.")
        if not res.get("ok"):
            log(key, f"Could not go to sleep: {res.get('error')}", "ERROR")
            update_service(key, last_visit=now)   # try again after another full period

def wake_site(key):
    try:
        ok, msg = resume_site(key)
        log(key, "Woken by a visitor." if ok else f"Could not wake up: {msg}", "INFO" if ok else "ERROR")
    except Exception as e:
        log(key, f"Could not wake up: {e}", "ERROR")

@app.route("/api/public/wake", methods=["POST", "OPTIONS"])
def public_wake():
    """Called by a sleeping site's page in the visitor's browser (no login).
    Body: the site's hostname. It can only wake a site that idle sleep put to
    sleep, at most once every WAKE_THROTTLE seconds, and says nothing back."""
    resp = jsonify({"ok": True})
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Cache-Control"] = "no-store"
    if request.method == "OPTIONS":
        return resp, 204
    raw = request.get_data(cache=False, as_text=True)[:300].strip()
    if raw.startswith("{"):
        try:
            raw = str((json.loads(raw) or {}).get("fqdn") or "")
        except ValueError:
            raw = ""
    fqdn = raw.lower()
    for key, svc in load_config().get("services", {}).items():
        if svc_fqdn(key, svc).lower() != fqdn:
            continue
        if svc.get("status") == "paused" and svc.get("idle_slept"):
            now = time.monotonic()
            with _wake_lock:
                if now - _last_wake.get(key, -WAKE_THROTTLE) >= WAKE_THROTTLE:
                    _last_wake[key] = now
                    threading.Thread(target=wake_site, args=(key,), daemon=True).start()
        break
    return resp, 202

_wake_lock = threading.Lock()

def sleep_site(key, svc, reason):
    """Put a site to sleep now: paused with the waking page, woken by the next
    visitor. Returns the do_pause result."""
    theme = (svc.get("pause_page") or {}).get("theme")
    log(key, reason)
    return do_pause({"subdomain": key, "page": IDLE_PAGE, **({"theme": theme} if theme else {})}, idle=True)

@app.route("/api/sleep", methods=["POST"])
@login_required
def sleep_now():
    """Put a site to sleep right away, without waiting for idle sleep. Works
    whether or not idle sleep is on; the next visitor wakes it."""
    data = request.json or {}
    subdomain, svc, err = get_service_or_error(data)
    if err:
        return err
    if svc.get("redirect_to"):
        return jsonify({"ok": False, "error": "A redirect has nothing to put to sleep."})
    if not svc.get("service_name"):
        return jsonify({"ok": False, "error": f"{subdomain} has no app service to stop, so sleeping saves nothing."})
    if svc.get("status") == "paused":
        return jsonify({"ok": False, "error": f"{subdomain} is already "
                        f"{'asleep' if svc.get('idle_slept') else 'paused'}."})
    if svc.get("status") != "online":
        return jsonify({"ok": False, "error": f"{subdomain} is busy ({svc.get('status')}). Try again when it's online."})
    if not public_url():
        return jsonify({"ok": False, "error": "ProxDeploy doesn't know its public address yet, so a sleeping "
                        "site couldn't wake. Set PUBLIC_URL in .env (e.g. https://deploy.example.com/)."})
    res = sleep_site(subdomain, svc, "Put to sleep by hand — the next visitor wakes it.")
    if res.get("ok"):
        res["message"] = f"{subdomain} is asleep. It wakes up when someone opens it."
    return jsonify(res)

@app.route("/api/idle", methods=["POST"])
@login_required
def idle_setting():
    """Turn idle sleep on (days: 1, 3, 7, 14 or 30) or off (0) for one site."""
    data = request.json or {}
    subdomain, svc, err = get_service_or_error(data)
    if err:
        return err
    aerr = adopted_error(svc, 'log its visits for idle sleep (Sleep now still works)')
    if aerr:
        return aerr
    try:
        days = int(data.get("days") or 0)
    except (TypeError, ValueError):
        days = -1
    if days and days not in IDLE_CHOICES:
        return jsonify({"ok": False, "error": f"Choose one of {', '.join(map(str, IDLE_CHOICES))} days, or 0 for off."})
    if days:
        if svc.get("redirect_to"):
            return jsonify({"ok": False, "error": "A redirect has nothing to put to sleep."})
        if not svc.get("service_name"):
            return jsonify({"ok": False, "error": f"{subdomain} has no app service to stop, so sleeping saves nothing."})
        if not public_url():
            return jsonify({"ok": False, "error": "ProxDeploy doesn't know its public address yet, so a sleeping "
                            "site couldn't wake. Set PUBLIC_URL in .env (e.g. https://deploy.example.com/)."})
    node = svc_node(svc)
    was = svc.get("idle_sleep_days")
    fields = {"idle_sleep_days": days or None, "last_visit": time.time() if days else None}
    if bool(days) != bool(was):
        if is_remote(node):
            ok, res = node_api(node, "POST", "/agent/idle", {"key": subdomain, "enabled": bool(days)})
            if not ok:
                msg = res if "404" not in str(res) else f"Node '{node}' runs an older agent without idle sleep."
                return jsonify({"ok": False, "error": msg})
        else:
            if days and not os.path.exists(VISITS_CONF):
                return jsonify({"ok": False, "error": f"This Pi can't log visits yet: {VISITS_CONF} is missing (see the README)."})
            update_service(subdomain, **fields)
            if svc.get("status") != "paused":
                if not regen_config_with_rollback(subdomain, load_config()["services"][subdomain]):
                    update_service(subdomain, idle_sleep_days=was, last_visit=svc.get("last_visit"))
                    return jsonify({"ok": False, "error": "Nginx rejected the change, so it was undone."})
    update_service(subdomain, **fields)
    if not days and svc.get("idle_slept") and svc.get("status") == "paused":
        resume_site(subdomain)   # asleep, and sleeping is now off: wake it
    log(subdomain, f"Idle sleep {'on: sleeps after ' + str(days) + ' day' + ('s' if days != 1 else '') + ' without visits' if days else 'off'}.")
    return jsonify({"ok": True, "message": f"{subdomain}: " + (
        f"sleeps after {days} day{'s' if days != 1 else ''} without visits, and wakes when someone opens it."
        if days else "idle sleep is off.")})

def _resume_timer_loop():
    next_idle = time.monotonic() + 60
    next_cache = time.monotonic() + 30
    while True:
        try:
            resume_due_sites()
        except Exception as e:
            print(f"resume timer: {e}", flush=True)
        if time.monotonic() >= next_idle:
            next_idle = time.monotonic() + IDLE_CHECK_EVERY
            try:
                with app.app_context():
                    check_idle_sites()
            except Exception as e:
                print(f"idle check: {e}", flush=True)
        if time.monotonic() >= next_cache:
            next_cache = time.monotonic() + CACHE_SYNC_EVERY
            try:
                sync_cache_rules()
            except Exception as e:
                print(f"cache sync: {e}", flush=True)
        time.sleep(20)

def start_resume_timer():
    threading.Thread(target=_resume_timer_loop, name="resume-timer", daemon=True).start()

# ── Edit metadata (project group / systemd service name) ─────────────────────
@app.route("/api/edit", methods=["POST"])
@login_required
def edit():
    data = request.json
    subdomain, svc, err = get_service_or_error(data)
    if err:
        return err

    fields = {}
    if "project" in data:
        fields["project"] = (data.get("project") or "").strip()[:60]
    if "service_name" in data:
        unit = (data.get("service_name") or "").strip()
        if unit and not valid_unit(unit):
            return jsonify({"ok": False, "error": "Invalid systemd service name."})
        fields["service_name"] = unit
    if not fields:
        return jsonify({"ok": False, "error": "Nothing to update."})

    update_service(subdomain, **fields)

    # The node starts and stops the site's systemd unit, so it needs the unit
    # name too — otherwise Pause on a remote site would leave the app running.
    node = svc_node(svc)
    if is_remote(node) and "service_name" in fields:
        ok, res = node_api(node, "POST", "/agent/edit",
                           {"key": subdomain, "service_name": fields["service_name"]})
        if not ok:
            return jsonify({"ok": True,
                            "message": f"{subdomain} updated here, but node '{node}' did not accept it: {res}"})
    return jsonify({"ok": True, "message": f"{subdomain} updated."})

# ── Path extensions (site.example.com/<path>) ───────────────────────────────
def regen_config_with_rollback(subdomain, svc):
    """Rewrite a site's nginx config; if nginx rejects it, restore the old one.
    Returns True on success."""
    cfg_path = f"{NGINX_SITES}/{subdomain}"
    old = None
    if os.path.exists(cfg_path):
        with open(cfg_path) as f:
            old = f.read()
    write_site_config(subdomain, svc)
    ok, _ = reload_nginx(subdomain)
    if not ok and old is not None:
        log(subdomain, "Nginx rejected new config — rolling back.", "ERROR")
        with open(cfg_path, "w") as f:
            f.write(old)
        reload_nginx(subdomain)
    return ok

@app.route("/api/ext/add", methods=["POST"])
@login_required
def ext_add():
    data = request.json
    subdomain, svc, err = get_service_or_error(data)
    if err:
        return err
    aerr = adopted_error(svc, 'add path extensions')
    if aerr:
        return aerr
    guard = remote_only_error(svc, "Path extensions")
    if guard:
        return guard
    if svc.get("status") == "paused":
        return jsonify({"ok": False, "error": "Resume the site before editing its extensions."})

    path     = (data.get("path") or "").strip().strip("/").lower()
    repo_url = (data.get("repo_url") or "").strip()
    ok, port = parse_port(data.get("port"))
    if not ok:
        return jsonify({"ok": False, "error": port})
    if not valid_ext_path(path):
        return jsonify({"ok": False, "error": "Path can only contain lowercase letters, numbers, and hyphens."})
    if not repo_url and not port:
        return jsonify({"ok": False, "error": "Give a repo URL (static) and/or a port (dynamic)."})
    if path in (svc.get("extensions") or {}):
        return jsonify({"ok": False, "error": f"/{path} already exists on {subdomain}."})

    root = ext_web_root(subdomain, path)
    ext = {"path": path, "repo_url": repo_url, "port": port,
           "web_root": root, "status": "deploying",
           "added_at": datetime.now().isoformat()}

    def do_add():
        log(subdomain, f"Adding extension /{path} → {svc_fqdn(subdomain, svc)}/{path}")
        if repo_url:
            ok, _ = run_cmd(git_cmd(f"clone {repo_url} {root}"), name=subdomain)
            if not ok:
                log(subdomain, f"Git clone for /{path} failed — aborting.", "ERROR")
                with config_lock:
                    cfg = load_config()
                    cfg["services"][subdomain]["extensions"][path]["status"] = "error"
                    save_config(cfg)
                return
            run_cmd(f"sudo chown -R www-data:www-data {root}", name=subdomain)

        with config_lock:
            cfg = load_config()
            cur = cfg["services"].get(subdomain)
            if not cur:
                return
            ok = regen_config_with_rollback(subdomain, cur)
            cur["extensions"][path]["status"] = "online" if ok else "error"
            save_config(cfg)
        log(subdomain, f"Extension /{path} is live." if ok else f"Extension /{path} failed — nginx rejected the config.",
            "INFO" if ok else "ERROR")

    with config_lock:
        cfg = load_config()
        cfg["services"][subdomain].setdefault("extensions", {})[path] = ext
        save_config(cfg)

    threading.Thread(target=do_add, daemon=True).start()
    return jsonify({"ok": True, "message": f"Adding /{path} to {svc_fqdn(subdomain, svc)} — check logs."})

@app.route("/api/ext/update", methods=["POST"])
@login_required
def ext_update():
    data = request.json
    subdomain, svc, err = get_service_or_error(data)
    if err:
        return err
    guard = remote_only_error(svc, "Path extensions")
    if guard:
        return guard
    path = (data.get("path") or "").strip().strip("/").lower()
    ext = (svc.get("extensions") or {}).get(path)
    if not ext:
        return jsonify({"ok": False, "error": "Extension not found."})
    if not ext.get("repo_url"):
        return jsonify({"ok": False, "error": "This extension has no repo to pull."})

    def do_update():
        log(subdomain, f"Updating extension /{path}")
        ok, _ = run_cmd(git_cmd("pull"), cwd=ext["web_root"], name=subdomain)
        if ok:
            run_cmd(f"sudo chown -R www-data:www-data {ext['web_root']}", name=subdomain)
        log(subdomain, f"Extension /{path} updated." if ok else f"git pull for /{path} failed.",
            "INFO" if ok else "ERROR")

    threading.Thread(target=do_update, daemon=True).start()
    return jsonify({"ok": True, "message": f"Updating /{path} — check logs."})

@app.route("/api/ext/remove", methods=["POST"])
@login_required
def ext_remove():
    data = request.json
    subdomain, svc, err = get_service_or_error(data)
    if err:
        return err
    guard = remote_only_error(svc, "Path extensions")
    if guard:
        return guard
    if svc.get("status") == "paused":
        return jsonify({"ok": False, "error": "Resume the site before editing its extensions."})
    path = (data.get("path") or "").strip().strip("/").lower()
    ext = (svc.get("extensions") or {}).get(path)
    if not ext:
        return jsonify({"ok": False, "error": "Extension not found."})

    log(subdomain, f"Removing extension /{path}")
    if ext.get("service_name"):
        systemctl_unit("stop", ext["service_name"], subdomain)
    root = ext.get("web_root", "")
    if re.match(rf'^{WWW_ROOT}/[a-z0-9.\-]+(--[a-z0-9\-]+)?$', root):
        run_cmd(f"sudo rm -rf {root}", name=subdomain)

    with config_lock:
        cfg = load_config()
        cur = cfg["services"].get(subdomain)
        if not cur:
            return jsonify({"ok": False, "error": "Service not found."})
        cur.get("extensions", {}).pop(path, None)
        ok = regen_config_with_rollback(subdomain, cur)
        save_config(cfg)

    if not ok:
        return jsonify({"ok": False, "error": f"/{path} removed from config, but the Nginx reload failed — check logs."})
    log(subdomain, f"Extension /{path} removed.")
    return jsonify({"ok": True, "message": f"/{path} removed from {svc_fqdn(subdomain, svc)}."})

# ── Redirects ─────────────────────────────────────────────────────────────────
@app.route("/api/redirect/add", methods=["POST"])
@login_required
def redirect_add():
    data = request.json
    subdomain = (data.get("subdomain") or "").strip().strip(".").lower()
    domain    = (data.get("domain") or DOMAIN).strip().lower()
    project   = (data.get("project") or "").strip()
    preserve  = bool(data.get("preserve_path"))

    if not valid_domain(domain):
        return jsonify({"ok": False, "error": f"Unknown domain '{domain}'."})
    if not valid_site_name(subdomain):
        return jsonify({"ok": False, "error": "Invalid subdomain."})
    ok, target = normalize_redirect_target(data.get("target"))
    if not ok:
        return jsonify({"ok": False, "error": target})

    key  = service_key(subdomain, domain)
    fqdn = make_fqdn(subdomain, domain)

    with config_lock:
        cfg = load_config()
        if key in cfg.get("services", {}):
            return jsonify({"ok": False, "error": f"'{fqdn}' already exists."})

        svc = {
            "repo_url": "",
            "subdomain": subdomain,
            "domain": domain,
            "fqdn": fqdn,
            "web_root": "",
            "port": None,
            "project": project,
            "service_name": "",
            "extensions": {},
            "redirect_to": target,
            "preserve_path": preserve,
            "status": "online",
            "cf_record_id": None,
            "deployed_at": datetime.now().isoformat(),
        }
        log(key, f"Adding redirect {fqdn} → {target}")
        write_site_config(key, svc)
        nginx_ok, _ = reload_nginx(key)
        if not nginx_ok:
            remove_nginx_config(key)
            reload_nginx(key)
            return jsonify({"ok": False, "error": "Nginx rejected the redirect config — nothing was added."})

        cfg.setdefault("services", {})[key] = svc
        save_config(cfg)

    dns_ok, result = cf_add_dns(subdomain, domain)
    if dns_ok:
        update_service(key, cf_record_id=result)
        log(key, "DNS record created.")
    else:
        log(key, f"DNS failed: {result} — add manually if needed.", "WARN")

    log(key, f"Redirect live → {fqdn} → {target}")
    return jsonify({"ok": True, "message": f"{fqdn} now redirects to {target}"})

@app.route("/api/redirect/edit", methods=["POST"])
@login_required
def redirect_edit():
    data = request.json
    subdomain, svc, err = get_service_or_error(data)
    if err:
        return err
    if not svc.get("redirect_to"):
        return jsonify({"ok": False, "error": "That site is not a redirect."})
    ok, target = normalize_redirect_target(data.get("target"))
    if not ok:
        return jsonify({"ok": False, "error": target})
    preserve = bool(data.get("preserve_path"))

    with config_lock:
        cfg = load_config()
        cur = cfg.get("services", {}).get(subdomain)
        if not cur:
            return jsonify({"ok": False, "error": "Service not found."})
        cur["redirect_to"] = target
        cur["preserve_path"] = preserve
        if not regen_config_with_rollback(subdomain, cur):
            return jsonify({"ok": False, "error": "Nginx rejected the new redirect — nothing changed."})
        save_config(cfg)

    log(subdomain, f"Redirect updated → {target}")
    return jsonify({"ok": True, "message": f"{svc_fqdn(subdomain, svc)} now redirects to {target}"})

# ── Convert a site (no re-upload: files stay put, only nginx/DNS change) ─────
@app.route("/api/convert/extension", methods=["POST"])
@login_required
def convert_to_extension():
    data = request.json
    subdomain, svc, err = get_service_or_error(data)
    if err:
        return err
    aerr = adopted_error(svc, 'move it')
    if aerr:
        return aerr
    guard = remote_only_error(svc, "Converting a site")
    if guard:
        return guard
    parent_name = (data.get("parent") or "").strip().lower()
    path = (data.get("path") or "").strip().strip("/").lower()

    if not valid_ext_path(path):
        return jsonify({"ok": False, "error": "Path can only contain lowercase letters, numbers, and hyphens."})
    if parent_name == subdomain:
        return jsonify({"ok": False, "error": "A site can't become an extension of itself."})
    if svc.get("extensions"):
        return jsonify({"ok": False, "error": "Remove this site's own extensions first."})
    if svc.get("redirect_to"):
        return jsonify({"ok": False, "error": "Redirects can't become extensions — remove it and add a new one instead."})
    if svc.get("status") == "paused":
        return jsonify({"ok": False, "error": "Resume this site before converting it."})

    with config_lock:
        cfg = load_config()
        cur    = cfg.get("services", {}).get(subdomain)
        parent = cfg.get("services", {}).get(parent_name)
        if not cur:
            return jsonify({"ok": False, "error": "Service not found."})
        if not parent:
            return jsonify({"ok": False, "error": "Parent site not found."})
        if parent.get("status") == "paused":
            return jsonify({"ok": False, "error": "Resume the parent site before converting."})
        guard = remote_only_error(parent, "Nesting under a site on another node")
        if guard:
            return guard
        if path in (parent.get("extensions") or {}):
            return jsonify({"ok": False, "error": f"/{path} already exists on {parent_name}."})

        # Reuse the existing files/port/service — nothing is moved or re-cloned
        parent.setdefault("extensions", {})[path] = {
            "path": path,
            "repo_url": cur.get("repo_url", ""),
            "port": cur.get("port"),
            "web_root": cur.get("web_root", f"{WWW_ROOT}/{subdomain}"),
            "service_name": cur.get("service_name", ""),
            "status": "online",
            "added_at": datetime.now().isoformat(),
        }
        old_fqdn    = svc_fqdn(subdomain, cur)
        parent_fqdn = svc_fqdn(parent_name, parent)
        log(parent_name, f"Converting site {old_fqdn} into extension /{path}")
        if not regen_config_with_rollback(parent_name, parent):
            return jsonify({"ok": False, "error": "Nginx rejected the parent's new config — conversion aborted, nothing changed."})

        # Retire the old standalone server block
        remove_nginx_config(subdomain)
        reload_nginx(subdomain)

        record_id  = cur.get("cf_record_id")
        old_domain = svc_domain(cur)
        del cfg["services"][subdomain]
        save_config(cfg)

    if record_id:
        if cf_delete_dns(record_id, old_domain):
            log(parent_name, f"Old DNS record for {old_fqdn} removed.")
        else:
            log(parent_name, f"Could not remove old DNS record for {old_fqdn} — delete it manually.", "WARN")

    log(parent_name, f"Conversion complete → https://{parent_fqdn}/{path}/")
    return jsonify({"ok": True, "message": f"{old_fqdn} is now {parent_fqdn}/{path}/"})

@app.route("/api/convert/detach", methods=["POST"])
@login_required
def detach_extension():
    """Revert: turn a path extension back into its own standalone site."""
    data = request.json
    subdomain, svc, err = get_service_or_error(data)   # subdomain = the parent
    if err:
        return err
    aerr = adopted_error(svc, 'move it')
    if aerr:
        return aerr
    guard = remote_only_error(svc, "Detaching an extension")
    if guard:
        return guard
    path = (data.get("path") or "").strip().strip("/").lower()
    new  = (data.get("new_subdomain") or "").strip().strip(".").lower()

    if not valid_subdomain(new):
        return jsonify({"ok": False, "error": "Invalid new subdomain name."})
    if svc.get("status") == "paused":
        return jsonify({"ok": False, "error": "Resume the site before detaching an extension."})

    with config_lock:
        cfg = load_config()
        parent = cfg.get("services", {}).get(subdomain)
        ext = (parent or {}).get("extensions", {}).get(path)
        if not ext:
            return jsonify({"ok": False, "error": "Extension not found."})
        # A detached extension stays on whichever domain its parent is on
        new_domain = svc_domain(parent)
        new_key    = service_key(new, new_domain)
        new_fqdn   = make_fqdn(new, new_domain)
        if new_key in cfg["services"]:
            return jsonify({"ok": False, "error": f"'{new_fqdn}' already exists."})

        log(subdomain, f"Detaching /{path} → standalone site {new_fqdn} (files stay in place)")
        new_svc = {
            "repo_url": ext.get("repo_url", ""),
            "subdomain": new,
            "domain": new_domain,
            "fqdn": new_fqdn,
            "web_root": ext.get("web_root", ext_web_root(subdomain, path)),
            "port": ext.get("port"),
            "project": parent.get("project", ""),
            "service_name": ext.get("service_name", ""),
            "extensions": {},
            "status": "online",
            "cf_record_id": None,
            "deployed_at": ext.get("added_at") or datetime.now().isoformat(),
        }

        # Bring the standalone server block up first
        write_site_config(new_key, new_svc)
        ok, _ = reload_nginx(subdomain)
        if not ok:
            remove_nginx_config(new_key)
            reload_nginx(subdomain)
            return jsonify({"ok": False, "error": "Nginx rejected the new site config — detach aborted, nothing changed."})

        # Then drop the extension from the parent
        parent["extensions"].pop(path, None)
        if not regen_config_with_rollback(subdomain, parent):
            remove_nginx_config(new_key)
            reload_nginx(subdomain)
            return jsonify({"ok": False, "error": "Nginx rejected the parent's config — detach aborted, nothing changed."})

        cfg["services"][new_key] = new_svc
        save_config(cfg)

    ok, result = cf_add_dns(new, new_domain)
    if ok:
        update_service(new_key, cf_record_id=result)
        log(new_key, f"DNS record for {new_fqdn} created.")
    else:
        log(new_key, f"DNS for {new_fqdn} failed: {result} — add manually if needed.", "WARN")

    log(new_key, f"Detach complete → https://{new_fqdn}")
    return jsonify({"ok": True, "message": f"/{path} is now its own site: {new_fqdn}"})

@app.route("/api/convert/subdomain", methods=["POST"])
@login_required
def convert_to_subdomain():
    data = request.json
    subdomain, svc, err = get_service_or_error(data)
    if err:
        return err
    aerr = adopted_error(svc, 'move it')
    if aerr:
        return aerr
    guard = remote_only_error(svc, "Renaming or moving a site")
    if guard:
        return guard
    new = (data.get("new_subdomain") or "").strip().strip(".").lower()
    # Omitting "domain" keeps the site where it is; passing another configured
    # domain moves it across (files stay put — only nginx + DNS change).
    new_domain = (data.get("domain") or svc_domain(svc)).strip().lower()

    if not valid_domain(new_domain):
        return jsonify({"ok": False, "error": f"Unknown domain '{new_domain}'."})
    if not valid_site_name(new):
        return jsonify({"ok": False, "error": "Invalid new subdomain name."})
    if svc.get("status") == "paused":
        return jsonify({"ok": False, "error": "Resume this site before converting it."})

    old_domain = svc_domain(svc)
    old_fqdn   = svc_fqdn(subdomain, svc)
    new_key    = service_key(new, new_domain)
    new_fqdn   = make_fqdn(new, new_domain)

    if new_key == subdomain:
        return jsonify({"ok": False, "error": "That's already this site's name."})

    with config_lock:
        cfg = load_config()
        cur = cfg.get("services", {}).get(subdomain)
        if not cur:
            return jsonify({"ok": False, "error": "Service not found."})
        if new_key in cfg["services"]:
            return jsonify({"ok": False, "error": f"'{new_fqdn}' already exists."})

        log(subdomain, f"Renaming {old_fqdn} → {new_fqdn} (files stay in place)")
        cur["subdomain"] = new
        cur["domain"]    = new_domain
        cur["fqdn"]      = new_fqdn

        # Bring the new server block up first; only then retire the old one
        write_site_config(new_key, cur)
        ok, _ = reload_nginx(subdomain)
        if not ok:
            remove_nginx_config(new_key)
            reload_nginx(subdomain)
            return jsonify({"ok": False, "error": "Nginx rejected the new config — conversion aborted, nothing changed."})

        remove_nginx_config(subdomain)
        reload_nginx(subdomain)

        old_record = cur.get("cf_record_id")
        cfg["services"][new_key] = cur
        del cfg["services"][subdomain]
        save_config(cfg)

    # Carry the log history over to the new name
    try:
        if os.path.exists(f"{LOG_DIR}/{subdomain}.log") and not os.path.exists(f"{LOG_DIR}/{new_key}.log"):
            os.rename(f"{LOG_DIR}/{subdomain}.log", f"{LOG_DIR}/{new_key}.log")
    except OSError:
        pass

    # DNS: add the new record, then drop the old one
    ok, result = cf_add_dns(new, new_domain)
    if ok:
        update_service(new_key, cf_record_id=result)
        log(new_key, f"DNS record for {new_fqdn} created.")
    else:
        update_service(new_key, cf_record_id=None)
        log(new_key, f"DNS for {new_fqdn} failed: {result} — add manually if needed.", "WARN")
    if old_record:
        if cf_delete_dns(old_record, old_domain):
            log(new_key, f"Old DNS record for {old_fqdn} removed.")
        else:
            log(new_key, f"Could not remove old DNS record for {old_fqdn} — delete it manually.", "WARN")

    log(new_key, f"Conversion complete → https://{new_fqdn}")
    return jsonify({"ok": True, "message": f"{old_fqdn} is now {new_fqdn}"})

# ── Logs ──────────────────────────────────────────────────────────────────────
def _log_ts(line):
    """Sort key for a log line: its leading [YYYY-MM-DD HH:MM:SS] stamp.

    Lines without one sort first rather than blowing up — a log is a debugging
    aid, and a malformed line must not take the whole panel down."""
    return line[1:20] if line.startswith("[") else ""

@app.route("/api/logs/<subdomain>")
@login_required
def logs(subdomain):
    if not valid_subdomain(subdomain):
        return jsonify({"all": [], "errors": []})
    lines = read_log(subdomain)

    # A site on a worker node logs in two places: here (deploy start, DNS,
    # tunnel) and on the node (clone, nginx). await_node mirrors the node's
    # lines across verbatim, so merging on the exact line de-duplicates the
    # overlap and still picks up anything logged there since.
    svc  = load_config().get("services", {}).get(subdomain) or {}
    node = svc_node(svc)
    if is_remote(node):
        ok, data = node_api(node, "GET", f"/agent/logs/{subdomain}", timeout=8)
        if ok:
            merged = dict.fromkeys(l if l.endswith("\n") else l + "\n"
                                   for l in lines + data.get("all", []))
            lines = sorted(merged, key=_log_ts)[-400:]
        else:
            lines = lines + [f"[WARN] Could not reach node '{node}': {data}\n"]

    errors = [l for l in lines if "[ERROR]" in l or "[WARN]" in l]
    return jsonify({"all": lines, "errors": errors})

@app.route("/api/status")
@login_required
def status():
    cfg = load_config()
    services = cfg.get("services", {})
    # Surface the resolved hostname on every service so API clients (the CLI,
    # the dashboard) never have to reimplement the legacy-record fallback.
    for key, svc in services.items():
        svc.setdefault("domain", svc_domain(svc))
        svc["fqdn"] = svc_fqdn(key, svc)
        svc["node"] = svc_node(svc)
        svc["cache"] = site_cache_state(svc)
    return jsonify(services)

@app.route("/api/public/status")
def public_status():
    """Unauthenticated status feed for an external status page.

    Deliberately narrow: only allowlisted sites, and only name/url/status —
    never repo URLs, ports, web roots, systemd unit names or record IDs.
    Returns 404 when the allowlist is empty so it can't be probed for the
    full service list."""
    if not PUBLIC_STATUS:
        return jsonify({"error": "Not found"}), 404

    cfg = load_config()
    sites = []
    for key, svc in sorted(cfg.get("services", {}).items()):
        if key.lower() not in PUBLIC_STATUS:
            continue
        status = svc.get("status", "unknown")
        sites.append({
            "name":   key,
            "url":    f"https://{svc_fqdn(key, svc)}",
            # Collapse internal states to something meaningful to a visitor
            "status": status if status in ("online", "paused") else "offline",
        })

    resp = jsonify({
        "checked_at": datetime.now().isoformat(timespec="seconds"),
        "online":     sum(1 for s in sites if s["status"] == "online"),
        "total":      len(sites),
        "sites":      sites,
    })
    # Read-only public data — allow the static site on another origin to read it
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Cache-Control"] = "public, max-age=30"
    return resp

@app.route("/api/authcheck")
@login_required
def authcheck():
    """Session probe for nginx's auth_request, which guards the other Pis'
    dashboards at deploy.example.com/<node>/ so one login covers the fleet.

    It has to be under /api/ : login_required answers /api/* with a 401, and
    everything else with a 302 to the login page — and auth_request reads a
    302 as success, which would leave those dashboards wide open."""
    return "", 204

@app.route("/api/nodes")
@login_required
def nodes():
    """Every machine this ProxDeploy can deploy to, and whether it is up.

    Each remote node is contacted with a short timeout — the dashboard polls
    this, and one sleeping Pi must not stall the whole page."""
    cfg = load_config().get("services", {})
    counts = {}
    for key, svc in cfg.items():
        counts[svc_node(svc)] = counts.get(svc_node(svc), 0) + 1

    out = []
    for name in sorted(NODES, key=lambda n: (n != LOCAL_NODE, n)):
        info = NODES[name]
        row = {"name": name, "label": info["label"], "dashboard": info["dashboard"],
               "local": info["local"], "url": info["url"],
               "sites": counts.get(name, 0), "tunnel_id": info["tunnel_id"],
               "online": None, "version": None, "sysinfo": None, "error": None}
        if info["local"]:
            row["online"] = True
            row["version"] = "controller"
        else:
            ok, data = node_api(name, "GET", "/agent/ping", timeout=5)
            if ok:
                row["online"], row["version"] = True, data.get("version")
                ok2, sysinfo_data = node_api(name, "GET", "/agent/sysinfo", timeout=5)
                if ok2:
                    row["sysinfo"] = sysinfo_data
            else:
                row["online"], row["error"] = False, data
        out.append(row)
    return jsonify({"default": LOCAL_NODE, "nodes": out})

@app.route("/api/domains")
@login_required
def domains():
    """Which domains this ProxDeploy can deploy to, and whether each is usable."""
    return jsonify({
        "default": DOMAIN,
        "domains": [
            {"name": name,
             "zone_id": bool(zone_for(name)),
             "apex_ready": bool(CF_TUNNEL_ID),
             "in_tunnel": domain_in_tunnel(name)}
            for name in sorted(DOMAINS)
        ],
    })

@app.route("/api/domains/check", methods=["POST"])
@login_required
def domains_check():
    """Dry run for the Add-domain dialog. Changes nothing, so it's safe to
    call while the field is still being typed into."""
    data    = request.json or {}
    domain  = (data.get("domain") or "").strip().strip(".").lower()
    zone_id = (data.get("zone_id") or "").strip().lower() or None

    if not valid_new_domain(domain):
        return jsonify({"ok": False, "error": "That doesn't look like a domain name."})
    if zone_id and not ZONE_ID_RE.match(zone_id):
        return jsonify({"ok": False, "error": "A Cloudflare zone ID is 32 hex characters."})

    return jsonify({"ok": True, **inspect_domain(domain, zone_id)})

@app.route("/api/domains/add", methods=["POST"])
@login_required
def domains_add():
    """Connect a new domain end to end.

    Ordering is deliberate. The zone check is the only hard prerequisite —
    without a readable zone, nothing about the domain can work — so it fails
    the whole request. The tunnel edit is a *soft* failure that still leaves
    the domain configured, matching how deploys treat a failed DNS call: get
    as far as you can, then say plainly what's left to do by hand. A domain
    that's configured but unrouted deploys nothing; one that's routed but
    unconfigured would answer for a domain ProxDeploy doesn't know it owns.

    Nothing here restarts ProxDeploy. DOMAINS is updated in memory as well as
    in .env, so the new domain is usable immediately and still there after a
    reboot — restarting mid-request would kill the response and, worse, any
    deploy running in a background thread."""
    data    = request.json or {}
    domain  = (data.get("domain") or "").strip().strip(".").lower()
    zone_id = (data.get("zone_id") or "").strip().lower() or None

    if not valid_new_domain(domain):
        return jsonify({"ok": False, "error": "That doesn't look like a domain name."})
    if zone_id and not ZONE_ID_RE.match(zone_id):
        return jsonify({"ok": False, "error": "A Cloudflare zone ID is 32 hex characters."})
    if domain in DOMAINS:
        return jsonify({"ok": False, "error": f"{domain} is already connected."})

    # 1. The zone, and a token that can actually see it.
    if zone_id:
        name, status, err = cf_zone_check(zone_id, domain)
        if err:
            return jsonify({"ok": False, "error": err})
        if (name or "").lower() != domain:
            return jsonify({"ok": False,
                            "error": f"Zone {zone_id} belongs to {name}, not {domain}."})
    else:
        zone_id, status, err = cf_lookup_zone(domain)
        if err:
            return jsonify({"ok": False, "error": err})

    log("_domains", f"Connecting {domain} (zone {zone_id}, status {status})")

    warnings = []
    if status and status != "active":
        # Cloudflare says the nameservers haven't finished moving. Everything
        # below still works; the domain just won't resolve until they do.
        warnings.append(
            f"Cloudflare reports this zone as '{status}' — point the domain's "
            f"nameservers at Cloudflare and it'll go live once they propagate.")

    # 2. Persist, then take effect immediately without a restart.
    pairs = [f"{d}:{z}" for d, z in sorted(DOMAINS.items())] + [f"{domain}:{zone_id}"]
    try:
        env_set("DOMAINS", ",".join(pairs))
    except Exception as e:
        log("_domains", f"Could not write .env: {e}", "ERROR")
        return jsonify({"ok": False, "error": f"Couldn't write .env: {e}"})
    DOMAINS[domain] = zone_id

    # 3. Route it through the tunnel — soft failure, see the docstring.
    tunnel_ok, tunnel_msg = tunnel_add_domain(domain, name="_domains")
    if not tunnel_ok:
        warnings.append(
            f"{tunnel_msg} Until the tunnel routes {domain} and *.{domain}, "
            f"sites deployed there will 404.")
    log("_domains", f"{domain} connected. Tunnel: {tunnel_msg}",
        "INFO" if tunnel_ok else "WARN")

    return jsonify({
        "ok": True,
        "domain": domain,
        "zone_id": zone_id,
        "zone_status": status,
        "in_tunnel": tunnel_ok,
        "warnings": warnings,
        "message": f"{domain} is connected — it's now in the domain picker.",
    })

# ── Per-site resources ────────────────────────────────────────────────────────
_disk_cache = {}  # web_root -> (timestamp, mb)

def disk_usage_mb(web_root):
    if not web_root or not os.path.isdir(web_root):
        return None
    now = time.time()
    cached = _disk_cache.get(web_root)
    if cached and now - cached[0] < 120:
        return cached[1]
    try:
        out = subprocess.run(["du", "-sm", web_root], capture_output=True,
                             text=True, timeout=20)
        mb = int(out.stdout.split()[0]) if out.returncode == 0 else None
    except Exception:
        mb = None
    _disk_cache[web_root] = (now, mb)
    return mb

def unit_stats(unit):
    """CPU %, RSS MB and uptime for a site's systemd service (no sudo needed)."""
    if not valid_unit(unit):
        return None
    if not unit.endswith(".service"):
        unit += ".service"
    try:
        out = subprocess.run(
            ["systemctl", "show", unit, "-p", "MainPID,ActiveState,ActiveEnterTimestampMonotonic"],
            capture_output=True, text=True, timeout=10)
        props = dict(l.split("=", 1) for l in out.stdout.splitlines() if "=" in l)
        active = props.get("ActiveState") == "active"
        pid = int(props.get("MainPID", "0") or 0)
        stats = {"active": active, "cpu": None, "ram_mb": None, "uptime_s": None}
        if active:
            mono = int(props.get("ActiveEnterTimestampMonotonic", "0") or 0)
            if mono:
                with open("/proc/uptime") as f:
                    up_now = float(f.read().split()[0])
                stats["uptime_s"] = max(0, int(up_now - mono / 1_000_000))
        if active and pid > 0:
            ps = subprocess.run(["ps", "-o", "%cpu=,rss=", "-p", str(pid)],
                                capture_output=True, text=True, timeout=10)
            if ps.returncode == 0 and ps.stdout.strip():
                cpu, rss = ps.stdout.split()
                stats["cpu"] = float(cpu)
                stats["ram_mb"] = round(int(rss) / 1024, 1)
        return stats
    except Exception:
        return None

@app.route("/api/resources")
@login_required
def resources():
    cfg = load_config()
    out = {}

    # One round trip per remote node rather than one per site on it.
    remote = {}
    for name, svc in cfg.get("services", {}).items():
        node = svc_node(svc)
        if is_remote(node) and node not in remote:
            ok, data = node_api(node, "GET", "/agent/resources", timeout=10)
            remote[node] = data if ok else {}

    for name, svc in cfg.get("services", {}).items():
        node = svc_node(svc)
        if is_remote(node):
            info = remote.get(node, {}).get(name) or {
                "disk_mb": None, "cpu": None, "ram_mb": None,
                "uptime_s": None, "unit_active": None,
            }
            out[name] = info
            continue

        info = {
            "disk_mb": disk_usage_mb(svc.get("web_root")),
            "cpu": None, "ram_mb": None, "uptime_s": None, "unit_active": None,
        }
        unit = svc.get("service_name") or ""
        if unit:
            st = unit_stats(unit)
            if st:
                info.update({
                    "cpu": st["cpu"], "ram_mb": st["ram_mb"],
                    "uptime_s": st["uptime_s"], "unit_active": st["active"],
                })
        out[name] = info
    return jsonify(out)

# ── System info ───────────────────────────────────────────────────────────────
@app.route("/api/sysinfo")
@login_required
def sysinfo():
    def read_stat():
        with open("/proc/stat") as f:
            fields = f.readline().split()
        idle  = int(fields[4]) + int(fields[5])
        total = sum(int(x) for x in fields[1:])
        return idle, total

    idle1, total1 = read_stat()
    time.sleep(0.25)
    idle2, total2 = read_stat()
    delta_total = total2 - total1
    cpu_pct = round(100 * (1 - (idle2 - idle1) / delta_total), 1) if delta_total else 0.0

    mem = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, v = line.split(":", 1)
            mem[k.strip()] = int(v.split()[0])
    ram_total = mem["MemTotal"] // 1024
    ram_avail = mem["MemAvailable"] // 1024
    ram_used  = ram_total - ram_avail
    ram_pct   = round(100 * ram_used / ram_total, 1) if ram_total else 0.0

    st = os.statvfs("/")
    disk_total = st.f_blocks * st.f_frsize // (1024 ** 2)
    disk_free  = st.f_bavail * st.f_frsize // (1024 ** 2)

    # Same shape as a node agent's /agent/sysinfo, so the machine page and the
    # fleet tiles show every Pi the same way.
    return jsonify({
        "node":         LOCAL_NODE,
        "cpu_percent":  cpu_pct,
        "ram_used_mb":  ram_used,
        "ram_total_mb": ram_total,
        "ram_percent":  ram_pct,
        "disk_used_mb": disk_total - disk_free,
        "disk_total_mb": disk_total,
    })

def _unit_active(unit):
    try:
        out = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, timeout=8)
        return out.stdout.strip() == "active"
    except (subprocess.SubprocessError, OSError):
        return None

def tunnel_units():
    """Every cloudflared service on this machine (one per tunnel)."""
    try:
        out = subprocess.run(["systemctl", "list-units", "cloudflared*.service", "--type=service",
                              "--all", "--no-legend", "--plain"], capture_output=True, text=True, timeout=8)
        units = sorted({line.split()[0].removesuffix(".service") for line in out.stdout.splitlines()
                        if line.strip() and not line.split()[0].startswith("cloudflared-update")})
        return units or ["cloudflared"]
    except (subprocess.SubprocessError, OSError):
        return ["cloudflared"]

def tunnel_connections(unit):
    """Edge connections registered in the tunnel's recent log, or None."""
    try:
        out = subprocess.run(["journalctl", "-u", unit, "-n", "200", "--no-pager", "-q"],
                             capture_output=True, text=True, timeout=10)
        return out.stdout.count("Registered tunnel connection") or None
    except (subprocess.SubprocessError, OSError):
        return None

def ready_connections():
    for port in range(20241, 20246):
        try:
            r = requests.get(f"http://127.0.0.1:{port}/ready", timeout=1)
            n = r.json().get("readyConnections")
            if isinstance(n, int):
                return n or None
        except (requests.RequestException, ValueError):
            continue
    return None

@app.route("/api/machine/health")
@login_required
def machine_health():
    """This machine's serving stack, in the same shape as a node agent's
    /agent/health (plus the controller as its own process)."""
    with open("/proc/uptime") as f:
        up = int(float(f.read().split()[0]))
    units = tunnel_units()
    tunnels = [{"unit": u, "active": _unit_active(u), "connections": tunnel_connections(u)}
               for u in units]
    if len(tunnels) == 1 and tunnels[0]["connections"] is None:
        # No journal access (the app's user isn't in systemd-journal). With a
        # single tunnel, cloudflared's own metrics server says the same thing,
        # live: it listens on the first free port from 20241.
        tunnels[0]["connections"] = ready_connections()
    return jsonify({
        "node": LOCAL_NODE, "hostname": os.uname().nodename, "uptime_s": up,
        "nginx": _unit_active("nginx"),
        "cloudflared": all(t["active"] for t in tunnels),
        "tunnel_connections": sum(t["connections"] or 0 for t in tunnels) or None,
        "tunnels": tunnels,
        "process": "proxdeploy", "version": "Controller",
    })

@app.route("/machine")
@login_required
def machine():
    """This Pi's own page: the same machine page every node agent serves."""
    return render_template(
        "machine.html", node=LOCAL_NODE, hostname=os.uname().nodename, role="controller",
        ctl=url_for("index"), static_base=url_for("static", filename=""),
        urls={"sysinfo": url_for("sysinfo"), "health": url_for("machine_health"),
              "resources": url_for("resources")})

# ── Health monitor ────────────────────────────────────────────────────────────
def monitor_targets():
    """Every site the monitor should check, as a visitor would reach it."""
    cfg = load_config()
    return [{"key": key, "fqdn": svc_fqdn(key, svc), "status": svc.get("status", ""),
             "node": svc_node(svc), "pause_status": pausepages.status_of(svc.get("pause_page"))}
            for key, svc in cfg.get("services", {}).items()]

def tunnel_settings(path):
    """protocol / post-quantum from a cloudflared config.yml, without a YAML
    dependency: both are plain top-level scalars."""
    out = {"pq": None, "protocol": None}
    try:
        text = Path(path).read_text()
    except OSError:
        return out
    m = re.search(r"^post-quantum:\s*(\S+)", text, re.M)
    out["pq"] = bool(m and m.group(1).strip("'\"").lower() in ("true", "yes", "on"))
    m = re.search(r"^protocol:\s*(\S+)", text, re.M)
    out["protocol"] = m.group(1).strip("'\"") if m else "auto"
    return out

def monitor_tunnels():
    """Tunnel post-quantum status per node. Only this machine's config can be
    read; a remote node's tunnel is reported as unknown (None)."""
    out = {}
    for name, info in NODES.items():
        out[name] = tunnel_settings(TUNNEL_CONFIG) if info["local"] else {"pq": None, "protocol": None}
    return out

@app.route("/api/health")
@login_required
def health():
    return jsonify(monitor.snapshot())

@app.route("/api/health/check", methods=["POST"])
@login_required
def health_check_now():
    monitor.check_now()
    return jsonify({"ok": True, "message": "Checking every site now. Results appear within a minute."})

@app.route("/api/health/test-alert", methods=["POST"])
@login_required
def health_test_alert():
    errors = monitor.send_test()
    if errors:
        return jsonify({"ok": False, "error": "; ".join(errors)})
    return jsonify({"ok": True, "message": "Test alert sent."})

def start_monitor():
    if os.environ.get("MONITOR", "1") == "0":
        return
    monitor.start(monitor_targets, monitor_tunnels, log)

# ── Restart ───────────────────────────────────────────────────────────────────
@app.route("/api/restart", methods=["POST"])
@login_required
def restart_service():
    subdomain, svc, err = get_service_or_error(request.json)
    if err:
        return err

    log(subdomain, "Manual restart requested.")

    node = svc_node(svc)
    if is_remote(node):
        ok, res = node_api(node, "POST", "/agent/restart", {"key": subdomain})
        if not ok:
            log(subdomain, f"Node '{node}' could not restart the site: {res}", "ERROR")
            return jsonify({"ok": False, "error": res})
        log(subdomain, "Restart complete.")
        return jsonify({"ok": True, "message": f"{subdomain} restarted on {node}."})

    # If a systemd service name is registered, restart it first
    svc_name = svc.get("service_name", "")
    if svc_name:
        if not systemctl_unit("restart", svc_name, subdomain):
            return jsonify({"ok": False, "error": f"Failed to restart '{svc_name}' — check logs."})

    ok, _ = reload_nginx(subdomain)
    if not ok:
        log(subdomain, "Nginx reload failed.", "ERROR")
        return jsonify({"ok": False, "error": "Nginx reload failed — check logs."})

    log(subdomain, "Restart complete.")
    return jsonify({"ok": True, "message": f"{subdomain} restarted."})

if __name__ == "__main__":
    os.makedirs(LOG_DIR, exist_ok=True)
    os.makedirs(SERVICES_DIR, exist_ok=True)
    cleanup_stale_statuses()
    start_monitor()
    start_resume_timer()
    # Loopback by default: cloudflared and nginx both reach the dashboard on
    # localhost, and nothing else on the LAN needs to. setup.sh writes PORT.
    app.run(host=os.environ.get("BIND", "127.0.0.1"),
            port=int(os.environ.get("PORT", "2096")), debug=False)

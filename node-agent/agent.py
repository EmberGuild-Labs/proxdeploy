"""proxdeploy-agent — the worker half of ProxDeploy.

ProxDeploy on the controller Pi owns the things there can only be one of:
config.json, Cloudflare DNS, the domain list, the dashboard. This agent owns
the things that are per-machine: the cloned repo, the nginx vhost, the site's
systemd unit. The controller decides *what* should exist on this node; the
agent is what actually makes it exist.

It deliberately knows nothing about Cloudflare, domains, or zone IDs — it is
handed a finished FQDN and does local work with it. That keeps the blast
radius small: a bug here can break sites on this node and nowhere else.

Auth is a single shared key in the X-API-Key header, compared in constant
time. The agent listens on the LAN because the controller is a different
machine, so the key is the whole security boundary — keep it in .env (mode
600) and off the internet.
"""

import os
import re
import json
import time
import secrets
import subprocess
import threading
from datetime import datetime
from functools import wraps
from pathlib import Path

from flask import Flask, request, jsonify, render_template
from werkzeug.middleware.proxy_fix import ProxyFix

app = Flask(__name__)
# The controller's nginx mounts this agent under a path (for example
# https://deploy.example.com/node1/) and
# sends X-Forwarded-Prefix; ProxyFix makes url_for and redirects respect it.
# Every fetch() in the template is relative for the same reason.
app.wsgi_app = ProxyFix(app.wsgi_app, x_prefix=1, x_proto=1)

# ── Config ────────────────────────────────────────────────────────────────────
BASE_DIR      = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE   = os.path.join(BASE_DIR, "config.json")
LOG_DIR       = os.path.join(BASE_DIR, "logs")
WWW_ROOT      = "/var/www"
NGINX_SITES   = "/etc/nginx/sites-available"
NGINX_ENABLED = "/etc/nginx/sites-enabled"
# Custom paused pages (rendered by the controller, see its pausepages.py).
# Must be readable by nginx and writable by this agent.
PAUSE_DIR     = os.environ.get("PAUSE_PAGES_DIR", "/var/www/_proxdeploy-paused")
PAUSE_STATUSES = (403, 404, 410, 503)
PAUSE_MAX_BYTES = 200_000

NODE_NAME    = os.environ.get("NODE_NAME", "node")
AGENT_PORT   = int(os.environ.get("AGENT_PORT", "2097"))
AGENT_KEY    = os.environ.get("AGENT_API_KEY", "")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")

AGENT_VERSION = "1.5.0"

# Same shapes the controller validates against — a bad value should be rejected
# at both ends, not just the one that happens to be reachable.
KEY_RE  = re.compile(r'^[a-z0-9][a-z0-9.\-]*$')
FQDN_RE = re.compile(r'^(?!-)[a-z0-9\-]{1,63}(?<!-)(\.(?!-)[a-z0-9\-]{1,63}(?<!-))+$')
UNIT_RE = re.compile(r'^[A-Za-z0-9@_.\-]+$')

config_lock = threading.RLock()


# ── Config file ───────────────────────────────────────────────────────────────
def load_config():
    with config_lock:
        if not os.path.exists(CONFIG_FILE):
            return {"services": {}}
        try:
            with open(CONFIG_FILE) as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return {"services": {}}


def save_config(cfg):
    """Atomic write — a half-written config.json would lose the node's whole
    idea of what it is hosting."""
    with config_lock:
        tmp = CONFIG_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(cfg, f, indent=2)
        os.replace(tmp, CONFIG_FILE)


def get_service(key):
    return load_config().get("services", {}).get(key)


def put_service(key, **fields):
    with config_lock:
        cfg = load_config()
        cfg.setdefault("services", {}).setdefault(key, {}).update(fields)
        save_config(cfg)
        return cfg["services"][key]


def drop_service(key):
    with config_lock:
        cfg = load_config()
        cfg.get("services", {}).pop(key, None)
        save_config(cfg)


# ── Logging ───────────────────────────────────────────────────────────────────
def log(name, line, level="INFO"):
    os.makedirs(LOG_DIR, exist_ok=True)
    if GITHUB_TOKEN:
        # git errors echo the tokenised remote URL — never let it reach a file
        line = line.replace(GITHUB_TOKEN, "***")
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(os.path.join(LOG_DIR, f"{name}.log"), "a") as f:
        f.write(f"[{ts}] [{level}] [{NODE_NAME}] {line}\n")


def read_log(name):
    path = os.path.join(LOG_DIR, f"{name}.log")
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return f.readlines()[-200:]


# ── Shell ─────────────────────────────────────────────────────────────────────
def run_cmd(cmd, cwd=None, name=None, timeout=300):
    try:
        result = subprocess.run(cmd, shell=True, capture_output=True,
                                text=True, cwd=cwd, timeout=timeout)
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
    """Transparently authenticate github.com for private repos, without ever
    writing the token into the clone's .git/config."""
    # safe.directory=*: clones are owned by www-data but pulled by root, which
    # git otherwise rejects as "dubious ownership" (the Aug 28 update failures).
    base = "sudo git -c safe.directory=*"
    if GITHUB_TOKEN:
        rewrite = (f"-c url.https://x-access-token:{GITHUB_TOKEN}@github.com/"
                   f".insteadOf=https://github.com/")
        return f"{base} {rewrite} {args}"
    return f"{base} {args}"


def reload_nginx(name=None):
    return run_cmd("sudo nginx -t && sudo systemctl reload nginx", name=name)


def systemctl_unit(action, unit, name):
    if not unit or not UNIT_RE.match(unit):
        log(name, f"Invalid systemd unit name: {unit!r}", "ERROR")
        return False
    if not unit.endswith(".service"):
        unit += ".service"
    ok, _ = run_cmd(f"sudo systemctl {action} {unit}", name=name)
    log(name, f"systemctl {action} {unit} {'succeeded' if ok else 'FAILED'}",
        "INFO" if ok else "ERROR")
    return ok


# ── Nginx config generation ───────────────────────────────────────────────────
# Kept byte-for-byte compatible with the controller's generator so that a site
# behaves identically whichever node it lands on. If you change one, change
# both — regression.py on the Mac diffs them.

# Visit logs for idle sleep (the controller decides when a site sleeps). The
# map and log format live in this file, installed once with sudo; without it a
# vhost must not name them, or nginx -t fails.
VISITS_CONF = "/etc/nginx/conf.d/proxdeploy-visits.conf"
# Static sites: Cloudflare may keep a copy for 10 minutes (the controller
# clears it after every change); browsers always check back. Same value as
# the controller's cfcache.CACHE_CONTROL.
CACHE_CONTROL = "public, max-age=0, s-maxage=600, stale-while-revalidate=60, stale-if-error=86400"
VISITS_DIR = "/var/log/nginx"


def visit_log_lines(key, track):
    if not track or not os.path.exists(VISITS_CONF):
        return ""
    # A server-level access_log replaces the inherited one, so name both.
    return (f"\n    access_log /var/log/nginx/access.log;"
            f"\n    access_log {VISITS_DIR}/visits-{key}.log pd_visit if=$pd_visit;\n")


def write_nginx_config(key, fqdn, web_root, port=None, track=False):
    visits = visit_log_lines(key, track)
    if port:
        block = f"""server {{
    listen 80;
    server_name {fqdn};
{visits}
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
    absolute_redirect off;

    error_page 404 /404.html;
    location = /404.html {{ internal; }}

    location / {{
        try_files $uri $uri/ =404;
        add_header Cache-Control "{CACHE_CONTROL}";
    }}

    location ~* \\.(zip|tar\\.gz|gz|dmg|exe|AppImage|deb|rpm|apk|pdf)$ {{
        add_header Content-Disposition "attachment";
    }}
}}
"""
    return _install_vhost(key, block)


PAUSED_HTML = (
    "<!doctype html><html lang=en><head><meta charset=utf-8>"
    "<meta name=viewport content=\"width=device-width,initial-scale=1\">"
    "<meta name=color-scheme content=\"light dark\"><title>Paused</title>"
    "<style>:root{--bg:#f5f5f7;--fg:#1d1d1f;--mute:#6e6e73}"
    "@media (prefers-color-scheme:dark){:root{--bg:#000;--fg:#f5f5f7;--mute:#98989d}}"
    "body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--fg);"
    "font:17px/1.47 -apple-system,BlinkMacSystemFont,system-ui,sans-serif;text-align:center;padding:24px}"
    "i{display:block;width:12px;height:12px;border-radius:50%;background:#ff9f0a;margin:0 auto 20px;"
    "box-shadow:0 0 0 6px rgba(255,159,10,.18)}"
    "h1{font-size:32px;line-height:1.1;letter-spacing:-.02em;font-weight:700;margin:0 0 8px}"
    "p{color:var(--mute);margin:0;max-width:28em}"
    "</style></head><body><main><i></i><h1>This site is paused</h1>"
    "<p>It has been switched off for now to save resources. Check back soon.</p></main></body></html>"
)


def direct_tunnel_port(fqdn):
    """The local port a cloudflared ingress rule sends this exact hostname to,
    when that rule skips nginx (anything but port 80). None for sites that go
    through nginx. Same logic as the controller's."""
    rule = re.compile(r'^\s*-\s*hostname:\s*["\']?([^"\'\s]+)["\']?\s*\n\s*service:\s*["\']?'
                      r'https?://(?:localhost|127\.0\.0\.1)(?::(\d+))?', re.M)
    for path in sorted(str(p) for p in Path("/etc").glob("cloudflared*/config.yml")):
        try:
            text = Path(path).read_text()
        except OSError:
            continue
        for host, port in rule.findall(text):
            if host.lower() == fqdn.lower() and port and port != "80":
                return int(port)
    return None


def _direct_listen(direct_port):
    return f"\n    listen 127.0.0.1:{int(direct_port)};" if direct_port else ""


def write_paused_config(key, fqdn, direct_port=None):
    block = f"""server {{
    listen 80;{_direct_listen(direct_port)}
    server_name {fqdn};

    location / {{
        default_type text/html;
        return 503 '{PAUSED_HTML}';
    }}
}}
"""
    return _install_vhost(key, block)


def pause_page_path(key):
    return os.path.join(PAUSE_DIR, f"{key}.html")


def write_custom_paused_config(key, fqdn, status, html, direct_port=None):
    """A paused page chosen on the controller: served from a file with its own
    status, so nothing in the page text can reach nginx's config syntax."""
    os.makedirs(PAUSE_DIR, mode=0o755, exist_ok=True)
    path = pause_page_path(key)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(html)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    retry = "\n        add_header Retry-After 3600 always;" if status == 503 else ""
    block = f"""server {{
    listen 80;{_direct_listen(direct_port)}
    server_name {fqdn};

    error_page {status} /__proxdeploy_paused.html;
    location = /__proxdeploy_paused.html {{
        internal;
        alias {path};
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
    return _install_vhost(key, block)


def remove_pause_page(key):
    try:
        os.remove(pause_page_path(key))
    except OSError:
        pass


def _install_vhost(key, block):
    cfg_path = os.path.join(NGINX_SITES, key)
    with open(cfg_path, "w") as f:
        f.write(block)
    link = os.path.join(NGINX_ENABLED, key)
    if not os.path.lexists(link):
        os.symlink(cfg_path, link)
    return cfg_path


def write_site_config(key, svc):
    return write_nginx_config(key, svc["fqdn"], svc.get("web_root", f"{WWW_ROOT}/{key}"),
                              port=int(svc["port"]) if svc.get("port") else None,
                              track=svc.get("track_visits"))


def remove_nginx_config(key):
    # lexists, not exists — a dangling symlink left in sites-enabled makes
    # `nginx -t` fail for every site on the node, not just this one.
    for path in (os.path.join(NGINX_ENABLED, key), os.path.join(NGINX_SITES, key)):
        if os.path.lexists(path):
            os.remove(path)
    remove_pause_page(key)


# ── Auth ──────────────────────────────────────────────────────────────────────
def require_key(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        sent = request.headers.get("X-API-Key", "")
        if not AGENT_KEY or not secrets.compare_digest(sent, AGENT_KEY):
            return jsonify({"ok": False, "error": "Unauthorized"}), 401
        return f(*args, **kwargs)
    return wrapper


def validated(data):
    """Pull (key, fqdn) out of a request body, or return an error response."""
    key = (data.get("key") or "").strip().lower()
    if not key or not KEY_RE.match(key):
        return None, None, jsonify({"ok": False, "error": f"Invalid site key {key!r}."})
    fqdn = (data.get("fqdn") or "").strip().lower()
    if fqdn and not FQDN_RE.match(fqdn):
        return None, None, jsonify({"ok": False, "error": f"Invalid fqdn {fqdn!r}."})
    return key, fqdn, None


# ── Health ────────────────────────────────────────────────────────────────────
@app.route("/agent/ping")
@require_key
def ping():
    return jsonify({
        "ok": True,
        "node": NODE_NAME,
        "version": AGENT_VERSION,
        "hostname": os.uname().nodename,
        "services": len(load_config().get("services", {})),
    })


@app.route("/agent/sysinfo")
@require_key
def sysinfo():
    def read_stat():
        with open("/proc/stat") as f:
            fields = f.readline().split()
        return int(fields[4]) + int(fields[5]), sum(int(x) for x in fields[1:])

    idle1, total1 = read_stat()
    time.sleep(0.25)
    idle2, total2 = read_stat()
    dt = total2 - total1
    cpu_pct = round(100 * (1 - (idle2 - idle1) / dt), 1) if dt else 0.0

    mem = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, v = line.split(":", 1)
            mem[k.strip()] = int(v.split()[0])
    ram_total = mem["MemTotal"] // 1024
    ram_avail = mem["MemAvailable"] // 1024
    ram_used = ram_total - ram_avail

    st = os.statvfs("/")
    disk_total = st.f_blocks * st.f_frsize // (1024 ** 2)
    disk_free = st.f_bavail * st.f_frsize // (1024 ** 2)

    return jsonify({
        "node": NODE_NAME,
        "cpu_percent": cpu_pct,
        "ram_used_mb": ram_used,
        "ram_total_mb": ram_total,
        "ram_percent": round(100 * ram_used / ram_total, 1) if ram_total else 0.0,
        "disk_used_mb": disk_total - disk_free,
        "disk_total_mb": disk_total,
    })


def _unit_active(unit):
    try:
        out = subprocess.run(["systemctl", "is-active", unit],
                             capture_output=True, text=True, timeout=8)
        return out.stdout.strip() == "active"
    except (subprocess.SubprocessError, OSError):
        return None


@app.route("/agent/health")
@require_key
def health():
    """What a person actually wants to know about this machine: are the three
    things that make it serve traffic all running?"""
    with open("/proc/uptime") as f:
        up = int(float(f.read().split()[0]))
    # Every cloudflared tunnel on this machine (a node may run more than one). Same shape as
    # the controller's /api/machine/health, so both machine pages match.
    tunnels = [{"unit": u, "active": _unit_active(u), "connections": _tunnel_connections(u)}
               for u in _tunnel_units()]

    return jsonify({
        "node": NODE_NAME,
        "hostname": os.uname().nodename,
        "version": AGENT_VERSION,
        "uptime_s": up,
        "nginx": _unit_active("nginx"),
        "cloudflared": all(t["active"] for t in tunnels),
        "tunnel_connections": sum(t["connections"] or 0 for t in tunnels) or None,
        "tunnels": tunnels,
        "process": os.environ.get("AGENT_SERVICE", "proxdeploy-agent"),
        "services": len(load_config().get("services", {})),
    })


def _tunnel_units():
    try:
        out = subprocess.run(["systemctl", "list-units", "cloudflared*.service", "--type=service",
                              "--all", "--no-legend", "--plain"], capture_output=True, text=True, timeout=8)
        units = sorted({line.split()[0].removesuffix(".service") for line in out.stdout.splitlines()
                        if line.strip() and not line.split()[0].startswith("cloudflared-update")})
        return units or ["cloudflared"]
    except (subprocess.SubprocessError, OSError):
        return ["cloudflared"]


def _tunnel_connections(unit):
    try:
        out = subprocess.run(["journalctl", "-u", unit, "-n", "200", "--no-pager", "-q"],
                             capture_output=True, text=True, timeout=10)
        return out.stdout.count("Registered tunnel connection") or None
    except (subprocess.SubprocessError, OSError):
        return None


# ── Dashboard ─────────────────────────────────────────────────────────────────
@app.route("/")
@require_key
def dashboard():
    """The management page for this node.

    Served behind the controller's nginx, which checks the ProxDeploy session
    first and only then adds the X-API-Key header — so reaching this page at
    all already means an authenticated operator."""
    # The shared machine page (same template as the controller's /machine).
    # Paths are relative to where the controller's nginx mounts this agent.
    ctl = os.environ.get("CONTROLLER_PATH", "../")
    return render_template("machine.html", node=NODE_NAME, hostname=os.uname().nodename,
                           role=f"agent {AGENT_VERSION}", ctl=ctl, static_base=ctl + "static/",
                           urls={"sysinfo": "agent/sysinfo", "health": "agent/health",
                                 "resources": "agent/resources"})


# ── Deploy ────────────────────────────────────────────────────────────────────
@app.route("/agent/deploy", methods=["POST"])
@require_key
def deploy():
    data = request.json or {}
    key, fqdn, err = validated(data)
    if err:
        return err
    if not fqdn:
        return jsonify({"ok": False, "error": "fqdn is required."})

    repo_url = (data.get("repo_url") or "").strip()
    if not repo_url:
        return jsonify({"ok": False, "error": "repo_url is required."})
    port = data.get("port")
    if port not in (None, ""):
        try:
            port = int(port)
            assert 1 <= port <= 65535
        except (ValueError, TypeError, AssertionError):
            return jsonify({"ok": False, "error": "Port must be a number between 1 and 65535."})
    else:
        port = None
    unit = (data.get("service_name") or "").strip()
    if unit and not UNIT_RE.match(unit):
        return jsonify({"ok": False, "error": "Invalid systemd service name."})

    web_root = f"{WWW_ROOT}/{key}"
    if os.path.exists(web_root):
        return jsonify({"ok": False, "error": f"{web_root} already exists on {NODE_NAME}."})

    put_service(key, fqdn=fqdn, repo_url=repo_url, web_root=web_root,
                port=port, service_name=unit,
                status="deploying", deployed_at=None)

    def do_deploy():
        log(key, f"Deploying {repo_url} → {fqdn} on {NODE_NAME}")

        ok, _ = run_cmd(git_cmd(f"clone {repo_url} {web_root}"), name=key)
        if not ok:
            log(key, "git clone failed — aborting.", "ERROR")
            put_service(key, status="error")
            return

        run_cmd(f"sudo chown -R www-data:www-data {web_root}", name=key)

        try:
            write_nginx_config(key, fqdn, web_root, port=int(port) if port else None)
            log(key, "Nginx config written.")
        except OSError as e:
            log(key, f"Failed to write nginx config: {e}", "ERROR")
            put_service(key, status="error")
            return

        ok, _ = reload_nginx(key)
        if not ok:
            log(key, "Nginx reload failed.", "ERROR")
            put_service(key, status="error")
            return

        put_service(key, status="online", deployed_at=datetime.now().isoformat())
        log(key, f"Deploy complete on {NODE_NAME} → {fqdn}")

    threading.Thread(target=do_deploy, daemon=True).start()
    return jsonify({"ok": True, "message": f"Deploying {fqdn} on {NODE_NAME}."})


# ── Update ────────────────────────────────────────────────────────────────────
@app.route("/agent/update", methods=["POST"])
@require_key
def update():
    data = request.json or {}
    key, _, err = validated(data)
    if err:
        return err
    svc = get_service(key)
    if not svc:
        return jsonify({"ok": False, "error": f"{key} is not hosted on {NODE_NAME}."})

    # Pulling new code must not un-pause a site — its vhost stays on the
    # paused page, so reporting "online" afterwards would be wrong.
    was_paused = svc.get("status") == "paused"

    def do_update():
        put_service(key, status="updating")
        log(key, f"Updating {svc.get('fqdn', key)}")
        ok, _ = run_cmd(git_cmd("pull"), cwd=svc["web_root"], name=key)
        if not ok:
            log(key, "git pull failed.", "ERROR")
            put_service(key, status="error")
            return
        run_cmd(f"sudo chown -R www-data:www-data {svc['web_root']}", name=key)
        if svc.get("service_name") and not was_paused:
            systemctl_unit("restart", svc["service_name"], key)
        ok, _ = reload_nginx(key)
        log(key, "Nginx reloaded." if ok else "Nginx reload failed.",
            "INFO" if ok else "ERROR")
        put_service(key, status="paused" if was_paused else "online",
                    updated_at=datetime.now().isoformat())
        log(key, "Update complete.")

    threading.Thread(target=do_update, daemon=True).start()
    return jsonify({"ok": True, "message": f"Updating {key} on {NODE_NAME}."})


# ── Delete ────────────────────────────────────────────────────────────────────
@app.route("/agent/delete", methods=["POST"])
@require_key
def delete():
    data = request.json or {}
    key, _, err = validated(data)
    if err:
        return err
    svc = get_service(key)
    if not svc:
        # Idempotent: the controller may be cleaning up a half-failed deploy.
        remove_nginx_config(key)
        reload_nginx(key)
        return jsonify({"ok": True, "message": f"{key} was not on {NODE_NAME}; nothing to remove."})

    log(key, f"Removing {svc.get('fqdn', key)} from {NODE_NAME}")

    if svc.get("service_name"):
        systemctl_unit("stop", svc["service_name"], key)

    web_root = svc.get("web_root", "")
    # Only ever delete inside /var/www/<key> — never a path the controller
    # could talk us into by sending a crafted web_root.
    if re.match(rf'^{WWW_ROOT}/[a-z0-9.\-]+$', web_root):
        run_cmd(f"sudo rm -rf {web_root}", name=key)
    else:
        log(key, f"Refusing to delete suspicious path: {web_root!r}", "ERROR")

    remove_nginx_config(key)
    ok, _ = reload_nginx(key)
    drop_service(key)

    if not ok:
        return jsonify({"ok": False, "error": f"{key} removed, but nginx reload failed on {NODE_NAME}."})
    return jsonify({"ok": True, "message": f"{key} removed from {NODE_NAME}."})


# ── Pause / Resume / Restart ──────────────────────────────────────────────────
def unit_enabled(unit):
    if not unit or not UNIT_RE.match(unit):
        return False
    if not unit.endswith(".service"):
        unit += ".service"
    try:
        out = subprocess.run(["systemctl", "is-enabled", unit], capture_output=True, text=True, timeout=10)
        return out.stdout.strip() == "enabled"
    except Exception:
        return False


def answers_on(port, fqdn, status):
    """After a reload, check nginx really took over the app's port."""
    import urllib.request, urllib.error
    req = urllib.request.Request(f"http://127.0.0.1:{port}/", headers={"Host": fqdn})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status == status
    except urllib.error.HTTPError as e:
        return e.code == status
    except Exception:
        return False


@app.route("/agent/pause", methods=["POST"])
@require_key
def pause():
    """Pause a site, or change the page of an already paused one.

    Optional `status` + `html` carry a page rendered on the controller; without
    them the built-in paused page is used (older controllers). Pausing stops
    the site's app and switches it off at boot (switched back on at resume).
    When the site's tunnel rule skips nginx, nginx also answers on the app's
    port while it is paused, so visitors still see the page."""
    data = request.json or {}
    key, _, err = validated(data)
    if err:
        return err
    svc = get_service(key)
    if not svc:
        return jsonify({"ok": False, "error": f"{key} is not hosted on {NODE_NAME}."})

    html, status = data.get("html"), data.get("status")
    custom = html is not None
    if custom:
        if not isinstance(html, str) or len(html.encode()) > PAUSE_MAX_BYTES:
            return jsonify({"ok": False, "error": "Paused page is missing or too large."})
        if status not in PAUSE_STATUSES:
            return jsonify({"ok": False, "error": f"Paused page status must be one of {PAUSE_STATUSES}."})

    already = svc.get("status") == "paused"
    unit = svc.get("service_name") or ""
    direct = direct_tunnel_port(svc["fqdn"])
    disabled = list(svc.get("pause_disabled_units") or [])
    if unit and not already:
        systemctl_unit("stop", unit, key)
        if unit_enabled(unit) and systemctl_unit("disable", unit, key):
            disabled = [unit]
    try:
        if custom:
            write_custom_paused_config(key, svc["fqdn"], status, html, direct)
        else:
            write_paused_config(key, svc["fqdn"], direct)
            remove_pause_page(key)
    except OSError as e:
        return jsonify({"ok": False, "error": f"Could not write paused config: {e}"})

    ok, _ = reload_nginx(key)
    if not ok:
        # Put it back the way it was rather than leaving the site half-broken.
        log(key, "Nginx rejected paused config — rolling back.", "ERROR")
        if already:
            write_paused_config(key, svc["fqdn"], direct)
        else:
            write_site_config(key, svc)
            remove_pause_page(key)
        reload_nginx(key)
        if unit and not already:
            for u in disabled:
                systemctl_unit("enable", u, key)
            systemctl_unit("start", unit, key)
        return jsonify({"ok": False, "error": "Nginx reload failed — pause rolled back."})

    warning = ""
    if direct and not answers_on(direct, svc["fqdn"], status if custom else 503):
        warning = (f"Nginx could not take over port {direct} (is something else still using it?),"
                   " so visitors may see Cloudflare's error page instead.")
        log(key, warning, "WARN")
    put_service(key, status="paused", paused_at=svc.get("paused_at") if already else datetime.now().isoformat(),
                pause_disabled_units=disabled, pause_direct_port=direct)
    log(key, "Paused page updated." if already else "Site paused.")
    return jsonify({"ok": True, "page": custom, "direct_port": direct, "warning": warning,
                    "message": f"{key} {'page updated' if already else 'paused'} on {NODE_NAME}."})


@app.route("/agent/resume", methods=["POST"])
@require_key
def resume():
    data = request.json or {}
    key, _, err = validated(data)
    if err:
        return err
    svc = get_service(key)
    if not svc:
        return jsonify({"ok": False, "error": f"{key} is not hosted on {NODE_NAME}."})

    try:
        write_site_config(key, svc)
    except OSError as e:
        return jsonify({"ok": False, "error": f"Could not restore config: {e}"})
    # Reload first: a tunnel-direct site's app can only start once nginx has
    # let go of its port.
    ok, _ = reload_nginx(key)
    for u in svc.get("pause_disabled_units") or []:
        systemctl_unit("enable", u, key)
    if svc.get("service_name"):
        systemctl_unit("start", svc["service_name"], key)
    if not ok:
        return jsonify({"ok": False, "error": "Nginx reload failed on resume."})

    remove_pause_page(key)
    put_service(key, status="online", paused_at=None, pause_disabled_units=None, pause_direct_port=None)
    log(key, "Site resumed.")
    return jsonify({"ok": True, "message": f"{key} resumed on {NODE_NAME}."})


@app.route("/agent/restart", methods=["POST"])
@require_key
def restart():
    data = request.json or {}
    key, _, err = validated(data)
    if err:
        return err
    svc = get_service(key)
    if not svc:
        return jsonify({"ok": False, "error": f"{key} is not hosted on {NODE_NAME}."})

    log(key, "Manual restart requested.")
    if svc.get("service_name") and not systemctl_unit("restart", svc["service_name"], key):
        return jsonify({"ok": False, "error": f"Failed to restart {svc['service_name']}."})
    ok, _ = reload_nginx(key)
    if not ok:
        return jsonify({"ok": False, "error": "Nginx reload failed."})
    return jsonify({"ok": True, "message": f"{key} restarted on {NODE_NAME}."})


# ── Metadata ──────────────────────────────────────────────────────────────────
@app.route("/agent/edit", methods=["POST"])
@require_key
def edit():
    """The controller owns site metadata, but the agent needs its own copy of
    the fields it acts on — the systemd unit it starts and stops, and the port
    its vhost proxies to."""
    data = request.json or {}
    key, _, err = validated(data)
    if err:
        return err
    svc = get_service(key)
    if not svc:
        return jsonify({"ok": False, "error": f"{key} is not hosted on {NODE_NAME}."})

    fields = {}
    if "service_name" in data:
        unit = (data.get("service_name") or "").strip()
        if unit and not UNIT_RE.match(unit):
            return jsonify({"ok": False, "error": "Invalid systemd service name."})
        fields["service_name"] = unit
    if "port" in data:
        fields["port"] = data.get("port")
    if not fields:
        return jsonify({"ok": False, "error": "Nothing to update."})

    svc = put_service(key, **fields)
    # A changed port means the vhost is now pointing at the wrong process.
    if "port" in fields and svc.get("status") != "paused":
        write_site_config(key, svc)
        reload_nginx(key)
    return jsonify({"ok": True, "message": f"{key} updated on {NODE_NAME}."})


# ── Idle sleep: visit logs ────────────────────────────────────────────────────
@app.route("/agent/idle", methods=["POST"])
@require_key
def idle():
    """Turn a site's visit log on or off. The controller reads the logs' times
    through /agent/visits and pauses or resumes the site itself."""
    data = request.json or {}
    key, _, err = validated(data)
    if err:
        return err
    svc = get_service(key)
    if not svc:
        return jsonify({"ok": False, "error": f"{key} is not hosted on {NODE_NAME}."})
    enabled = bool(data.get("enabled"))
    if enabled and not os.path.exists(VISITS_CONF):
        return jsonify({"ok": False, "error": f"{NODE_NAME} can't log visits yet: {VISITS_CONF} is missing."})
    svc = put_service(key, track_visits=enabled or None)
    if svc.get("status") != "paused":
        try:
            write_site_config(key, svc)
        except OSError as e:
            return jsonify({"ok": False, "error": f"Could not rewrite the site's config: {e}"})
        ok, out = reload_nginx(key)
        if not ok:
            put_service(key, track_visits=None)
            write_site_config(key, get_service(key))
            reload_nginx(key)
            return jsonify({"ok": False, "error": "Nginx rejected the change, so it was undone."})
    return jsonify({"ok": True})


@app.route("/agent/visits")
@require_key
def visits():
    """Size and change time of each site's visit log (no need to read them)."""
    out = {}
    for key, svc in load_config().get("services", {}).items():
        if not svc.get("track_visits"):
            continue
        try:
            st = os.stat(os.path.join(VISITS_DIR, f"visits-{key}.log"))
            out[key] = {"size": st.st_size, "mtime": st.st_mtime}
        except OSError:
            out[key] = None
    return jsonify({"ok": True, "visits": out})


# ── Logs and resources ────────────────────────────────────────────────────────
@app.route("/agent/logs/<key>")
@require_key
def logs(key):
    key = key.strip().lower()
    if not KEY_RE.match(key):
        return jsonify({"all": [], "errors": []})
    lines = read_log(key)
    return jsonify({
        "all": lines,
        "errors": [l for l in lines if "[ERROR]" in l or "[WARN]" in l],
    })


_disk_cache = {}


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
    except (subprocess.SubprocessError, ValueError, IndexError):
        mb = None
    _disk_cache[web_root] = (now, mb)
    return mb


def unit_stats(unit):
    if not unit or not UNIT_RE.match(unit):
        return None
    if not unit.endswith(".service"):
        unit += ".service"
    try:
        out = subprocess.run(
            ["systemctl", "show", unit, "-p",
             "MainPID,ActiveState,ActiveEnterTimestampMonotonic"],
            capture_output=True, text=True, timeout=10)
        props = dict(l.split("=", 1) for l in out.stdout.splitlines() if "=" in l)
        active = props.get("ActiveState") == "active"
        pid = int(props.get("MainPID", "0") or 0)
        stats = {"active": active, "cpu": None, "ram_mb": None, "uptime_s": None}
        if active:
            mono = int(props.get("ActiveEnterTimestampMonotonic", "0") or 0)
            if mono:
                with open("/proc/uptime") as f:
                    stats["uptime_s"] = max(0, int(float(f.read().split()[0]) - mono / 1_000_000))
        if active and pid > 0:
            ps = subprocess.run(["ps", "-o", "%cpu=,rss=", "-p", str(pid)],
                                capture_output=True, text=True, timeout=10)
            if ps.returncode == 0 and ps.stdout.strip():
                cpu, rss = ps.stdout.split()
                stats["cpu"] = float(cpu)
                stats["ram_mb"] = round(int(rss) / 1024, 1)
        return stats
    except (subprocess.SubprocessError, ValueError, OSError):
        return None


@app.route("/agent/resources")
@require_key
def resources():
    out = {}
    for key, svc in load_config().get("services", {}).items():
        info = {"disk_mb": disk_usage_mb(svc.get("web_root")),
                "cpu": None, "ram_mb": None, "uptime_s": None, "unit_active": None}
        st = unit_stats(svc.get("service_name") or "")
        if st:
            info.update({"cpu": st["cpu"], "ram_mb": st["ram_mb"],
                         "uptime_s": st["uptime_s"], "unit_active": st["active"]})
        out[key] = info
    return jsonify(out)


@app.route("/agent/services")
@require_key
def services():
    """What this node believes it is hosting. The controller's config.json is
    authoritative; this is what you compare it against when they disagree."""
    return jsonify(load_config().get("services", {}))


# ── Startup ───────────────────────────────────────────────────────────────────
def cleanup_stale_statuses():
    """A restart mid-deploy would otherwise leave a site 'deploying' forever.
    Resolve it from what is actually on disk."""
    with config_lock:
        cfg = load_config()
        changed = False
        for key, svc in cfg.get("services", {}).items():
            if svc.get("status") in ("deploying", "updating"):
                svc["status"] = "online" if os.path.lexists(
                    os.path.join(NGINX_ENABLED, key)) else "error"
                changed = True
        if changed:
            save_config(cfg)


if __name__ == "__main__":
    if not AGENT_KEY:
        raise SystemExit("AGENT_API_KEY is not set — refusing to start without auth.")
    os.makedirs(LOG_DIR, exist_ok=True)
    cleanup_stale_statuses()
    app.run(host="0.0.0.0", port=AGENT_PORT, debug=False)

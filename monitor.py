"""Uptime and security monitor for every deployed site.

A background thread checks each site the way a visitor reaches it (HTTPS
through Cloudflare, so the whole chain is tested: DNS, edge, tunnel, nginx and
the app) and keeps the results in memory for the dashboard.

* Uptime, every MONITOR_INTERVAL seconds (default 300): one GET, no redirects
  followed. Any answer below 500 counts as up. A paused site is expected to
  answer its pause page's status (503, or 404/410) and is shown as paused,
  never alerted on.
* Security, every MONITOR_TLS_INTERVAL seconds (default 6 h): the TLS key
  exchange the edge negotiates (is it post-quantum, i.e. X25519MLKEM768?) and
  how many days the certificate has left. The local tunnel's config is read
  for `post-quantum: true` as well.

Alerts go out when a site has failed DOWN_AFTER checks in a row, when it
recovers, and when a certificate drops under CERT_WARN_DAYS. Destinations,
both optional, set in .env:

  NTFY_URL=https://ntfy.sh/<your-topic>      (NTFY_TOKEN=<token> if protected)
  ALERT_WEBHOOK_URL=<Discord or Slack incoming webhook>

With neither set, alerts are still written to logs/_monitor.log and shown in
the dashboard. State survives restarts in monitor_state.json, so a restart
does not re-send alerts that already went out.
"""

import json
import os
import re
import socket
import ssl
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import requests

INTERVAL       = int(os.environ.get("MONITOR_INTERVAL", "300"))
TLS_INTERVAL   = int(os.environ.get("MONITOR_TLS_INTERVAL", str(6 * 3600)))
DOWN_AFTER     = int(os.environ.get("MONITOR_DOWN_AFTER", "2"))
CERT_WARN_DAYS = int(os.environ.get("MONITOR_CERT_WARN_DAYS", "14"))
STARTUP_DELAY  = int(os.environ.get("MONITOR_STARTUP_DELAY", "60"))
TIMEOUT        = 10
WORKERS        = 6
STATE_FILE     = "monitor_state.json"
PQ_GROUPS      = {"X25519MLKEM768", "SecP256r1MLKEM768", "SecP384r1MLKEM1024",
                  "X25519Kyber768Draft00"}

NTFY_URL          = os.environ.get("NTFY_URL", "").strip()
NTFY_TOKEN        = os.environ.get("NTFY_TOKEN", "").strip()
ALERT_WEBHOOK_URL = os.environ.get("ALERT_WEBHOOK_URL", "").strip()

_lock = threading.RLock()
_wake = threading.Event()
_state = {"sites": {}, "alerts": [], "checked_at": None, "tls_checked_at": None,
          "tunnels": {}}
_hooks = {}   # targets(), tunnels(), log(name, line, level)
_started = False


def alerts_configured():
    return bool(NTFY_URL or ALERT_WEBHOOK_URL)


# ── Persistence ───────────────────────────────────────────────────────────────
def _load():
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
        if isinstance(data, dict):
            _state.update({k: data[k] for k in _state if k in data})
        # A failure streak from before a restart (often a power cut) says
        # nothing about now; start counting again.
        for rec in _state["sites"].values():
            rec["fails"] = 0
    except (OSError, ValueError):
        pass


def _save():
    tmp = STATE_FILE + ".tmp"
    with _lock:
        data = json.dumps(_state)
    with open(tmp, "w") as f:
        f.write(data)
    os.replace(tmp, STATE_FILE)


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── Alerts ────────────────────────────────────────────────────────────────────
def _send(title, message, priority="default", tags=""):
    """Deliver one alert. Returns a list of errors (empty = delivered).
    Never raises: a broken webhook must not stop checks."""
    errors = []
    if NTFY_URL:
        try:
            # HTTP headers are latin-1; an internationalised hostname must not crash this.
            h = {"Title": title.encode("ascii", "replace").decode(), "Priority": priority}
            if tags:
                h["Tags"] = tags
            if NTFY_TOKEN:
                h["Authorization"] = f"Bearer {NTFY_TOKEN}"
            r = requests.post(NTFY_URL, data=message.encode(), headers=h, timeout=10)
            if r.status_code >= 300:
                errors.append(f"ntfy HTTP {r.status_code}")
        except Exception as e:
            errors.append(f"ntfy {type(e).__name__}")
    if ALERT_WEBHOOK_URL:
        try:
            text = f"**{title}**\n{message}"
            # "content" is Discord's field, "text" is Slack's; each ignores the other.
            r = requests.post(ALERT_WEBHOOK_URL, json={"content": text, "text": text}, timeout=10)
            if r.status_code >= 300:
                errors.append(f"webhook HTTP {r.status_code}")
        except Exception as e:
            errors.append(f"webhook {type(e).__name__}")
    return errors


def _alert(kind, key, title, message, priority="default", tags=""):
    """Send and record an alert. Returns True if it was delivered (or there is
    nowhere to deliver it), False if delivery failed and it should be retried."""
    entry = {"at": _now(), "kind": kind, "site": key, "title": title, "message": message}
    errors = _send(title, message, priority, tags) if alerts_configured() else []
    if errors:
        entry["delivery_error"] = ", ".join(errors)
    with _lock:
        _state["alerts"] = ([entry] + _state["alerts"])[:50]
    _log(f"ALERT {kind} {key}: {title} — {message}"
         + (f" (delivery failed: {entry['delivery_error']})" if errors else ""),
         "WARN" if kind != "recovered" else "INFO")
    return not errors


def send_test():
    if not alerts_configured():
        return ["No alert destination is set. Add NTFY_URL or ALERT_WEBHOOK_URL to .env."]
    return _send("ProxDeploy test alert",
                 "Alerts are working. You'll hear from ProxDeploy here when a site goes down, "
                 "recovers, or its certificate is about to expire.", tags="white_check_mark")


def _log(line, level="INFO"):
    fn = _hooks.get("log")
    if fn:
        try:
            fn("_monitor", line, level)
        except Exception:
            pass


# ── Checks ────────────────────────────────────────────────────────────────────
def _check_http(fqdn):
    t0 = time.monotonic()
    try:
        r = requests.get(f"https://{fqdn}/", timeout=TIMEOUT, allow_redirects=False,
                         stream=True, headers={"User-Agent": "ProxDeploy-monitor/1"})
        code = r.status_code
        r.close()
        return code, round((time.monotonic() - t0) * 1000), None
    except requests.exceptions.SSLError:
        return None, None, "TLS error"
    except requests.exceptions.ConnectTimeout:
        return None, None, "Connect timeout"
    except requests.exceptions.ReadTimeout:
        return None, None, "Timed out"
    except requests.exceptions.ConnectionError:
        return None, None, "Connection failed"
    except requests.RequestException as e:
        return None, None, type(e).__name__


def _check_cert(fqdn):
    """Days left on the certificate the edge serves, and its expiry date."""
    ctx = ssl.create_default_context()
    try:
        with socket.create_connection((fqdn, 443), timeout=TIMEOUT) as sock:
            with ctx.wrap_socket(sock, server_hostname=fqdn) as tls:
                cert = tls.getpeercert()
        expires = datetime.fromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]), timezone.utc)
        days = (expires - datetime.now(timezone.utc)).days
        return days, expires.date().isoformat(), None
    except ssl.SSLCertVerificationError as e:
        return None, None, f"Invalid certificate ({e.verify_message})"
    except (OSError, ssl.SSLError, KeyError, ValueError) as e:
        return None, None, type(e).__name__


_local_pq = None


def _openssl_has_pq():
    """Can the local openssl offer X25519MLKEM768 at all? (OpenSSL 3.5+.)
    Without it, a classical result would say nothing about the edge."""
    global _local_pq
    if _local_pq is None:
        try:
            out = subprocess.run(["openssl", "list", "-kem-algorithms"], capture_output=True,
                                 timeout=10).stdout.decode(errors="replace")
            _local_pq = "ML-KEM-768" in out or "MLKEM768" in out.upper()
        except (OSError, subprocess.TimeoutExpired):
            _local_pq = False
    return _local_pq


def _s_client(fqdn, groups=None):
    cmd = ["openssl", "s_client", "-connect", f"{fqdn}:443", "-servername", fqdn]
    if groups:
        cmd += ["-groups", groups]
    try:
        out = subprocess.run(cmd, input=b"", capture_output=True,
                             timeout=TIMEOUT + 5).stdout.decode(errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"Negotiated TLS1\.3 group:\s*(\S+)", out) or re.search(r"Server Temp Key:\s*([^,\s]+)", out)
    return m.group(1) if m else None


def _check_group(fqdn):
    """The TLS key-exchange group the edge uses with a post-quantum-capable
    client, or None if that can't be determined from here. Python's ssl
    module does not expose this before 3.15, so ask the openssl binary.

    Offer only X25519MLKEM768 first: if the edge accepts it, it is
    post-quantum. If it refuses, ask again with the defaults to name the
    classical group it uses instead."""
    if not _openssl_has_pq():
        return None
    g = _s_client(fqdn, "X25519MLKEM768")
    if g:
        return g
    return _s_client(fqdn)


def _uptime_one(t):
    key, fqdn = t["key"], t["fqdn"]
    code, ms, err = _check_http(fqdn)
    paused = t.get("status") == "paused"
    up = code is not None and code < 500
    if paused and code == t.get("pause_status", 503):   # 503, or 404/410 for those pages
        state = "paused"
    elif up:
        state = "up"
    else:
        state = "down"

    with _lock:
        prev = _state["sites"].get(key, {})
        fails = 0 if state != "down" else prev.get("fails", 0) + 1
        rec = dict(prev)
        rec.update({"fqdn": fqdn, "state": state, "code": code, "ms": ms, "error": err,
                    "fails": fails, "checked_at": _now(),
                    "what": f"HTTP {code}" if code is not None else err})
        if prev.get("state") != state:
            rec["since"] = rec["checked_at"]
        _state["sites"][key] = rec


def _uptime_alerts(targets):
    """Decide alerts after a full pass, so a mass outage becomes one message.

    Only sites whose stored status is "online" alert: paused, deploying and
    failed deploys are the owner's own doing. A flag is set only once the
    alert is delivered, so a failed delivery is retried on the next pass."""
    with _lock:
        sites = {k: dict(v) for k, v in _state["sites"].items()}
    watched = [t for t in targets if t.get("status") == "online"]
    newly_down, recovered = [], []
    for t in targets:
        rec = sites.get(t["key"], {})
        if t.get("status") == "online" and rec.get("state") == "down" \
                and rec.get("fails", 0) >= DOWN_AFTER and not rec.get("down_alerted"):
            newly_down.append(t)
        elif rec.get("down_alerted") and rec.get("state") != "down":
            if rec.get("state") == "up" and t.get("status") == "online":
                recovered.append(t)
            else:   # paused or otherwise taken offline on purpose: no "back up" message
                _set_flag([t["key"]], "down_alerted", False)

    def many(group):
        return len(group) >= 3 and len(group) > len(watched) / 2

    if newly_down:
        if many(newly_down):
            names = ", ".join(t["fqdn"] for t in newly_down[:8]) + (" …" if len(newly_down) > 8 else "")
            ok = _alert("down", "*", f"{len(newly_down)} of {len(watched)} sites are down",
                        "So many at once usually means this machine, its network or its tunnel "
                        f"is the problem, not the sites. Down: {names}",
                        priority="urgent", tags="rotating_light")
            if ok:
                _set_flag([t["key"] for t in newly_down], "down_alerted", True)
        else:
            for t in newly_down:
                rec = sites[t["key"]]
                if _alert("down", t["key"], f"{t['fqdn']} is down",
                          f"{rec.get('what')} on {rec.get('fails')} checks in a row. https://{t['fqdn']}/",
                          priority="high", tags="rotating_light"):
                    _set_flag([t["key"]], "down_alerted", True)
    if recovered:
        if len(recovered) >= 3:
            if _alert("recovered", "*", f"{len(recovered)} sites are back up",
                      ", ".join(t["fqdn"] for t in recovered[:8]) + (" …" if len(recovered) > 8 else ""),
                      tags="white_check_mark"):
                _set_flag([t["key"] for t in recovered], "down_alerted", False)
        else:
            for t in recovered:
                if _alert("recovered", t["key"], f"{t['fqdn']} is back up",
                          f"Answering again ({sites[t['key']].get('what')}).", tags="white_check_mark"):
                    _set_flag([t["key"]], "down_alerted", False)


def _set_flag(keys, name, value):
    with _lock:
        for k in keys:
            if k in _state["sites"]:
                _state["sites"][k][name] = value


def _tls_one(t):
    key, fqdn = t["key"], t["fqdn"]
    days, expires, cert_err = _check_cert(fqdn)
    group = _check_group(fqdn)
    with _lock:
        rec = _state["sites"].setdefault(key, {"fqdn": fqdn})
        rec.update({"cert_days": days, "cert_expires": expires, "cert_error": cert_err,
                    "edge_group": group,
                    "edge_pq": (group in PQ_GROUPS) if group else None,
                    "tls_checked_at": _now()})
        warned_for = rec.get("cert_warned_for")
    if t.get("status") != "online":
        return
    if days is not None and days < CERT_WARN_DAYS and warned_for != expires:
        if _alert("cert", key, f"Certificate for {fqdn} expires in {days} day{'s' if days != 1 else ''}",
                  f"Expires {expires}.", priority="high", tags="warning"):
            _set_flag([key], "cert_warned_for", expires)


def _run(fn, targets):
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for t in targets:
            ex.submit(_safe, fn, t)


def _safe(fn, t):
    try:
        fn(t)
    except Exception as e:   # one odd site must not kill the loop
        _log(f"check of {t.get('key')} crashed: {type(e).__name__}: {e}", "ERROR")


def _loop():
    next_tls = 0
    # After a reboot the tunnel and the site units may still be starting.
    _wake.wait(STARTUP_DELAY)
    while True:
        force_tls = _wake.is_set()
        _wake.clear()
        try:
            targets = _hooks["targets"]()
            keys = {t["key"] for t in targets}
            with _lock:   # forget deleted sites
                for k in list(_state["sites"]):
                    if k not in keys:
                        del _state["sites"][k]
            _run(_uptime_one, targets)
            _uptime_alerts(targets)
            with _lock:
                _state["checked_at"] = _now()
            if force_tls or time.time() >= next_tls:
                _run(_tls_one, targets)
                next_tls = time.time() + TLS_INTERVAL
                with _lock:
                    _state["tls_checked_at"] = _now()
            tunnels = _hooks.get("tunnels")
            if tunnels:
                with _lock:
                    _state["tunnels"] = tunnels()
            _save()
        except Exception as e:
            _log(f"monitor pass failed: {type(e).__name__}: {e}", "ERROR")
        _wake.wait(INTERVAL)


def start(targets, tunnels=None, log=None):
    """Start the background thread once. targets() returns
    [{"key", "fqdn", "status"}]; tunnels() returns {node: {...}}."""
    global _started
    with _lock:
        if _started:
            return
        _started = True
    _hooks.update({"targets": targets, "tunnels": tunnels, "log": log})
    _load()
    threading.Thread(target=_loop, name="monitor", daemon=True).start()


def check_now():
    """Run a full pass (uptime and security) as soon as possible."""
    _wake.set()


def snapshot():
    with _lock:
        return json.loads(json.dumps({
            "running": _started,
            "interval": INTERVAL,
            "checked_at": _state["checked_at"],
            "tls_checked_at": _state["tls_checked_at"],
            "alerts_configured": alerts_configured(),
            "sites": _state["sites"],
            "tunnels": _state["tunnels"],
            "alerts": _state["alerts"][:20],
        }))

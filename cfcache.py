"""Cloudflare edge caching for static sites.

ProxDeploy keeps one cache rule per zone, identified by RULE_REF, that makes
every static site on that zone eligible for caching at Cloudflare. How long a
response stays cached is up to nginx, which sends CACHE_CONTROL on static
sites: Cloudflare keeps a copy for 10 minutes and may serve it for a day if
the Pi can't answer, while browsers always check back (a cheap 304). Paused
pages send no-store, so they are never cached.

After any change to a site (update, pause, resume, delete), ProxDeploy purges
that hostname, so visitors see the change at once instead of after 10 minutes.

The token needs two extra zone permissions: Cache Rules (edit) and Cache Purge.
Without them nothing here changes anything at Cloudflare; status() says why.
"""

import hashlib
import threading

import requests

API = "https://api.cloudflare.com/client/v4"
PHASE = "http_request_cache_settings"
RULE_REF = "proxdeploy_static_cache"
CACHE_CONTROL = "public, max-age=0, s-maxage=600, stale-while-revalidate=60, stale-if-error=86400"

_lock = threading.Lock()
_applied = {}   # zone_id -> hash of the hosts last written
_state = {}     # zone_id -> {"ok": bool, "hosts": int, "error": str}


def _h(token):
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def _err(r):
    try:
        errs = r.json().get("errors") or []
        msg = errs[0].get("message", "") if errs else ""
    except ValueError:
        msg = ""
    if r.status_code in (401, 403):
        return "the Cloudflare token can't edit cache rules (add Zone → Cache Rules: Edit and Cache Purge)"
    return f"Cloudflare said HTTP {r.status_code}{': ' + msg if msg else ''}"


def _rule(hosts):
    quoted = " ".join(f'"{h}"' for h in sorted(hosts))
    return {
        "ref": RULE_REF,
        "description": "ProxDeploy: cache static sites (managed automatically, edits are overwritten)",
        "expression": f"(http.host in {{{quoted}}})",
        "action": "set_cache_settings",
        "action_parameters": {"cache": True, "edge_ttl": {"mode": "respect_origin"},
                              "browser_ttl": {"mode": "respect_origin"}},
        "enabled": True,
    }


def sync_zone(zone_id, token, hosts, force=False):
    """Make the zone's ProxDeploy cache rule cover exactly `hosts`.
    Leaves every other cache rule in the zone alone. Returns (ok, message)."""
    hosts = sorted(set(hosts))
    digest = hashlib.sha256("\n".join(hosts).encode()).hexdigest()
    with _lock:
        if not force and _applied.get(zone_id) == digest:
            return True, "unchanged"
    url = f"{API}/zones/{zone_id}/rulesets/phases/{PHASE}/entrypoint"
    try:
        r = requests.get(url, headers=_h(token), timeout=20)
        if r.status_code == 404:
            rules = []
        elif not r.ok:
            raise RuntimeError(_err(r))
        else:
            rules = r.json()["result"].get("rules") or []
        keep = [{k: v for k, v in rule.items()
                 if k in ("ref", "description", "expression", "action", "action_parameters", "enabled")}
                for rule in rules if rule.get("ref") != RULE_REF]
        if hosts:
            keep.append(_rule(hosts))
        if not hosts and len(keep) == len(rules):
            ok = True          # nothing to add and nothing of ours to remove
        else:
            w = requests.put(url, headers=_h(token), json={"rules": keep}, timeout=20)
            if not w.ok:
                raise RuntimeError(_err(w))
            ok = True
    except (requests.RequestException, RuntimeError, KeyError, ValueError) as e:
        with _lock:
            _state[zone_id] = {"ok": False, "hosts": 0, "error": str(e)}
        return False, str(e)
    with _lock:
        _applied[zone_id] = digest
        _state[zone_id] = {"ok": ok, "hosts": len(hosts), "error": ""}
    return True, f"{len(hosts)} site{'s' if len(hosts) != 1 else ''} cached"


def purge_host(zone_id, token, fqdn):
    """Drop Cloudflare's copies of one site. Tries by hostname, then falls back
    to the site's home page. Returns (ok, message)."""
    url = f"{API}/zones/{zone_id}/purge_cache"
    try:
        r = requests.post(url, headers=_h(token), json={"hosts": [fqdn]}, timeout=20)
        if r.ok:
            return True, "purged"
        r2 = requests.post(url, headers=_h(token),
                           json={"files": [f"https://{fqdn}/", f"https://{fqdn}/index.html"]}, timeout=20)
        return (True, "purged the home page") if r2.ok else (False, _err(r2))
    except requests.RequestException as e:
        return False, str(e)


def status():
    """{zone_id: {"ok", "hosts", "error"}} from the last sync of each zone."""
    with _lock:
        return {z: dict(s) for z, s in _state.items()}

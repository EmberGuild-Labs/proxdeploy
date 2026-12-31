"""Brute-force protection for the login form and the X-API-Key header.

In-memory and per-process, which matches how ProxDeploy runs: one process
(`python app.py`, threaded). If it is ever run under several gunicorn workers,
each worker keeps its own counters, so the effective limit multiplies.

Two layers, both over a sliding WINDOW (default 15 minutes):

* Per client: after IP_MAX_FAILURES failures, that client gets HTTP 429 until
  its oldest failure ages out. IPv6 clients are counted per /64, because one
  attacker usually holds a whole /64 and could otherwise rotate through it.
* Global: after GLOBAL_MAX_FAILURES failures from everyone together, password
  logins are refused, which stops an attacker who rotates through many
  addresses. Two kinds of client are exempt from the global lock, so an
  attacker can't lock the owner out with it:
    - addresses that have logged in successfully before (remembered until
      the process restarts), and
    - the machine itself (the CLI, curling localhost over SSH).

Attempts are reserved atomically (`acquire`) before the password is checked,
so a burst of parallel requests can't all slip through before the first
failure is recorded. bcrypt checks are also capped at BCRYPT_SLOTS at a time,
so a flood can't pin the CPU.
"""

import ipaddress
import os
import threading
import time
from collections import deque

WINDOW              = int(os.environ.get("AUTH_WINDOW_SECONDS", "900"))   # 15 min
IP_MAX_FAILURES     = int(os.environ.get("AUTH_IP_MAX_FAILURES", "5"))
GLOBAL_MAX_FAILURES = int(os.environ.get("AUTH_GLOBAL_MAX_FAILURES", "100"))
BCRYPT_SLOTS        = 2

_lock = threading.Lock()
_by_client = {}      # bucket -> deque[timestamp]
_global = deque()    # timestamps of every failure
_trusted = set()     # buckets that have logged in successfully
bcrypt_gate = threading.BoundedSemaphore(BCRYPT_SLOTS)


def _is_loopback(addr):
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def client_ip(request):
    """The real visitor IP.

    The dashboard only listens on loopback, so visitors arrive from
    cloudflared (or nginx) on 127.0.0.1, with the visitor in CF-Connecting-IP
    or X-Real-IP. Those headers are trusted only from a loopback peer, so
    nobody on the network can spoof them. A process on the machine itself
    still could; that is accepted, since such a process can already read
    config.json."""
    peer = request.remote_addr or ""
    if _is_loopback(peer):
        for h in ("CF-Connecting-IP", "X-Real-IP"):
            v = (request.headers.get(h) or "").strip()
            if v and not _is_loopback(v):
                return v
    return peer


def _bucket(addr):
    """IPv4 per address, IPv6 per /64."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return addr
    if ip.version == 6:
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


def _prune(q, now):
    while q and now - q[0] > WINDOW:
        q.popleft()


def acquire(request):
    """Reserve one attempt. Returns (token, 0) if the caller may check a
    password now, or (None, seconds_to_wait) if it is locked out.

    The reservation counts as a failure until the caller passes the token to
    success(); that is what makes parallel bursts count."""
    addr = client_ip(request)
    b = _bucket(addr)
    now = time.time()
    with _lock:
        q = _by_client.setdefault(b, deque())
        _prune(q, now)
        _prune(_global, now)
        if len(q) >= IP_MAX_FAILURES:
            return None, max(1, int(WINDOW - (now - q[0])) + 1)
        exempt = _is_loopback(addr) or b in _trusted
        if len(_global) >= GLOBAL_MAX_FAILURES and not exempt:
            return None, max(1, int(WINDOW - (now - _global[0])) + 1)
        q.append(now)
        _global.append(now)
        # Bounded memory even if something sprays from many addresses.
        if len(_by_client) > 10000:
            for k in [k for k, v in _by_client.items() if not v or now - v[-1] > WINDOW]:
                _by_client.pop(k, None)
        return (b, now), 0


def success(token):
    """The password was right: drop the reservation and this client's
    failures, and exempt it from the global lock from now on."""
    b, ts = token
    with _lock:
        _by_client.pop(b, None)
        try:
            _global.remove(ts)
        except ValueError:
            pass
        _trusted.add(b)


def tries_left(request):
    with _lock:
        q = _by_client.get(_bucket(client_ip(request)), ())
        return max(0, IP_MAX_FAILURES - len(q))


def fmt_wait(seconds):
    m = (seconds + 59) // 60
    return f"{m} minute{'s' if m != 1 else ''}"

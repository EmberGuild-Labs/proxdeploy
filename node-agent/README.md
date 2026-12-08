# ProxDeploy node agent

ProxDeploy runs on one Pi, the **controller**. This agent runs on every other
machine you want to deploy to (a **node**) and does the local work the
controller asks for. You only need it if you have more than one Pi; a single Pi
needs nothing from this folder.

| The controller owns | A node owns |
|---|---|
| `config.json`, the one service registry | the cloned repo in `/var/www/<key>` |
| Cloudflare DNS records | the nginx vhost |
| the domain list and zone IDs | the site's own systemd unit |
| the dashboard and login | its own cloudflared tunnel |

The agent knows nothing about Cloudflare, domains or zone IDs. It is handed a
finished hostname and does local work with it, so a bug in here can only break
sites on that one node.

---

## How a deploy reaches a node

```
you  →  ProxDeploy on the controller
          ├─ writes config.json
          ├─ POST /agent/deploy  ──────►  agent on the node
          │                                 ├─ git clone → /var/www/<key>
          │                                 ├─ writes the nginx vhost
          │                                 └─ nginx -t && reload
          ├─ polls /agent/logs + /agent/services until it settles
          └─ creates the Cloudflare CNAME → the node's OWN tunnel
```

Visitors then never touch the controller:

```
visitor → Cloudflare → the node's tunnel → nginx on the node → the site
```

That is why each node needs its own cloudflared tunnel: a site on a node gets a
CNAME straight to `<node-tunnel-id>.cfargotunnel.com`.

---

## Install on a new node

Assumes Raspberry Pi OS Lite (Bookworm or newer) or Debian.

```bash
# 1. Packages
sudo apt update
sudo apt install -y git nginx python3-venv python3-pip curl ca-certificates

# 2. Files: copy this folder to the node, plus the shared machine page
mkdir -p ~/proxdeploy-agent/templates
cp agent.py requirements.txt .env.example proxdeploy-agent.service ~/proxdeploy-agent/
cp ../templates/machine.html ~/proxdeploy-agent/templates/

# 3. Virtualenv
cd ~/proxdeploy-agent
python3 -m venv venv
./venv/bin/pip install -r requirements.txt

# 4. Settings (keep the file private)
cp .env.example .env && chmod 600 .env
nano .env        # NODE_NAME, AGENT_API_KEY, optional GITHUB_TOKEN

# 5. Let the agent's user write nginx site files
sudo chown $USER:$USER /etc/nginx/sites-available /etc/nginx/sites-enabled

# 6. Remove nginx's default site (see "The IPv6 trap" below). Not optional.
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t && sudo systemctl reload nginx

# 7. Paused pages and visit logs
sudo install -d -o $USER -m 755 /var/www/_proxdeploy-paused
sudo cp ../nginx/proxdeploy-visits.conf /etc/nginx/conf.d/
sudo nginx -t && sudo systemctl reload nginx

# 8. Passwordless sudo for the few commands the agent runs
#    Start from sudoers.example; check paths with: which nginx systemctl git chown rm
sudo visudo -f /etc/sudoers.d/proxdeploy-agent

# 9. systemd: replace NODE_USER and NODE_HOME in the unit first
sed -e "s|NODE_USER|$USER|" -e "s|NODE_HOME|$HOME|g" proxdeploy-agent.service \
  | sudo tee /etc/systemd/system/proxdeploy-agent.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now proxdeploy-agent nginx
```

Then register the node on the **controller**, in its `.env` (the name in
`NODES` must match the node's `NODE_NAME`, upper-cased in the variable names):

```ini
NODES=worker1
NODE_WORKER1_URL=http://worker1.local:2097
NODE_WORKER1_KEY=<the same AGENT_API_KEY>
NODE_WORKER1_TUNNEL=<this node's cloudflared tunnel UUID>
```

and restart ProxDeploy (`sudo systemctl restart proxdeploy`). The node now shows
up in the dashboard's machine picker.

### Giving the node its own tunnel

Create the tunnel **on the controller**, which already holds the Cloudflare
account certificate, then copy only the tunnel's own credential file across.
The account-level `cert.pem` should never leave the controller.

```bash
# on the controller
cloudflared tunnel create worker1          # prints a UUID and writes <uuid>.json

# on the node
sudo mkdir -p /etc/cloudflared
sudo install -m 400 -o root -g root <uuid>.json /etc/cloudflared/
#   write /etc/cloudflared/config.yml: the apex and a wildcard for each of
#   your domains, all pointing at http://127.0.0.1:80
sudo cloudflared tunnel --config /etc/cloudflared/config.yml ingress validate
sudo cloudflared service install
sudo systemctl enable --now cloudflared
```

With wildcard ingress, a new subdomain on this node needs no tunnel change, only
nginx and DNS, and a deploy already handles both.

### Security

The agent listens on your LAN because the controller is a different machine.
**The API key is the whole security boundary.** Keep it in `.env` (mode 600),
don't expose port 2097 to the internet, and if you can, allow it only from the
controller (a firewall rule, or a private network such as WireGuard or
Tailscale). The sudo rules let the agent run `git`, `chown` and `rm -rf` under
`/var/www` as root: the node is only as safe as the key that reaches it.

---

## The IPv6 trap

Site vhosts are written with `listen 80;`, which is IPv4 only. Debian's stock
`default` site listens on `[::]:80 default_server`, so on a machine with a
global IPv6 address **every IPv6 request lands on the default site instead of
yours**. It looks exactly like a broken vhost. Two things prevent it, and the
install steps do both:

1. remove `/etc/nginx/sites-enabled/default`
2. point the tunnel at `http://127.0.0.1:80`, not `localhost:80` (`localhost`
   can resolve to `::1`, where nothing listens)

With no vhosts at all nginx binds no port. That is normal; it starts listening
when the first deploy reloads it.

---

## API

Everything requires the `X-API-Key` header, compared in constant time.

| Method | Path | Description |
|---|---|---|
| GET | `/` | the node's machine page (see below) |
| GET | `/agent/ping` | node name, version, service count |
| GET | `/agent/health` | nginx and cloudflared state, tunnel connections, uptime |
| GET | `/agent/sysinfo` | CPU %, RAM, disk |
| GET | `/agent/services` | what this node believes it hosts |
| GET | `/agent/resources` | per-site CPU, RAM, disk, uptime |
| GET | `/agent/logs/<key>` | last 200 log lines |
| POST | `/agent/deploy` | `{key, fqdn, repo_url, port?}` |
| POST | `/agent/update` | `{key}` |
| POST | `/agent/delete` | `{key}`, idempotent |
| POST | `/agent/pause` / `/agent/resume` | `{key, status?, html?}` / `{key}` |
| POST | `/agent/restart` | `{key}` |
| POST | `/agent/edit` | `{key, service_name?, port?}` |
| POST | `/agent/idle` | `{key, enabled}`: turn the site's visit log on or off |
| GET | `/agent/visits` | `{site: {size, mtime}}` for each site with a visit log |

`deploy` and `update` return as soon as the work is accepted; the clone runs in a
background thread. The controller polls `/agent/logs` and `/agent/services` and
copies the node's log lines into its own, so a remote deploy shows the same
detail as a local one.

---

## The machine page (optional)

The agent serves a machine page at `/` using the same `templates/machine.html`
as the controller's `/machine` page: CPU, RAM, disk, nginx, every cloudflared
tunnel with its connection count, and the agent itself. Copy `machine.html`
again whenever you update ProxDeploy.

Because every request needs the API key, you can't open it directly in a
browser. The usual setup puts it behind the controller's nginx, which checks
your ProxDeploy login first and only then adds the key:

```nginx
# inside the controller's dashboard server block
location = /_pd_auth {
    internal;
    proxy_pass http://127.0.0.1:2096/api/authcheck;
    proxy_pass_request_body off;
    proxy_set_header Content-Length "";
    proxy_set_header Cookie $http_cookie;
}
location /node1/ {
    auth_request /_pd_auth;
    error_page 401 = @login;
    proxy_pass http://worker1.local:2097/;
    proxy_set_header X-API-Key "<that node's AGENT_API_KEY>";
    proxy_set_header X-Forwarded-Prefix /node1;
    proxy_set_header X-Forwarded-Proto $scheme;
}
location @login { return 302 /login; }
```

One login then covers every machine, and the browser never sees a node's key.
`/api/authcheck` answers **401** when you aren't logged in (not a 302, which
`auth_request` would treat as success). The page is prefix-aware, so it works
under any path. `CONTROLLER_PATH` (default `../`) is where its "Open the
dashboard" link goes, relative to that path.

---

## Features and the versions that need them

- **Custom paused pages.** `/agent/pause` accepts `status` (403, 404,
  410 or 503) and `html`, a page rendered by the controller's `pausepages.py`.
  It is written to `/var/www/_proxdeploy-paused/<key>.html` and served through an
  internal `error_page`, so page text never reaches nginx's config.
- **Boot switch-off and tunnel-direct sites (1.2.0).** Pausing disables the
  site's systemd unit so it stays off after a reboot; resume enables it again.
  If a cloudflared ingress rule sends the hostname straight to a local port
  (not 80), the paused vhost also listens there so visitors still get the page.
- **Shared machine page (1.3.0).** The same page as the controller's `/machine`.
- **Sleep when idle (1.4.0).** `/agent/idle` adds a second access log,
  `/var/log/nginx/visits-<key>.log`, using the `pd_visit` format from
  `nginx/proxdeploy-visits.conf`. The controller reads its size and time through
  `/agent/visits` and decides when a site sleeps.
- **Cloudflare cache headers (1.5.0).** Static sites send the same
  `Cache-Control` header the controller uses, so Cloudflare's edge can cache them.

---

## Notes and decisions

- **Why an agent and not SSH from the controller?** Shell-quoting a whole deploy
  over SSH is fragile and leaves no per-site logs on the node. An HTTP agent
  mirrors the API shape ProxDeploy already has.
- **Why not run ProxDeploy itself on the node?** Two `config.json` files, two
  ideas of which domains exist, two things writing Cloudflare DNS. One
  controller with many workers can't split-brain.
- **The nginx generator is duplicated on purpose.** `write_nginx_config` here is
  kept identical to the controller's, so a site behaves the same whichever
  machine it lands on. Change one, change both.
- `config.json`, `.env` and `logs/` exist only on the node and are gitignored.

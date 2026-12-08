# ProxDeploy

**A self-hosted deploy dashboard for a Raspberry Pi homelab.** Paste a GitHub
repo URL, pick a subdomain, click Deploy — ProxDeploy clones the repo, writes
the nginx config, creates the Cloudflare DNS record, restarts the Cloudflare
Tunnel, and brings the site online. No ports forwarded, no public IP exposed.

It runs happily on a Raspberry Pi 4 with 1 GB of RAM, and has been used in
production to host ~25 sites across two domains.

```
Browser / CLI
   └── ProxDeploy (Flask, localhost:2096)
         ├── git clone   →  /var/www/<site>/
         ├── nginx conf  →  /etc/nginx/sites-available/<site>
         ├── Cloudflare API  →  CNAME <site>.example.com
         └── systemctl restart cloudflared
```

---

## Table of contents

- [What it does](#what-it-does)
- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Installation](#installation)
- [The CLI](#the-cli)
- [Usage](#usage)
- [Configuration reference](#configuration-reference)
- [API reference](#api-reference)
- [Project structure](#project-structure)
- [Design notes and decisions](#design-notes-and-decisions)
- [Troubleshooting](#troubleshooting)
- [Security](#security)
- [Changelog](#changelog)
- [License](#license)

---

## What it does

| | |
|---|---|
| **One-click deploys** | Repo URL + subdomain → live HTTPS site |
| **Static and dynamic sites** | Static files served by nginx; give it a port and it reverse-proxies instead |
| **Multi-domain** | Deploy to any number of domains from one dashboard |
| **Connect a domain from the UI** | The **+ Domain** button (or `proxdeploy domain add`) finds the Cloudflare zone, routes the apex and wildcard through your tunnel, and adds it to `.env` — no restart |
| **Domains in other Cloudflare accounts** | Per-domain token and tunnel overrides for a zone that isn't in your main account |
| **Landing pages** | Deploy to a domain's root (apex), not just subdomains |
| **Path extensions** | Mount a second repo at `site.example.com/blog/` |
| **Redirects** | A "site" that is just a 301 to somewhere else |
| **Convert without re-uploading** | Rename a site, move it to another domain, or turn it into a path extension — files never move |
| **Pause / resume** | Swap a site for a page you choose (paused, maintenance, coming soon, 404, 410) with your own wording, and stop its process to free RAM |
| **Sleep when idle** | Off by default. A site can stop itself after days without visitors and wake up when the next person opens it |
| **Nested sites** | Deploy `api.blog.example.com` under an existing site from its card |
| **Live logs** | Per-site log panel with an errors-and-warnings-only tab |
| **Resource stats** | Per-site disk usage, CPU, RAM, and uptime; plus whole-machine CPU/RAM |
| **Private repos** | Optional GitHub token, redacted from logs |
| **Public status feed** | Opt-in, unauthenticated JSON endpoint for a status page |
| **Survives reboots** | Runs as a systemd service |

## How it works

When you deploy a site, ProxDeploy:

1. Runs `git clone <repo>` into `/var/www/<key>/`
2. Sets ownership to `www-data`
3. Writes an nginx server block to `/etc/nginx/sites-available/<key>` and symlinks it into `sites-enabled/`
4. Runs `nginx -t && systemctl reload nginx` — and if nginx rejects the config, rolls back
5. Calls the Cloudflare API to create a proxied `CNAME`
6. Runs `systemctl restart cloudflared`
7. Records the site in `config.json`

All of that happens on a background thread, so the UI stays responsive. Watch
the Logs panel for progress.

**Nothing is ever exposed directly to the internet.** Flask binds to
`127.0.0.1:2096` (change it with `PORT`). All inbound traffic arrives through a Cloudflare Tunnel,
which hands it to nginx. Your home IP address is never published.

---

## Requirements

- A Linux box — designed for and tested on **Raspberry Pi OS (Bookworm / Trixie)** on a Pi 4, but any Debian-family machine works
- **Python 3.9+** (Raspberry Pi OS ships it)
- A **Cloudflare account** (the free plan is fine)

`setup.sh` installs nginx and cloudflared and creates the tunnel for you. You
only need to do the things that can't be done from the Pi:

### Before you run setup: three things in the Cloudflare dashboard

1. **Add your domain to Cloudflare.** In the dashboard, choose **Add a domain**
   and pick the Free plan.
2. **Change your nameservers at your registrar** (Namecheap, Porkbun, GoDaddy,
   and so on) to the two that Cloudflare shows you. This can take anywhere from
   minutes to a day to take effect. You can run setup while you wait; it shows
   the nameservers again if the domain isn't active yet.
3. **Create an API token.** Go to **My Profile → API Tokens → Create Token →**
   the **Edit zone DNS** template. Under **Zone Resources**, choose
   **All zones from an account**, so you never have to edit the token when you
   add a domain later. Copy the token; setup asks for it.

   Optional, for [Cloudflare caching](#cloudflare-caching-for-static-sites): also
   add **Zone → Cache Rules → Edit** and **Zone → Cache Purge → Purge** to the
   same token. Without them everything else works and static sites are simply
   served from your Pi every time.

If you deploy private GitHub repos, you'll also want a GitHub token with read
access to them. Setup asks for that too, but it's optional.

---

## Installation

### Automatic (recommended)

On the Pi:

```bash
sudo apt install -y git
git clone https://github.com/EmberGuild-Labs/proxdeploy.git ~/proxdeploy
cd ~/proxdeploy
./setup.sh
```

`setup.sh` asks a handful of questions and does the rest:

- **Installs what's missing**: python tooling, git, curl, **nginx**, and
  **cloudflared** (from Cloudflare's own apt repository)
- **Verifies your Cloudflare token** against the API before going any further
- **Looks up your zone IDs automatically.** You type domain names, not hex
  strings, and it tells you which nameservers to set if a domain isn't active yet
- **Creates a Cloudflare Tunnel** if the machine doesn't have one. It shows
  one link to open in a browser to authorise the Pi; that's the only manual
  step. It then writes `/etc/cloudflared/config.yml` and runs the tunnel as a
  service. An existing locally-managed tunnel is detected and reused
- **Generates `SECRET_KEY` and `API_KEY`** for you and writes `.env` at mode `600`
- **Asks for your dashboard password** (hidden, typed twice, 12+ characters) and stores only a bcrypt hash in `config.json`
- **Installs `proxdeploy-ingress`**, the small root helper the **+ Domain** button uses to edit the tunnel config safely
- **Builds the sudoers rule** from `which`-resolved paths, validates it with `visudo -c`, and refuses to install it if it doesn't parse
- **Installs and starts the systemd service**, generated for your actual user and directory
- **Adds tunnel ingress rules** for the dashboard, plus the apex and a `*.domain` wildcard for every domain, keeping the `http_status:404` catch-all last
- **Creates DNS records**: one for the dashboard, and one for each domain's apex that has no record yet, pointing it at the tunnel (new sites CNAME to their apex, so the apex must reach the tunnel). It never overwrites an apex that already points somewhere
- **Sets up start-on-boot** (see below)

Nothing is written to your system until an explicit confirmation prompt, every
file it replaces is backed up as `*.bak-<timestamp>`, and it's safe to re-run —
it detects an existing `.env` and won't clobber it without asking.

Afterwards, open the dashboard and sign in with the password you chose.

### Changing your password, keys or tokens

| To change | Do this |
|---|---|
| Dashboard password | `./setup.sh --password` — takes effect immediately |
| Cloudflare token, GitHub token, domains | Edit `.env`, then `sudo systemctl restart proxdeploy` |
| `API_KEY` (CLI access) | Generate one with `python3 -c "import secrets;print(secrets.token_hex(32))"`, put it in `.env`, restart, then run `proxdeploy setup` on your laptop |
| Everything at once | Re-run `./setup.sh`; it backs up the old `.env` first |

### Manual

If you'd rather do it by hand, or the script hits something unusual on your
setup, **[docs/SETUP.md](docs/SETUP.md)** walks through every step individually.

> A wildcard ingress rule (`*.example.com`) means new subdomains never need a
> tunnel change again — only nginx and DNS, both of which ProxDeploy handles.

> **Tunnels made in the Cloudflare dashboard don't work with ProxDeploy.**
> Cloudflare's dashboard creates tunnels whose routes live in the cloud, so
> there's no local config file for ProxDeploy to edit. If setup finds one, it
> explains this and offers to replace it with a locally-managed tunnel.

### Surviving reboots and power cuts

The installer offers to enable start-on-boot, which covers all three pieces —
losing any one of them leaves your sites dark:

| Unit | Why it matters |
|---|---|
| `proxdeploy` | The dashboard and API |
| `nginx` | Actually serves every site |
| `cloudflared` | The only route in from the internet |

On a re-run it also reads `config.json` and offers to enable the systemd units
belonging to your **deployed sites** — otherwise the dashboard returns after a
reboot but the apps behind it don't, and every dynamic site 502s. It warns about
any unit sitting in a `failed` state, since an enabled-but-failing unit is one
reboot away from silent breakage.

The service unit itself is written for unattended recovery:

- `Restart=always` with `RestartSec=5` — crashes come back on their own
- `StartLimitIntervalSec=0` — systemd's default gives up after 5 restarts in 10
  seconds and leaves the unit dead. After a power cut, when the app may lose
  several races against a not-yet-ready network, that default is exactly wrong.
- `After=network-online.target` — so the first deploy after boot has working DNS

Worth testing once, deliberately:

```bash
sudo reboot
# then, once it's back:
systemctl is-enabled proxdeploy nginx cloudflared   # 3x "enabled"
systemctl is-active  proxdeploy nginx cloudflared   # 3x "active"
```

---

## The CLI

`cli/proxdeploy` is an optional command-line client. It exists because
Cloudflare's bot protection blocks non-browser HTTP clients hitting the
dashboard's public hostname — so instead of going through Cloudflare, the CLI
SSHes into the box and curls the dashboard on `localhost` from the inside.

Install it on your laptop (not the server):

```bash
mkdir -p ~/.local/bin
curl -o ~/.local/bin/proxdeploy \
  https://raw.githubusercontent.com/EmberGuild-Labs/proxdeploy/main/cli/proxdeploy
chmod +x ~/.local/bin/proxdeploy
proxdeploy setup
```

`proxdeploy setup` asks for the host, SSH user, SSH password (leave blank to
use key-based auth — **recommended**), the dashboard port, your default domain, and the `API_KEY`
you put in the server's `.env`. It writes them to `~/.proxdeploy` with mode
`600`.

```
proxdeploy status                              list all deployed sites
proxdeploy domains                             list domains available to deploy to
proxdeploy domain check <domain>               is a domain ready to connect? (read-only)
proxdeploy domain add   <domain> [zone_id]     connect a new domain
proxdeploy sysinfo                             CPU and RAM usage
proxdeploy deploy <repo_url> <site>            deploy a static site
proxdeploy deploy <repo_url> <site> <port> [--service unit]
                                               deploy a dynamic (reverse-proxy) site
proxdeploy update  <site>                      git pull + nginx reload
proxdeploy restart <site>                      reload nginx (+ restart its systemd unit)
proxdeploy pause   <site> [page options]       show a paused page and stop its unit
proxdeploy pages                               list the pages a paused site can show
proxdeploy pages preview <page> [options]      open a page in your browser without pausing
proxdeploy resume  <site>                      bring a paused site back
proxdeploy idle    <site> <days|off>           sleep when idle (1, 3, 7, 14 or 30 days; off by default)
proxdeploy sleep   <site>                      sleep now; the next visitor wakes it
proxdeploy cache                               re-apply the Cloudflare cache rules for static sites
proxdeploy import [hostname]                   list older sites this Pi serves, or add one
proxdeploy service <site> <unit|->             set the systemd unit Pause/Update act on
proxdeploy delete  <site>                      remove site, nginx config, DNS record
proxdeploy logs    <site> [--errors]           last 200 log lines
```

Deploying to a second domain — add `--domain`, and use `@` for the domain root:

```bash
proxdeploy deploy <repo> blog --domain example.org   # -> blog.example.org
proxdeploy deploy <repo> @    --domain example.org   # -> example.org itself
```

Password auth needs [`sshpass`](https://linux.die.net/man/1/sshpass) installed.
Key-based auth needs nothing extra and is the better choice.

---

## Usage

### Static vs dynamic sites

- **Static** (no port): nginx serves files straight from `/var/www/<key>/`.
  Downloadable file types (`.zip`, `.dmg`, `.AppImage`, `.pdf`, …) are served
  with `Content-Disposition: attachment` automatically. A `404.html` in the repo
  root is picked up as the custom error page if present.
- **Dynamic** (port given): nginx reverse-proxies to `127.0.0.1:<port>`. **Your
  app must manage its own process** — write a systemd unit for it, then set that
  unit name on the site card so ProxDeploy can start/stop/restart it alongside
  the site.

### Site names and keys

A site's **key** is its `config.json` entry, its nginx filename, and its log
filename, all at once:

| Domain | Key | Example |
|---|---|---|
| the default `DOMAIN` | bare name | `blog` |
| any other domain | full hostname | `blog.example.org` |
| root of a non-default domain | the domain itself | `example.org` |

Because default-domain sites keep bare names, adding a second domain to an
existing install requires no migration at all. As a bonus, a name can never
collide across two domains. `proxdeploy status` always prints the exact key to
use.

### Path extensions

Mount another repo (or another running app) under a path on an existing site:
`example.com/blog/`. Static extensions get an `alias` block; dynamic ones get
a `proxy_pass` with `X-Forwarded-Prefix` set, so a prefix-aware app (Flask with
`ProxyFix(app.wsgi_app, x_prefix=1)`) generates correct URLs for its own assets
and redirects.

### Pause / resume

Pausing stops the site's systemd unit and swaps its nginx config for a page that
answers every request. On a 1 GB Pi this is the difference between running
twenty services and running twenty-five. Resume restores the real config and
starts the process again. If nginx rejects either config, the change is rolled
back automatically.

A unit that starts at boot is also switched off at boot while the site is paused
(`systemctl disable`), so a reboot can't bring a paused app back, and switched on
again at resume. This needs passwordless sudo for `systemctl enable/disable`
(`setup.sh` grants all of `systemctl`; older installs, see
[Upgrading](#upgrading-older-installs-for-timed-pauses)). Without it the pause
still works and the log notes that the unit stays enabled.

**Sites whose tunnel skips nginx.** Some apps (WebSocket relays, for example) have
their own cloudflared ingress rule straight to `localhost:<port>`, so nginx never
sees their visitors. Pausing one stops the app first and then has nginx listen on
`127.0.0.1:<port>` too, so visitors still get the page. Resume reloads nginx before
starting the app, so the port is free again. The response says when this happens.

**Choosing the page.** Pick one from the library and, optionally, replace its words:

| Page (`--page`) | Status | Default headline | Use it for |
|---|---|---|---|
| `paused` (default) | 503 | This site is paused | Switched off for now |
| `maintenance` | 503 | Back shortly | Planned work; pair with `--eta` |
| `coming-soon` | 503 | Coming soon | A site that isn't open yet |
| `updating` | 503 | Updating | A short update; with `--until` it reloads itself when done |
| `sleeping` | 503 | This site is asleep | Off for a season; set a wake-up time with `--until` |
| `private` | 403 | This site is private | Closed to the public; optional `--link` elsewhere |
| `moved` | 410 | This site has moved | Needs `--link`; forwards visitors there after 10 seconds |
| `not-found` | 404 | Nothing here | Act as if nothing is at the address |
| `gone` | 410 | This site has closed | Closed for good; pair with `--link` to where it went |

**Choosing the look.** Any page can wear any theme (`--theme`, or **Look** in the
pause sheet). The page still decides the words and the HTTP status.

| Theme (`--theme`) | Look | Pairs well with |
|---|---|---|
| `classic` (default) | Flat background, gradient headline, one accent dot. Light and dark. | Anything |
| `terminal` | A shell session: `curl -I`, the status code, `cat notice.txt`, a blinking cursor. Dark. | Maintenance, Updating |
| `night-sky` | Stars, a crescent moon, a shooting star, "Wakes up" with a countdown. Dark. | Sleeping |
| `standby` | A retro TV test card with colour bars and "Please stand by" ("Error 404" on 404s). Dark. | Updating, Maintenance |
| `countdown` | Big flip-clock cards ticking down to the resume time, or the status code without one. Light and dark. | Coming soon, timed pauses |
| `blueprint` | A technical drawing on a blue grid with a dimension line, a title block and a rubber stamp ("Under revision", "Void"...). Dark. | Maintenance, Gone |
| `glitch` | The status code with an RGB split that glitches on load, then settles. Dark. | Not found, Gone |

```bash
proxdeploy pause blog --page sleeping --theme night-sky --until "2027-01-05 09:00"
proxdeploy pause blog --theme terminal          # on a paused site: change only the look
```

Every theme is self-contained (no outside requests), readable at 320px wide, keeps
text contrast at 4.5:1 or better, and stops its motion for visitors who ask for
reduced motion and in the dashboard preview. Themes are files in `pause_themes/`;
[pause_themes/README.md](pause_themes/README.md) describes how to add one.

`moved` is for telling people where a site went. For a permanent move that search
engines should follow, add a redirect in the dashboard instead.

```bash
proxdeploy pause blog --page maintenance --eta "Monday morning"
proxdeploy pause shop --page gone --message "We moved to a new home." --link https://newshop.example.org
proxdeploy pause blog --title "Taking a break"          # on a paused site: changes only that
proxdeploy pause blog --page updating --until 20m       # comes back by itself in 20 minutes
proxdeploy pause blog --until none                      # keep it paused, drop the timer
proxdeploy pages preview coming-soon --title "Soon"     # look first, pause nothing
```

`--title` (90 characters), `--message` (600; a blank line starts a new paragraph),
`--eta` (an "Expected back" note), `--link` + `--link-text` (one button, http(s) only),
`--until` (when to resume by itself: `45m`, `2h`, `1d`, `18:00`, `"tomorrow 9:00"`,
`"2026-12-24 18:00"` in your own time zone, or a full ISO time; `none` clears it).
On a paused site, `pause` without `--page` changes only the options you pass.

**Timed pauses.** With a back-at time the controller resumes the site by itself
(it checks every 20 seconds, and retries every 5 minutes if a resume fails). The
page shows "Expected back" in the visitor's own time zone with a countdown ("That's
in about 2 h 15 min"), and once the time has passed it reloads itself every 15 to 30
seconds, so people waiting on it land on the real site. Without script the time is
shown in UTC. The dashboard shows "Resumes …" on the site's row.
In the dashboard, **Pause** opens a sheet with the same choices (including
**Resume automatically**) and a live preview, and a paused site's menu has
**Change paused page**. The last choice is remembered for the next pause, except
its back-at time.

The page is self-contained (inline CSS, a few lines of optional inline script for
the countdown, reloading and the Moved page's forwarding, no outside requests), follows
the visitor's light or dark mode, and is sent with `Cache-Control: no-store`,
`X-Robots-Tag: noindex`, and `Retry-After` on 503s. It is written to
`/var/www/_proxdeploy-paused/<site>.html` and served by nginx through an internal
`error_page`, never pasted into the nginx config, so nothing typed into a page can
change nginx's configuration. All text is HTML-escaped. Worker nodes get the page
rendered by the controller; an older node agent falls back to its standard page
and the response says so.

#### Upgrading older installs for timed pauses

Installs whose sudoers rule lists only `systemctl start/stop/restart` need one more
line so Pause can switch a unit off at boot. Run on the Pi (and on each worker node,
with that node's user):

```bash
echo "$USER ALL=(ALL) NOPASSWD: /usr/bin/systemctl enable *.service, /usr/bin/systemctl disable *.service" | sudo tee /etc/sudoers.d/proxdeploy-pause >/dev/null
sudo chmod 440 /etc/sudoers.d/proxdeploy-pause && sudo visudo -c
```

Worker nodes also need node agent 1.2.0 or newer for the 403 page, the boot
switch-off and tunnel-direct sites.

### Sleep when idle

**Off by default for every site.** Turn it on per site in the site's settings
(**Sleep when idle**) or with the CLI:

```bash
proxdeploy idle mysite 7      # sleep after 7 days without visits (1, 3, 7, 14 or 30)
proxdeploy idle mysite off
```

When nobody has opened the site for that long, ProxDeploy pauses it the normal way
(the app is stopped and switched off at boot) and shows a **"Getting things ready
for you"** page in the site's last chosen look. The next person to open it wakes it:
the page asks ProxDeploy to start the site, shows "Starting up... 3 s" while it
waits, then "Ready. Opening the site." and reloads into it. In testing, a small
Flask app was back within 8 seconds.

In the dashboard a sleeping site shows **Asleep** (indigo), not Paused (orange), and
`proxdeploy status` lists it as `asleep`.

**Sleep now.** To put an app to sleep straight away, without waiting, use **Sleep
now** in the site's settings, **Sleep until visited** in its row menu, or
`proxdeploy sleep <site>`. It works whether idle sleep is on or not; the next
visitor wakes it the same way. Resume wakes it by hand.

How it works:

- **Only for sites with an app service.** A static site uses no memory, so
  sleeping saves nothing.
- **What counts as a visit.** An opted-in site gets a second nginx access log,
  `/var/log/nginx/visits-<site>.log`, holding only a timestamp per request. The
  map in `nginx/proxdeploy-visits.conf` (installed to `/etc/nginx/conf.d/`) leaves
  out the ProxDeploy monitor, bots, crawlers, link previews, `curl`, `wget` and
  uptime services. ProxDeploy only reads each log's size and change time. The logs
  are rotated with nginx's own logs, and an empty, just-rotated log is ignored.
- **The check** runs every 10 minutes inside the back-at timer thread. Worker
  nodes report their logs' times through `/agent/visits` (agent 1.4.0).
- **Waking.** `POST /api/public/wake` is the only public endpoint that changes
  anything. Its body is just the site's hostname. It can only wake a site that idle
  sleep put to sleep, at most once every 30 seconds, and it answers the same
  `202` whatever it does. A paused-by-hand site can't be woken this way.
- **Bots don't wake it.** Waking needs a browser running the page's script, so
  crawlers keep seeing the 503 page (with `Retry-After`, which search engines treat
  as temporary).
- **The public address.** The page has to know where to call. That's `PUBLIC_URL`
  in `.env` (e.g. `https://deploy.example.com/`); without it, ProxDeploy uses the
  https address the dashboard was last opened at. If it knows neither, it won't
  turn idle sleep on, and it never puts a site to sleep it couldn't wake.
- **Resume or pause by hand** ends the sleep: Resume starts the idle clock again,
  and choosing a page while asleep turns it into an ordinary pause.
  Turning idle sleep off wakes a sleeping site.

#### Upgrading older installs for idle sleep

`setup.sh` installs the visits config. On an existing Pi (and each worker node):

```bash
sudo install -m 644 nginx/proxdeploy-visits.conf /etc/nginx/conf.d/
sudo nginx -t && sudo systemctl reload nginx
```

Worker nodes also need node agent 1.4.0.

### Health monitor and alerts

A background thread checks every site over HTTPS every 5 minutes, the way a
visitor reaches it, so the whole chain is tested: DNS, Cloudflare, the tunnel,
nginx and the app. Any answer below 500 counts as up; a paused site is expected
to answer its page's status (503, or 404/410) and is never alerted on. Every 6 hours it also records:

- **Visitor encryption:** the TLS 1.3 key exchange Cloudflare's edge
  negotiates. `X25519MLKEM768` means post-quantum hybrid; anything else is
  classical only. This needs OpenSSL 3.5 or newer on the machine (Debian 13
  has it); with an older OpenSSL it shows as unknown rather than guessing.
- **Certificate:** days until the certificate the edge serves expires.
- **Tunnel:** whether this machine's `cloudflared` config sets
  `post-quantum: true`, and which protocol it uses. Worker nodes don't report
  this yet.

The dashboard shows a **Health** tile with the totals, a red **Down** badge
on any row that isn't answering, and the details in each site's sheet. Down
sites and certificates under 14 days count toward **Needs attention**.

**Alerts** are sent when a site fails two checks in a row, when it recovers,
and when a certificate drops under 14 days. Only sites whose status is
*online* alert; paused sites and failed deploys don't. When more than half
the sites go down in one pass you get a single message, since that usually
means the machine, its network or its tunnel is the problem. An alert that
fails to send is retried on the next pass. Set one or both in `.env`:

```
NTFY_URL=https://ntfy.sh/<a-long-random-topic>   # push to your phone with the ntfy app
ALERT_WEBHOOK_URL=<Discord or Slack incoming webhook URL>
```

then use **Send test alert** on the Health tile. With neither set, alerts are
still written to `logs/_monitor.log`. Results survive restarts in
`monitor_state.json`, so a restart doesn't re-send an alert. The monitor runs
inside the dashboard process; set `MONITOR=0` to turn it off.

### Converting sites

None of these re-clone or move a single file — they only rewrite nginx configs
and DNS records:

- **Rename / move domain** — `POST /api/convert/subdomain`. Brings the new
  server block up *before* retiring the old one, so there is no window where the
  site is down. Log history follows the rename.
- **Site → path extension** — `POST /api/convert/extension`. `blog.example.com`
  becomes `example.com/blog/`.
- **Path extension → site** — `POST /api/convert/detach`. The reverse.

### Cloudflare caching for static sites

Static sites send `Cache-Control: public, max-age=0, s-maxage=600,
stale-while-revalidate=60, stale-if-error=86400`. Browsers always check for a new
copy, while Cloudflare's edge keeps one for 10 minutes, and keeps serving the last
good copy for up to a day if your Pi is offline.

Cloudflare doesn't cache HTML unless a rule tells it to, so ProxDeploy keeps one
cache rule per zone (named `proxdeploy_static_cache`) that lists your static
sites' hostnames and respects the header above. It syncs that rule every 10
minutes and after deploys, and it leaves any other cache rules you have alone.
After a deploy, update or nginx change it purges that site's hostname from the
cache, so changes show up straight away.

Apps (sites with a port), redirects and imported sites are never cached.

- Needs the two extra token permissions listed under
  [Requirements](#requirements). Until the token has them, the site sheet's
  **Cloudflare cache** row says so and nothing else changes.
- `proxdeploy cache` re-applies the rules now.
- `CF_CACHE=0` in `.env` turns the feature off.

### Importing older sites

If the Pi already served sites before you installed ProxDeploy, **New → Import
existing sites** (or `proxdeploy import`) lists every hostname nginx serves that
ProxDeploy doesn't know about, including ones a cloudflared tunnel sends straight
to a local port. Import one and it appears in the list with an **Imported** chip.

Importing changes nothing on the server. ProxDeploy keeps the site's nginx files
exactly as they are (and saves a copy in `adopted/`), so:

- **Pause, resume, sleep and logs** work. Pausing takes the original config
  down and puts it back, byte for byte, on resume.
- **Update, extensions and converting** are off, because ProxDeploy didn't
  write the config and won't rewrite it.
- **Delete** only takes the site off the list. It never removes files, nginx
  config or DNS.

Set the site's systemd unit in its settings so Pause and Sleep can stop the app.

---

## Configuration reference

Every setting lives in `.env`. See [`.env.example`](.env.example) for the fully
commented version.

| Variable | Required | Purpose |
|---|---|---|
| `SECRET_KEY` | **yes** | Signs Flask session cookies. Generate with `secrets.token_hex(32)` |
| `DOMAIN` | **yes** | The default domain. Sites here keep bare names — don't change it after sites exist |
| `DOMAINS` | **yes** | `domain:zone_id` pairs, comma-separated. One domain is fine |
| `CF_API_TOKEN` | **yes** | One Cloudflare token scoped to every zone in `DOMAINS` |
| `CF_ZONE_ID` | no | Legacy single-domain fallback; `DOMAINS` wins |
| `CF_TUNNEL_ID` | only for apex | Tunnel UUID. Needed only to deploy a domain root |
| `API_KEY` | no | Enables the CLI. Blank disables API-key auth entirely |
| `GITHUB_TOKEN` | no | Deploy/update private repos. Redacted from logs |
| `PUBLIC_STATUS` | no | Site keys allowed on the public status feed. Blank → endpoint 404s |
| `CF_CACHE` | no | `0` turns off [Cloudflare caching](#cloudflare-caching-for-static-sites). Default on |
| `NODES` | no | Other machines to deploy to, each running the [node agent](node-agent/README.md). See `.env.example` |
| `PUBLIC_URL` | for idle sleep | The dashboard's public https address, which a sleeping site's page calls to wake it, e.g. `https://deploy.example.com/` |
| `PORT` | no | Dashboard port. Default `2096` |
| `BIND` | no | Dashboard bind address. Default `127.0.0.1` — leave it |
| `LOCAL_LABEL` | no | What the dashboard calls this machine. Default `This Pi` |
| `NTFY_URL` | no | ntfy topic URL for alerts, e.g. `https://ntfy.sh/<topic>` |
| `NTFY_TOKEN` | no | Access token, if the ntfy topic is protected |
| `ALERT_WEBHOOK_URL` | no | Discord or Slack incoming webhook for alerts |
| `MONITOR` | no | `0` turns the health monitor off. Default on |
| `MONITOR_INTERVAL` | no | Seconds between uptime checks. Default `300` |
| `MONITOR_TLS_INTERVAL` | no | Seconds between encryption and certificate checks. Default `21600` |
| `MONITOR_DOWN_AFTER` | no | Failed checks in a row before a down alert. Default `2` |
| `MONITOR_CERT_WARN_DAYS` | no | Warn when a certificate has fewer days left. Default `14` |
| `AUTH_IP_MAX_FAILURES` | no | Failed logins or API keys per IP before a lockout. Default `5` |
| `AUTH_GLOBAL_MAX_FAILURES` | no | Failed attempts from everyone before login locks for new addresses. Default `100` |
| `MONITOR_STARTUP_DELAY` | no | Seconds to wait after start before the first check. Default `60` |
| `AUTH_WINDOW_SECONDS` | no | Window for both limits, and the lockout length. Default `900` |
| `DOMAIN_<NAME>_TOKEN` | no | Cloudflare token for a domain in a *different* account, e.g. `DOMAIN_EXAMPLE_NET_TOKEN` |
| `DOMAIN_<NAME>_TUNNEL` | with the above | A tunnel in that other account — a tunnel only routes zones in its own account |

The dashboard password is **not** an environment variable. It lives as a bcrypt
hash in `config.json`; set it with `./setup.sh --password`.

> `.env` is read by **systemd**, not a shell. No quotes, no spaces around `=`,
> no inline comments on a value line. This trips everyone up once.

---

## API reference

All endpoints accept either an `X-API-Key` header or a logged-in browser
session.

| Method | Path | Body / notes |
|---|---|---|
| `GET` | `/api/status` | All services and their metadata |
| `GET` | `/api/domains` | Configured domains and whether each is usable |
| `POST` | `/api/domains/check` | `{domain, zone_id?}` — dry run, changes nothing |
| `POST` | `/api/domains/add` | `{domain, zone_id?}` — look up the zone, route it through the tunnel, add to `.env` |
| `GET` | `/api/sysinfo` | Machine CPU % and RAM usage |
| `GET` | `/api/resources` | Per-site disk MB, CPU, RAM, uptime |
| `GET` | `/api/logs/<site>` | `{"all": [...], "errors": [...]}` |
| `POST` | `/api/deploy` | `{repo_url, subdomain, domain?, port?, project?}` |
| `POST` | `/api/update` | `{subdomain}` — git pull + reload |
| `POST` | `/api/restart` | `{subdomain}` — nginx reload + optional systemd restart |
| `POST` | `/api/delete` | `{subdomain}` |
| `POST` | `/api/pause` | `{subdomain, page?, title?, message?, eta?, link_url?, link_text?}`; on a paused site, changes its page |
| `POST` | `/api/resume` | `{subdomain}` |
| `GET` | `/api/pause/pages` | The page library with each page's status and default wording |
| `POST` | `/api/sleep` | `{subdomain}`: put an app to sleep now; the next visitor wakes it |
| `POST` | `/api/idle` | `{subdomain, days}`: sleep when idle after 1, 3, 7, 14 or 30 days; `0` turns it off |
| `POST` | `/api/public/wake` | No login. Body: a sleeping site's hostname. Wakes it (see Sleep when idle) |
| `POST` | `/api/pause/preview` | Same options as pause; returns `{status, html}` without pausing |
| `POST` | `/api/edit` | `{subdomain, project?, service_name?}` |
| `POST` | `/api/ext/add` · `/ext/update` · `/ext/remove` | `{subdomain, path, repo_url?, port?}` |
| `POST` | `/api/redirect/add` · `/redirect/edit` | `{subdomain, target, preserve_path?, domain?}` |
| `POST` | `/api/convert/subdomain` · `/convert/extension` · `/convert/detach` | see [Converting sites](#converting-sites) |

**One endpoint needs no auth:**

| Method | Path | |
|---|---|---|
| `GET` | `/api/public/status` | Opt-in feed. Returns **404** unless `PUBLIC_STATUS` lists sites, and exposes only `name`, `url`, `status` — never repo URLs, ports, web roots, unit names, or record IDs |

---

## Project structure

```
proxdeploy/
├── app.py                  Flask backend — all deploy/update/delete/log logic
├── monitor.py              Background uptime, encryption and certificate checks + alerts
├── ratelimit.py            Brute-force limits for the login form and the API key
├── pausepages.py           The paused-page library: validation and rendering
├── cfcache.py              Cloudflare cache rules and purges for static sites
├── nginx/proxdeploy-visits.conf  What counts as a visit for Sleep when idle (to /etc/nginx/conf.d/)
├── pause_themes/           One Jinja file per paused-page theme, plus base.html
├── requirements.txt        Python dependencies (flask, bcrypt, requests)
├── proxdeploy.service      systemd unit (setup.sh writes one for your user)
├── proxdeploy-ingress      Root helper that adds a domain to the tunnel config
├── setup.sh                Interactive installer; --password changes the password
├── .env.example            Environment variable template — copy to .env
├── templates/
│   ├── index.html          Dashboard UI
│   ├── machine.html        Machine page (CPU, RAM, disk, tunnels), shared with nodes
│   └── login.html          Login page
├── static/
│   ├── ui.css              Shared styles (light + dark)
│   └── ui.js               Shared UI helpers
├── cli/
│   └── proxdeploy          Optional command-line client (runs on your laptop)
├── node-agent/             Worker agent for extra Pis — see node-agent/README.md
├── docs/
│   ├── SETUP.md            Full step-by-step installation guide
│   └── SECURITY.md         Threat model and hardening notes
├── logs/                   Per-site log files      (created at runtime)
├── adopted/                Original nginx files of imported sites (created at runtime)
├── services/               Reserved                (created at runtime)
├── config.json             Service registry + password hash (created at runtime)
└── monitor_state.json      Last health results and sent alerts (created at runtime)
```

`config.json` and `logs/` are **runtime state**, not source. Both are
gitignored. Neither is recoverable from GitHub, so back them up — see
[Design notes](#design-notes-and-decisions).

---

## Design notes and decisions

Things that are the way they are for a reason, mostly learned the hard way.

**A single lock guards `config.json`.** Deploys and updates run on background
threads. An earlier version had each thread hold its own full copy of the config
and save it wholesale — services could vanish or get stuck in `deploying`
forever when two threads overlapped. Every read and write now goes through one
`RLock`, and `update_service()` reloads-modifies-saves as one unit. Saves are
atomic (`write to .tmp` → `os.replace`), so a crash mid-write can't leave a
truncated config.

**Stale statuses are resolved at startup.** If the process dies mid-deploy, a
site is left marked `deploying` with nothing to finish it. On boot,
`cleanup_stale_statuses()` re-derives the truth from what's actually in
`sites-enabled/`.

**Nginx changes roll back.** One bad server block makes `nginx -t` fail for
*every* site on the box — a single broken deploy would take everything down.
So every config write is followed by `nginx -t && systemctl reload nginx`, and
on failure the previous config is restored and reloaded. Conversions bring the
new server block up *before* retiring the old one.

**`os.path.lexists`, not `os.path.exists`.** A dangling symlink in
`sites-enabled/` fails `exists()` but still breaks `nginx -t`. Cleanup uses
`lexists` so broken links actually get removed.

**Deletion is path-constrained.** `rm -rf` only ever runs against a path
matching `^/var/www/[a-z0-9.\-]+$`. Anything else is refused and logged as an
error, because a `web_root` field is ultimately data and data can be wrong.

**The GitHub token never touches disk.** Private-repo auth is injected per
command via `git -c url.<token>@github.com.insteadOf=...`, so it is never
written into any repo's `.git/config`. Git errors that echo the tokenised URL
are scrubbed before they reach a log file.

**`absolute_redirect off`.** nginx listens on plain `:80` behind the tunnel, so
it builds directory redirects (`/foo` → `/foo/`) as `http://` and downgrades the
visitor's scheme. Relative redirects keep whatever scheme the browser used.

**Apex records point at the tunnel directly.** Subdomains CNAME to their apex,
but an apex can't CNAME to itself — so it points at
`<tunnel-id>.cfargotunnel.com`, which is legal because Cloudflare flattens apex
CNAMEs. That is the only thing `CF_TUNNEL_ID` is for. If a parked placeholder
record already occupies the hostname (very common on a freshly registered
domain), ProxDeploy takes it over with a `PUT` rather than failing the deploy.

**`DOMAINS` is not JSON.** It's parsed from `domain:zone,domain:zone` because
systemd's `EnvironmentFile=` does not handle quoting reliably.

### Known limitations

- **`config.json` is the single source of truth and lives on one SD card.**
  Code is recoverable from GitHub; `config.json`, `/etc/nginx/sites-available/`,
  `/etc/cloudflared/` and `.env` are not. Back them up.
- **Cloudflare caches static assets at the edge.** Shipping a changed
  `style.css` at the same URL can leave visitors with new HTML and an old
  stylesheet. Use a content hash in the filename. Diagnose with
  `curl -sI https://example.com/style.css | grep -iE 'cf-cache-status|age'`.
- **Dynamic sites manage their own processes.** ProxDeploy writes the proxy
  config and can start/stop a unit you name, but it does not create systemd
  units for you.
- **nginx configs are only rewritten on deploy, pause, resume, and convert** —
  not on update. `update` is `git pull` + reload. To force a regeneration after
  changing the config template, pause and resume the site.

---

## Troubleshooting

**`pip install` fails with "externally-managed-environment"**
You're not in the venv. `source venv/bin/activate` first — your prompt should
show `(venv)`.

**Service won't start**
`sudo journalctl -u proxdeploy -n 30 --no-pager`. Most common cause: the
`WorkingDirectory` or `ExecStart` path in `proxdeploy.service` doesn't match
where you actually put the files.

**"Permission denied" / "sudo: a password is required" in the logs**
The sudoers rule paths don't match your real binaries. Re-run
`which nginx systemctl git chown rm` and fix the file with
`sudo visudo -f /etc/sudoers.d/proxdeploy`.

**Deploy stuck on "Deploying…"**
Check the Logs panel. Usually: the repo is private and `GITHUB_TOKEN` isn't set,
an nginx syntax error, or `git` isn't installed.

**Nginx reload failed**
Open the logs and read the `nginx -t` output. Usually a leftover broken config
in `sites-enabled/`.

**Cloudflare DNS not created**
Check that `CF_API_TOKEN` has **Edit zone DNS** for that specific zone, and that
the zone ID in `DOMAINS` is right. The deploy still completes — add the record
by hand if needed.

**Site not reachable after a successful deploy**
The tunnel config doesn't cover the new hostname. Use a wildcard ingress rule
(`*.example.com`) so this stops happening.

**Deploying a domain root fails**
`CF_TUNNEL_ID` isn't set. An apex record needs it — see
[Design notes](#design-notes-and-decisions).

**CLI says "empty response from Pi" or "SSH error"**
SSH itself is failing. Test with `ssh <user>@<host>` directly. If you configured
a password, make sure `sshpass` is installed.

---

## Security

Read **[docs/SECURITY.md](docs/SECURITY.md)** before exposing this to the
internet. The headlines:

- Flask binds to `localhost` only — never directly reachable
- The dashboard sits behind the Cloudflare proxy; your IP is never exposed
- Password is set by `setup.sh` (or `./setup.sh --password`), bcrypt-hashed, and stored in `config.json`
- API keys are compared with `secrets.compare_digest` (constant-time)
- Failed logins and wrong API keys are rate limited: 5 per client in 15
  minutes (IPv6 counted per /64), then that client gets HTTP 429 until the
  window clears. 100 failures from everyone together lock password login for
  new addresses, which stops an attacker who rotates IPs without locking you
  out: addresses that have logged in before, and the CLI on the machine
  itself, are exempt. A correct API key is never limited. Attempts are
  reserved before the password check, so parallel bursts count too, and at
  most two bcrypt checks run at once. The visitor's IP comes from
  `CF-Connecting-IP`, trusted only from loopback. Failures are logged to
  `logs/_security.log`
- The sudoers rule is scoped to the specific commands ProxDeploy needs
- The public status endpoint is opt-in per site and 404s when unconfigured

**ProxDeploy runs `git clone` and `sudo rm -rf` on your behalf.** It is a tool
for an account you control, not a multi-tenant platform. Anyone with the
dashboard password or the API key can run code on your machine. Treat both like
root credentials.

## Changelog

### December 2026
- **Asleep is its own status.** Sleeping sites show an indigo **Asleep** badge, their
  own list filter and count, and `asleep` in `proxdeploy status`, apart from paused ones.
- **The node agent is released.** `node-agent/` holds the worker that lets one
  ProxDeploy deploy to several Pis, with install steps in its README.
- **Import existing sites.** Older sites nginx already serves can be listed,
  paused and slept without ProxDeploy touching their config.
- **Cloudflare caching for static sites**, with automatic purges after deploys.
- **Sleep now** (`proxdeploy sleep`, a button in site settings) and a friendlier
  wake page: "Getting things ready for you" with a live "Starting up" line.
- **Sleep when idle.** Off by default. A site can sleep after 1 to 30 days
  without real visits and wakes when the next person opens it. `proxdeploy idle`,
  **Sleep when idle** in site settings, `nginx/proxdeploy-visits.conf`, agent 1.4.0.
- **Same machine page for every Pi.** The controller's `/machine` page and each
  node's page now share one template with the same CPU, RAM, disk and tunnel
  details; the controller reads its tunnel connections from cloudflared's `/ready`
  endpoint.
- **Themes for paused pages.** Classic (the existing look) plus Terminal, Night
  sky, Stand by, Countdown, Blueprint and Glitch. `--theme` in the CLI, **Look**
  in the pause sheet with the live preview. Themes live in `pause_themes/`.
- **Timed pauses, more pages, tunnel-direct sites.** `pause --until 2h` (or
  "Resume automatically" in the sheet) resumes the site by itself; the page shows
  a live countdown in the visitor's time zone and reloads itself when the site is
  back. New pages: Updating, Sleeping, Private (403) and Moved (forwards after 10
  seconds). Pausing now also switches the app off at boot, and a site whose tunnel
  skips nginx gets its page served on the app's own port. `pause` on a paused site
  without `--page` changes only what you pass. See
  [Upgrading](#upgrading-older-installs-for-timed-pauses) for the sudoers line.
- **Choose the paused page.** Five pages (paused, maintenance, coming soon,
  404, 410) with your own headline, message, "expected back" note and link.
  CLI `pause --page ...` and `pages`, a pause sheet with live preview in the
  dashboard. Pages are served from files, so page text can never reach nginx's
  config. Needs `/var/www/_proxdeploy-paused` (setup.sh creates it; on an
  existing install run `sudo install -d -o $USER -m 755 /var/www/_proxdeploy-paused`).
- **Health monitor.** Every site is checked over HTTPS every 5 minutes. The
  dashboard gets a Health tile, a Down badge on failing rows, and per-site
  details: uptime, whether visitors get post-quantum encryption, certificate
  expiry and whether the tunnel enforces post-quantum. See
  [Health monitor and alerts](#health-monitor-and-alerts).
- **Alerts** for down, recovered and expiring certificates, to ntfy and/or a
  Discord or Slack webhook. Off until you set `NTFY_URL` or `ALERT_WEBHOOK_URL`.
- **Rate limiting** on the login form and the `X-API-Key` header.

### October 2026
- **Setup from a bare Pi.** `setup.sh` now installs nginx and cloudflared,
  creates a locally-managed Cloudflare Tunnel (one browser click to
  authorise), routes every domain through it, and points each domain's empty
  apex at the tunnel. It also prints the nameservers to set when a domain
  isn't active on Cloudflare yet, and explains how to switch over from a
  tunnel managed in the Cloudflare dashboard.
- Fixed the installer's `cloudflared ingress validate` call. The old argument
  order may have made it reject a valid config.
- **Redesigned dashboard.** New light and dark UI with shared styles in
  `static/ui.css` and helpers in `static/ui.js`. Every URL is relative, so the
  dashboard also works when it's mounted under a path.
- **+ Domain.** You can now connect a new domain from the dashboard or the CLI
  (`proxdeploy domain check|add`). Tunnel edits go through the root helper
  `proxdeploy-ingress`, never through blanket sudo on the tunnel config.
- **Cross-account domains.** A domain in a second Cloudflare account can now
  have its own token and tunnel (`DOMAIN_<NAME>_TOKEN` / `_TUNNEL`).
- **CLI.** New commands: `pause`, `resume`, `service`, `domain`, and
  `deploy --service`. A configurable dashboard port.
- **The password is set at install time.** `setup.sh` now asks for the
  dashboard password, and `./setup.sh --password` changes it. Before this,
  the first visitor to the login page chose it.
- **Safer defaults.** The dashboard binds to `127.0.0.1` and honours
  `PORT`/`BIND`. With `SECRET_KEY` missing, it now uses a random key and no
  longer falls back to a well-known string. The tunnel helper also finds
  `cloudflared` installed from the `.deb`, at `/usr/bin`.
- The backend can already deploy to other machines (`NODES`). The worker
  agent that runs on those machines isn't released yet, so leave `NODES`
  empty.

### July 2026
- Initial public release and the interactive `setup.sh` installer.

## License

MIT — see [LICENSE](LICENSE).

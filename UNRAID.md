# Running Shopping Hub on Unraid

Everything below was built and verified against a real Docker daemon: the image
builds, runs as `nobody:users`, launches Chromium unprivileged, crawls live sites,
and its data survives container recreation.

---

## Renamed from SourceHub (2.3.0)

An existing install needs no change. The old `SOURCEHUB_*` settings still work (the matching
`SHOPPINGHUB_*` name wins if both are set), an existing `sourcehub.db` stays in use, old
backups still count towards the backup limit, and `python -m sourcehub.cli` still runs.
From 2.3.0 the `.env` file in `/config` is read as well: check it, because settings
written there earlier were ignored and now apply.

## What you get

One container running the web UI **and** the crawl scheduler. It stores everything --
database, downloaded images, browser login profile, and the editable YAML config --
under a single `/config` mount you point at appdata.

| | |
|---|---|
| Image size | **~4.2 GB** |
| Memory | ~400 MB idle, ~1.2 GB while a browser-rendered site is crawling |
| Appdata | ~16 MB after a small crawl; grows mostly with downloaded images |
| Ports | one, default `8000` |
| Volumes | one, `/config` -> `/mnt/user/appdata/shopping-hub` |
| Database | SQLite, inside `/config` -- no second container needed |

The image is large because several enabled sites render their listings in JavaScript
or sit behind a bot check and need a real Chromium (plus Scrapling's stealth
browser for eBay, Best Buy and Octopart when their API keys are unset). It is built on Microsoft's official Playwright image rather than
`python:slim` -- Chromium pulls in around 90 system libraries, and hand-assembling
those on a slim base is a brittle apt incantation that breaks on Debian point
releases.

---

## Get the image

The image is published, so you do not need to build anything:

```bash
docker pull allornothing/shopping-hub:latest
```

It is around 4.2 GB, so give the pull a few minutes on a normal connection.

<details>
<summary>Building it yourself instead</summary>

Clone the repo onto a share and build on the Unraid box:

```bash
git clone https://github.com/AllorNothingHQ/shopping-hub.git /mnt/user/isos/shopping-hub
```

```bash
cd /mnt/user/isos/shopping-hub && docker build -t allornothing/shopping-hub:latest .
```

Roughly 3-5 minutes, most of it pulling the Playwright base layer. Tagging it with
the same name means the template and compose file work unchanged.

</details>

---

## Add the container

**Easiest: Community Applications.** Open the **Apps** tab and search for
**shopping-hub**. Everything below is already filled in.
The manual routes are below for anyone not using CA.

**Option A -- the template (recommended).** On the Unraid box:

```bash
wget -O /boot/config/plugins/dockerMan/templates-user/my-shopping-hub.xml \
  https://raw.githubusercontent.com/aon082910/AoN-Unraid-Apps/main/Shopping-Hub/shopping-hub.xml
```

Then
**Docker -> Add Container** and pick **shopping-hub** from the template dropdown. Every
setting below is already filled in and described in the form.

**Option B -- by hand.** Docker -> Add Container, then:

| Field | Value |
|---|---|
| Name | `shopping-hub` |
| Repository | `allornothing/shopping-hub:latest` |
| Network Type | `Bridge` |
| Port | Container `8000` -> Host `8000` |
| Path | Container `/config` -> Host `/mnt/user/appdata/shopping-hub` (Read/Write) |
| Extra Parameters | `--shm-size=1g` |

Add these variables:

| Variable | Value | Why |
|---|---|---|
| `AUTH_USERNAME` | `aon0829` | The sign-in account's name. No password ships: see **First login** below |
| `TRUSTED_PROXIES` | *(empty)* | List the Cloudflare tunnel or reverse proxy (SWAG/NPM) that sends `X-Forwarded-For`. **Set it behind a tunnel or proxy** (AoN Sign-In S-RATE-4): 50 failed sign-ins in 15 minutes from one client address block that address for every user name, and with it empty every visitor has the proxy's address, so 50 wrong tries by anyone lock everyone out for up to 15 minutes. List the address the tunnel's or proxy's requests arrive from (look at `client=` in a sign-in log line); the proxy must send `X-Forwarded-For`. Sign-in and the live-search rate limit both read the caller's address through it. Replaces `SHOPPINGHUB_TRUST_PROXY`, which is ignored since 1.3.7 |
| `TZ` | `America/New_York` | The crawl schedule is interpreted in this zone |
| `PUID` | `99` | Unraid's `nobody` -- keeps appdata editable from the host |
| `PGID` | `100` | Unraid's `users` |
| `SHOPPINGHUB_MODE` | `serve` | Web UI and scheduler in one process |

Optional single sign-on (off until the first three are set; see the README, "Sign in"):

| Variable | Value | Why |
|---|---|---|
| `OIDC_ISSUER` | *(empty)* | Provider address, for example `https://auth.example.com` |
| `OIDC_CLIENT_ID` | *(empty)* | Shopping Hub's own client at the provider |
| `OIDC_REDIRECT_URL` | *(empty)* | `https://<address>/auth/oidc/callback` |
| `OIDC_CLIENT_SECRET` | *(empty)* | The client's secret (masked field) |
| `OIDC_PROVIDER_2FA` | `false` | `true` only if the provider client always asks for its own second factor |

Start it, then open `http://<tower-ip>:8000`.

---

## First login, and the setting that will bite you

### 1. First login: the setup code is in the log

Every page needs a signed-in session. The account is `aon0829` (or `AUTH_USERNAME`)
and **no password ships with the image**. On first start the log
(**Docker -> shopping-hub -> Logs**) shows a line like:

```
First login: open Shopping Hub from your local network, and use setup code ABCD-EFGH-JKMN-PQRS to choose the password for 'aon0829'.
```

Open `http://<tower-ip>:8000` from a computer on your home network, enter the code and
choose a password (12 characters or more). The code works once. Five wrong codes make
a new one (check the log again). First login is refused from the internet: a request
that came through the Cloudflare tunnel carries forwarding headers, so it never counts
as local, even though cloudflared connects from the server itself.

**Forgot the password:**

```bash
docker exec -u 99:100 shopping-hub python -m shoppinghub.cli reset-password
```

It clears the password, removes the second step (authenticator, backup codes) and the
single sign-on link, and signs out every browser. Within a minute (the next health
check) the log shows a new setup code; repeat first login with it. Restarting the
container also prints a new code while the password is not set.

Back up `/config/db/signin.key` with the database: it unlocks the authenticator secret of
the optional second step (**Account -> Sign-in security**).

`SHOPPINGHUB_ADMIN_TOKEN` from older versions is ignored now. Remove it from the template.

### 2. `--shm-size=1g` -- or browser-rendered sites go blank

Docker gives `/dev/shm` 64 MB by default. Chromium needs far more on heavy pages and
crashes when it runs out. The symptom is nasty because it is not an error: Banggood
and eBay simply return **zero listings**, which looks exactly like a broken selector.
Put `--shm-size=1g` in Extra Parameters and it goes away.

---

## First run

The container seeds `/config` on first start and says so:

```
[shopping-hub] seeded config.yaml into /config (edit it there; the image copy is ignored)
[shopping-hub] running as shopping-hub (99:100), TZ=America/New_York
Database ready. 16 sites seeded.
[shopping-hub] mode=serve (web UI + scheduler) on port 8000
[shopping-hub] scheduled full_crawl       0 3 * * *
[shopping-hub] scheduled refresh_prices   0 */6 * * *
```

(The `useradd warning: uid 99 outside of the UID_MIN 1000` line above it is normal --
Unraid's `nobody` is genuinely below the usual range.)

Your appdata now looks like this:

```
/mnt/user/appdata/shopping-hub/
├── config.yaml          which sites to crawl, keywords, schedule, matching weights
├── providers.yaml       API presets for Taobao / Tmall / 1688
├── duty.yaml            import duty rates (shipped disabled -- see below)
├── freight.yaml         shipping weight and volumetric rates
├── .env                 optional; container variables override anything here
├── db/shopping-hub.db      the catalog
├── media/               downloaded product images
├── fixtures/            saved HTML snapshots used by the offline tests
└── browser_profile/     saved logins for the domestic-China sites
```

**Edit the YAML files here, not in the image.** They survive rebuilds and upgrades.

To see the UI populated without waiting for a crawl:

```bash
docker exec -u 99:100 shopping-hub python -m shoppinghub.cli demo-seed
```

Then a real crawl:

```bash
docker exec -u 99:100 shopping-hub python -m shoppinghub.cli crawl --sites dhgate,banggood --keyword "usb c hub" --pages 2
```

That exact command was run inside the container during testing: 81 listings, zero
errors, Chromium included.

---

## Running the CLI

Everything works through `docker exec`. Use `-u 99:100` so anything it writes stays
owned correctly:

```bash
docker exec -u 99:100 shopping-hub python -m shoppinghub.cli health
```

```bash
docker exec -u 99:100 shopping-hub python -m shoppinghub.cli selftest --site dhgate
```

```bash
docker exec -u 99:100 shopping-hub python -m shoppinghub.cli stats
```

`health` is the one worth scheduling. It compares each site's recent yield against
its own history, so it distinguishes *broken* (worked last week, zero today) from
*idle* (never worked), and exits non-zero when something needs attention -- which
makes it a clean **User Scripts** cron job.

```bash
docker exec -u 99:100 shopping-hub python -m shoppinghub.cli rebuild-products --dry-run
```

`rebuild-products` recomputes every product's prices, counts, specs and title from its
listings. Products normally update only when one of their listings is crawled again, so
run it once after an update that fixes how products are summed up. `--dry-run` only reports;
drop it to save. It commits in batches, so it is safe while the app is running.

---

## Scheduled crawling

`SHOPPINGHUB_MODE=serve` runs the scheduler inside the web container. Seven jobs are
registered at boot; timings live in `config.yaml` under `schedule:` and are read in
your `TZ`:

```yaml
schedule:
  full_crawl: "0 3 * * *"        # 03:00 daily
  refresh_prices: "0 */6 * * *"  # every 6 hours
  spider_feed: "20 * * * *"      # hourly, only when Spider-Hub is set up
  fx_rates: "30 2 * * *"
  rematch: "0 5 * * 0"           # Sundays
  health_check: "0 7 * * *"
  retention: "0 4 * * 0"         # Sundays
```

Edit, then restart the container.

A full sweep of the default keyword list across all enabled sites takes roughly 20-40
minutes, and it is deliberately slow -- the per-host rate limiter spaces requests
2.5-6 s apart. Do not tighten it. You will get your home IP blocked by the same sites
you are trying to buy from.

To split the UI and the crawler into separate containers (handy if you want to
restart the UI without interrupting a crawl), run a second container from the same
image with `SHOPPINGHUB_MODE=schedule` and no port mapping, and set the first to
`SHOPPINGHUB_MODE=web`. Point both at the same `/config`.

---

## Optional variables

None of these are required to boot; the app skips whatever capability is missing.

| Variable | Effect if unset |
|---|---|
| `TRANSLATE_PROVIDER` + `ANTHROPIC_API_KEY` | Chinese listings are not translated, so they cannot be title-matched and mostly stay on their own product pages. `claude`, `openai`, `deepl`, `google_free` or `none` |
| `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY` | Used when `TRANSLATE_PROVIDER=openai`: any OpenAI-compatible gateway, for example OmniRoute at `http://<host>:20128/v1` with model `apps-default`. `LLM_API_KEY` can stay blank if the gateway needs none |
| `EBAY_CLIENT_ID` / `EBAY_CLIENT_SECRET` | eBay falls back to browser scraping -- works, just slower. Free keys at developer.ebay.com |
| `SHOPPINGHUB_PROXY` | Crawls come from your home IP. Fine for light use; a residential proxy is strongly recommended for sustained crawling. One URL, or several comma-separated for round-robin |
| `CN_PROVIDER_KEY` | Taobao / Tmall / 1688 stay unavailable without a browser login. See below |
| `OCTOPART_CLIENT_ID` / `SECRET` | Electronic-component part-number lookup is skipped |
| `SPIDERHUB_URL` / `SPIDERHUB_APP_KEY` | No shops from Spider-Hub. The address is its data API, `http://<server IP>:8788`; the key comes from its Settings, **Keys for apps** |

Translations are cached by content hash, so a repeat crawl of the same listings costs
nothing.

---

## Taobao, Tmall and 1688 in a container

These three need either a one-time interactive browser login or an API key, and the
login is genuinely awkward in a container because it wants a visible browser window.

**Recommended:** get an API key and set `CN_PROVIDER_KEY` (presets are in
`providers.yaml`). No login, no browser, works unattended -- which is what you want on
a server anyway. Verify it before enabling the sites:

```bash
docker exec shopping-hub python -m shoppinghub.cli provider-probe --preset otapi --keyword "usb hub"
```

**Alternative:** do the browser login on a desktop with the project checked out
normally, then copy the resulting `data/browser_profile/` into
`/mnt/user/appdata/shopping-hub/browser_profile/`. The cookies are portable. Expect to
redo it every few weeks.

Until you have done one or the other, leave those three `enabled: false` in
`config.yaml`, otherwise every crawl wastes minutes failing on them.

---

## Backup and keeping appdata from growing

Back up `/mnt/user/appdata/shopping-hub` -- that is the entire application state. The CA
Appdata Backup plugin covers it with no special configuration. `media/` is the bulk of
it and is regenerable by re-crawling, so exclude it if you want a small backup.

The container also looks after itself, weekly, without you doing anything: it takes
its own database snapshot into `/config/db/backups`, trims price history past a year,
deletes image files nothing references any more, and compacts the database file. This
matters more here than on a desktop -- an appdata share that quietly grows for two
years is the failure mode nobody notices until the array is full.

Two notes on the snapshots. They use SQLite's online backup API rather than copying
the file, so they are consistent even though the app never stops serving -- which is
also why they are worth keeping *in* appdata for the Appdata Backup plugin to pick up,
rather than relying on it to copy a live database safely. And they are rotated: seven
by default.

Change any of it under `retention:` in `/config/config.yaml`:

| Setting | Default | Effect |
|---|---|---|
| `price_history_days` | 400 | Older price points go. The newest for a listing is always kept |
| `orphan_media` | true | Sweep image files no record points at |
| `vacuum` | true | Compact the database file; SQLite does not shrink on its own |
| `backups` | 7 | Snapshots to keep. `0` turns them off |

Run it by hand any time:

```bash
docker exec shopping-hub python -m shoppinghub.cli retention
```

---

## Updating

Take a database snapshot first (safe while the app runs):

```bash
docker exec -u 99:100 shopping-hub python -m shoppinghub.cli backup
```

```bash
docker pull allornothing/shopping-hub:latest
```

Then **Docker -> shopping-hub -> Force Update**, or stop and start it.

Your YAML files in `/config` are never overwritten. A pristine copy of the defaults
lives at `/defaults` inside the image, so after an upgrade you can see what changed:

```bash
docker exec shopping-hub diff /defaults/config.yaml /config/config.yaml
```

Settings added by an upgrade show as missing from your copy. Add them by hand.

The first start on 1.3.6 or later re-keys the search index once, so each row's id
is its product id. This takes about half a second per 10,000 products. The log
shows a `search index: set rowid = product_id` line. Going back to an older image
is safe. The next start on 1.3.6 or later fixes any rows the older image added.

---

## Troubleshooting

**Every page sends me to Sign in / First login.** Expected: see **First login** above.
The setup code is in the container log. "First login works only from your local
network" means the request came through the tunnel or another proxy; open the app by
its LAN address instead.

**Every form says "Cross-site request refused." (403).** A reverse proxy in front of the
app rewrites the `Host` header. Keep the public host (cloudflared does by default; do not
set an HTTP Host Header override), or list the proxy in `TRUSTED_PROXIES` and have it
send `X-Forwarded-Host`.

**Banggood or eBay return zero listings.** Almost always a missing `--shm-size=1g` in
Extra Parameters.

**Permission denied writing to appdata.** Check `PUID=99` / `PGID=100` and that the
share is not read-only. The entrypoint chowns `/config` at start and warns in the log
if it cannot.

**A site that used to work now finds nothing.** Run `health` (above) to confirm, then
`selftest --site <key>` to see the live failure. These sites change their markup
without notice; that is why both commands exist.

**Everything fails with CERTIFICATE_VERIFY_FAILED.** Something on your network is
intercepting TLS -- antivirus HTTPS scanning is the usual culprit:

```bash
docker exec shopping-hub python -m shoppinghub.cli trust-setup
```

It probes a live certificate and reports which authority actually signed it.

**Container restarts in a loop.** `docker logs shopping-hub`. The entrypoint prints each
step as it happens, so the failing stage is normally the last line.

**Is it alive?** `http://<tower-ip>:8000/healthz` returns 200 when it is. That is also
the container's own HEALTHCHECK, so Unraid's Docker tab shows it as healthy.

---

## Notes on what it will not do

Duty ships **disabled with an empty rate table**, because rates depend on HTS
classification and change. Enable it in `duty.yaml` only if you have real numbers for
the goods you actually import -- a plausible-looking wrong duty rate is worse than
none.

Two sites ship **disabled** with the reason recorded in `config.yaml`: Alibaba (its
terms ban automated search) and GreetBuy (needs a login, and its 1688 data is
already covered by BuckyDrop and the USFans provider). TomTop and GearBest are also
off (TomTop is unreachable, GearBest is behind a Cloudflare challenge).

And the tool will not make importing cheaper than it is. The eBay baseline exists
precisely because buying domestically sometimes wins, and the break-even page will
tell you when.

# Shopping Hub

I wanted one page that shows what a part really costs on AliExpress, Alibaba, 1688, DHgate, LCSC and the rest, without ten open tabs. Shopping Hub crawls those sites, works out which listings are the same item, and puts every site's price, minimum order and shipping in one table, translated to English. eBay and Best Buy prices sit next to them, so I can see whether importing is cheaper than buying here.

Sites that don't ship to the US are marked, and the product page shows what a forwarding agent would add. It runs on my Unraid server on my own network. It doesn't buy anything. Every link opens the seller's page or a forwarding agent's.

![Shopping Hub home page: catalog summary, newest listings, categories and sources](docs/screenshot.png)

Image: [allornothing/shopping-hub](https://hub.docker.com/r/allornothing/shopping-hub) · Source: [AllorNothingHQ/shopping-hub](https://github.com/AllorNothingHQ/shopping-hub)

## Renamed from SourceHub (2.3.0)

An existing install needs no change. The old `SOURCEHUB_*` settings still work (the matching
`SHOPPINGHUB_*` name wins if both are set), an existing `sourcehub.db` stays in use, old
backups still count towards the backup limit, and `python -m sourcehub.cli` still runs.
From 2.3.0 the `.env` file in `/config` is read as well: check it, because settings
written there earlier were ignored and now apply.

## Install

**Unraid:** search **shopping-hub** in Apps and keep `--shm-size=1g` in Extra Parameters. The full walkthrough is in `UNRAID.md`.

**Docker:**

```bash
docker run -d --name shopping-hub -p 8000:8000 --shm-size=1g \
  -v ./appdata:/config \
  allornothing/shopping-hub:latest
```

Open `http://127.0.0.1:8000`. There's a `docker-compose.yml` in the repo too.

| Setting | Default | What it's for |
|---|---|---|
| Port | `8000` | Web UI |
| `/config` | your appdata folder | Database and settings |
| `AUTH_USERNAME` | `aon0829` | The sign-in account's name |
| `TRUSTED_PROXIES` | empty | IPs or CIDRs of reverse proxies whose forwarding headers are believed. **Set it behind a tunnel or proxy** (AoN Sign-In S-RATE-4): 50 failed sign-ins in 15 minutes from one client address block that address for every user name, and with it empty every visitor has the proxy's address, so 50 wrong tries by anyone lock everyone out for up to 15 minutes. List the address the tunnel's or proxy's requests arrive from (look at `client=` in a sign-in log line); the proxy must send `X-Forwarded-For`. |
| `CORS_ORIGINS` | empty | Other full origins (`https://host`) allowed to send signed-in writes. Rarely needed |
| `SHOPPINGHUB_PROXY` | none | Optional residential proxy for heavy crawling |
| `SPIDERHUB_URL` | empty | Address of Spider-Hub's data API, for example `http://192.0.2.10:8788`. See **Shops from Spider-Hub** |
| `SPIDERHUB_APP_KEY` | empty | The key for apps from Spider-Hub's Settings. Set it in the container template, never in a file in the repo |
| `OIDC_ISSUER` | empty | Single sign-on provider address (for example `https://auth.example.com`). Single sign-on stays off until this, `OIDC_CLIENT_ID` and `OIDC_REDIRECT_URL` are set |
| `OIDC_CLIENT_ID` | empty | This app's client ID at the provider (one client per app) |
| `OIDC_CLIENT_SECRET` | empty | The client's secret. Set it in the container template, never in a file in the repo |
| `OIDC_REDIRECT_URL` | empty | `https://<your address>/auth/oidc/callback`, as registered at the provider |
| `OIDC_PROVIDER_2FA` | `false` | `true` only when the provider's client always asks for its own second factor (Authelia `two_factor`); then a single sign-on skips Shopping Hub's code |

## Sign in

Every page needs a signed-in session (the AoN Sign-In Spec 2.1.0, vendored in `shoppinghub/aon_signin/`; the second step and single sign-on use its `one_account.py`, `seal.py` and `sso.py`). No password ships with the app.

1. Start the container and open its log (`docker logs shopping-hub`, or on Unraid Docker > shopping-hub > Logs). It prints a setup code like `ABCD-EFGH-JKMN-PQRS`.
2. Open Shopping Hub **from your home network** (first login is refused through the internet or a tunnel). You land on **First login**.
3. Enter the code and choose a password (at least 12 characters). You are signed in as `aon0829`.

Forgot the password? Run this, then use the new code from the log (it shows within a minute):

```bash
docker exec -u 99:100 shopping-hub python -m shoppinghub.cli reset-password
```

On a plain checkout, run `python -m shoppinghub.cli reset-password` while the server runs, and read the code in the server's console.

Sessions last 30 days. Change the password or sign out on the **Account** page; a password change signs out every other browser. Ten wrong passwords in 15 minutes block that address and name for the rest of the window.

**Second step (optional).** On **Account > Sign-in security**, turn on a code from an authenticator app (Aegis, 2FAS, Google Authenticator, 1Password). You get 10 backup codes, shown once; each works once in place of a code. After that, a right password asks for the code before you are signed in, and wrong codes count toward the same 10-tries limit. Turning it off or making new backup codes needs the password and a code. The secret is encrypted with the key file `signin.key` next to the database (`/config/db/signin.key`): back it up together with the database. Without it, sign in with a backup code and set the second step up again, or run `reset-password`.

**Single sign-on (optional, off by default).** Set `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` and `OIDC_REDIRECT_URL` (make a client for Shopping Hub at your provider, for example Authelia, with the callback `/auth/oidc/callback`). Single sign-on never makes accounts: sign in with your password, turn the second step on, then link it on **Sign-in security** with your password and a current authenticator code. After that **Sign in with single sign-on** works; Shopping Hub still asks for its own code unless `OIDC_PROVIDER_2FA=true`.

`reset-password` also removes the second step, the backup codes and the single sign-on link.

Scripts that used the JSON API without signing in now get `401`. The old `SHOPPINGHUB_ADMIN_TOKEN` is ignored (the log says so); remove it.

Use the `slim` tag if you don't want the bundled browser (about 0.3 GB instead of 1.2 GB). It skips eBay, 1688, Taobao and Tmall.

## How the pages are read

Each site is parsed by a recipe: a small YAML file of ordered rules for a listing and for a product page, in `shoppinghub/recipes/<site>/`. A rule can read the site's own JSON, its schema.org markup, a CSS selector or a URL shape, and every field has a fallback list, so ordinary markup reshuffles do not break a site. Where a shop has no working search at all, the recipe reads its product sitemap instead.

When a page stops matching, the crawl asks the configured LLM gateway for new rules and keeps them only if the repair finds at least as many listings as the site usually does. Learned rules live in `/config/recipes/` (shipped ones in the image), the last three versions are kept, and a site repairs at most once every 6 hours. `extract: legacy` in a site's block of `config.yaml` pins a site back to its hand-written adapter where one still exists (the API sites and the category walkers); sites that are recipe-only are parsed by their recipe regardless. `heal: false` turns repair off for it.

Repairs are rate-limited and reviewed only by their own result: an answer that finds too little, prices a listing at zero or produces the wrong URL shape is thrown away and the old recipe stays. The **Parse** column on the admin page shows each site's recipe version and tier.

## Shops from Spider-Hub

Spider-Hub is a self-hosted scraper: you click the data on a shop's page, and it collects the whole catalog on a schedule. Shopping Hub can read its product feed, so a shop without a recipe here still shows up in the comparison.

1. In Spider-Hub, make a key under **Keys for apps** and tick the shops.
2. Set `SPIDERHUB_URL` (the data API, normally port 8788, not the page you sign in to) and `SPIDERHUB_APP_KEY`, then restart. A container often cannot find a `.local` name; use the IP address then.
3. Open **Admin** and press **Import now**. After that, new runs are read every hour (`spider_feed` under `schedule:` in `config.yaml`).

Good to know:

- Each shop becomes a site with the name it has in Spider-Hub. Price watches are checked right after an import.
- A price that Spider-Hub could not read for certain, or one without a currency, stays empty. Set the shop's currency in Spider-Hub.
- A product leaves when Spider-Hub marks it as gone, or when no run has found it for 30 days. Nothing is removed because Spider-Hub does not answer; only after 30 days without contact do its products go, like those of any other site.
- A shop that is crawled here too can move to Spider-Hub. While it is still crawled here, products that are here already are left out of the import, and Admin shows how many wait. Set `enabled: false` for the shop in `config.yaml`: the next check moves its offers over, with product, price history and pictures. An offer stays as it is while Spider-Hub has no price or currency for it.
- Seller, minimum order and rating stay as this app found them, because the feed does not have them. Do not turn the shop's own crawl on again after the move, or its products show twice.

## Exporting for another app

The catalog can be handed to another app or to an agent in a portable shape
(`shoppinghub/pipeline/portable.py` has the schema):

    python -m shoppinghub.cli export --format jsonl --out catalog.jsonl
    python -m shoppinghub.cli export --format json --site madeinchina --out mde.json
    python -m shoppinghub.cli export --format csv --q "usb hub" --out usb.csv

Or run the MCP server (`python -m shoppinghub.mcp_server`, stdio) and let Claude or
another MCP client call `search_products`, `get_product`, `list_sites`,
`export_products`, `export_schema` and `crawl_site` directly.

## Fetch tiers

Plain HTTP and Playwright cover most sites. A recipe can also name
`via: scrapling` (a browser TLS fingerprint) or `via: stealth` (Scrapling's
patched Chromium, for bot walls and client-rendered pages) in its YAML; those
need the optional `scrapling[fetchers]` package and its browser, and the rest of
the app runs without them.

## Read before crawling

Taobao, Tmall and 1688 need a logged-in session, and most marketplaces rate-limit scrapers and may forbid it in their terms. The defaults are deliberately slow. Check each site's terms and crawl politely.

## Help

[Open an issue](https://github.com/AllorNothingHQ/shopping-hub/issues). MIT licensed.

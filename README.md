# Shopping Hub

I wanted one page that shows what a part really costs on AliExpress, Alibaba, 1688, DHgate, LCSC and the rest, without ten open tabs. Shopping Hub crawls those sites, works out which listings are the same item, and puts every site's price, minimum order and shipping in one table, translated to English. eBay and Best Buy prices sit next to them, so I can see whether importing is cheaper than buying here.

Sites that don't ship to the US are marked, and the product page shows what a forwarding agent would add. It runs on my Unraid server on my own network. It doesn't buy anything. Every link opens the seller's page or a forwarding agent's.

![Shopping Hub home page: catalog summary, newest listings, categories and sources](docs/screenshot.png)

Image: [allornothing/shopping-hub](https://hub.docker.com/r/allornothing/shopping-hub) · Source: [aon082910/shopping-hub](https://github.com/aon082910/shopping-hub)

## Install

**Unraid:** search **shopping-hub** in Apps, set an admin token, and keep `--shm-size=1g` in Extra Parameters. The full walkthrough is in `UNRAID.md`.

**Docker:**

```bash
docker run -d --name shopping-hub -p 8000:8000 --shm-size=1g \
  -v ./appdata:/config \
  -e SOURCEHUB_ADMIN_TOKEN=change-me \
  allornothing/shopping-hub:latest
```

Open `http://127.0.0.1:8000`. There's a `docker-compose.yml` in the repo too.

| Setting | Default | What it's for |
|---|---|---|
| Port | `8000` | Web UI |
| `/config` | your appdata folder | Database and settings |
| `SOURCEHUB_ADMIN_TOKEN` | none | Admin access |
| `SOURCEHUB_PROXY` | none | Optional residential proxy for heavy crawling |

Use the `slim` tag if you don't want the bundled browser (about 0.3 GB instead of 1.2 GB). It skips eBay, 1688, Taobao and Tmall.

## Read before crawling

Taobao, Tmall and 1688 need a logged-in session, and most marketplaces rate-limit scrapers and may forbid it in their terms. The defaults are deliberately slow. Check each site's terms and crawl politely.

## Help

[Open an issue](https://github.com/aon082910/shopping-hub/issues). MIT licensed.

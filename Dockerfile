# Shopping Hub -- container image for Unraid / any Docker host.
#
# Built on Microsoft's Playwright image rather than python:slim. Six of the enabled
# adapters need a real Chromium to run the page's JavaScript -- eBay, Banggood and
# AliExpress detail pages, plus 1688/Taobao/Tmall -- and Chromium pulls in ~90 system
# libraries. Installing those onto a slim base by hand is a long, brittle apt incantation that breaks on
# every Debian point release; this image is maintained by the Playwright team and
# already matches the browser build the Python package expects.
FROM mcr.microsoft.com/playwright/python:v1.66.1-noble

LABEL org.opencontainers.image.title="Shopping Hub" \
      org.opencontainers.image.description="Cross-marketplace product aggregation and price comparison" \
      org.opencontainers.image.source="https://github.com/AllorNothingHQ/shopping-hub"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    # Everything mutable lives under /config, which is the volume Unraid maps to
    # appdata. Nothing the app writes should land inside the image.
    # Image defaults have their own names, so they never override a setting you
    # make, under the new name or the old one (see shoppinghub/envnames.py).
    SHOPPINGHUB_IMAGE_CONFIG_DIR=/config \
    SHOPPINGHUB_IMAGE_HEADLESS=true \
    SHOPPINGHUB_IMAGE_MODE=serve \
    SHOPPINGHUB_IMAGE_PORT=8000 \
    PUID=99 \
    PGID=100 \
    UMASK=022 \
    TZ=Etc/UTC

WORKDIR /app

# Dependencies first so a source edit does not invalidate the pip layer.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Scrapling's patched stealth Chromium for the `via: stealth` recipes (eBay UK,
# Best Buy, Octopart). The slim image skips it: those sites fall back to drift.
RUN scrapling install || true
# `scrapling install` puts its own patched Chromium in /ms-playwright and can
# displace the build the Playwright package expects; put that one back so the
# Playwright sites (Temu, 1688, AliExpress detail) still launch.
RUN python -m playwright install chromium
COPY shoppinghub/ ./shoppinghub/
# The old package name, for scripts that still use it.
COPY sourcehub/ ./sourcehub/
COPY config.yaml providers.yaml duty.yaml freight.yaml ./
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# The defaults are copied into /config on first start (see entrypoint), so keep a
# pristine copy inside the image to seed from and to diff against after upgrades.
RUN mkdir -p /defaults \
    && cp config.yaml providers.yaml duty.yaml freight.yaml /defaults/

EXPOSE 8000
VOLUME ["/config"]

HEALTHCHECK --interval=60s --timeout=10s --start-period=40s --retries=3 \
    CMD python -c "import urllib.request,sys; from shoppinghub.envnames import env,load_env_files; load_env_files(); \
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:'+(env('PORT') or '8000')+'/healthz', timeout=8).status==200 else 1)"

ENTRYPOINT ["/entrypoint.sh"]

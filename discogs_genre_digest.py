#!/usr/bin/env python3
"""
Daily Discogs record-store genre digest.

Checks a list of Discogs marketplace sellers for items listed in the last
LOOKBACK_HOURS, keeps the ones whose release genres/styles match
GENRES_INCLUDE, and emails an HTML digest.

Stateless by design: "new" means "posted inside the lookback window", so there
is no database and nothing to commit back to the repo. The window is
deliberately longer than 24h, which means a listing posted very late in the day
can show up in two consecutive digests. That is an accepted, documented
trade-off -- see README.md.

Every setting in the CONFIG block can be overridden by an environment variable,
so genres, sellers and the lookback window can be changed from the GitHub web UI
(repo Variables, or the "Run workflow" form) without editing this file.
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import smtplib
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from urllib.parse import quote, quote_plus, urlparse

import requests

# ---------------------------------------------------------------------------
# CONFIG -- edit these, or override them with environment variables
# ---------------------------------------------------------------------------

# Discogs seller username -> display name used in the email.
# The key must be the store's Discogs SELLER USERNAME, not their website.
# Find it in the URL of their shop page: discogs.com/seller/<username>/profile
# Verified against the live API on 2026-08-18. decks.de added 2026-08-23:
# 39,915 items for sale, updating in real time -- like Rush Hour, expect it
# to occasionally bulk-list and push the run into the MAX_RELEASE_LOOKUPS /
# MAX_PAGES safety caps rather than checking every listing.
#
# KillaCutz added 2026-09-19, verified live the same day: 20,505 items for
# sale, 99.8% over 13,978 ratings, Amsterdam. Their own site (killacutz.com,
# and killacutz.nl which redirects to it) is a plain WordPress page with no
# webshop -- no WooCommerce REST API, no product feed, nothing to scrape --
# so Discogs is the only place their stock is listed. The API resolves the
# username case-insensitively (checked: "killacutz" and "KILLACUTZ" both
# return this same account), so only the display name below is cosmetic.
SELLERS = {
    "RushHour": "Rush Hour",             # rushhour.nl
    "clone.nl": "Clone",                 # clone.nl
    "offbeat__records": "Offbeat Records",  # note: two underscores
    "decks.de": "Decks",                 # decks.de -- huge, very active seller
    "KillaCutz": "Killa Cutz",           # killacutz.com, second-hand, Amsterdam
}

# Genres/styles to keep, matched whole-word and case-insensitively against the
# release's genres + styles. "house" also catches "Deep House" / "Acid House" /
# "Tech House"; "techno" also catches "Dub Techno" / "Minimal Techno"; and
# punctuation is ignored, so "italo" catches "Italo-Disco".
#
# Because matching is whole-word, "electro" means Electro and Electro House --
# NOT "Electronic". Add or remove freely; empty list = keep everything.
GENRES_INCLUDE = [
    "techno", "house", "electro", "acid",
    "disco", "italo", "new beat", "ebm",
    "breakbeat", "trance",
]

# Formats to keep, matched case-insensitively against the release's format
# names (as Discogs categorises them: "Vinyl", "CD", "Cassette", "File", ...).
# A release can carry more than one -- e.g. "Vinyl" + "File" for a record that
# ships with a download code -- and is kept if ANY of its formats matches.
# Empty list = keep everything.
FORMATS_INCLUDE = ["Vinyl"]

# Per-store genre/style override. A store not mentioned here uses the global
# GENRES_INCLUDE above; a store listed here uses ONLY its own list instead
# (replaces, does not add to, the global one). Give a store's list as
# empty/"all"/"*" via GENRES_BY_STORE to switch off genre filtering for just
# that one store while the rest keep the global filter.
#
# Example: Offbeat mostly stocks trance/new-beat, Clone mostly house --
# GENRES_BY_STORE = {"offbeat__records": ["trance", "new beat"], "clone.nl": ["house"]}
#
# Empty dict (the default) means every store uses the same global filter.
GENRES_BY_STORE: dict[str, list[str]] = {}

# Non-Discogs sources: fetched directly from a shop's own site rather than
# via the Discogs API, so neither carries structured genre/style/format data
# the way a Discogs release does. Genre matching for these runs against the
# item's title + description TEXT instead (same whole-word engine, just fed
# prose instead of a genres/styles array), and format is classified from
# whatever format signal each source actually exposes -- see
# classify_clone_format() / classify_deejay_format() for exactly what that
# means for each one. Both respect GENRES_INCLUDE/GENRES_BY_STORE (using the
# *_KEY below) and FORMATS_INCLUDE like every other source.

# clone.nl's own new-arrivals RSS feed -- a different catalogue from their
# Discogs marketplace listings (if "clone.nl" is also in SELLERS above), so
# both can legitimately appear as separate sections without duplicating.
# Verified live and real (not every shop exposes one -- deejay.de below does
# not). pubDate is day-precision only (always midnight in every item
# observed), coarser than Discogs' second-precision `posted` field.
CLONE_RSS_URL = "https://clone.nl/rss/all"
CLONE_RSS_KEY = "clone-rss"  # use this as a key in GENRES_BY_STORE to override just this source
CLONE_RSS_ENABLED = True

# Same idea as DEEJAY_SOFT_FAIL below, for the same kind of reason. Observed
# live, five scheduled runs in a row (2026-10-06 to 2026-10-10): clone.nl's
# Cloudflare answered the feed request from GitHub Actions with 403 Forbidden
# on every attempt, while the identical request from a residential connection
# returned 200. A block on the runner's IP range is not something this script
# can retry its way past, and the cost of treating it as a hard failure was
# out of proportion: the email still went out, but the non-zero exit skipped
# the publish step, so the player link in each of those emails was dead and
# the already-shown ids were never committed. With this on, a clone.nl RSS
# failure is still logged as an ERROR and still shown in the digest as "Could
# not check: clone.nl RSS", but the run stays green and publishes.
# Set CLONE_RSS_SOFT_FAIL=false to go back to a hard failure (red run).
CLONE_RSS_SOFT_FAIL = True

# How many whole days before the lookback cutoff the clone.nl feed is still
# read back to. pubDate is day-precision (see fetch_clone_rss), and the 403
# above still happens on some days (again on 2026-10-22..25, while 10-19 and
# 10-21 got through): without slack, anything clone.nl published on a
# blocked day has aged out of the window by the next day the fetch works,
# and is never shown. With it, the first run that gets through catches up on
# the whole blocked stretch. clone_seen.json stops the wider window from
# repeating anything, so the only cost is skipping a few more already-seen
# items per run. The feed only holds its newest 100 items -- about ten days'
# worth on 2026-10-25 -- so going much past 7 buys nothing.
CLONE_RSS_SLACK_DAYS = 7

# clone.nl's own item pages embed direct MP3 preview clips per track (not
# YouTube), e.g. clone.nl/platen/mp3/84483/1 Release It.mp3 -- confirmed live
# by fetching a real item page, not assumed. That means real inline playback
# for this source, same as Discogs releases get via YouTube, just backed by
# a plain <audio> element instead of a hidden YouTube player.
#
# Getting it costs one extra HTTP request per MATCHED item (not per item in
# the feed -- only for the ones that already passed genre/format filtering),
# so this is capped independently of MAX_VIDEOS_PER_RELEASE to bound worst
# case request volume on a broad-filter run. Items beyond the cap still
# appear in the digest, just without playable tracks.
CLONE_AUDIO_MAX_ITEMS = 30

# deejay.de has no RSS/Atom feed (checked directly: no <link rel="alternate">
# anywhere, and every guessed feed path returns their normal 200 HTML rather
# than a real feed). This scrapes their "All / News" page's HTML instead,
# which is NOT a publisher-provided contract the way RSS is -- it WILL break
# silently if deejay.de redesigns that page. fetch_deejay_html() logs a loud
# warning if it ever finds zero items, since that page realistically always
# has some, so a scraper break is noticeable rather than just going quiet.
#
# There is also no reliable "when was this added to the shop" signal: the
# page's own per-item date looks like a release date, not an arrival date
# (some items literally show "Release unknown"), so unlike every other
# source here, this one can't use a time-based lookback cutoff at all.
# Instead, article ids are remembered explicitly: docs/deejay_seen.json
# (committed by the workflow, same git-as-state pattern as docs/likes.json)
# tracks every id already shown, and each run skips anything already in it
# -- so "new" here means "not shown before", checked once and forgotten,
# rather than derived from a timestamp. See fetch_deejay_html().
DEEJAY_URL = "https://www.deejay.de/m_All/sm_News/lang_en"
DEEJAY_KEY = "deejay"
DEEJAY_ENABLED = True
DEEJAY_MAX_ITEMS = 60  # how many of the page's items to consider each run

# Observed live, repeatedly: deejay.de is reachable in well under a second
# from a plain residential connection, but GitHub Actions runs against the
# exact same URL have failed with a connect timeout multiple times in a
# row -- consistent with the runner's datacenter IP range being blocked or
# rate-limited specifically, which more retries or a longer timeout cannot
# fix (a deliberate block just keeps timing out regardless). Since this
# isn't something you can act on day to day, a deejay.de failure no longer
# fails the whole run's exit code when this is on -- it's still logged as
# an ERROR and still shown in the digest as "Could not check: deejay.de",
# just not treated as urgent. Set DEEJAY_SOFT_FAIL=false to go back to a
# hard failure (red run) for this source too.
DEEJAY_SOFT_FAIL = True

# How many days to remember a deejay.de article id before pruning it from
# docs/deejay_seen.json, bounding the file's growth. Long enough that the
# id has certainly scrolled off the page's own "News" listing by then (it
# only ever shows recent stock), so nothing is lost by forgetting it.
DEEJAY_SEEN_KEEP_DAYS = 90

# deejay.de items DO get real audio: each track's own MP3 lives at a
# predictable, static URL sharded by the article id's own last two digits
# (streamit/{tens}/{units}/{id}{letter}.mp3 -- same pattern as their cover
# image URLs), confirmed directly fetchable over plain HTTP with no session
# or cookie required. Their player JS routes playback through a
# session-gated AJAX call, which looked like a hard wall at first, but a
# real browser network capture showed that call is for play-count tracking,
# not access control -- the file itself needs no ticket. See
# extract_deejay_tracks() / deejay_stream_url().
#
# For the rarer item with no tracklist of its own (e.g. a single with
# nothing listed), this falls back to cross-referencing Discogs' release
# search and borrowing its community-submitted YouTube links when a
# confident match is found (never a guess -- see confident_discogs_match()).
# That costs one extra Discogs API search per fallback item (plus a
# release-detail fetch on a hit, counted against MAX_RELEASE_LOOKUPS same as
# everything else), so it's capped independently.
DEEJAY_DISCOGS_LOOKUP_MAX_ITEMS = 20

# clone.nl and deejay.de's "new arrivals" feeds mix items that are actually
# in stock with pre-orders and sold-out listings still shown for a while --
# confirmed live: 9 of 10 sampled clone.nl items were "preorder", not
# available now. Both sites only expose this on the item's own detail page,
# not the list/feed view, so checking it costs one extra request per item --
# free for clone.nl (same page already fetched for audio) but a genuinely
# new fetch for deejay.de, hence its own cap. 0 disables the deejay.de check.
DEEJAY_STOCK_CHECK_MAX_ITEMS = 20

# yoyaku.io (Paris) is the best-behaved source in this file, and the only one
# that needs no scraping at all: it runs WordPress/WooCommerce with the REST
# API left open, so everything comes from documented JSON endpoints rather
# than from regexes over markup that can be redesigned away.
#
# Three things it gives that clone.nl and deejay.de cannot:
#
#   * A real genre taxonomy. /wp-json/wp/v2/product returns `musicstyle` term
#     ids per release ("House", "Deep House", "Electro", ...), so this source
#     filters on the shop's OWN genre tags, exactly like Discogs does -- not
#     on whether a word happens to appear in the blurb, which is the
#     best the other two allow.
#   * Server-side date filtering. `?after=<timestamp>&orderby=date` means the
#     lookback window costs one request regardless of how much they listed,
#     instead of paging until the dates run out.
#   * Direct MP3s. Their player plugin exposes /wp-json/fwap/v1/track/<id>,
#     which returns real per-track MP3 URLs on a CDN -- verified live: plain
#     GET, no nonce, no cookie, audio/mpeg with byte ranges, so the playbar
#     can seek in it. One request per matched item, capped below.
#
# Verified live on 2026-09-03: 58 releases in a 48h window, 25 of them tagged
# House, and the track endpoint returned playable MP3s for them.
YOYAKU_API_BASE = "https://yoyaku.io/wp-json"
YOYAKU_KEY = "yoyaku"  # use this as a key in GENRES_BY_STORE to override just this source
YOYAKU_ENABLED = True

# Safety cap on how many releases from the window are considered, in case
# they bulk-list. Same intent as MAX_PAGES for Discogs sellers.
YOYAKU_MAX_ITEMS = 120

# One extra request per MATCHED item buys its tracklist and MP3s (see
# YOYAKU_API_BASE above). Capped independently, same as clone.nl's: items
# past the cap still appear, just without playable tracks. 0 disables audio.
YOYAKU_AUDIO_MAX_ITEMS = 30

# SoundCloud likes and Discogs sellers, published by the browser extension.
#
# The "Bandcamp collectie sorteren" Chrome extension matches every track you
# like on SoundCloud to a release, and checks stock at record shops this
# runner can't reach (clone.nl, Juno and Discogs' sell pages all refuse a
# datacenter IP -- see "SoundCloud likes and Discogs sellers" in README.md).
# It writes the result into docs/ through the GitHub API:
#   docs/soundcloud_likes.json  -- every liked release + stock per shop
#   docs/discogs_sellers.json   -- sellers in your country with 2+ of them
# This script only READS those two files. What it saw last time lives in its
# own docs/soundcloud_seen.json / docs/discogs_sellers_seen.json, so there is
# never a second writer on the extension's files (the publish step's
# "-X ours" merge would otherwise silently drop the extension's update).
SOUNDCLOUD_ENABLED = True
SOUNDCLOUD_MAX_ITEMS = 25      # releases listed in the "came in stock" block

# Likes (the hearts on the player page): every run checks each liked record
# at its shop again -- is the Discogs listing still for sale, is the shop's
# copy in stock, on pre-order, sold out, or gone -- and writes the answer to
# docs/likes_status.json, which likes.html sorts each store's likes by: in
# stock on top, out of stock and gone below. Nothing is ever removed from
# your likes: a sold Discogs listing stays, marked gone, until you unlike it
# yourself.
# likes.json is written only by the browser and likes_status.json only by
# this script, for the same never-two-writers reason as above.
LIKES_STATUS_ENABLED = True
# Most likes checked per run, longest-unchecked first, so a long list is
# worked through over a few days rather than stretching one run.
LIKES_CHECK_MAX_ITEMS = 200
SOUNDCLOUD_SEEN_KEEP_DAYS = 30 # a shop row that vanishes is remembered this long
SELLERS_ENABLED = True
# Older than this and the sellers block says so instead of presenting the
# list as today's: the extension only runs while your PC/Chrome is on.
SELLERS_MAX_AGE_HOURS = 72

# How far back to look, in hours.
#
# The digest is stateless: it asks "was this listed in the last N hours?"
# rather than remembering what it already sent. So this value should roughly
# match how often the workflow runs, plus a couple of hours of buffer.
#
# Widening this makes emails REPEAT rather than find more: anything still
# inside the window on the next run gets sent again.
#
# On the default daily schedule:
#   26  = each record appears exactly once, and nothing is ever missed,
#         because consecutive 26h windows cover every hour of the day.
#   48  = the setting here. Records can appear twice, but a shop that lists
#         every other day still lands in a digest.
#   72+ = measured at 2038 listings on 2026-08-18, because Rush Hour
#         bulk-lists thousands at a time. That blows past
#         MAX_RELEASE_LOOKUPS, so the digest truncates -- and then repeats
#         the same truncated batch for three days running.
#
# For fuller emails without repeats, run less often and keep the two in step,
# e.g. cron "17 5 */3 * *" in the workflow with LOOKBACK_HOURS = 74.
LOOKBACK_HOURS = 48

# ---------------------------------------------------------------------------
# Tunables (rarely need changing)
# ---------------------------------------------------------------------------

API_BASE = "https://api.discogs.com"

# Discogs silently blocks generic user agents (curl/..., python-requests/...).
# Must be distinctive. Override with USER_AGENT once you know your repo URL.
USER_AGENT = "DiscogsGenreDigest/1.0 +https://github.com/joris/discogs-genre-digest"

HTTP_TIMEOUT = 30           # seconds per request

# Per-item detail fetches (clone.nl tracklists, deejay.de stock pages) are
# enrichment: nice to have, never worth stalling a run for. They get a
# short timeout and a single retry, unlike the one big per-run feed fetch.
#
# This matters because of a real incident: a run that normally finishes in
# 0-2 minutes ran 22+ minutes and still produced no clone.nl audio. With
# the default 3 attempts at a 30s timeout, ~30 unreachable items is close
# to an hour of pure waiting, for nothing -- the host simply wasn't
# reachable from that runner.
ITEM_FETCH_KW = {"timeout": 10, "attempts": 2, "backoff": (2,)}

# ...and if that many item fetches fail back to back, stop trying for the
# rest of the run. Consecutive failures mean the host is unreachable from
# here, not that individual pages are flaky, so working through the
# remaining items can only waste time. Bounds the worst case no matter how
# many items matched.
ITEM_FETCH_GIVE_UP_AFTER = 3
MAX_ATTEMPTS = 4            # attempts per request before giving up
MIN_REQUEST_INTERVAL = 1.1  # seconds between calls -> ~54/min, under the 60/min cap
RATELIMIT_FLOOR = 5         # when this few requests remain in the window...
RATELIMIT_SLEEP = 15        # ...pause this long to let the window roll over
MAX_PAGES = 20              # safety cap on inventory pages per seller per run.
                             # Override with MAX_PAGES to see more than 2000
                             # listings/seller in the lookback window.
PER_PAGE = 100              # max allowed by the API

# How many "listen" links to show per release.
#
# Discogs videos are community-contributed, so a well-known record can carry
# dozens -- one Steve Bug 12" had 56, which would swamp the email. This caps
# the list after deduplication. Override with MAX_VIDEOS_PER_RELEASE.
MAX_VIDEOS_PER_RELEASE = 6

# How many days of dated player pages to keep in the archive directory.
ARCHIVE_KEEP_DAYS = 30

# On the player page, covers for the first this-many records load straight
# away; the rest load as they come near (see render_player_page).
THUMBS_EAGER = 80

# Hard ceiling on release lookups per run, across all sellers.
#
# This exists because shops bulk-list. Rush Hour was measured dumping 2000+
# records in a single batch; at ~1.1s per lookup that is 37+ minutes, which
# would blow the workflow timeout and produce an unreadable email. When the
# budget runs out the digest is sent with what it has, plus a note saying how
# many listings went unchecked. Override with MAX_RELEASE_LOOKUPS.
MAX_RELEASE_LOOKUPS = 400

LOG = logging.getLogger("digest")


# ---------------------------------------------------------------------------
# Environment helpers
# ---------------------------------------------------------------------------

def env_str(name: str, default: str) -> str:
    value = os.environ.get(name)
    return value.strip() if value and value.strip() else default


def env_int(name: str, default: int) -> int:
    """Read an int from the environment, falling back to the default if unset
    or unparseable (a typo in a repo variable should not kill the run)."""
    raw = os.environ.get(name)
    if not raw or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        LOG.warning("%s=%r is not a whole number - using default %s", name, raw, default)
        return default


def env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def env_csv_list(name: str, default: list[str]) -> list[str]:
    """Comma-separated list, e.g. GENRES_INCLUDE="techno,deep house,electro"
    or FORMATS_INCLUDE="Vinyl,CD". Shared by the genre and format filters,
    since both are "comma list, empty means no filtering" in the same way.

    Unset or empty keeps the in-code default -- GitHub Actions passes an empty
    string for variables and inputs that were never set, so empty cannot mean
    "no filtering" here. To actually turn filtering off, set it to "all" or "*".
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return list(default)
    raw = raw.strip()
    if raw.lower() in {"all", "*"}:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def env_sellers(name: str, default: dict[str, str]) -> dict[str, str]:
    """Optional override, format: "username=Display Name, other=Other Name".

    A bare "username" with no "=" uses the username as the display name.
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return dict(default)
    sellers: dict[str, str] = {}
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        username, _, display = chunk.partition("=")
        username = username.strip()
        if username:
            sellers[username] = display.strip() or username
    return sellers or dict(default)


def env_genres_by_store(name: str, default: dict[str, list[str]]) -> dict[str, list[str]]:
    """Per-seller genre override, format: "user1: techno, house; user2: disco".

    A username not mentioned here is absent from the returned dict, which
    build_digest() reads as "use the global GENRES_INCLUDE filter for this
    store". A username IS present but with an empty list when its terms are
    "all"/"*", which means "no genre filtering for this one store" -- that is
    deliberately a different, distinguishable state from "not overridden".
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return dict(default)
    result: dict[str, list[str]] = {}
    for block in raw.split(";"):
        block = block.strip()
        if not block:
            continue
        username, sep, term_part = block.partition(":")
        username = username.strip()
        if not username or not sep:
            continue
        term_part = term_part.strip()
        if term_part.lower() in {"all", "*"}:
            result[username] = []
        else:
            result[username] = [t.strip() for t in term_part.split(",") if t.strip()]
    return result or dict(default)


# ---------------------------------------------------------------------------
# Discogs API access
# ---------------------------------------------------------------------------

class DiscogsError(RuntimeError):
    """A Discogs request failed after exhausting retries.

    `status` is the HTTP status when Discogs answered with a 4xx, None for
    network errors and exhausted retries. The likes check needs the
    difference: a 404 means the listing is gone, a timeout means nothing."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class FeedError(RuntimeError):
    """A non-Discogs source (RSS feed or scraped page) failed. `status` as
    for DiscogsError: set only when the server answered with a 4xx."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


# Fuller, more browser-like headers than User-Agent alone. Doesn't change
# anything observed from a residential IP (deejay.de and clone.nl both
# answer in well under a second either way, no rate-limit or CDN headers
# either way) -- kept anyway since it's a real, free reduction in how
# obviously automated a request looks, and costs nothing.
def http_headers(user_agent: str) -> dict[str, str]:
    return {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }


def http_get_text(url: str, user_agent: str, timeout: int = HTTP_TIMEOUT,
                  attempts: int = 3, backoff: tuple[float, ...] = (3, 10)) -> str:
    """The body of http_get(); see there."""
    return http_get(url, user_agent, timeout, attempts, backoff).text


def http_get(url: str, user_agent: str, timeout: int = HTTP_TIMEOUT,
             attempts: int = 3, backoff: tuple[float, ...] = (3, 10)) -> requests.Response:
    """Plain GET with retries and growing backoff. Used by the non-Discogs
    sources, which don't need the Discogs client's rate-limit and paging
    machinery -- that's specific to a 60/min marketplace budget.

    Observed live and repeatedly: deejay.de has failed with a CONNECT
    timeout from GitHub Actions specifically -- the TCP handshake itself
    never completes -- while answering the identical request in under a
    second from elsewhere, and the SAME workflow has then succeeded again a
    run or two later with nothing changed. That pattern (fails, then
    recovers on its own) is exactly what backoff-and-retry is for: a longer
    timeout on one attempt would not help a connection that is not merely
    slow, but retrying again after a real pause can, if what's blocking it
    is a transient or rate-limit condition that clears on its own. The
    default here is deliberately modest (per-item detail fetches use it too,
    and should fail fast rather than slow down a run with many items) --
    callers making the one big per-run feed fetch pass more attempts and
    longer backoff explicitly, since that single call is worth spending
    more time on.
    """
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            resp = requests.get(url, headers=http_headers(user_agent), timeout=timeout)
            resp.raise_for_status()
            return resp
        except requests.RequestException as exc:
            last_exc = exc
            # A 4xx is the server's answer, not a hiccup: a 403 from a block
            # or a 404 for a page that isn't there stays that way however
            # long we wait (seen live: clone.nl's 403 cost 110s of backoff
            # per run for nothing). 408 and 429 are the two worth retrying.
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status is not None and 400 <= status < 500 and status not in (408, 429):
                raise FeedError(f"GET {url} failed: {exc}", status=status)
            if attempt < attempts:
                wait = backoff[min(attempt - 1, len(backoff) - 1)]
                LOG.warning("GET %s failed (attempt %d/%d): %s - retrying in %ss",
                           url, attempt, attempts, exc, wait)
                time.sleep(wait)
    raise FeedError(f"GET {url} failed after {attempts} attempt(s): {last_exc}")


class Discogs:
    """Thin Discogs client: paces requests, retries transient failures, and
    backs off when the live rate-limit headers say the window is nearly spent."""

    def __init__(self, token: str, user_agent: str,
                 lookup_budget: int = MAX_RELEASE_LOOKUPS,
                 video_limit: int = MAX_VIDEOS_PER_RELEASE,
                 max_pages: int = MAX_PAGES) -> None:
        self.session = requests.Session()
        headers = {"User-Agent": user_agent}
        if token:
            headers["Authorization"] = f"Discogs token={token}"
        self.session.headers.update(headers)
        self._last_request_at = 0.0
        self.request_count = 0
        self.lookup_budget = lookup_budget
        self.video_limit = video_limit
        self.max_pages = max_pages
        # release id -> {"genres": [...], "styles": [...], "thumb", "videos"}
        self._release_cache: dict[int, dict] = {}

    def _throttle(self) -> None:
        wait = MIN_REQUEST_INTERVAL - (time.monotonic() - self._last_request_at)
        if wait > 0:
            time.sleep(wait)
        self._last_request_at = time.monotonic()

    @staticmethod
    def _respect_ratelimit(resp: requests.Response) -> None:
        raw = resp.headers.get("X-Discogs-Ratelimit-Remaining")
        if raw is None:
            return
        try:
            remaining = int(raw)
        except ValueError:
            return
        if remaining <= RATELIMIT_FLOOR:
            total = resp.headers.get("X-Discogs-Ratelimit", "?")
            LOG.info(
                "Rate limit nearly spent (%s/%s left) - pausing %ss",
                remaining, total, RATELIMIT_SLEEP,
            )
            time.sleep(RATELIMIT_SLEEP)

    def get(self, path: str, params: dict | None = None) -> dict:
        url = f"{API_BASE}{path}"
        last_error = "unknown error"

        for attempt in range(1, MAX_ATTEMPTS + 1):
            self._throttle()
            try:
                resp = self.session.get(url, params=params, timeout=HTTP_TIMEOUT)
            except requests.RequestException as exc:
                last_error = f"network error: {exc}"
                if attempt == MAX_ATTEMPTS:
                    break
                backoff = 2 ** attempt
                LOG.warning("%s on %s - retrying in %ss", last_error, path, backoff)
                time.sleep(backoff)
                continue

            self.request_count += 1

            # 429: too many requests. Honour Retry-After when Discogs sends it.
            if resp.status_code == 429:
                retry_after = resp.headers.get("Retry-After")
                try:
                    delay = float(retry_after) if retry_after else RATELIMIT_SLEEP
                except ValueError:
                    delay = RATELIMIT_SLEEP
                last_error = "rate limited (HTTP 429)"
                if attempt == MAX_ATTEMPTS:
                    break
                LOG.warning("Rate limited on %s - waiting %ss", path, delay)
                time.sleep(delay)
                continue

            # 5xx: Discogs having a moment. Retry.
            if resp.status_code >= 500:
                last_error = f"server error (HTTP {resp.status_code})"
                if attempt == MAX_ATTEMPTS:
                    break
                backoff = 2 ** attempt
                LOG.warning("%s on %s - retrying in %ss", last_error, path, backoff)
                time.sleep(backoff)
                continue

            # 4xx: our fault (bad username, bad token). Do not retry.
            if resp.status_code >= 400:
                detail = ""
                try:
                    detail = str(resp.json().get("message", ""))[:200]
                except ValueError:
                    detail = resp.text[:200]
                hint = ""
                if resp.status_code == 401:
                    hint = " - check DISCOGS_TOKEN"
                elif resp.status_code == 404:
                    hint = " - check the seller username"
                elif resp.status_code == 403:
                    hint = " - Discogs may be blocking the User-Agent"
                raise DiscogsError(
                    f"HTTP {resp.status_code} on {path}{hint}"
                    + (f": {detail}" if detail else ""),
                    status=resp.status_code,
                )

            self._respect_ratelimit(resp)

            try:
                return resp.json()
            except ValueError:
                last_error = "response was not valid JSON"
                if attempt == MAX_ATTEMPTS:
                    break
                LOG.warning("%s on %s - retrying", last_error, path)
                time.sleep(2 ** attempt)
                continue

        raise DiscogsError(f"{path} failed after {MAX_ATTEMPTS} attempts: {last_error}")

    def release_info(self, release_id: int) -> dict | None:
        """Genres, styles and thumbnail for a release, or None if the per-run
        lookup budget is spent.

        Cached, because the same record is often listed by more than one shop
        (or twice by one shop). Cache hits are free and never cost budget.
        """
        cached = self._release_cache.get(release_id)
        if cached is not None:
            return cached
        if self.lookup_budget <= 0:
            return None
        self.lookup_budget -= 1

        data = self.get(f"/releases/{release_id}")
        info = {
            "genres": [g for g in (data.get("genres") or []) if g],
            "styles": [s for s in (data.get("styles") or []) if s],
            "thumb": data.get("thumb") or "",
            # Free: these are the same response we already fetch for genres.
            "videos": extract_videos(data.get("videos"), self.video_limit),
            "formats": [f.get("name") for f in (data.get("formats") or []) if f.get("name")],
            "year": release_year(data.get("year")),
            # Also free, same response: the release's own tracklist, and how
            # many Discogs users have it in their collection / wantlist.
            "tracklist": extract_tracklist(data.get("tracklist")),
            "have": community_count(data.get("community"), "have"),
            "want": community_count(data.get("community"), "want"),
        }
        self._release_cache[release_id] = info
        return info

    def search_release(self, query: str) -> list[dict]:
        """Discogs' own release search, used to cross-reference a release
        from a source that has no video data of its own (deejay.de) against
        Discogs' community-submitted YouTube links. Not counted against
        lookup_budget -- that budget is specifically for /releases/{id}
        detail calls, and search is a distinct, comparatively cheap step."""
        try:
            data = self.get("/database/search", params={"q": query, "type": "release", "per_page": 5})
        except DiscogsError:
            return []
        return data.get("results") or []


# ---------------------------------------------------------------------------
# Fetching and filtering
# ---------------------------------------------------------------------------

def parse_posted(value: str | None) -> datetime | None:
    """Parse a listing's `posted` timestamp into an aware UTC datetime.

    Discogs sends e.g. "2026-08-18T05:59:45-07:00". We also tolerate a
    trailing "Z" and naive timestamps (assumed UTC) so a format change on
    their side does not crash the run.
    """
    if not value:
        return None
    text = str(value).strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def fetch_recent_listings(api: Discogs, username: str, cutoff: datetime):
    """Yield listings posted at or after `cutoff`, newest first.

    Relies on sort=listed&sort_order=desc: as soon as we see something older
    than the cutoff we can stop, so we never page through a whole inventory.
    """
    page = 1
    while page <= api.max_pages:
        data = api.get(
            f"/users/{username}/inventory",
            params={
                "status": "For Sale",
                "sort": "listed",
                "sort_order": "desc",
                "per_page": PER_PAGE,
                "page": page,
            },
        )

        listings = data.get("listings") or []
        if not listings:
            if page == 1:
                LOG.info("[%s] inventory is empty", username)
            return

        for listing in listings:
            posted = parse_posted(listing.get("posted"))
            if posted is None:
                LOG.warning(
                    "[%s] listing %s has no usable 'posted' timestamp - skipped",
                    username, listing.get("id", "?"),
                )
                continue
            if posted < cutoff:
                return
            yield listing

        pagination = data.get("pagination") or {}
        total_pages = pagination.get("pages") or 1
        if page >= total_pages:
            return
        page += 1

    LOG.warning(
        "[%s] stopped at the %d-page safety cap - some new listings may be missing. "
        "Raise MAX_PAGES if this store really lists >%d items in the lookback window.",
        username, api.max_pages, api.max_pages * PER_PAGE,
    )


YOUTUBE_ID_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?(?:[^#]*&)?v=|embed/|v/)|youtu\.be/)([A-Za-z0-9_-]{11})"
)


def youtube_id(url: str | None) -> str | None:
    """Pull the 11-character video id out of a YouTube URL, or None."""
    match = YOUTUBE_ID_RE.search(url or "")
    return match.group(1) if match else None


def extract_videos(raw: list | None, limit: int = MAX_VIDEOS_PER_RELEASE) -> list[dict]:
    """Clean up the release's `videos` array into listenable links.

    Discogs videos are community-contributed, which means two problems worth
    handling: the same clip is frequently listed more than once (deduped here
    by video id, falling back to the raw URL), and popular records can carry
    dozens, so the list is capped.
    """
    videos: list[dict] = []
    seen: set[str] = set()

    for item in raw or []:
        uri = ((item or {}).get("uri") or "").strip()
        if not uri:
            continue
        vid = youtube_id(uri)
        key = vid or uri
        if key in seen:
            continue
        seen.add(key)
        try:
            dur = int(item.get("duration") or 0)
        except (TypeError, ValueError):
            dur = 0
        videos.append({
            "title": ((item.get("title") or "").strip() or "Listen"),
            "uri": uri,
            "yt": vid,
            "dur": max(0, dur),  # seconds, 0 = unknown
        })
        if len(videos) >= limit:
            break
    return videos


DISCOGS_NAME_NUMBER_RE = re.compile(r"\s*\(\d+\)$")


def discogs_artist_names(artists: list | None) -> str:
    """"A & B Feat. C" from a Discogs artists array, joined the way Discogs
    joins them. Drops the "(2)" Discogs adds to tell same-named artists
    apart, and the "*" it puts on a name credited differently on this
    release -- both are bookkeeping, not part of the name."""
    artists = [a for a in (artists or []) if a]
    text = ""
    for i, artist in enumerate(artists):
        name = (artist.get("anv") or artist.get("name") or "").strip()
        name = DISCOGS_NAME_NUMBER_RE.sub("", name).rstrip("*").strip()
        if not name:
            continue
        text += name
        if i < len(artists) - 1:
            join = (artist.get("join") or "").strip()
            text += ", " if join in ("", ",") else f" {join} "
    return text.strip(" ,")


def extract_tracklist(raw: list | None) -> list[dict]:
    """The release's tracklist as [{"pos", "artist", "title", "dur"}].

    Headings ("Side A") are dropped, since the positions already say which
    side a track is on. An index track (a medley listed with sub-tracks) is
    replaced by its sub-tracks. "artist" is only set when the track credits
    someone of its own -- on most 12"s every track is by the release artist,
    who is already in the title line above it.
    """
    tracks: list[dict] = []
    for entry in raw or []:
        entry = entry or {}
        kind = entry.get("type_") or "track"
        if kind == "index" and entry.get("sub_tracks"):
            tracks.extend(extract_tracklist(entry["sub_tracks"]))
            continue
        if kind != "track":
            continue
        title = (entry.get("title") or "").strip()
        if not title:
            continue
        tracks.append({
            "pos": (entry.get("position") or "").strip(),
            "artist": discogs_artist_names(entry.get("artists")),
            "title": title,
            "dur": (entry.get("duration") or "").strip(),
        })
    return tracks


def community_count(community: dict | None, key: str) -> int | None:
    """Have/want count from a release's `community` block, or None when
    Discogs didn't send one (as opposed to a real 0)."""
    value = (community or {}).get(key)
    return value if isinstance(value, int) and value >= 0 else None


def track_text(track: dict) -> str:
    """One tracklist line as plain text: 'A1 Artist - Title (5:32)'."""
    name = f'{track["artist"]} - {track["title"]}' if track.get("artist") else track["title"]
    line = f'{track["pos"]} {name}' if track.get("pos") else name
    return f'{line} ({track["dur"]})' if track.get("dur") else line


def community_text(item: dict) -> str:
    """'Have 567 · Want 1,234' for a Discogs release, or "" for anything
    without counts (other sources, or digests saved before this existed)."""
    parts = [f"{label} {item[key]:,}" for key, label in (("have", "Have"), ("want", "Want"))
             if isinstance(item.get(key), int)]
    return " · ".join(parts)


def fmt_mmss(seconds: int) -> str:
    seconds = max(0, int(seconds or 0))
    m, s = divmod(seconds, 60)
    return f"{m}:{s:02d}"


def playlist_url(videos: list[dict]) -> str:
    """A one-click "play the whole record" URL.

    YouTube's watch_videos endpoint builds a throwaway playlist from a list of
    ids, so a single link plays the release back to back. Only worth showing
    when there are at least two YouTube-hosted clips.
    """
    ids = [v["yt"] for v in videos if v.get("yt")]
    if len(ids) < 2:
        return ""
    return "https://www.youtube.com/watch_videos?video_ids=" + ",".join(ids)


def youtube_search_url(description: str) -> str:
    """Fallback for the rare release with no videos attached."""
    return "https://www.youtube.com/results?search_query=" + quote_plus(description)


def buy_button_label(url: str) -> str:
    """The label always matches where the button actually goes, rather than
    hardcoding "Buy on Discogs" for every item regardless of source -- clone.nl
    and deejay.de items link to their own site, not Discogs, and saying
    otherwise there is just wrong. Derived from the URL itself rather than a
    separate per-item "source" field, so it can never drift out of sync with
    the actual link."""
    host = (urlparse(url).netloc or "").removeprefix("www.")
    if not host:
        return "View listing"
    if "discogs.com" in host:
        return "Buy on Discogs"
    return f"View on {host[0].upper()}{host[1:]}"


def normalise_tag(text: str) -> str:
    """Lowercase and reduce anything non-alphanumeric to single spaces, so
    "Italo-Disco", "italo disco" and "Italo Disco" all compare equal."""
    return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()


def matches_genre(tags: list[str], wanted_norm: list[str]) -> bool:
    """Whole-word match of each wanted term against each genre/style.

    Word-level rather than raw substring, because plain substring matching has
    a nasty failure: "electro" is a substring of "Electronic", and Discogs tags
    nearly every dance record with the genre "Electronic" -- so a substring
    filter containing "electro" would quietly match everything. Here "electro"
    matches "Electro" and "Electro House" but not "Electronic".

    Multi-word terms still work ("new beat", "deep house"), and matching per
    tag rather than against one joined string avoids hits that span two tags.
    """
    if not wanted_norm:
        return True
    # Pad with spaces so " house " matches at the start and end of a tag too.
    haystacks = [f" {normalise_tag(tag)} " for tag in tags if tag]
    return any(f" {want} " in hay for want in wanted_norm for hay in haystacks)


def matches_format(formats: list[str], wanted_lower: list[str]) -> bool:
    """Case-insensitive match against Discogs' own format-name vocabulary
    (Vinyl, CD, Cassette, File, ...). Plain equality is enough here, unlike
    genre matching -- these are a small, clean, fixed set of names rather than
    free-text tags, so there's no "electro"-inside-"Electronic" style trap.
    """
    if not wanted_lower:
        return True
    have = {f.lower() for f in formats if f}
    return any(want in have for want in wanted_lower)


def matching_terms(text: str, wanted_norm: list[str]) -> list[str]:
    """Which of the wanted genre terms actually matched inside free text.

    Used only by the non-Discogs sources, to show *why* an item appeared in
    place of real genre/style tags they don't have. Showing nothing there
    would be less honest than Discogs items showing their actual tags.
    """
    if not wanted_norm:
        return []
    hay = f" {normalise_tag(text)} "
    return [w for w in wanted_norm if f" {w} " in hay]


def confident_discogs_match(candidate_title: str, artist: str, title: str) -> bool:
    """True only if a Discogs search result is confidently the same release
    as (artist, title) -- requires the candidate's own title to contain the
    artist (whole-word, every word of a multi-word name) AND at least one
    real word from the title. This is deliberately an ALL-of check, not
    matches_genre()'s ANY-of semantics: a wrong record borrowed here would
    show the wrong audio entirely, which is worse than showing none.

    Catalog number alone is not trustworthy for this: verified live that a
    short code like "PS01" matches 2,157 unrelated Discogs releases on its
    own, while "artist + PS01" narrows to exactly the right one -- so this
    is only ever called on results from a query that already included the
    artist, not on catalog number in isolation.
    """
    hay = f" {normalise_tag(candidate_title)} "

    artist_norm = normalise_tag(artist)
    artist_words = [w for w in artist_norm.split() if len(w) > 1]
    if not artist_words or not all(f" {w} " in hay for w in artist_words):
        return False

    title_words = [w for w in normalise_tag(title).split() if len(w) > 2]
    if title_words and not any(f" {w} " in hay for w in title_words[:4]):
        return False

    return True


def find_discogs_videos(api: "Discogs", artist: str, title: str, catno: str = "") -> list[dict]:
    """Best-effort: borrow Discogs' community-submitted YouTube links for a
    release that came from a source with no video data of its own (currently
    deejay.de). Returns [] rather than a guess when not confident -- see
    confident_discogs_match() for what "confident" means here.

    Reuses release_info() for the actual release fetch once a candidate id
    is found, so this gets caching and the lookup_budget cap for free and
    produces videos in exactly the shape extract_videos() already builds --
    no separate item-shape handling needed for this path.
    """
    query = " ".join(p for p in (artist, title, catno) if p).strip()
    if not query:
        return []

    try:
        results = api.search_release(query)
    except Exception:  # noqa: BLE001 - a failed cross-reference must not lose the item
        return []

    for result in results[:5]:
        candidate_title = result.get("title") or ""
        if not confident_discogs_match(candidate_title, artist, title):
            continue
        release_id = result.get("id")
        if not release_id:
            continue
        try:
            info = api.release_info(release_id)
        except DiscogsError:
            continue
        if info and info.get("videos"):
            return info["videos"]

    return []


BARE_AMP_RE = re.compile(r'&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)')

CLONE_TITLE_RE = re.compile(r'^(?P<desc>.*?)\s*\((?P<format>[^)]+)\)\s*(?:-\s*(?P<catno>\S.*))?$')
CLONE_IMG_RE = re.compile(r'<img[^>]+src="([^"]+)"')
CLONE_STATUS_RE = re.compile(
    r'<td class="col-xs-2 status">\s*<span class="hidden-xs">\s*([^<]*?)\s*</span>'
)
CLONE_TRACK_TAG_RE = re.compile(r'<a class="preview"[^>]*>', re.I)
# The item's own add-to-cart button carries its price, keyed by the item id
# (`addplaat85137`), so a related item elsewhere on the page can't match.
# Seen live 2026-11-05: `...addplaat84566" ...> <i ...></i> &euro;&nbsp;15,99`.
CLONE_PRICE_RE = r'addplaat{id}"[^>]*>\s*<i[^>]*>\s*</i>\s*&euro;(?:&nbsp;|\s)*([\d.,]+)'
HREF_ATTR_RE = re.compile(r'href="([^"]+)"')
TITLE_ATTR_RE = re.compile(r'title="([^"]*)"')


def extract_clone_tracks(item_page_html: str, limit: int = CLONE_AUDIO_MAX_ITEMS) -> list[dict]:
    """Direct MP3 preview links from a clone.nl item page's tracklist.

    Confirmed live: `<a class="preview" itemprop="audio" href="...mp3" ...>`
    per track. The href isn't percent-encoded (spaces appear literally in the
    URL), so it's encoded here before use.
    """
    tracks: list[dict] = []
    for tag in CLONE_TRACK_TAG_RE.findall(item_page_html):
        href_match = HREF_ATTR_RE.search(tag)
        if not href_match:
            continue
        title_match = TITLE_ATTR_RE.search(tag)
        title = html.unescape(title_match.group(1)) if title_match else "Listen"
        src = quote(html.unescape(href_match.group(1)), safe=":/")
        tracks.append({"title": title, "src": src, "uri": src, "yt": None, "dur": 0})
        if len(tracks) >= limit:
            break
    return tracks


# A shop's own words for a record: "2LP", "12inch", 7", "vinyl".
VINYL_FORMAT_RE = re.compile(r'(?<![a-z])lps?(?![a-z])|inch|vinyl|\d\s*"')


def classify_clone_format(format_text: str) -> list[str]:
    """Best-effort classification from the format shown in clone.nl's title
    text -- there is no structured format field in the feed. Unrecognised
    text defaults to Vinyl: clone.nl badges itself a vinyl specialist and
    every item sampled while building this was vinyl, so an unrecognised
    token here is far more likely to be a formatting variant ("2x12inch",
    "10inch") than a genuinely different medium. A record that ships with
    something extra ("2LP + Download", "LP + CD") is still vinyl.
    """
    t = format_text.lower()
    if VINYL_FORMAT_RE.search(t):
        return ["Vinyl"]
    if "cd" in t:
        return ["CD"]
    if any(w in t for w in ("cassette", "tape", "mc")):
        return ["Cassette"]
    if any(w in t for w in ("download", "digital", "file", "mp3", "flac")):
        return ["File"]
    return ["Vinyl"]


def classify_clone_stock(status_text: str) -> tuple[str, str]:
    """(status_code, human note) from clone.nl's item-detail status cell.

    Confirmed live across 10 sampled items: the cell holds "preorder" or
    "out of stock" when either applies. No "in stock" text was ever observed
    -- clone.nl appears to only render this cell for the exceptional states,
    leaving it empty/absent for a normal, immediately-available item. An
    empty match is therefore treated as in stock, not as unknown.
    """
    t = status_text.strip().lower()
    if not t:
        return "in_stock", ""
    if "preorder" in t or "pre-order" in t or "pre order" in t:
        return "preorder", "Pre-order"
    if "out of stock" in t:
        return "out_of_stock", "Out of stock"
    if "backorder" in t or "back order" in t:
        return "preorder", "Back order"
    # Seen live from 2026-11-05: the cell now also says "in stock" outright.
    if "in stock" in t:
        return "in_stock", ""
    return "", ""  # unrecognised text -- say nothing rather than guess


def fetch_clone_rss(cutoff: datetime, wanted_norm: list[str], wanted_formats: list[str],
                    user_agent: str, url: str = CLONE_RSS_URL,
                    audio_max_items: int = CLONE_AUDIO_MAX_ITEMS,
                    seen: dict[str, str] | None = None,
                    now: datetime | None = None,
                    ) -> tuple[list[dict], int, dict[str, str]]:
    """New arrivals from clone.nl's own webshop RSS feed. See the CLONE_RSS_*
    comments near the top of the file for what is and isn't reliable here.

    `seen` (item link -> first-seen-timestamp, from docs/clone_seen.json)
    stops the same item reappearing purely because it's still inside the
    lookback window on a later run -- same reasoning and pattern as
    collect_seller's discogs_seen and fetch_deejay_html's deejay_seen.
    """
    seen = dict(seen or {})
    now = now or datetime.now(timezone.utc)
    now_iso = now.isoformat()
    updated_seen = dict(seen)
    already_seen = 0

    # Audio-fetch outcome counters. These exist because "clone.nl has no
    # audio any more" was, from the run log alone, indistinguishable
    # between three very different causes: the per-item fetch never ran,
    # it failed, or it succeeded and returned a page with no player. The
    # first two are silent without this. See the summary log below.
    audio_attempted = 0
    audio_found = 0
    audio_failed = 0
    audio_consecutive_failures = 0
    audio_empty_sizes: list[int] = []

    # The one fetch this whole source lives or dies on -- worth spending
    # real time retrying, unlike the per-item detail fetches below.
    raw = http_get_text(url, user_agent, attempts=5, backoff=(5, 15, 30, 60))

    # clone.nl's feed generator does not escape bare "&" in artist names
    # (observed live: "Phat Kat & Jon Doe"), which is invalid XML. "&" is
    # common in collab artist names in this genre, so this needs real
    # handling, not a one-off workaround.
    raw = BARE_AMP_RE.sub("&amp;", raw)

    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise FeedError(f"clone.nl feed was not parseable XML even after sanitising: {exc}")

    ns = {"content": "http://purl.org/rss/1.0/modules/content/"}
    matched: list[dict] = []
    considered = 0

    # pubDate is day-precision (always midnight), but `cutoff` is an exact
    # time: a daily run at 11:00 with a 26h lookback cuts off at 09:00
    # yesterday, so everything dated yesterday (00:00) fell outside it. An
    # item clone.nl dated D but published after D's run was therefore never
    # shown at all -- observed live on 2026-10-25: 14 items dated 2026-10-20
    # and 2026-10-23 sitting in the feed, absent from clone_seen.json. Compare
    # by calendar day instead, plus CLONE_RSS_SLACK_DAYS for days the fetch
    # was blocked. `seen` already stops the wider window repeating anything.
    day_cutoff = (cutoff.replace(hour=0, minute=0, second=0, microsecond=0)
                  - timedelta(days=CLONE_RSS_SLACK_DAYS))

    for item in root.findall("./channel/item"):
        title = (item.findtext("title") or "").strip()
        if not title:
            continue

        posted = parse_posted((item.findtext("pubDate") or "").strip())
        if posted is None:
            continue
        if posted < day_cutoff:
            # Feed is newest-first (verified), so nothing after this can be
            # newer -- same early-stop trick as the Discogs inventory pages.
            break

        link = (item.findtext("link") or "").strip()
        seen_key = link or title
        if seen_key in seen:
            already_seen += 1
            continue
        updated_seen[seen_key] = now_iso
        considered += 1

        description_html = item.findtext("description") or ""
        blurb = item.findtext("content:encoded", namespaces=ns) or ""

        title_match = CLONE_TITLE_RE.match(title)
        desc_text = title_match.group("desc").strip() if title_match else title
        format_text = title_match.group("format") if title_match else ""
        catno = (title_match.group("catno") or "").strip() if title_match else ""

        formats = classify_clone_format(format_text) if format_text else ["Vinyl"]
        if not matches_format(formats, wanted_formats):
            continue

        haystack = f"{title} {blurb}"
        if not matches_genre([haystack], wanted_norm):
            continue
        hit_terms = matching_terms(haystack, wanted_norm)

        img_match = CLONE_IMG_RE.search(description_html)

        tracks: list[dict] = []
        stock_status, stock_note = "", ""
        item_url = link or url
        if (link and audio_max_items > 0 and len(matched) < audio_max_items
                and audio_consecutive_failures < ITEM_FETCH_GIVE_UP_AFTER):
            audio_attempted += 1
            try:
                item_html = http_get_text(link, user_agent, **ITEM_FETCH_KW)
                audio_consecutive_failures = 0
                tracks = extract_clone_tracks(item_html)
                if tracks:
                    audio_found += 1
                else:
                    # Fetched fine but nothing in it. Worth recording the
                    # page size: these pages run ~39-105KB with previews, so
                    # a much smaller body points at a block/interstitial
                    # rather than a record that genuinely has no clips.
                    audio_empty_sizes.append(len(item_html))
                # Free: same page already fetched above for tracks, so
                # stock status costs nothing extra here.
                status_match = CLONE_STATUS_RE.search(item_html)
                if status_match:
                    stock_status, stock_note = classify_clone_stock(status_match.group(1))
            except FeedError as exc:
                # One item's page failing to load must not lose the item
                # itself -- it just shows up without playable tracks.
                audio_failed += 1
                audio_consecutive_failures += 1
                LOG.warning("[clone-rss] could not fetch tracklist for %s: %s", link, exc)
                if audio_consecutive_failures >= ITEM_FETCH_GIVE_UP_AFTER:
                    LOG.warning(
                        "[clone-rss] %d tracklist fetches failed in a row - not trying "
                        "the rest this run. The host is not reachable from this runner, "
                        "and retrying every remaining item would only stretch the run.",
                        audio_consecutive_failures)
            time.sleep(0.5)  # be a reasonable citizen -- this is an extra
                             # per-item request beyond the single feed fetch

        matched.append({
            "description": f"{desc_text} ({format_text})" if format_text else desc_text,
            "price": "price on request",
            "condition": "New",
            "sleeve": "",
            "url": item_url,
            "tags": ", ".join(hit_terms) if hit_terms else "new arrival",
            "thumb": img_match.group(1) if img_match else "",
            "label": "",
            "catno": catno,
            "videos": tracks,
            "formats": formats,
            "stock_status": stock_status,
            "stock_note": stock_note,
        })

    if already_seen:
        LOG.info("[clone-rss] %d already shown in a prior digest, skipped", already_seen)

    # Say plainly what happened to the audio, so "clone.nl has no audio"
    # can be diagnosed from the log instead of by re-testing by hand.
    if audio_max_items <= 0:
        LOG.warning("[clone-rss] audio disabled (CLONE_AUDIO_MAX_ITEMS=%d) - "
                    "no tracklists fetched", audio_max_items)
    elif audio_attempted:
        LOG.info("[clone-rss] tracklists: %d/%d item(s) got audio, %d fetch failure(s)",
                 audio_found, audio_attempted, audio_failed)
        if audio_empty_sizes and not audio_found:
            # Every single fetch succeeded yet none had a player. That is
            # not what "these records have no previews" looks like -- it is
            # what being served a different page looks like.
            avg = sum(audio_empty_sizes) // len(audio_empty_sizes)
            LOG.warning(
                "[clone-rss] every tracklist fetch returned a page with no player "
                "(%d page(s), avg %d bytes). Pages with previews normally run "
                "~39-105KB, so a much smaller body here suggests clone.nl served "
                "this runner something different rather than these records "
                "genuinely having no clips.", len(audio_empty_sizes), avg)
    elif matched:
        LOG.info("[clone-rss] no tracklist fetches attempted for %d matched item(s) "
                 "- every item lacked a usable link", len(matched))

    return matched, considered, updated_seen


DEEJAY_ARTICLE_RE = re.compile(r'<article id="a(\d+)"[^>]*>(.*?)</article>', re.S)
DEEJAY_ARTIST_RE = re.compile(r'<h2 class="artist[^>]*>.*?<a href="[^"]*">([^<]+)</a>', re.S)
DEEJAY_TITLE_RE = re.compile(r'<h3 class="title[^>]*><a href="([^"]+)">([^<]+)</a>')
DEEJAY_MEDIUM_RE = re.compile(r'<span class="medium[^"]*">([^<]+)</span>')
DEEJAY_LABELCAT_RE = re.compile(
    r'<span class="musiclabel[^>]*>\s*<strong>([^<]*)</strong>\s*(?:<br\s*/?>)?\s*'
    r'(?:<a[^>]*>([^<]*)</a>)?', re.S
)
DEEJAY_DATE_RE = re.compile(r'<span class="date">([^<]+)</span>')
DEEJAY_IMG_RE = re.compile(r'<img src="([^"]+)"')
DEEJAY_PRICE_RE = re.compile(r'<span class="price">([\d.,]+)')
DEEJAY_FORMAT_TOKEN_RE = re.compile(r'_([A-Za-z0-9]+)__\d+$')
DEEJAY_TAG_STRIP_RE = re.compile(r"<[^>]+>")
# Captures the anchor's whole inner HTML rather than its exact layout:
# observed live, deejay.de changed it around 2026-10-12 from
# `<b>A1</b>: Title` to `<b class="track-pos">A1</b><span class="track-sep">: </span>
# <span class="track-title">Title</span>`, which silently zeroed every
# item's tracks. Position and title are pulled out of the inner HTML by
# extract_deejay_tracks(), which handles both layouts.
DEEJAY_TRACK_RE = re.compile(
    r'<a class="track[^"]*"[^>]*id="playTrack_(\d+)_([a-z])"[^>]*>(.*?)</a>', re.S
)
DEEJAY_TRACK_POS_RE = re.compile(r'<b[^>]*>([^<]*)</b>')
# Only present on the item's own detail page, not the list page this module
# otherwise scrapes -- confirmed live across a real presale item ("ships from
# {date}"), a real pre-order item ("pre-order now {date}"), and several
# "In Stock" items with no date in the second span.
DEEJAY_STOCKSTATUS_RE = re.compile(
    r'<div class="stockstatus"><span class="first">([^<]*)</span>'
    r'<span class="second">([^<]*)</span></div>'
)
# Also detail-page-only. Confirmed live: holds text like "Vinyl Only" or
# "Vinyl Only, 180g" when present, but is frequently absent entirely (its
# absence means nothing either way -- just that deejay.de didn't add that
# particular marketing callout for this release, not that it ships with a
# download code). The "Features:" label went away in the redesign that also
# removed the stockstatus div (seen 2026-11-05: `<span class="feature">Vinyl
# Only, 2x12"</span>`), so it is optional here.
DEEJAY_FEATURE_RE = re.compile(r'<span class="feature">(?:<b>Features:</b>)?\s*([^<]*)</span>')

# The stockstatus div above is gone since deejay.de's redesign (checked
# 2026-11-05 on 21 item pages: not one had it, so every stock badge had
# silently disappeared). What every page does carry is schema.org product
# data for search engines, whose `availability` agreed with the page's own
# meta description on all 21 ("currently out of stock", "available to
# order", ...). Search-engine data is a contract the shop has its own reasons
# to keep stable, unlike class names, so it's read first.
LD_JSON_RE = re.compile(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.S)
DEEJAY_EXPECTED_RE = re.compile(r'expected to be published on\s*([^<]{3,20}?)\s*<')
SCHEMA_STOCK = {
    "instock": ("in_stock", ""),
    "instoreonly": ("in_stock", ""),
    "limitedavailability": ("in_stock", ""),
    "preorder": ("preorder", "Pre-order"),
    "presale": ("preorder", "Pre-order"),
    # deejay.de's own wording for this one: "available to order".
    "backorder": ("preorder", "Available to order"),
    "outofstock": ("out_of_stock", "Out of stock"),
    "soldout": ("out_of_stock", "Out of stock"),
    "discontinued": ("out_of_stock", "Discontinued"),
}


def schema_offers(page_html: str) -> list[dict]:
    """Every schema.org Offer in a page's JSON-LD blocks."""
    offers: list[dict] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            if node.get("@type") in ("Offer", "AggregateOffer"):
                offers.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for block in LD_JSON_RE.findall(page_html):
        try:
            walk(json.loads(block))
        except ValueError:
            continue
    return offers


def deejay_page_stock(page_html: str) -> tuple[str, str]:
    """(status_code, human note) from a deejay.de item page.

    schema.org data first (see LD_JSON_RE), the pre-redesign stockstatus
    div as a fallback. ("", "") when neither is there -- unknown, which
    callers must not mistake for out of stock.

    The offer's price is deliberately not used: it includes VAT for wherever
    the request comes from (checked 2026-11-05 from the Netherlands: every
    one exactly 21% above the list-page price the digest shows), so it would
    differ by runner location rather than by anything the shop changed.
    """
    for offer in schema_offers(page_html):
        key = str(offer.get("availability") or "").rstrip("/").rsplit("/", 1)[-1].lower()
        if key not in SCHEMA_STOCK:
            continue
        status, note = SCHEMA_STOCK[key]
        if status == "preorder" and note == "Pre-order":
            expected = DEEJAY_EXPECTED_RE.search(page_html)
            if expected:
                note = f"Pre-order — expected {html.unescape(expected.group(1)).strip()}"
        return status, note
    match = DEEJAY_STOCKSTATUS_RE.search(page_html)
    if match:
        return classify_deejay_stock(*match.groups())
    return "", ""


def classify_deejay_stock(first_text: str, second_text: str) -> tuple[str, str]:
    """(status_code, human note) from deejay.de's item-detail stockstatus."""
    first = first_text.strip().lower()
    date = second_text.strip()
    if "pre-order" in first or "preorder" in first:
        return "preorder", f"Pre-order — expected {date}" if date else "Pre-order"
    if "ships from" in first:
        return "preorder", f"Ships from {date}" if date else "Ships soon"
    if "in stock" in first:
        return "in_stock", ""
    if "out of stock" in first:
        return "out_of_stock", "Out of stock"
    return "", ""  # unrecognised text -- say nothing rather than guess


def deejay_stream_url(article_id: str, letter: str) -> str:
    """The direct MP3 URL for one track, sharded by the article id's own
    last two digits -- the same pattern deejay.de uses for its cover image
    URLs (images/l/{tens}/{units}/{id}.jpg). Confirmed live: this file is
    directly fetchable over plain HTTP, no session or cookie required,
    despite their player JS routing playback through a session-gated AJAX
    call -- that call turned out to be for play-count tracking, not access
    control (verified with a real browser network capture)."""
    padded = article_id.zfill(2)
    return f"https://www.deejay.de/streamit/{padded[-2]}/{padded[-1]}/{article_id}{letter}.mp3"


def extract_deejay_tracks(block: str, limit: int = MAX_VIDEOS_PER_RELEASE) -> list[dict]:
    """Direct MP3 preview links for one deejay.de item, built entirely from
    the page block already scraped for everything else -- no extra request
    needed, unlike clone.nl's per-item tracklist fetch."""
    tracks: list[dict] = []
    for article_id, letter, inner in DEEJAY_TRACK_RE.findall(block):
        pos_match = DEEJAY_TRACK_POS_RE.search(inner)
        position = pos_match.group(1).strip() if pos_match else ""
        title_html = inner[pos_match.end():] if pos_match else inner
        title_text = DEEJAY_TAG_STRIP_RE.sub("", title_html).strip().lstrip(":").strip()
        clean_title = html.unescape(" ".join(title_text.split()))
        if not position and not clean_title:
            continue
        title = ": ".join(p for p in (position, clean_title) if p)
        url = deejay_stream_url(article_id, letter)
        tracks.append({"title": title, "src": url, "uri": url, "yt": None, "dur": 0})
        if len(tracks) >= limit:
            break
    return tracks


def classify_deejay_format(medium_text: str, url_path: str) -> list[str]:
    """deejay.de's own "medium" badge is usually a real format (12inch, LP,
    CD...), but shop-exclusive items show "excl" instead -- observed live,
    not assumed. When the badge isn't a recognised format, fall back to the
    format token embedded in the item's own URL slug (e.g.
    ..._Vinyl__1239340), which was present even on the "excl"-badged items.
    """
    t = (medium_text or "").lower().strip()
    if VINYL_FORMAT_RE.search(t) or t in ("box", "flexi", "picture disc"):
        return ["Vinyl"]
    if t == "cd" or ("cd" in t and "inch" not in t):
        return ["CD"]
    if t in ("mc", "cassette", "tape"):
        return ["Cassette"]
    if t in ("download", "digital", "file", "mp3", "flac", "wav"):
        return ["File"]

    token_match = DEEJAY_FORMAT_TOKEN_RE.search(url_path)
    if token_match:
        token = token_match.group(1).lower()
        if "vinyl" in token:
            return ["Vinyl"]
        if token == "cd":
            return ["CD"]
    return [medium_text] if medium_text else ["Unknown"]


def fetch_deejay_html(wanted_norm: list[str], wanted_formats: list[str], user_agent: str,
                      api: "Discogs | None" = None, url: str = DEEJAY_URL,
                      max_items: int = DEEJAY_MAX_ITEMS,
                      discogs_lookup_max_items: int = DEEJAY_DISCOGS_LOOKUP_MAX_ITEMS,
                      stock_check_max_items: int = DEEJAY_STOCK_CHECK_MAX_ITEMS,
                      seen: dict[str, str] | None = None,
                      now: datetime | None = None,
                      ) -> tuple[list[dict], int, dict[str, str]]:
    """New arrivals scraped from deejay.de's "All / News" page.

    Unlike every other source here, this page carries no per-item posted
    timestamp at all -- there is nothing to compare against a lookback
    cutoff. So "new" is tracked explicitly instead: `seen` is the
    article-id -> first-seen-timestamp map from the previous run (persisted
    to docs/deejay_seen.json and committed by the workflow, the same
    git-as-state pattern already used for docs/likes.json). An article id
    already in `seen` is skipped outright, before genre/format filtering,
    matching how a Discogs listing ages out of the lookback window
    regardless of whether it would otherwise match today's filter -- so
    changing your genre filter later never resurfaces something already
    shown. The third return value is the updated map to persist for next
    time; the caller is responsible for actually writing it (this function
    has no side effects on disk)."""
    # Deliberately NOT the generous multi-minute retry used for clone.nl's
    # feed fetch. Tried that here first -- observed live: all 5 attempts
    # failed identically over 4.5 minutes straight, every one hitting the
    # same 30s connect timeout with no variation at all. That rules out a
    # short-lived, self-clearing block (at least one attempt should then
    # have landed in a gap) and points instead at something that holds for
    # a GitHub Actions run's entire duration -- runners draw an IP from a
    # pool, and it does not change mid-run, so if deejay.de (or something in
    # front of it) has that particular IP blocked, every attempt this run
    # makes fails the same way regardless of how many times or how long
    # apart. Retrying harder here does not raise the odds of success, it
    # just delays the graceful DEEJAY_SOFT_FAIL fallback and the email
    # behind it for no benefit -- so this stays fast and cheap instead.
    html = http_get_text(url, user_agent)
    articles = DEEJAY_ARTICLE_RE.findall(html)

    if not articles:
        LOG.warning(
            "[deejay.de] scraper found 0 items on a page that always has "
            "some -- deejay.de likely redesigned the page and this scraper "
            "needs updating, rather than the shop genuinely having nothing new."
        )
    elif not any(extract_deejay_tracks(block, limit=1) for _, block in articles[:max_items]):
        LOG.warning(
            "[deejay.de] found %d items but not one track preview among them -- "
            "deejay.de likely changed its track markup and DEEJAY_TRACK_RE "
            "needs updating; items will fall back to Discogs videos or none.",
            len(articles),
        )

    seen = dict(seen or {})
    now = now or datetime.now(timezone.utc)
    now_iso = now.isoformat()
    updated_seen = dict(seen)

    matched: list[dict] = []
    considered = 0
    already_seen = 0
    # Same circuit breaker as clone.nl's tracklist fetches -- see
    # ITEM_FETCH_GIVE_UP_AFTER.
    stock_consecutive_failures = 0

    for article_id, block in articles[:max_items]:
        if article_id in seen:
            already_seen += 1
            continue
        updated_seen[article_id] = now_iso
        considered += 1

        title_match = DEEJAY_TITLE_RE.search(block)
        if not title_match:
            continue
        url_path, raw_title = title_match.group(1), title_match.group(2).strip()

        artist_match = DEEJAY_ARTIST_RE.search(block)
        artist = artist_match.group(1).strip() if artist_match else ""
        desc_text = f"{artist} - {raw_title}" if artist else raw_title

        medium_match = DEEJAY_MEDIUM_RE.search(block)
        medium_text = medium_match.group(1).strip() if medium_match else ""
        formats = classify_deejay_format(medium_text, url_path)
        if not matches_format(formats, wanted_formats):
            continue

        # No structured genre data here either -- match against artist,
        # title, tracklist and blurb text instead, same as clone.nl.
        text_block = DEEJAY_TAG_STRIP_RE.sub(" ", block)
        haystack = f"{desc_text} {text_block}"
        if not matches_genre([haystack], wanted_norm):
            continue
        hit_terms = matching_terms(haystack, wanted_norm)

        labelcat_match = DEEJAY_LABELCAT_RE.search(block)
        catno = (labelcat_match.group(1) or "").strip() if labelcat_match else ""
        label = (labelcat_match.group(2) or "").strip() if labelcat_match else ""
        date_match = DEEJAY_DATE_RE.search(block)
        release_note = date_match.group(1).strip() if date_match else ""

        price_match = DEEJAY_PRICE_RE.search(block)
        price = "price on request"
        if price_match:
            try:
                price = f'{float(price_match.group(1).replace(",", ".")):.2f} EUR'
            except ValueError:
                pass

        img_match = DEEJAY_IMG_RE.search(block)

        label_line = " - ".join(p for p in (label, catno) if p)
        if release_note and release_note.lower() != "release unknown":
            label_line = f"{label_line} - released {release_note}" if label_line else f"released {release_note}"

        # Native tracklist first -- free, since the data's already in the
        # block we scraped, and it's deejay.de's own actual audio rather
        # than a possibly-different mix borrowed from Discogs. The Discogs
        # cross-reference only runs as a fallback for the rarer item that
        # has no tracklist of its own (e.g. a single with no listed tracks).
        tracks = extract_deejay_tracks(block)
        if not tracks and api is not None and discogs_lookup_max_items > 0 \
                and len(matched) < discogs_lookup_max_items:
            tracks = find_discogs_videos(api, artist, raw_title, catno)

        item_url = ("https://www.deejay.de" + url_path) if url_path.startswith("/") else url_path

        # Stock status only exists on the item's own detail page -- unlike
        # tracks, this is a genuinely new request, not free, hence its own cap.
        stock_status, stock_note = "", ""
        vinyl_only = False
        if (stock_check_max_items > 0 and len(matched) < stock_check_max_items
                and stock_consecutive_failures < ITEM_FETCH_GIVE_UP_AFTER):
            try:
                detail_html = http_get_text(item_url, user_agent, **ITEM_FETCH_KW)
                stock_consecutive_failures = 0
                stock_status, stock_note = deejay_page_stock(detail_html)
                # Free: same page fetch as the stock check above.
                feature_match = DEEJAY_FEATURE_RE.search(detail_html)
                if feature_match:
                    vinyl_only = "vinyl only" in feature_match.group(1).lower()
            except FeedError as exc:
                # A stock-check failure must not lose the item itself.
                stock_consecutive_failures += 1
                LOG.warning("[deejay] could not check stock for %s: %s", item_url, exc)
                if stock_consecutive_failures >= ITEM_FETCH_GIVE_UP_AFTER:
                    LOG.warning(
                        "[deejay] %d stock checks failed in a row - skipping the rest "
                        "this run rather than waiting on an unreachable host.",
                        stock_consecutive_failures)
            time.sleep(0.5)  # extra per-item request beyond the single page fetch

        matched.append({
            "description": f"{desc_text} ({medium_text})" if medium_text else desc_text,
            "price": price,
            "condition": "New",
            "sleeve": "",
            "url": item_url,
            "tags": ", ".join(hit_terms) if hit_terms else "new arrival",
            "thumb": img_match.group(1) if img_match else "",
            "label": label_line,
            # The label on its own, for the page's Personal filter: the line
            # above also carries the catno and the release date.
            "label_name": label,
            "catno": "",
            "videos": tracks,
            "formats": formats,
            "stock_status": stock_status,
            "stock_note": stock_note,
            "vinyl_only": vinyl_only,
        })

    if already_seen:
        LOG.info("[deejay.de] %d already shown in a prior digest, skipped", already_seen)

    return matched, considered, updated_seen


def yoyaku_get_json(url: str, user_agent: str, **kw):
    """GET a yoyaku.io REST endpoint and parse it.

    Wrapping the parse in FeedError (rather than letting json raise) keeps
    this source failing the same way as the other two: one bad response
    takes out yoyaku.io's section and nothing else.
    """
    raw = http_get_text(url, user_agent, **kw)
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise FeedError(f"yoyaku.io returned unparseable JSON from {url}: {exc}")


def yoyaku_terms(rest_base: str, ids: set[int], user_agent: str,
                 api_base: str = YOYAKU_API_BASE) -> dict[int, str]:
    """Resolve WordPress term ids to their names, e.g. 37955 -> "House".

    Products carry taxonomy ids, not names, so this is what turns
    `musicstyle: [37914, 38017]` into something the genre filter and the
    digest's tag line can actually use. Batched: one request per 100 ids
    rather than one per id, because a 48h window routinely touches well
    over a hundred distinct artists.
    """
    names: dict[int, str] = {}
    ordered = sorted(i for i in ids if i)
    for start in range(0, len(ordered), 100):
        chunk = ordered[start:start + 100]
        url = (f"{api_base}/wp/v2/{rest_base}"
               f"?include={','.join(str(i) for i in chunk)}"
               f"&per_page=100&_fields=id,name")
        for term in yoyaku_get_json(url, user_agent, **ITEM_FETCH_KW) or []:
            if isinstance(term, dict) and term.get("id"):
                names[int(term["id"])] = html.unescape(str(term.get("name") or "")).strip()
    return names


def yoyaku_tracks(product_id: int, user_agent: str,
                  api_base: str = YOYAKU_API_BASE,
                  limit: int = MAX_VIDEOS_PER_RELEASE) -> tuple[list[dict], str]:
    """(playable tracks, label name) for one yoyaku.io release.

    Their player plugin's own endpoint, the same one the site's play buttons
    call. Returns ready-made MP3 URLs, so unlike clone.nl and deejay.de
    there is no markup to parse and nothing to guess at.
    """
    url = f"{api_base}/fwap/v1/track/{product_id}"
    payload = yoyaku_get_json(url, user_agent, **ITEM_FETCH_KW)
    if not isinstance(payload, dict) or not payload.get("success"):
        return [], ""
    tracks: list[dict] = []
    for entry in payload.get("data") or []:
        src = str(entry.get("mp3") or "").strip()
        # `playable` is the plugin's own flag for "this track has no clip".
        if not src or entry.get("playable") is False:
            continue
        title = html.unescape(str(entry.get("title") or "Listen")).strip()
        tracks.append({"title": title, "src": src, "uri": src, "yt": None, "dur": 0})
        if len(tracks) >= limit:
            break
    return tracks, html.unescape(str(payload.get("label") or "")).strip()


def yoyaku_price(prices: dict) -> str:
    """WooCommerce reports money in minor units plus the number of decimals
    (1500 with minor_unit 2 = 15.00), so it has to be scaled, not printed."""
    raw = prices.get("price")
    if raw in (None, ""):
        return "price on request"
    try:
        minor = int(prices.get("currency_minor_unit", 2))
        value = int(raw) / (10 ** minor)
    except (TypeError, ValueError):
        return "price on request"
    symbol = html.unescape(str(prices.get("currency_symbol") or "")).strip()
    code = str(prices.get("currency_code") or "").strip()
    return f"{symbol}{value:.2f}" if symbol else f"{value:.2f} {code}".strip()


def yoyaku_stock(in_stock, category_names: list[str]) -> tuple[str, str]:
    """(status_code, human note), same vocabulary as the other sources.

    Two signals, checked in order of authority: WooCommerce's own stock flag
    first, then yoyaku.io's product categories, which is where "Forthcoming"
    and "Pre-Order" live -- a pre-order is technically in stock as far as
    WooCommerce is concerned, so the flag alone would call it available now.
    """
    lowered = {c.lower() for c in category_names}
    if in_stock is False or "out of stock" in lowered:
        return "out_of_stock", "Out of stock"
    if "forthcoming" in lowered:
        return "preorder", "Forthcoming"
    if "pre-order" in lowered or "pre order" in lowered:
        return "preorder", "Pre-order"
    return "in_stock", ""


def fetch_yoyaku(cutoff: datetime, wanted_norm: list[str], wanted_formats: list[str],
                 user_agent: str, api_base: str = YOYAKU_API_BASE,
                 max_items: int = YOYAKU_MAX_ITEMS,
                 audio_max_items: int = YOYAKU_AUDIO_MAX_ITEMS,
                 seen: dict[str, str] | None = None,
                 now: datetime | None = None,
                 ) -> tuple[list[dict], int, dict[str, str]]:
    """New arrivals from yoyaku.io's public WordPress/WooCommerce REST API.

    Four requests plus one per matched item:
      1. wp/v2/product      -- the window itself, with genre/artist term ids
      2. wp/v2/musicstyle   -- + musicartist, musiclabel, product_cat, one
         batched call each, only for the ids this window actually used
      3. wc/store/v1/products -- price, image, sku and stock, matched items only
      4. fwap/v1/track/<id> -- the MP3s, one per matched item, capped

    `seen` (product id -> first-seen timestamp, docs/yoyaku_seen.json) stops
    an item reappearing purely because two lookback windows overlap -- same
    pattern as the other three sources.
    """
    seen = dict(seen or {})
    now = now or datetime.now(timezone.utc)
    now_iso = now.isoformat()
    updated_seen = dict(seen)
    already_seen = 0

    # `after` filters on the site's own local time, and WordPress exposes no
    # after_gmt, so the request deliberately asks for a wider window than
    # wanted and the exact cutoff is applied below against each item's real
    # date_gmt. Six hours covers any plausible site timezone either way.
    coarse = (cutoff - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%S")
    listing_url = (
        f"{api_base}/wp/v2/product?after={coarse}&orderby=date&order=desc"
        f"&per_page={min(max(max_items, 1), 100)}"
        "&_fields=id,date_gmt,link,title,musicstyle,musicartist,musiclabel,product_cat"
    )
    products = yoyaku_get_json(listing_url, user_agent, attempts=4, backoff=(5, 15, 30))
    if not isinstance(products, list):
        raise FeedError("yoyaku.io product listing was not a JSON array")

    # Resolve every term id this window touched in one batch per taxonomy,
    # before filtering -- genre names are needed to decide what matches.
    style_ids: set[int] = set()
    artist_ids: set[int] = set()
    label_ids: set[int] = set()
    cat_ids: set[int] = set()
    for product in products:
        style_ids.update(product.get("musicstyle") or [])
        artist_ids.update(product.get("musicartist") or [])
        label_ids.update(product.get("musiclabel") or [])
        cat_ids.update(product.get("product_cat") or [])
    styles = yoyaku_terms("musicstyle", style_ids, user_agent, api_base)
    artists = yoyaku_terms("musicartist", artist_ids, user_agent, api_base)
    labels = yoyaku_terms("musiclabel", label_ids, user_agent, api_base)
    categories = yoyaku_terms("product_cat", cat_ids, user_agent, api_base)

    considered = 0
    candidates: list[dict] = []
    for product in products[:max_items]:
        posted = parse_posted(str(product.get("date_gmt") or "") + "+00:00")
        if posted is None or posted < cutoff:
            continue

        product_id = product.get("id")
        if not product_id:
            continue
        seen_key = str(product_id)
        if seen_key in seen:
            already_seen += 1
            continue

        style_names = [styles[i] for i in (product.get("musicstyle") or []) if i in styles]
        # No style at all means it isn't a record: yoyaku.io also sells
        # slipmats, needles, t-shirts and gift cards, and only actual
        # releases carry a Styles term. This is what keeps merch out,
        # since there is no format field in the API to filter on.
        if not style_names:
            continue

        updated_seen[seen_key] = now_iso
        considered += 1

        if not matches_genre(style_names, wanted_norm):
            continue

        # yoyaku.io is a vinyl distributor and the API exposes no format
        # field at all -- "Format: 7 Inch" exists only in the item page's
        # HTML, which this source deliberately never fetches. Everything
        # that gets here is a record rather than merch (see the style check
        # above), so it is reported as Vinyl. A rare CD-only release would
        # therefore slip through a Vinyl-only filter; that is the honest
        # cost of not scraping a page per item just to read one word.
        formats = ["Vinyl"]
        if not matches_format(formats, wanted_formats):
            continue

        artist_names = [artists[i] for i in (product.get("musicartist") or []) if i in artists]
        label_names = [labels[i] for i in (product.get("musiclabel") or []) if i in labels]
        cat_names = [categories[i] for i in (product.get("product_cat") or []) if i in categories]
        title = html.unescape(str((product.get("title") or {}).get("rendered") or "")).strip()

        candidates.append({
            "id": int(product_id),
            "title": title,
            "artists": artist_names,
            "labels": label_names,
            "styles": style_names,
            "categories": cat_names,
            "url": str(product.get("link") or "https://yoyaku.io/"),
        })

    if already_seen:
        LOG.info("[yoyaku] %d already shown in a prior digest, skipped", already_seen)
    if not candidates:
        return [], considered, updated_seen

    # Price, artwork, SKU and stock for the matched items only -- one
    # request for all of them, so this does not scale with the window.
    details: dict[int, dict] = {}
    ids = [c["id"] for c in candidates]
    try:
        for start in range(0, len(ids), 100):
            chunk = ids[start:start + 100]
            store_url = (f"{api_base}/wc/store/v1/products"
                         f"?include={','.join(str(i) for i in chunk)}&per_page=100")
            for entry in yoyaku_get_json(store_url, user_agent, **ITEM_FETCH_KW) or []:
                if isinstance(entry, dict) and entry.get("id"):
                    details[int(entry["id"])] = entry
    except FeedError as exc:
        # Prices are nice to have; losing them must not lose the records.
        LOG.warning("[yoyaku] could not fetch prices/stock: %s", exc)

    matched: list[dict] = []
    audio_attempted = audio_found = audio_failed = 0
    audio_consecutive_failures = 0

    for cand in candidates:
        detail = details.get(cand["id"], {})
        images = detail.get("images") or []
        thumb = str(images[0].get("thumbnail") or images[0].get("src") or "") if images else ""
        catno = str(detail.get("sku") or "").strip()
        stock_status, stock_note = yoyaku_stock(detail.get("is_in_stock"), cand["categories"])

        tracks: list[dict] = []
        label_from_player = ""
        if (audio_max_items > 0 and len(matched) < audio_max_items
                and audio_consecutive_failures < ITEM_FETCH_GIVE_UP_AFTER):
            audio_attempted += 1
            try:
                tracks, label_from_player = yoyaku_tracks(cand["id"], user_agent, api_base)
                audio_consecutive_failures = 0
                if tracks:
                    audio_found += 1
            except FeedError as exc:
                audio_failed += 1
                audio_consecutive_failures += 1
                LOG.warning("[yoyaku] could not fetch tracks for %s: %s", cand["url"], exc)
                if audio_consecutive_failures >= ITEM_FETCH_GIVE_UP_AFTER:
                    LOG.warning(
                        "[yoyaku] %d track fetches failed in a row - not trying the "
                        "rest this run. The host is not reachable from this runner, "
                        "and retrying every remaining item would only stretch the run.",
                        audio_consecutive_failures)
            time.sleep(0.4)  # one extra request per item, on top of the batched ones

        artist_line = ", ".join(cand["artists"])
        description = f"{artist_line} - {cand['title']}" if artist_line else cand["title"]
        label_line = ", ".join(cand["labels"]) or label_from_player

        matched.append({
            "description": description,
            "price": yoyaku_price(detail.get("prices") or {}),
            "condition": "New",
            "sleeve": "",
            "url": cand["url"],
            # Unlike clone.nl and deejay.de, these are the shop's real genre
            # tags rather than "which of my filter words appeared in the
            # blurb", so all of them are worth showing.
            "tags": ", ".join(cand["styles"]),
            "thumb": thumb,
            "label": label_line,
            "catno": catno,
            "videos": tracks,
            "formats": ["Vinyl"],
            "stock_status": stock_status,
            "stock_note": stock_note,
            # No badge. Yoyaku publishes no "vinyl only" marker, and their
            # API has no format field at all, so there is nothing here that
            # would count as evidence -- same call as clone.nl.
            "vinyl_only": False,
        })

    if audio_max_items <= 0:
        LOG.warning("[yoyaku] audio disabled (YOYAKU_AUDIO_MAX_ITEMS=%d)", audio_max_items)
    elif audio_attempted:
        LOG.info("[yoyaku] tracks: %d/%d item(s) got audio, %d fetch failure(s)",
                 audio_found, audio_attempted, audio_failed)

    return matched, considered, updated_seen


def release_year(value) -> str:
    """Discogs' release year as text, or "" when unknown (Discogs sends 0)."""
    try:
        year = int(value or 0)
    except (TypeError, ValueError):
        return ""
    return str(year) if year > 0 else ""


def fineprint_text(item: dict) -> str:
    """Label - catno - year, skipping whatever a source didn't provide."""
    parts = [item.get("label"), item.get("catno"), item.get("year")]
    return " - ".join(p for p in parts if p)


# Discogs' grading scale, best first. Matched on the abbreviation in
# parentheses ("Very Good Plus (VG+)") so the long name's wording doesn't
# matter; anything unrecognised ("Generic", "No Cover", "?") ranks last.
CONDITION_RANK = {"M": 0, "NM": 1, "M-": 1, "VG+": 2, "VG": 3, "G+": 4, "G": 5, "F": 6, "P": 7}
CONDITION_ABBR_RE = re.compile(r'\(([^)]+)\)\s*$')


def condition_rank(text: str | None) -> int:
    text = (text or "").strip()
    match = CONDITION_ABBR_RE.search(text)
    abbr = (match.group(1) if match else text).split(" or ")[0].strip().upper()
    return CONDITION_RANK.get(abbr, len(CONDITION_RANK))


def keep_best_copies(items: list[dict]) -> list[dict]:
    """One entry per Discogs release: when a store lists the same release
    more than once, keep only the copy in the best vinyl (media) condition.
    Ties go to the better sleeve, then the lower price. Items without a
    release id (other sources) pass through untouched; order is preserved,
    with the kept copy taking the place of the first one listed."""
    best: dict[int, int] = {}  # release id -> index into out
    out: list[dict] = []
    for item in items:
        rid = item.get("release_id")
        if not rid:
            out.append(item)
            continue
        if rid not in best:
            best[rid] = len(out)
            out.append(item)
            continue
        if copy_rank(item) < copy_rank(out[best[rid]]):
            out[best[rid]] = item
    return out


def copy_rank(item: dict) -> tuple:
    """Lower is better: media condition, then sleeve, then price."""
    price = item.get("price_value")
    return (condition_rank(item.get("condition")),
            condition_rank(item.get("sleeve")),
            price if price is not None else float("inf"))


def price_value(listing: dict) -> float | None:
    try:
        return float((listing.get("price") or {}).get("value"))
    except (TypeError, ValueError):
        return None


def format_price(listing: dict) -> str:
    price = listing.get("price") or {}
    value = price.get("value")
    currency = price.get("currency") or ""
    if value is None:
        return "price on request"
    try:
        return f"{float(value):.2f} {currency}".strip()
    except (TypeError, ValueError):
        return f"{value} {currency}".strip()


def collect_seller(api: Discogs, username: str, display_name: str, cutoff: datetime,
                   wanted_norm: list[str], wanted_formats: list[str],
                   seen: dict[str, str] | None = None,
                   now: datetime | None = None,
                   ) -> tuple[list[dict], int, int, dict[str, str]]:
    """Return (matching items, listings past the date cutoff, listings left
    unchecked because the release-lookup budget ran out, updated seen-map).

    The lookback window alone means the same listing can land in two
    consecutive digests just because the windows overlap -- `seen` (the
    Discogs listing-id -> first-seen-timestamp map from
    docs/discogs_seen.json, same git-as-state pattern as deejay.de's) makes
    "already shown" explicit and permanent instead, so nothing repeats
    purely because less than LOOKBACK_HOURS has passed since it last did.
    """
    seen = dict(seen or {})
    now = now or datetime.now(timezone.utc)
    now_iso = now.isoformat()
    updated_seen = dict(seen)

    matched: list[dict] = []
    considered = 0
    unchecked = 0
    already_seen = 0

    for listing in fetch_recent_listings(api, username, cutoff):
        listing_id = str(listing.get("id") or "")
        if listing_id and listing_id in seen:
            already_seen += 1
            continue
        if listing_id:
            updated_seen[listing_id] = now_iso
        considered += 1
        release = listing.get("release") or {}
        release_id = release.get("id")
        if not release_id:
            LOG.warning("[%s] listing %s has no release id - skipped",
                        username, listing.get("id", "?"))
            continue

        try:
            info = api.release_info(release_id)
        except DiscogsError as exc:
            # One bad release should not lose the rest of the store.
            LOG.warning("[%s] could not read release %s (%s) - skipped",
                        username, release_id, exc)
            continue

        if info is None:
            # Budget spent. Keep counting so the digest can say how many were
            # missed, but stop spending requests on lookups.
            unchecked += 1
            continue

        tags = info["genres"] + info["styles"]
        if not matches_genre(tags, wanted_norm):
            continue
        if not matches_format(info.get("formats") or [], wanted_formats):
            continue

        matched.append({
            "description": release.get("description") or release.get("title") or "Unknown release",
            "price": format_price(listing),
            "price_value": price_value(listing),
            "release_id": release_id,
            "condition": listing.get("condition") or "?",
            "sleeve": listing.get("sleeve_condition") or "",
            "url": listing.get("uri") or f"https://www.discogs.com/sell/item/{listing.get('id', '')}",
            "tags": ", ".join(tags) or "untagged",
            "thumb": info["thumb"],
            "label": release.get("label") or "",
            "catno": release.get("catalog_number") or "",
            "year": info.get("year") or release_year(release.get("year")),
            "videos": info.get("videos") or [],
            "formats": info.get("formats") or [],
            # Vinyl with nothing else bundled -- a release tagged ["Vinyl",
            # "File"] ships with a download code, so is not vinyl-only.
            "vinyl_only": (info.get("formats") or []) == ["Vinyl"],
            "tracklist": info.get("tracklist") or [],
            "have": info.get("have"),
            "want": info.get("want"),
        })

    deduped = keep_best_copies(matched)
    if len(deduped) < len(matched):
        LOG.info("[%s] %d duplicate copy/copies of the same release dropped "
                 "(kept the best condition)", username, len(matched) - len(deduped))
    matched = deduped

    if already_seen:
        LOG.info("[%s] %d already shown in a prior digest, skipped", username, already_seen)
    if unchecked:
        LOG.warning(
            "[%s] %s: %d new listing(s) in window, %d matched, "
            "%d LEFT UNCHECKED (release-lookup budget of %d spent)",
            username, display_name, considered, len(matched), unchecked,
            MAX_RELEASE_LOOKUPS,
        )
    else:
        LOG.info("[%s] %s: %d new listing(s) in window, %d matched the genre filter",
                 username, display_name, considered, len(matched))
    return matched, considered, unchecked, updated_seen


def build_digest(api: Discogs, sellers: dict[str, str], cutoff: datetime,
                 genres: list[str], formats: list[str],
                 genres_by_store: dict[str, list[str]] | None = None,
                 user_agent: str = USER_AGENT,
                 clone_rss_enabled: bool = CLONE_RSS_ENABLED,
                 clone_audio_max_items: int = CLONE_AUDIO_MAX_ITEMS,
                 deejay_enabled: bool = DEEJAY_ENABLED,
                 deejay_max_items: int = DEEJAY_MAX_ITEMS,
                 deejay_discogs_max_items: int = DEEJAY_DISCOGS_LOOKUP_MAX_ITEMS,
                 deejay_stock_max_items: int = DEEJAY_STOCK_CHECK_MAX_ITEMS,
                 yoyaku_enabled: bool = YOYAKU_ENABLED,
                 yoyaku_max_items: int = YOYAKU_MAX_ITEMS,
                 yoyaku_audio_max_items: int = YOYAKU_AUDIO_MAX_ITEMS,
                 deejay_seen: dict[str, str] | None = None,
                 discogs_seen: dict[str, str] | None = None,
                 clone_seen: dict[str, str] | None = None,
                 yoyaku_seen: dict[str, str] | None = None,
                 now: datetime | None = None,
                 ) -> tuple[list[tuple[str, list[dict], str | None]], dict]:
    """Each section is (display_name, matched_items, genre_label).

    genre_label is None when the source used the global genre filter (the
    common case, rendered with no extra note), or a string describing its
    own override when genres_by_store applies to it -- so the digest can
    show, right under that heading, that it was filtered differently rather
    than leaving that silent.

    Discogs sellers, clone.nl's RSS feed, the deejay.de scrape and yoyaku.io's
    REST API all feed into the same sections/stats here, because they all end
    up producing the same item shape (see collect_seller / fetch_clone_rss /
    fetch_deejay_html / fetch_yoyaku) -- which is what lets
    render_html/render_player_page/render_text stay completely unaware that
    four different fetch mechanisms exist.
    """
    genres_by_store = genres_by_store or {}
    default_norm = [n for n in (normalise_tag(g) for g in genres) if n]
    wanted_formats = [f.lower() for f in formats if f]
    sections: list[tuple[str, list[dict], str | None]] = []
    stats = {"considered": 0, "matched": 0, "unchecked": 0, "failed_sellers": [],
             "deejay_seen": dict(deejay_seen or {}),
             "discogs_seen": dict(discogs_seen or {}),
             "clone_seen": dict(clone_seen or {}),
             "yoyaku_seen": dict(yoyaku_seen or {})}

    def genre_filter_for(key: str) -> tuple[list[str], str | None]:
        override = genres_by_store.get(key)
        if override is not None:
            norm = [n for n in (normalise_tag(g) for g in override) if n]
            label = ", ".join(override) if override else "everything (no genre filter)"
            return norm, label
        return default_norm, None

    def record(display_name: str, matched: list[dict], considered: int,
              unchecked: int, genre_label: str | None) -> None:
        stats["considered"] += considered
        stats["matched"] += len(matched)
        stats["unchecked"] += unchecked
        if matched:
            sections.append((display_name, matched, genre_label))

    for username, display_name in sellers.items():
        seller_norm, genre_label = genre_filter_for(username)
        LOG.info("Checking %s (%s)%s...", display_name, username,
                 f" [genres: {genre_label}]" if genre_label is not None else "")
        try:
            matched, considered, unchecked, updated_discogs_seen = collect_seller(
                api, username, display_name, cutoff, seller_norm, wanted_formats,
                seen=stats["discogs_seen"], now=now,
            )
            stats["discogs_seen"] = updated_discogs_seen
        except DiscogsError as exc:
            # A dead store must not take the whole digest down.
            LOG.error("[%s] FAILED: %s", username, exc)
            stats["failed_sellers"].append(username)
            continue
        except Exception as exc:  # noqa: BLE001 - last line of defence per seller
            LOG.exception("[%s] unexpected error: %s", username, exc)
            stats["failed_sellers"].append(username)
            continue
        record(display_name, matched, considered, unchecked, genre_label)

    if clone_rss_enabled:
        norm, genre_label = genre_filter_for(CLONE_RSS_KEY)
        LOG.info("Checking Clone.nl (new arrivals, RSS)%s...",
                 f" [genres: {genre_label}]" if genre_label is not None else "")
        try:
            matched, considered, updated_clone_seen = fetch_clone_rss(
                cutoff, norm, wanted_formats, user_agent, audio_max_items=clone_audio_max_items,
                seen=stats["clone_seen"], now=now,
            )
            stats["clone_seen"] = updated_clone_seen
            record("Clone.nl (new arrivals)", matched, considered, 0, genre_label)
            LOG.info("[clone-rss] %d new listing(s) in window, %d matched",
                     considered, len(matched))
        except FeedError as exc:
            LOG.error("[clone-rss] FAILED: %s", exc)
            stats["failed_sellers"].append("clone.nl RSS")
        except Exception as exc:  # noqa: BLE001
            LOG.exception("[clone-rss] unexpected error: %s", exc)
            stats["failed_sellers"].append("clone.nl RSS")

    if deejay_enabled:
        norm, genre_label = genre_filter_for(DEEJAY_KEY)
        LOG.info("Checking deejay.de (new arrivals, scraped)%s...",
                 f" [genres: {genre_label}]" if genre_label is not None else "")
        try:
            matched, considered, updated_seen = fetch_deejay_html(
                norm, wanted_formats, user_agent, api=api, max_items=deejay_max_items,
                discogs_lookup_max_items=deejay_discogs_max_items,
                stock_check_max_items=deejay_stock_max_items,
                seen=deejay_seen, now=now,
            )
            stats["deejay_seen"] = updated_seen
            record("deejay.de (new arrivals)", matched, considered, 0, genre_label)
            LOG.info("[deejay] %d item(s) considered, %d matched", considered, len(matched))
        except FeedError as exc:
            LOG.error("[deejay] FAILED: %s", exc)
            stats["failed_sellers"].append("deejay.de")
        except Exception as exc:  # noqa: BLE001
            LOG.exception("[deejay] unexpected error: %s", exc)
            stats["failed_sellers"].append("deejay.de")

    if yoyaku_enabled:
        norm, genre_label = genre_filter_for(YOYAKU_KEY)
        LOG.info("Checking yoyaku.io (new arrivals, REST API)%s...",
                 f" [genres: {genre_label}]" if genre_label is not None else "")
        try:
            matched, considered, updated_yoyaku_seen = fetch_yoyaku(
                cutoff, norm, wanted_formats, user_agent,
                max_items=yoyaku_max_items,
                audio_max_items=yoyaku_audio_max_items,
                seen=stats["yoyaku_seen"], now=now,
            )
            stats["yoyaku_seen"] = updated_yoyaku_seen
            record("Yoyaku (new arrivals)", matched, considered, 0, genre_label)
            LOG.info("[yoyaku] %d new listing(s) in window, %d matched",
                     considered, len(matched))
        except FeedError as exc:
            LOG.error("[yoyaku] FAILED: %s", exc)
            stats["failed_sellers"].append("yoyaku.io")
        except Exception as exc:  # noqa: BLE001
            LOG.exception("[yoyaku] unexpected error: %s", exc)
            stats["failed_sellers"].append("yoyaku.io")

    return sections, stats


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def listen_html(item: dict, e) -> str:
    """The listen links for one record.

    Email clients strip <script>, <iframe> and <audio>, so playback cannot
    happen inside the message itself. These link out instead: one button that
    plays the whole record, then the individual clips.
    """
    videos = item.get("videos") or []

    if not videos:
        url = youtube_search_url(item["description"])
        return (
            '<div style="margin-top:7px;">'
            f'<a href="{e(url)}" style="color:#777;text-decoration:none;font-size:12px;">'
            '&#9654;&#65038; Search YouTube</a></div>'
        )

    out = ['<div style="margin-top:7px;">']

    playlist = playlist_url(videos)
    if playlist:
        out.append(
            f'<a href="{e(playlist)}" style="display:inline-block;background:#cc0000;'
            'color:#ffffff;text-decoration:none;font-size:12px;font-weight:600;'
            'padding:5px 10px;border-radius:4px;margin:0 6px 4px 0;">'
            f'&#9654;&#65038; Play all {len(videos)}</a>'
        )

    links = []
    for video in videos:
        title = video["title"]
        if len(title) > 42:
            title = title[:41].rstrip() + "…"
        links.append(
            f'<a href="{e(video["uri"])}" style="color:#0b5fff;text-decoration:none;'
            f'font-size:12px;">{e(title)}</a>'
        )
    out.append(
        '<div style="margin-top:3px;color:#bbb;font-size:12px;line-height:1.7;">'
        + ' &middot; '.join(links) + '</div>'
    )

    out.append('</div>')
    return "".join(out)


# Inline SVG icons rather than Unicode glyphs. A dingbat like U+25B6 or
# U+23F8 renders differently on every platform -- different weights, some
# systems substitute a colour emoji font, and vertical alignment drifts --
# so the transport controls looked inconsistent between phone and laptop.
# A path is identical everywhere and inherits currentColor, so hover and
# disabled states just work.
#
# Deliberately NOT used in the email: Gmail and Outlook strip inline SVG,
# so listen_html() keeps its text entities, which do survive there.
ICON_PLAY = ('<svg viewBox="0 0 24 24" width="13" height="13" aria-hidden="true" '
             'focusable="false"><path fill="currentColor" d="M8 5v14l11-7z"/></svg>')
ICON_PAUSE = ('<svg viewBox="0 0 24 24" width="13" height="13" aria-hidden="true" '
              'focusable="false"><path fill="currentColor" '
              'd="M6 5h3.5v14H6zM14.5 5H18v14h-3.5z"/></svg>')
ICON_PREV = ('<svg viewBox="0 0 24 24" width="15" height="15" aria-hidden="true" '
             'focusable="false"><path fill="currentColor" '
             'd="M6 6h2.5v12H6zm3.5 6L18 6v12z"/></svg>')
ICON_NEXT = ('<svg viewBox="0 0 24 24" width="15" height="15" aria-hidden="true" '
             'focusable="false"><path fill="currentColor" '
             'd="M15.5 6H18v12h-2.5zM6 6l8.5 6L6 18z"/></svg>')
ICON_SETTINGS = (
    '<svg viewBox="0 0 24 24" width="13" height="13" aria-hidden="true" '
    'focusable="false"><path fill="currentColor" d="M19.14 12.94a7.1 7.1 0 000-1.88'
    'l2.03-1.58a.5.5 0 00.12-.64l-1.92-3.32a.5.5 0 00-.6-.22l-2.39.96a7 7 0 00-1.62-.94'
    'l-.36-2.54a.5.5 0 00-.5-.42h-3.84a.5.5 0 00-.5.42l-.36 2.54c-.59.24-1.13.56-1.62.94'
    'l-2.39-.96a.5.5 0 00-.6.22L2.71 8.84a.5.5 0 00.12.64l2.03 1.58a7.1 7.1 0 000 1.88'
    'l-2.03 1.58a.5.5 0 00-.12.64l1.92 3.32c.13.22.39.3.6.22l2.39-.96c.5.38 1.03.7 1.62.94'
    'l.36 2.54c.04.24.25.42.5.42h3.84c.25 0 .46-.18.5-.42l.36-2.54c.59-.24 1.13-.56 1.62-.94'
    'l2.39.96c.22.08.47 0 .6-.22l1.92-3.32a.5.5 0 00-.12-.64zM12 15.6A3.6 3.6 0 1112 8.4'
    'a3.6 3.6 0 010 7.2z"/></svg>'
)
ICON_HEART = ('<svg viewBox="0 0 24 24" width="13" height="13" aria-hidden="true" '
              'focusable="false"><path fill="none" stroke="currentColor" '
              'stroke-width="2" d="M12 20.3l-1.45-1.32C5.4 14.24 2 11.16 2 7.4 2 4.42 '
              '4.42 2 7.4 2c1.68 0 3.3.78 4.6 2.09C13.3 2.78 14.92 2 16.6 2 19.58 2 22 '
              '4.42 22 7.4c0 3.76-3.4 6.84-8.55 11.58z"/></svg>')

PLAYER_CSS = """
:root { color-scheme: dark; }
* { box-sizing: border-box; }
body {
  /* Bottom padding clears the fixed transport bar (~48px) so the last
     record and the footer are never hidden behind it. */
  margin: 0; padding: 24px 16px 96px;
  background: #0e0e10; color: #e8e8ea;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
  font-size: 15px; line-height: 1.45;
}
.wrap { max-width: 760px; margin: 0 auto; }
h1 { font-size: 22px; margin: 0 0 4px; letter-spacing: -0.01em; }
.sub { color: #8a8a92; font-size: 13px; margin: 0 0 28px; }
h2 {
  font-size: 15px; text-transform: uppercase; letter-spacing: 0.08em;
  color: #8a8a92; margin: 34px 0 12px; padding-bottom: 8px;
  border-bottom: 1px solid #26262b;
}
.rec {
  display: flex; gap: 14px; padding: 14px 0;
  border-bottom: 1px solid #1c1c21;
  /* A record off screen is not laid out or painted until it nears the
     viewport -- what keeps a page of 700+ records (2026-10-29) scrolling
     smoothly. "auto" remembers each one's real height once it has been
     seen, so the scrollbar settles instead of jumping. */
  content-visibility: auto;
  contain-intrinsic-size: auto 260px;
}
.rec img {
  width: 68px; height: 68px; border-radius: 5px;
  background: #26262b; flex: none; object-fit: cover;
}
.rec .body { min-width: 0; flex: 1; }
.rec .title { font-weight: 600; font-size: 15px; margin-bottom: 2px; }
.rec .title a { color: #e8e8ea; text-decoration: none; }
.rec .title a:hover { color: #6ea8ff; }
.meta { color: #8a8a92; font-size: 12.5px; margin-bottom: 2px; }
.price { font-weight: 700; font-size: 15px; color: #e8e8ea; margin-right: 7px; }
.badge {
  display: inline-block; font-size: 11px; font-weight: 600;
  padding: 3px 8px; border-radius: 10px; margin: 0 5px 4px 0;
  background: #202027; color: #9a9aa2;
}
.badge.format { background: #14202b; color: #7fb3e8; }
.badge.preorder { background: #2b2210; color: #e0af52; }
.badge.outofstock { background: #2b1414; color: #e08a8a; }
.badge.vinylonly { background: #2b2410; color: #e0c452; font-weight: 700; }
.fineprint { color: #6f6f78; font-size: 11.5px; margin-top: 3px; }
.fineprint .community { color: #8a8a92; white-space: nowrap; }
.tags { color: #5f5f68; font-size: 12px; margin-top: 3px; margin-bottom: 9px; }
/* The release's own tracklist, as text: what is on the record, which is
   not the same thing as the clips under it (those are whatever people
   uploaded to YouTube). */
ol.tracklist {
  list-style: none; margin: -2px 0 11px; padding: 0;
  font-size: 12.5px; line-height: 1.5; color: #b4b4bb;
}
ol.tracklist li { display: flex; gap: 8px; }
ol.tracklist .pos {
  flex: none; min-width: 2.4em; color: #6f6f78; font-variant-numeric: tabular-nums;
}
ol.tracklist .tt { flex: 1 1 auto; min-width: 0; overflow-wrap: anywhere; }
ol.tracklist .tdur { flex: none; color: #6f6f78; font-variant-numeric: tabular-nums; }
.buy {
  display: inline-block; font-size: 12px; color: #6ea8ff;
  text-decoration: none; margin-left: 10px;
}
button.likebtn {
  background: transparent; border: 0; cursor: pointer; font-size: 15px;
  color: #6a6a72; padding: 0 0 0 8px; line-height: 1; vertical-align: middle;
  font-family: inherit;
}
button.likebtn:hover { color: #e05a5a; }
button.likebtn.liked { color: #e05a5a; }
button.likebtn:disabled { opacity: .5; cursor: default; }
.buy:hover { text-decoration: underline; }
ul.tracks { list-style: none; margin: 0; padding: 0; }
li.track { margin: 0 0 9px; }
li.track .tname {
  font-size: 12.5px; color: #9a9aa2; margin: 0 0 3px 37px;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.trow { display: flex; align-items: center; gap: 8px; }
button.ppbtn {
  flex: none; width: 28px; height: 28px; border-radius: 50%;
  background: #cc0000; color: #fff; border: 0; cursor: pointer;
  font-size: 11px; display: inline-flex; align-items: center; justify-content: center;
  padding: 0; transition: background .12s, transform .08s;
}
button.ppbtn:hover { background: #e01212; }
button.ppbtn:active { transform: scale(0.94); }
button.ppbtn.loading { background: #4a4a52; }
/* display:block kills the inline-baseline gap that would otherwise push
   the icon a pixel off-centre inside the round button. The play path is
   already drawn slightly right of the viewBox centre, which is what makes
   a triangle look optically centred in a circle. */
button.ppbtn svg { display: block; }
/* .bar is the seek target: a tall, easy-to-tap hitbox around a thin visual
   line, so it works on a phone without needing a precise touch. */
.bar {
  flex: 1 1 auto; min-width: 0; height: 28px; display: flex; align-items: center;
  cursor: pointer; touch-action: manipulation; -webkit-tap-highlight-color: transparent;
}
.bar .track {
  position: relative; width: 100%; height: 6px; border-radius: 3px;
  background: #26262b; overflow: hidden;
}
.bar .fill {
  position: absolute; left: 0; top: 0; bottom: 0; width: 0%;
  background: #cc0000; border-radius: 3px;
}
.bar:hover .track { background: #303038; }
.bar:focus-visible { outline: 2px solid #6ea8ff; outline-offset: 3px; border-radius: 4px; }
.trow.playing .bar .fill { background: #ff3b3b; }
.time {
  flex: none; font-variant-numeric: tabular-nums; font-size: 11px;
  color: #6f6f78; width: 84px; text-align: right;
}
a.ytlink {
  flex: none; color: #6a6a72; text-decoration: none; font-size: 14px;
  width: 26px; height: 26px; display: inline-flex; align-items: center;
  justify-content: center; border-radius: 5px;
}
a.ytlink:hover { color: #e8e8ea; background: #202027; }
.trow.errored .bar { opacity: .45; cursor: not-allowed; pointer-events: none; }
.trow.errored .time { color: #9a5a5a; }
/* Floating transport, only visible once something is playing. Gives the
   skip controls a permanent home no matter how far down the page you've
   scrolled, so you can move through tracks without hunting for the row. */
#nowbar {
  position: fixed; left: 0; right: 0; bottom: 0; z-index: 50;
  display: none; background: rgba(18,18,22,.97);
  border-top: 1px solid #2c2c33; box-shadow: 0 -4px 24px rgba(0,0,0,.5);
}
#nowbar.show { display: block; }
/* Progress for the playing track, spanning the full page width along the
   bar's top edge. Click anywhere on it to seek, same as a row's own bar. */
#nowbar .nbseek {
  display: block; width: 100%; height: 10px; margin-top: -3px;
  cursor: pointer; touch-action: manipulation;
  -webkit-tap-highlight-color: transparent;
}
#nowbar .nbseek .nbtrack {
  position: relative; width: 100%; height: 4px; margin-top: 3px;
  background: #2c2c33; overflow: hidden;
}
#nowbar .nbseek .nbfill {
  position: absolute; left: 0; top: 0; bottom: 0; width: 0%; background: #cc0000;
}
#nowbar .nbseek:hover .nbtrack { background: #3a3a44; }
/* The controls must not move when the track name changes length, so the
   button group is flex:none at the start, the title is the ONLY flexible
   element (it ellipsises), and the time is flex:none at the end. */
#nowbar .nbrow {
  display: flex; align-items: center;
  max-width: 760px; margin: 0 auto; padding: 5px 16px 9px;
}
#nowbar .nbctrls { flex: none; display: flex; align-items: center; gap: 2px; }
#nowbar button {
  flex: none; width: 30px; height: 30px; padding: 0;
  background: transparent; border: 0; color: #d4d4d8; cursor: pointer;
  border-radius: 7px; font-family: inherit;
  display: inline-flex; align-items: center; justify-content: center;
}
#nowbar button:hover { background: #26262b; color: #fff; }
#nowbar button svg { display: block; }
#nowbar .nowtitle {
  flex: 1 1 auto; min-width: 0; margin: 0 12px;
  font-size: 12.5px; color: #9a9aa2;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
#nowbar .nbtime {
  flex: none; font-variant-numeric: tabular-nums;
  font-size: 11.5px; color: #6f6f78;
}
.topnav { margin: 0 0 18px; display: flex; gap: 8px; flex-wrap: wrap; }
.topnav a {
  color: #8a8a92; text-decoration: none; font-size: 13px;
  border: 1px solid #26262b; border-radius: 6px; padding: 6px 11px;
  display: inline-flex; align-items: center; gap: 6px;
}
.topnav a:hover { color: #e8e8ea; border-color: #3a3a44; }
.topnav a svg { display: block; }
/* How much of the page is preloaded: the pill fills up as it goes. */
.preload {
  position: relative; overflow: hidden; display: inline-flex; align-items: center;
  color: #b4b4bb; font-size: 13px; font-variant-numeric: tabular-nums;
  border: 1px solid #26262b; border-radius: 6px; padding: 6px 11px;
}
.preload[hidden] { display: none; }
.preload .pfill {
  position: absolute; left: 0; top: 0; bottom: 0; width: 0;
  background: rgba(204, 0, 0, .22); transition: width .3s;
}
.preload .plabel { position: relative; }
.preload.done { color: #8a8a92; }
.preload.done .pfill { background: rgba(110, 168, 255, .12); }
#preloadline {
  position: fixed; left: 0; top: 0; z-index: 60; height: 2px; width: 0;
  background: #cc0000; transition: width .3s; pointer-events: none;
}
#preloadline[hidden] { display: none; }
.none { color: #5f5f68; font-size: 13px; }
footer {
  margin-top: 40px; padding-top: 14px; border-top: 1px solid #1c1c21;
  color: #5f5f68; font-size: 12px;
}
footer a { color: #6ea8ff; }
@media (max-width: 520px) {
  .rec img { width: 52px; height: 52px; }
  .time { width: 66px; font-size: 10.5px; }
  button.ppbtn { width: 32px; height: 32px; }
  .bar { height: 32px; }
}
"""

# Two playback backends share one page: hidden YouTube players for Discogs
# releases (no direct audio file exists for those, only community-submitted
# YouTube links), and a plain <audio> element for sources that expose real
# MP3 preview clips directly (clone.nl). Every bar just says which backend it
# needs via data-yt or data-src; playFrom() below is the only place that
# needs to know both exist, so only one plays at a time regardless of which
# backend it came from.
#
# The <audio> element needs none of the YouTube player's setup ceremony --
# no async script load, no playsinline/autoplay-policy workaround, no
# "player ready" gate -- native <audio> just works.
#
# The YouTube side is warmed up front rather than on first click, because
# everything it needs is slow AND serial: fetch iframe_api, let that fetch
# www-widgetapi, build the <iframe>, load the embed, wait for onReady -- and
# only then can a video be loaded. Doing all of it inside the click handler
# (which is what this used to do, despite what this comment used to claim)
# put the whole chain between the tap and the first sound, and on mobile it
# also lost the user gesture: onReady fires long after the tap, so the
# autoplay policy could swallow the play call outright. prewarm() below runs
# that whole chain while the page is idle, so a press only has to load the
# video into a player that is already standing. Measured on a page with the
# same shape as a real digest: 1872ms from press to sound before, 757ms
# after.
#
# That 757ms is YouTube's own start-up for a video it has not seen yet, and
# no setting on a single player moves it. What does is a second player: it
# stays muted and loads the track most likely to be pressed next, and the
# press then swaps the two. See "fetching ahead" in PLAYER_JS for what was
# measured and for the one call (cueVideoById) that looks right and is not.
#
# The generated page's own <head> also starts the iframe_api fetch during
# HTML parse (see render_player_page) instead of leaving it until this
# script runs at the very end of a ~200KB document. The tail of this file
# stays as a fallback for any page that does not do that, and for the case
# where the API wins the race and fires its ready callback before this
# script has defined one.
PLAYER_JS = """
(function () {
  // Substituted at render time from the ICON_* constants, so the markup
  // and the JS that swaps it can never drift out of sync.
  var ICON_PLAY = '__ICON_PLAY__';
  var ICON_PAUSE = '__ICON_PAUSE__';
  var ICON_PREV = '__ICON_PREV__';
  var ICON_NEXT = '__ICON_NEXT__';

  // Two hidden YouTube players, not one: ytPlayer is the one you hear,
  // ytSpare sits muted behind it and fetches ahead. See "fetching ahead".
  var ytPlayer = null, ytSpare = null;
  var ytApiReady = false;   // iframe_api has loaded
  var ytUp = false;         // ytPlayer has fired onReady
  var ytSpareUp = false;    // so has ytSpare
  var ytQueued = null;      // a press that arrived before ytUp
  var spareBar = null, spareVideoId = null, spareStart = 0, spareAt = 0;
  var spareHeld = false;    // its fetch got as far as playing, and was paused there
  var swapPending = false, swapTimer = null, nearEndDone = false;
  var hoverTimer = null, hoverBar = null, hoverAt = 0, hoverEnterAt = 0, hoverFetchAt = 0;
  // Fetching ahead costs a second request per track. Off for anyone who
  // asked their browser to save data, and ?ahead=0 turns it off by hand --
  // the player then behaves exactly like the single-player one it replaced.
  var FETCH_AHEAD = !/[?&]ahead=0/.test(location.search) &&
    !(navigator.connection && navigator.connection.saveData);
  // youtube-nocookie.com is YouTube's own privacy-enhanced embed: the same
  // player and API, without your YouTube cookies. What that changes here is
  // the ads. Many of these videos have one in front (label uploads and
  // Content ID claims), and a press waits for it: without an ad blocker it
  // plays first, invisible in the hidden player (15-25s, "Sponsored" when
  // made visible); with uBlock Origin Lite YouTube instead holds the video
  // at "buffering" for ~5s per blocked ad. Measured 2026-11-22 in Chrome
  // with uBlock Origin Lite, fresh tracks to first sound: median 9.5s here
  // with cookies against 1.3s without (15 tracks each), and 149s against
  // 83s in total for 14 tracks loaded both ways. ?yt=www goes back to the
  // ordinary host.
  var YT_HOST = /[?&]yt=www/.test(location.search)
    ? 'https://www.youtube.com' : 'https://www.youtube-nocookie.com';
  // Preloading everything (see "preloading everything") is for the digest
  // page, which ships the element that shows its progress. likes.html does
  // not, and keeps fetching one track ahead.
  var preloadEl = document.getElementById('preload');
  var PRELOAD_ALL = FETCH_AHEAD && !!preloadEl;
  var ytMain = null;        // the player cold loads go into; see playYtFrom
  // audioBase plays any MP3 that was not preloaded; audioEl is whichever
  // <audio> is the one you hear, audioBase or a preloaded one.
  var audioBase = new Audio();
  audioBase.preload = 'none';
  var audioEl = audioBase;

  var activeEngine = null;  // 'yt' | 'audio' | null
  var activeBar = null, activeVideoId = null, activeSrc = null;
  var steppedTo = null;     // see playFrom

  // One console line per press: how the track was loaded and how long it
  // took to sound. Open the browser console (F12) on a slow track to see
  // which way it went. Over 1.5s is a warning.
  var pressLog = null;
  function logHow(how) { if (pressLog) pressLog.how = how; }
  // at: where in the track it started, in seconds, for a press that
  // started somewhere along the bar rather than at the beginning.
  function logSound(at) {
    if (!pressLog || pressLog.done) return;
    pressLog.done = true;
    var ms = Math.round(performance.now() - pressLog.t);
    var where = pressLog.fromBar && isFinite(at) ? ' at ' + fmt(at) : '';
    (ms > 1500 ? console.warn : console.info)(
      '[digest] ' + ms + ' ms to sound' + where + ' \\u00b7 ' + pressLog.how +
      ' \\u00b7 ' + pressLog.name);
  }
  function ytNow() {
    try { return ytPlayer.getCurrentTime(); } catch (err) { return NaN; }
  }
  function logWarn(text) {
    console.warn('[digest] ' + text + (pressLog ? ' \\u00b7 ' + pressLog.name : ''));
  }
  var pendingSeekFraction = null;
  var pollTimer = null;

  function fmt(t) {
    if (!isFinite(t) || t < 0) t = 0;
    var m = Math.floor(t / 60), s = Math.floor(t % 60);
    return m + ':' + (s < 10 ? '0' : '') + s;
  }

  function row(bar) { return bar.closest('.trow'); }

  // A record the page's filter is hiding (.dg-out, set by FILTER_JS).
  function filteredOut(bar) { return !!(bar.closest && bar.closest('.dg-out')); }

  // A track nobody can press right now: dead (.errored) or filtered out.
  // Next / previous, rolling on at the end of a track and preloading all
  // pass these by.
  function skipped(bar) {
    var r = row(bar);
    return !!(r && r.classList.contains('errored')) || filteredOut(bar);
  }

  function paint(bar, fraction, curLabel, durLabel, state) {
    var fillEl = bar.querySelector('.fill');
    if (fillEl) fillEl.style.width = (Math.max(0, Math.min(1, fraction)) * 100) + '%';
    bar.setAttribute('aria-valuenow', Math.round(fraction * 100));
    var r = row(bar);
    if (!r) return;
    r.classList.toggle('playing', state === 'playing');
    var t = r.querySelector('.time');
    if (t) t.textContent = curLabel + ' / ' + durLabel;
    var btn = r.querySelector('.ppbtn');
    if (btn) {
      btn.classList.toggle('loading', state === 'loading');
      btn.innerHTML = state === 'playing' ? ICON_PAUSE : ICON_PLAY;
    }
    // Keep the bottom transport in step with the row: same play/pause icon,
    // same progress, same clock.
    var nbToggle = document.querySelector('#nowbar [data-toggle]');
    if (nbToggle) {
      nbToggle.innerHTML = state === 'playing' ? ICON_PAUSE : ICON_PLAY;
    }
    if (bar === activeBar) {
      var nbFill = document.querySelector('#nowbar .nbfill');
      if (nbFill) nbFill.style.width = (Math.max(0, Math.min(1, fraction)) * 100) + '%';
      var nbSeek = document.querySelector('#nowbar .nbseek');
      if (nbSeek) nbSeek.setAttribute('aria-valuenow', Math.round(fraction * 100));
      var nbTime = document.querySelector('#nowbar .nbtime');
      if (nbTime) nbTime.textContent = curLabel + ' / ' + durLabel;
    }
  }

  function knownDuration(bar) {
    return parseInt(bar.getAttribute('data-dur'), 10) || 0;
  }

  function durLabel(bar) {
    var known = knownDuration(bar);
    return known ? fmt(known) : '--:--';
  }

  function resetBar(bar) {
    if (!bar) return;
    paint(bar, 0, '0:00', durLabel(bar), 'idle');
  }

  function stopPolling() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  }

  // ---- YouTube backend (Discogs releases) ----

  function pollYt() {
    if (!ytPlayer || !activeBar) return;
    var dur = 0, cur = 0, state = -1;
    try {
      dur = ytPlayer.getDuration() || 0;
      cur = ytPlayer.getCurrentTime() || 0;
      state = ytPlayer.getPlayerState();
    } catch (err) { return; }
    var justSeeked = false;
    if (pendingSeekFraction !== null && dur > 0) {
      var target = pendingSeekFraction; pendingSeekFraction = null;
      ytPlayer.seekTo(target * dur, true);
      cur = target * dur;
      justSeeked = true;
      if (pressLog && !pressLog.done) pressLog.seekTo = cur;
    }
    // A jump within the playing track that never stopped to buffer gives
    // onYtState nothing to report; this sees it arrive instead.
    if (!justSeeked && pressLog && !pressLog.done && pressLog.seekTo !== undefined &&
        state === 1 && Math.abs(cur - pressLog.seekTo) < 3) {
      logSound(cur);
    }
    // Hovering another row borrows the spare, so by the end of a track it
    // may no longer hold the one auto-advance is about to ask for.
    if (!nearEndDone && state === 1 && dur > 0 && dur - cur < 20) {
      nearEndDone = true;
      preloadNext();
    }
    var effectiveDur = dur || knownDuration(activeBar);
    var frac = effectiveDur > 0 ? cur / effectiveDur : 0;
    paint(activeBar, frac, fmt(cur), dur > 0 ? fmt(dur) : durLabel(activeBar),
          state === 1 ? 'playing' : (state === 3 ? 'loading' : 'paused'));
  }

  function buildYt(host, onReady) {
    return new YT.Player(host, {
      host: YT_HOST,
      height: '113', width: '200',
      playerVars: { playsinline: 1, controls: 0, disablekb: 1, rel: 0, modestbranding: 1 },
      events: {
        onReady: onReady, onStateChange: onYtState, onError: onYtError,
        onAutoplayBlocked: onYtBlocked
      }
    });
  }

  // A tab opened in the background is not allowed to start anything, muted
  // or not, so the spare's fetch never happens there. Forget it, or the
  // first press would sit waiting on it; visibilitychange asks again.
  function onYtBlocked(ev) {
    if (ev.target === ytPlayer) return;
    if (ev.target.__pool) { poolBlocked(ev.target.__pool); return; }
    spareBar = null; spareVideoId = null;
  }

  document.addEventListener('visibilitychange', function () {
    if (document.hidden) return;
    everShown = true; hiddenRefused = false;
    preloadNext();
    pumpPreload();
  });

  // Which video a player says it has, or '' when it does not say.
  function ytVideoId(player) {
    try { return player.getVideoData().video_id || ''; } catch (err) { return ''; }
  }

  function onYtState(ev) {
    // A preloaded player that got as far as playing has its video; it
    // counts as loaded whether it is held below or is already the one
    // you hear (pressed while still on its way).
    var entry = ev.target.__pool;
    // Not a word from the video a reclaimed player held before.
    if (entry && ev.data === 1 && ytVideoId(ev.target) && ytVideoId(ev.target) !== entry.key) {
      return;
    }
    if (entry && ev.data === 1) { entry.held = true; ytPoolWorked = true; poolSettle(entry, 'loaded'); }
    if (ev.target !== ytPlayer) {
      if (entry) {
        if (ev.data === 1) { try { ev.target.pauseVideo(); } catch (err) {} }
        return;
      }
      // The spare is there to fetch, never to be heard: hold it the moment
      // it actually starts. Not earlier -- pausing a load that is still on
      // its way throws the head start away (measured: paused 150ms in, the
      // press then waited as long as a cold one).
      if (ev.data === 1) {
        // Unless this is the previous track's last word, arriving after
        // the player was handed something new to fetch.
        if (!ytVideoId(ev.target) || ytVideoId(ev.target) === spareVideoId) spareHeld = true;
        try { ev.target.pauseVideo(); } catch (err) {}
      }
      return;
    }
    if (activeEngine !== 'yt' || !activeBar) return;
    if (ev.data === 1 || ev.data === 3) swapPending = false;
    if (ev.data === 1) {
      // Not while a seek is still to come (length unknown until now):
      // pollYt times that one once it lands.
      if (pendingSeekFraction === null) logSound(ytNow());
      preloadNext();
    } else if (ev.data === YT.PlayerState.ENDED) {
      var d = ytPlayer.getDuration() || knownDuration(activeBar);
      paint(activeBar, 1, fmt(d), fmt(d), 'paused');
      stopPolling();
      step(1);  // roll on to the next track, top to bottom
    }
  }

  function onYtError(ev) {
    if (ev.target !== ytPlayer && ev.target.__pool) {
      // Same as the spare below: a dead video found while preloading greys
      // its rows out now, so a press or auto-advance never stops on it.
      var pooled = ev.target.__pool;
      var gone = ytVideoId(ev.target);
      if (gone && gone !== pooled.key) return;  // about the video it held before
      if (ev.data === 100 || ev.data === 101 || ev.data === 150) {
        markErrored('data-yt', pooled.key);
      }
      poolSettle(pooled, 'failed');
      return;
    }
    if (ev.target !== ytPlayer) {
      // Found out while fetching ahead that this one cannot play here
      // (removed, or its owner switched embedding off). Grey the row out
      // now rather than on the press, and line up the one after it, so
      // auto-advance steps past a dead video instead of stopping on it.
      // Unless it is about a fetch that has since been replaced: that must
      // not grey out the row that replaced it.
      var dead = ev.data === 100 || ev.data === 101 || ev.data === 150;
      var failedId = ytVideoId(ev.target);
      if (failedId && failedId !== spareVideoId) return;
      var r = spareBar ? row(spareBar) : null;
      spareBar = null; spareVideoId = null;
      if (dead && r) { r.classList.add('errored'); preloadNext(); }
      return;
    }
    if (activeEngine === 'yt' && activeBar) {
      var ar = row(activeBar);
      if (ar) ar.classList.add('errored');
      logWarn('YouTube cannot play this video (error ' + ev.data + ')' +
              (activeBar === steppedTo ? ', skipping to the next' : ''));
      if (pressLog) pressLog.done = true;
      // Listening top to bottom: one dead video must not stop the run.
      if (activeBar === steppedTo) step(1);
    }
  }

  function ensureYt(cb) {
    if (ytUp) { if (cb) cb(); return; }
    if (cb) ytQueued = cb;  // the latest press wins
    if (ytPlayer || !ytApiReady) return;
    var host = document.getElementById('yt-audio-host');
    if (!host) return;
    ytPlayer = ytMain = buildYt(host, function () {
      ytUp = true;
      var queued = ytQueued; ytQueued = null;
      if (queued) queued();
      buildSpare();
      // Only now: the player a press needs first is standing, so building
      // the rest cannot hold that up.
      ytPoolStarted = true;
      pumpPreload();
    });
  }

  function buildSpare() {
    // With every video preloaded there is nothing left for a spare to do.
    // Only some of them (a windowed page), and it takes the row the mouse
    // is aiming at when that is outside the pool.
    if (ytSpare || !FETCH_AHEAD || (PRELOAD_ALL && !ytWindowed)) return;
    // Off-screen rather than display:none, same as the first one: see
    // render_player_page.
    var wrap = document.createElement('div');
    wrap.style.cssText =
      'position:fixed;left:-9999px;top:130px;width:200px;height:113px;';
    wrap.innerHTML = '<div></div>';
    document.body.appendChild(wrap);
    ytSpare = buildYt(wrap.firstChild, function () {
      ytSpareUp = true;
      preloadNext();
    });
  }

  window.onYouTubeIframeAPIReady = function () {
    ytApiReady = true;
    prewarm();
  };

  // Build the players while nothing is waiting on them, so the first press
  // pays for none of the setup. A press that lands before they are up is
  // queued in ensureYt and runs the moment the first one is.
  function prewarm() {
    ensureYt(null);
  }

  // ---- fetching ahead ----
  //
  // What makes a press slow is not the audio, it is everything YouTube does
  // before the audio: loadVideoById() on a standing player still took
  // 520-1060ms to first sound across five presses on a real digest page.
  // The same video already sitting in a second player starts in 190-390ms.
  // So the spare always holds the track most likely to be asked for next:
  // the one after what is playing (the first on the page before anything
  // is), or the row the mouse is aiming at, from the point on its bar the
  // pointer is over. A press on that track swaps the two players.
  //
  // cueVideoById() looks like the call for this and is not: it fetches the
  // thumbnail and nothing else, and playVideo() after it measured no faster
  // than loading cold (726-1150ms). It has to be a real, muted
  // loadVideoById(), held by onYtState as soon as it starts.

  // Seconds into the track for a point along the bar, from the length
  // Discogs gave us. 0 when that is unknown; the poll loop seeks then.
  function startAt(bar, fraction) {
    var known = knownDuration(bar);
    return fraction > 0.01 && known > 0 ? Math.floor(fraction * known) : 0;
  }

  function ytLoadArg(videoId, start) {
    return start > 0 ? { videoId: videoId, startSeconds: start } : videoId;
  }

  // Two points on a bar that are the same point to anyone listening: a
  // few seconds apart, or a handful of pixels. What the spare fetched from
  // one is played for a press on the other rather than fetched again.
  function closeEnough(bar, a, b) {
    return Math.abs(a - b) <= Math.max(3, knownDuration(bar) * 0.015);
  }

  // lastMoment: the press is already on its way (the button is down), so
  // there is no time left to fetch the same track again from another point.
  function preload(bar, fraction, lastMoment) {
    if (!ytSpareUp || !bar) return;
    var videoId = bar.getAttribute('data-yt');
    if (!videoId) return;  // direct MP3s start fast enough as they are
    if (activeEngine === 'yt' && videoId === activeVideoId) return;
    if (poolPlayerFor(videoId)) return;  // a pooled player has it already
    var start = startAt(bar, fraction);
    if (videoId === spareVideoId) {
      if (closeEnough(bar, start, spareStart)) return;
      // Seeking a player that has the video beat fetching it over
      // (530-860ms against 680ms and up), so the swap will seek instead.
      if (lastMoment && spareHeld) return;
    }
    spareBar = bar; spareVideoId = videoId; spareStart = start; spareHeld = false;
    spareAt = Date.now();
    try {
      ytSpare.mute();
      ytSpare.loadVideoById(ytLoadArg(videoId, start));
    } catch (err) { spareBar = null; spareVideoId = null; }
  }

  function preloadNext() {
    if (!ytSpareUp) return;
    // The pointer has only just settled on the track the spare is holding:
    // that one is the better guess for the next press.
    if (hoverBar && hoverBar === spareBar && Date.now() - hoverAt < 4000) return;
    if (activeBar && !activeBar.isConnected) return;
    preload(neighbour(activeBar, 1), 0);
  }

  // The swap asks a player that has only ever been muted and paused to
  // play out loud. If a browser will not have that, fall back to loading
  // the track the ordinary way rather than leave the press hanging.
  function watchSwap(videoId, start) {
    swapPending = true;
    clearTimeout(swapTimer);
    swapTimer = setTimeout(function () {
      if (!swapPending || activeEngine !== 'yt' || activeVideoId !== videoId) return;
      swapPending = false;
      var state = -1;
      try { state = ytPlayer.getPlayerState(); } catch (err) {}
      // Buffering is slow, not stuck: it was swapped in mid-fetch on a poor
      // connection, and starting that fetch over would only make it slower.
      if (state === 1 || state === 3) return;
      // Unstarted (-1) with this very video is YouTube holding it back
      // before it starts (see playYtFrom). Loading it again restarts that
      // wait, which the console log caught doing exactly that: 7.8s for one
      // that was retried twice. Only paused or cued -- the browser would not
      // let a muted player play out loud -- or a different video is stuck.
      var holding = ytVideoId(ytPlayer);
      if (state === -1 && (!holding || holding === videoId)) {
        logWarn('YouTube is holding this video back before it starts; waiting for it');
        return;
      }
      logWarn('not started after 1.5s (player state ' + state + '), loading it again');
      try { ytPlayer.loadVideoById(ytLoadArg(videoId, start)); } catch (err) {}
    }, 1500);
  }

  function playYtFrom(bar, fraction) {
    var videoId = bar.getAttribute('data-yt');
    logHow('waited for the YouTube player to start up');  // until the callback runs
    ensureYt(function () {
      if (activeBar && activeBar !== bar) resetBar(activeBar);
      if (activeEngine !== 'yt' || activeVideoId !== videoId) {
        var start = startAt(bar, fraction);
        // startSeconds puts the first request at the right place. Loading
        // from 0:00 and seeking afterwards, as this used to, fetches the
        // opening of the track only to throw it away.
        pendingSeekFraction = fraction > 0.01 && start === 0 ? fraction : null;
        swapPending = false; nearEndDone = false;
        // A pooled player still on its way is used too: it has a head start.
        // YouTube holds some videos back before it starts them: the ones
        // with an ad in front (see YT_HOST). Without an ad blocker that is
        // the ad itself, 15-25s at state -1 in a hidden player; with uBlock
        // Origin Lite it is ~5s at state 3 per blocked ad (5, 10, 20s).
        // Loading such a track again from cold, as this briefly did, starts
        // that wait over from zero (17-18s in the console log, against a
        // few for the ones that kept going).
        var pooled = poolPlayerFor(videoId);
        var swap = !pooled && ytSpareUp && spareVideoId === videoId;
        if (swap && !spareHeld && Date.now() - spareAt > 1000) {
          // Asked for over a second ago and not even buffering: that fetch
          // is not coming (blocked, most likely). Quicker to load it here.
          var spareState = -1;
          try { spareState = ytSpare.getPlayerState(); } catch (err) {}
          if (spareState !== 3) { swap = false; spareBar = null; spareVideoId = null; }
        }
        activeEngine = 'yt'; activeVideoId = videoId; activeSrc = null; activeBar = bar;
        if (pooled) {
          logHow((pooled.held ? 'preloaded' : 'preload still starting, ' +
            Math.round((Date.now() - pooled.startedAt) / 1000) + 's head start') +
            (pooled.at ? ', held at ' + fmt(pooled.at) : ''));
          playPooled(pooled, bar, fraction);
        } else if (swap) {
          logHow(spareHeld ? 'fetched ahead (hover/next)' : 'fetched ahead, still loading');
          // Muted on its way out: if it was itself still loading, it must
          // not be heard for the instant before onYtState holds it.
          try { ytPlayer.pauseVideo(); ytPlayer.mute(); } catch (err) {}
          // A pooled player stays in the pool, holding its track: the
          // main player is the one that becomes the next spare.
          var was = ytPlayer.__pool ? ytMain : ytPlayer;
          ytPlayer = ytSpare; ytSpare = was; ytMain = ytPlayer;
          spareBar = null; spareVideoId = null;
          ytPlayer.unMute();
          var seek = !closeEnough(bar, start, spareStart);
          if (seek) ytPlayer.seekTo(start, true);
          watchSwap(videoId, start);
          if (spareHeld) {
            ytPlayer.playVideo();
            // The player that just went quiet is free at once. Not waiting
            // for this track to sound first is what keeps a run of quick
            // "next" presses from outrunning the fetch every time.
            if (!seek) preloadNext();
          }
          // Otherwise it is still fetching, and it is now the player you
          // hear, so it starts by itself when it gets there. Both things
          // done above for a held one make that later, not sooner:
          // playVideo() into a load in progress, and a second player
          // beginning its own load beside it (the two share a thread),
          // each measured several hundred ms slower than leaving it be.
          // A seek is a fetch too, hence no preloadNext() beside one;
          // onYtState does it once this track is playing.
        } else {
          // Not preloaded yet. Never into a preloaded player that happens
          // to be the one you hear: that would throw away the video it
          // holds. Back to the main player instead.
          var pe = ytPool[videoId];
          logHow('cold load' + (pe ? ' (preload: ' + (pe.player ? pe.state : 'not near yet') + ')' : ''));
          if (PRELOAD_ALL && ytMain && ytPlayer !== ytMain) {
            silence(ytPlayer);
            ytPlayer = ytMain;
            try { ytPlayer.unMute(); } catch (err) {}
          }
          ytPlayer.loadVideoById(ytLoadArg(videoId, start));
        }
      } else {
        // A click on the bar of the track already playing (or paused).
        // Timed until it plays from the new point: onYtState when the seek
        // made it buffer, pollYt when it had that part already.
        logHow('jump within this track');
        activeBar = bar;
        var dur = ytPlayer.getDuration() || knownDuration(bar);
        if (dur > 0) {
          ytPlayer.seekTo(fraction * dur, true);
          if (pressLog) pressLog.seekTo = fraction * dur;
        }
        ytPlayer.playVideo();
      }
      stopPolling();
      pollTimer = setInterval(pollYt, 250);
      paint(bar, fraction, fmt(fraction * (ytPlayer.getDuration() || knownDuration(bar))),
            durLabel(bar), 'loading');
    });
  }

  function silence(player) {
    if (!player) return;
    try { player.pauseVideo(); player.mute(); } catch (err) {}
  }

  // Make a preloaded player the one you hear. It keeps its video when it
  // goes quiet again, so coming back to a track is as quick as the first
  // time.
  function playPooled(entry, bar, fraction) {
    if (ytPlayer !== entry.player) {
      silence(ytPlayer);
      ytPlayer = entry.player;
    }
    try { ytPlayer.unMute(); } catch (err) {}
    if (!entry.held) {
      // Still on its way. It is now the one you hear, so it starts by
      // itself when it gets there, and the poll loop seeks once it knows
      // the length -- same as a swap onto a spare that is still fetching.
      pendingSeekFraction = fraction > 0.01 ? fraction : null;
      watchSwap(entry.key, 0);
      return;
    }
    pendingSeekFraction = null;
    var dur = 0, cur = 0;
    try { dur = ytPlayer.getDuration() || 0; cur = ytPlayer.getCurrentTime() || 0; } catch (err) {}
    dur = dur || knownDuration(bar);
    var target = fraction > 0.01 && dur > 0 ? fraction * dur : 0;
    // Held a split second after 0:00 when it was preloaded, or wherever it
    // was left when last heard: only seek when that is noticeably off.
    if (Math.abs(cur - target) > 2) ytPlayer.seekTo(target, true);
    ytPlayer.playVideo();
    watchSwap(entry.key, Math.floor(target));
  }

  // ---- direct-audio backend (clone.nl, or any source with real MP3s) ----

  function pollAudio() {
    if (!activeBar) return;
    var dur = audioEl.duration || 0;
    var cur = audioEl.currentTime || 0;
    var effectiveDur = dur || knownDuration(activeBar);
    var frac = effectiveDur > 0 ? cur / effectiveDur : 0;
    var state = !audioEl.paused && !audioEl.ended ? 'playing'
               : (audioEl.readyState < 2 ? 'loading' : 'paused');
    paint(activeBar, frac, fmt(cur), dur > 0 ? fmt(dur) : durLabel(activeBar), state);
  }

  // Every <audio> gets these, preloaded ones included; each only acts while
  // its element is the one you hear.
  function wireAudio(el) {
    el.addEventListener('ended', function () {
      if (el === audioEl && activeEngine === 'audio' && activeBar) {
        var d = audioEl.duration || knownDuration(activeBar);
        paint(activeBar, 1, fmt(d), fmt(d), 'paused');
        stopPolling();
        step(1);  // roll on to the next track, top to bottom
      }
    });
    el.addEventListener('error', function () {
      if (el === audioEl && activeEngine === 'audio' && activeBar) {
        var r = row(activeBar);
        if (r) r.classList.add('errored');
        logWarn('MP3 could not be played (error ' + (el.error ? el.error.code : '?') + ')' +
                (activeBar === steppedTo ? ', skipping to the next' : ''));
        if (pressLog) pressLog.done = true;
        if (activeBar === steppedTo) step(1);  // same as a dead video
      }
    });
    // An MP3 row can be followed by a YouTube one; line that up as well.
    el.addEventListener('playing', function () {
      if (el === audioEl && activeEngine === 'audio') { logSound(el.currentTime); preloadNext(); }
    });
    // A jump within a clip that is already playing fires no 'playing'.
    el.addEventListener('seeked', function () {
      if (el === audioEl && !el.paused && pressLog && pressLog.seekTo !== undefined) {
        logSound(el.currentTime);
      }
    });
  }
  wireAudio(audioBase);

  function safePlay() {
    var p = audioEl.play();
    if (p && p.catch) p.catch(function () {});  // ignore benign AbortError on rapid re-clicks
  }

  function playAudioFrom(bar, fraction) {
    var src = bar.getAttribute('data-src');
    if (activeBar && activeBar !== bar) resetBar(activeBar);
    if (activeEngine !== 'audio' || activeSrc !== src) {
      activeEngine = 'audio'; activeSrc = src; activeVideoId = null; activeBar = bar;
      // A preloaded element has (some of) the file already: play that one
      // rather than start the same download over in audioBase.
      var pooled = audioPool[src] && audioPool[src].el;
      logHow(pooled ? 'MP3, preload ' + audioPool[src].state : 'MP3, not preloaded');
      var el = pooled || audioBase;
      if (audioEl !== el) { audioEl.pause(); audioEl = el; }
      if (!pooled) audioEl.src = src;
      if (pooled && audioEl.duration) {
        // Also rewinds a clip that was heard before and left halfway.
        audioEl.currentTime = fraction > 0.01 ? fraction * audioEl.duration : 0;
      } else if (fraction > 0.01) {
        var onMeta = function () {
          el.currentTime = fraction * (el.duration || 0);
          el.removeEventListener('loadedmetadata', onMeta);
        };
        el.addEventListener('loadedmetadata', onMeta);
      }
      safePlay();
    } else {
      logHow('jump within this MP3');
      activeBar = bar;
      if (audioEl.duration) {
        audioEl.currentTime = fraction * audioEl.duration;
        if (pressLog) pressLog.seekTo = audioEl.currentTime;
      }
      safePlay();
    }
    stopPolling();
    pollTimer = setInterval(pollAudio, 200);
    paint(bar, fraction, fmt(fraction * (audioEl.duration || knownDuration(bar))),
          durLabel(bar), 'loading');
  }

  // ---- preloading everything ----
  //
  // The spare above makes one press quick: the one most likely next. This
  // makes every press quick, by loading the whole page before it is asked
  // for. Each YouTube video gets a hidden, muted player of its own, which
  // starts the video and is held right there (the same "held" state the
  // spare reaches -- 190-390ms to sound instead of 520-1060ms); each MP3
  // gets an <audio> of its own that downloads it. Both go top to bottom, a
  // few at a time, and the counter at the top of the page shows how far.
  //
  // Every YouTube player is a whole embedded page, so they cannot all be
  // standing at once: 2026-10-29 had 3008 videos on one page, one player
  // each, and that brought the browser to its knees. There are at most
  // POOL_MAX players, and they go where a press is most likely to land
  // next -- the tracks after the one playing, then the rows on screen, then
  // further ahead. When that moves (a press, a scroll), a player holding a
  // track that is no longer near gets the new one: loading a video into a
  // standing player is cheap, building the player is what is slow. On a
  // day with no more videos than that, this is simply all of them, as
  // before. Further than that, the spare takes the row the mouse is aiming
  // at, so a press far down the page is still fetched ahead.
  //
  // ?pool=N sets the number of players by hand, ?parallel=N how many start
  // at once; ?ahead=0 or the browser's data saver turn all of it off, back
  // to one track ahead.
  //
  // YouTube players being set up at once. A phone keeps three. A computer
  // (mouse or trackpad) starts six: what a player mostly waits for is the
  // ad in front of its video (see YT_HOST), which costs no bandwidth, and
  // three at a time took ~35s to have the 24 nearest ready on 2026-11-22.
  var DESKTOP = !!(window.matchMedia && matchMedia('(hover: hover) and (pointer: fine)').matches);
  var parallelArg = /[?&]parallel=(\\d+)/.exec(location.search);
  var POOL_PARALLEL = parallelArg ? Math.max(1, parseInt(parallelArg[1], 10)) : (DESKTOP ? 6 : 3);
  var AUDIO_PARALLEL = 3;     // MP3s downloading at once
  // Stop holding a slot for one after this; it keeps loading and still
  // counts when it gets there. Short, because the slow ones are YouTube
  // holding a video back (up to ~20s), which costs no bandwidth: waiting
  // them out three at a time stalled the window behind them.
  var POOL_TIMEOUT = 5000;
  var PRESS_QUIET = 2000;     // after a press, start nothing new for this long
  var poolArg = /[?&]pool=(\\d+)/.exec(location.search);
  // Measured on that page in Chrome: each standing player is ~40MB.
  // Unbounded, Chrome grew by ~260MB a minute for as long as the tab was
  // open (3.2GB at five minutes and climbing); with 24 it stays flat at
  // ~1.9GB, against ~0.9GB for the page with no preloading at all.
  var POOL_MAX = poolArg ? Math.max(1, parseInt(poolArg[1], 10)) : 24;
  // Skimming a track every 5-10s (the console log of 2026-10-29) outran a
  // dozen; some videos need up to 20s before YouTube lets them start.
  var POOL_AHEAD = 18;        // tracks after the one playing, always first in line
  var POOL_VIEW = 5;          // then this many from the top of the screen down
  var ytPool = {}, audioPool = {};   // video id / MP3 url -> entry
  var ytPlayers = [];         // every pooled player built so far (<= POOL_MAX)
  var ytTargets = [];         // video ids the pool should hold right now, best first
  var audioQueue = [], audioEntries = [];
  var ytBusy = 0, audioBusy = 0, ytPoolStarted = false, ytRefused = false;
  var ytPoolWorked = false;   // a muted, preloaded player has started in this tab
  var ytWindowed = false;     // more videos on the page than POOL_MAX
  var everShown = !document.hidden, hiddenRefused = false;

  // ---- where you start a track ----
  //
  // The console log of 2026-10-29 had nearly every press somewhere along
  // the bar, 1:00-2:30 in, hardly any at 0:00. A player held at 0:00 then
  // has to fetch that part first: most of the 300-1200ms those presses
  // took. So the pool holds each video where you tend to start instead --
  // a little before it, because YouTube buffers ahead of where a player is
  // paused, not behind: a press anywhere in the next stretch plays from
  // what it already has. Learned from your last PRESS_HISTORY presses,
  // kept in this browser; mostly "next" (from 0:00) keeps it at 0:00.
  var PRESS_HISTORY = 20;
  var PRESS_KEY = 'digest.pressFractions';
  var pressFractions = [];
  try { pressFractions = JSON.parse(localStorage.getItem(PRESS_KEY) || '[]') || []; } catch (err) {}

  function rememberPress(fraction) {
    pressFractions.push(Math.round(fraction * 1000) / 1000);
    if (pressFractions.length > PRESS_HISTORY) pressFractions.shift();
    try { localStorage.setItem(PRESS_KEY, JSON.stringify(pressFractions)); } catch (err) {}
  }

  // The fraction of a track to hold preloaded videos at: the middle of
  // where you started, when at least 60% of recent presses were along the
  // bar; 0 otherwise. The middle rather than lower down, because a paused
  // player only buffers 10-22s ahead (measured on that page): held further
  // back, most presses landed past what it had.
  function holdFraction() {
    var along = pressFractions.filter(function (f) { return f > 0.05; });
    if (along.length < 3 || along.length < pressFractions.length * 0.6) return 0;
    along.sort(function (a, b) { return a - b; });
    return along[Math.floor((along.length - 1) / 2)];
  }

  // Seconds into this video to hold it at; 0 when its length is unknown.
  // A few seconds early, so a press just short of the usual point is
  // still inside what it buffered.
  function holdAt(entry) {
    var f = holdFraction();
    return f > 0 && entry.dur > 0 ? Math.max(0, Math.floor(f * entry.dur) - 3) : 0;
  }
  var allBars = [], recFirstBar = [], visibleRecs = {};
  var lastPressAt = 0, pumpTimer = null, scrollTimer = null, preloadLine = null;

  function markErrored(attr, value) {
    var bars = document.querySelectorAll('.bar[' + attr + ']');
    for (var i = 0; i < bars.length; i++) {
      if (bars[i].getAttribute(attr) !== value) continue;
      var r = row(bars[i]);
      if (r) r.classList.add('errored');
    }
  }

  // Each video / clip once however many rows share it. MP3s are cheap (an
  // <audio> each) and all go in line, top to bottom; YouTube videos only
  // get an entry here, and a player once they are near (see ytWanted).
  function collectPreload() {
    allBars = Array.prototype.slice.call(document.querySelectorAll('.bar'));
    var videos = 0;
    for (var i = 0; i < allBars.length; i++) {
      var yt = allBars[i].getAttribute('data-yt'), src = allBars[i].getAttribute('data-src');
      if (yt && !ytPool[yt]) {
        ytPool[yt] = { kind: 'yt', key: yt, state: 'queued', dur: knownDuration(allBars[i]) };
        videos++;
      } else if (!yt && src && !audioPool[src]) {
        audioPool[src] = { kind: 'audio', key: src, state: 'queued', bars: [] };
        audioQueue.push(audioPool[src]);
        audioEntries.push(audioPool[src]);
      }
      if (!yt && src) audioPool[src].bars.push(allBars[i]);
    }
    ytWindowed = videos > POOL_MAX;
    console.info('[digest] ' + videos + ' YouTube videos, ' + audioEntries.length + ' MP3s; ' +
      (ytWindowed ? 'preloading the ' + POOL_MAX + ' videos nearest to you' : 'preloading all of them') +
      ', ' + POOL_PARALLEL + ' at a time \\u00b7 ' + YT_HOST.replace('https://', ''));
    watchScreen();
  }

  // Which records are on screen, so the pool can follow a scroll. Records
  // rather than bars: far fewer to watch, and a record that is off screen
  // is not laid out at all (content-visibility in PLAYER_CSS).
  function watchScreen() {
    if (!ytWindowed || !window.IntersectionObserver) return;
    var recs = document.querySelectorAll('.rec');
    var recIndex = new Map();
    for (var i = 0; i < recs.length; i++) recIndex.set(recs[i], i);
    for (var b = 0; b < allBars.length; b++) {
      var rec = allBars[b].closest('.rec');
      var ri = rec ? recIndex.get(rec) : undefined;
      if (ri !== undefined && recFirstBar[ri] === undefined) recFirstBar[ri] = b;
    }
    var io = new IntersectionObserver(function (changes) {
      for (var c = 0; c < changes.length; c++) {
        var idx = recIndex.get(changes[c].target);
        if (changes[c].isIntersecting) visibleRecs[idx] = true; else delete visibleRecs[idx];
      }
      // Settle first: a flick down the page passes hundreds of rows that
      // nobody is going to press.
      clearTimeout(scrollTimer);
      scrollTimer = setTimeout(pumpPreload, 400);
    });
    for (var r = 0; r < recs.length; r++) io.observe(recs[r]);
  }

  // The first bar on screen, or 0 when that is not known.
  function firstBarOnScreen() {
    var top = -1;
    for (var k in visibleRecs) {
      var n = +k;
      if (top === -1 || n < top) top = n;
    }
    if (top === -1) return 0;
    for (var ri = top; ri < recFirstBar.length; ri++) {
      if (recFirstBar[ri] !== undefined) return recFirstBar[ri];
    }
    return 0;
  }

  // The videos the pool should hold, best first: the one playing and the
  // ones after it, the one before it (a "previous" press), the rows on
  // screen, then on down the page from whichever of those comes first.
  function ytWanted() {
    var out = [], have = {};
    function take(from, dir, count) {
      for (var i = from; count > 0 && out.length < POOL_MAX && i >= 0 && i < allBars.length; i += dir) {
        var yt = allBars[i].getAttribute('data-yt');
        if (!yt || have[yt]) continue;
        if (skipped(allBars[i])) continue;
        have[yt] = true; out.push(yt); count--;
      }
    }
    var active = activeBar ? allBars.indexOf(activeBar) : -1;
    var screen = ytWindowed ? firstBarOnScreen() : 0;
    if (active !== -1) {
      take(active, 1, POOL_AHEAD);
      take(active - 1, -1, 1);
    }
    take(screen, 1, POOL_VIEW);
    take(active !== -1 ? Math.min(active, screen) : screen, 1, POOL_MAX);
    return out;
  }

  function pumpPreload() {
    clearTimeout(pumpTimer); pumpTimer = null;
    // A tab opened in the background may not start video, so wait for it
    // to be shown once. After that, carry on while it is in the background:
    // listening top to bottom in another tab is exactly when the pool must
    // keep moving, or every track after the first dozen loads cold.
    if (!PRELOAD_ALL || (document.hidden && (!everShown || hiddenRefused))) return;
    // A press gets the connection to itself: a load starting beside it was
    // measured to make it several hundred ms slower (see the swap above).
    var quiet = PRESS_QUIET - (Date.now() - lastPressAt);
    if (quiet > 0) { pumpTimer = setTimeout(pumpPreload, quiet); return; }
    ytTargets = ytWanted();
    if (ytPoolStarted && !ytRefused) {
      var wanted = {};
      for (var w = 0; w < ytTargets.length; w++) wanted[ytTargets[w]] = true;
      for (var t = 0; t < ytTargets.length && ytBusy < POOL_PARALLEL; t++) {
        var entry = ytPool[ytTargets[t]];
        if (entry.state !== 'queued' || entry.busy) continue;
        if (!entry.player && ytPlayers.length >= POOL_MAX && !reclaimPlayer(entry, wanted)) break;
        startYtPreload(entry);
      }
    }
    for (var q = 0; q < audioQueue.length && audioBusy < AUDIO_PARALLEL; ) {
      if (audioShown(audioQueue[q])) startAudioPreload(audioQueue.splice(q, 1)[0]);
      else q++;
    }
    paintPreload();
  }

  // An MP3 that a shown record plays. One that only filtered-out records
  // have waits in line instead, so a filtered page spends no data on clips
  // nobody can press -- and moves up again when the filter lets it back.
  function audioShown(entry) {
    for (var i = 0; i < entry.bars.length; i++) {
      if (!filteredOut(entry.bars[i])) return true;
    }
    return !entry.bars.length;
  }

  // Hand a player that holds a track nobody is near any more to `entry`.
  // Never the one you hear, and never one still setting up.
  function reclaimPlayer(entry, wanted) {
    for (var i = 0; i < ytPlayers.length; i++) {
      var p = ytPlayers[i], old = p.__pool;
      if (p === ytPlayer || !old || old.busy || !old.up || wanted[old.key]) continue;
      silence(p);
      old.player = null; old.up = false; old.held = false; old.state = 'queued';
      entry.player = p; entry.up = true; entry.held = false;
      p.__pool = entry;
      return true;
    }
    return false;
  }

  function startYtPreload(entry) {
    ytBusy++; entry.busy = true; entry.state = 'loading'; entry.startedAt = Date.now();
    entry.at = holdAt(entry);  // decided now, so playPooled knows where it is held
    entry.timer = setTimeout(function () { poolRelease(entry); }, POOL_TIMEOUT);
    if (entry.player) {
      // A standing player: back from being blocked in a hidden tab, or
      // handed over by reclaimPlayer.
      if (entry.up) {
        try {
          entry.player.mute();
          entry.player.loadVideoById(ytLoadArg(entry.key, entry.at));
        } catch (err) { poolSettle(entry, 'failed'); }
      }
      return;
    }
    var wrap = document.createElement('div');
    wrap.style.cssText = 'position:fixed;left:-9999px;top:260px;width:200px;height:113px;';
    wrap.innerHTML = '<div></div>';
    document.body.appendChild(wrap);
    var player = buildYt(wrap.firstChild, function () {
      // By whichever entry holds it now: it may have changed hands while
      // it was being built.
      var owner = player.__pool;
      if (!owner) return;
      owner.up = true;
      try {
        player.mute();
        player.loadVideoById(ytLoadArg(owner.key, owner.at));
      } catch (err) { poolSettle(owner, 'failed'); }
    });
    entry.player = player;
    player.__pool = entry;
    ytPlayers.push(player);
  }

  function startAudioPreload(entry) {
    audioBusy++; entry.busy = true; entry.state = 'loading';
    entry.timer = setTimeout(function () { poolRelease(entry); }, POOL_TIMEOUT);
    var el = new Audio();
    el.preload = 'auto';
    wireAudio(el);
    // canplaythrough: the browser reckons it can play to the end without
    // stopping to buffer, which is the whole point.
    el.addEventListener('canplaythrough', function () { poolSettle(entry, 'loaded'); });
    el.addEventListener('error', function () {
      // 4 is what a missing file (404) turns into; a network blip is not
      // a reason to grey the row out.
      if (el.error && el.error.code === 4) markErrored('data-src', entry.key);
      poolSettle(entry, 'failed');
    });
    entry.el = el;
    el.src = entry.key;
  }

  // Frees the slot, without saying how it went: one that timed out keeps
  // loading, and still counts if it gets there.
  function poolRelease(entry) {
    if (!entry.busy) return;
    entry.busy = false;
    clearTimeout(entry.timer);
    if (entry.kind === 'yt') ytBusy--; else audioBusy--;
    pumpPreload();
  }

  function poolSettle(entry, state) {
    if (entry.state !== 'loaded') entry.state = state;
    poolRelease(entry);
    paintPreload();
  }

  // A tab opened in the background may not start anything, muted or not.
  // Those go back in line, first, for when the tab is shown.
  function poolBlocked(entry) {
    if (entry.state === 'loaded') return;
    if (!document.hidden) {
      // Shown, and still refused. Once another muted player has started
      // in this tab, the browser evidently allows it, and this is YouTube
      // refusing this one video: seen right after the wait for its ad, 2
      // of 30 fresh tracks in Chrome with uBlock Origin Lite (2026-11-22).
      // That track loads the ordinary way when pressed and the rest keep
      // preloading; this used to switch preloading off for the whole
      // visit. Before any has started, this browser lets no page start
      // video by itself, muted or not, and building the rest would only
      // cost memory.
      if (ytPoolWorked) {
        console.info('[digest] YouTube would not preload video ' + entry.key +
                     '; it loads when pressed');
      } else {
        ytRefused = true;
      }
      poolSettle(entry, 'failed');
      return;
    }
    // Back in line, and nothing more until the tab is shown again.
    if (!hiddenRefused) console.info('[digest] browser paused preloading in this background tab');
    hiddenRefused = true;
    entry.state = 'queued';
    poolRelease(entry);
  }

  // Only a player whose video is loaded or loading: one whose embed is
  // still being built would be slower than loading into the main player.
  function poolPlayerFor(videoId) {
    var entry = ytPool[videoId];
    return entry && entry.player && entry.up && entry.state !== 'failed' &&
      entry.state !== 'queued' ? entry : null;
  }

  // Counted over what is wanted right now: on a windowed page that is the
  // tracks near you, so the pill fills up again after a jump down the page.
  function paintPreload() {
    if (!preloadEl) return;
    var entries = audioEntries.filter(audioShown);
    for (var t = 0; t < ytTargets.length; t++) entries.push(ytPool[ytTargets[t]]);
    var total = entries.length, loaded = 0, failed = 0, waiting = 0;
    for (var i = 0; i < total; i++) {
      var st = entries[i].state;
      if (st === 'loaded') loaded++;
      else if (st === 'failed') failed++;
      else if (st === 'queued' && !(entries[i].kind === 'yt' && ytRefused)) waiting++;
    }
    if (!total) return;
    var pct = Math.floor(loaded * 100 / total);
    var finished = !waiting && !ytBusy && !audioBusy;
    var label = ytWindowed
      ? (finished ? 'Ready ' : 'Preloading ') + loaded + '/' + total + ' nearby'
      : (finished ? 'Preloaded ' : 'Preloading ') + pct + '%' +
        (pct < 100 ? ' \\u00b7 ' + loaded + '/' + total : '');
    preloadEl.hidden = false;
    preloadEl.classList.toggle('done', finished);
    preloadEl.querySelector('.plabel').textContent = label;
    preloadEl.querySelector('.pfill').style.width = pct + '%';
    preloadEl.title = loaded + ' of ' + total + ' tracks ready to play' +
      (ytWindowed ? ' (the ones after what is playing and on screen; ' +
        'this moves along as you listen and scroll)' : '') +
      (failed ? ', ' + failed + ' could not be loaded' : '') +
      (ytRefused ? '. This browser does not allow preloading video.' : '');
    // A thin line along the top of the window, so the progress stays in
    // sight further down the page. Gone once there is nothing left to do.
    if (!preloadLine) {
      preloadLine = document.createElement('div');
      preloadLine.id = 'preloadline';
      document.body.appendChild(preloadLine);
    }
    preloadLine.style.width = pct + '%';
    preloadLine.hidden = finished;
  }

  // ---- track navigation: walk the page top to bottom ----

  // The first playable bar after (delta 1) or before (-1) `bar`, counted
  // from where `bar` sits on the page even when it has just been greyed
  // out itself. Looking it up among the playable ones only, as this used
  // to, lost a dead track's place and "next" went back to the top.
  // null at the ends: stop there, don't wrap. Read from the page on each
  // call, so a row marked .errored mid-session (a dead YouTube video or a
  // 404 preview) is skipped from then on, and so is a record the filter
  // at the top of the page hides (see skipped()).
  function neighbour(bar, delta) {
    var all = document.querySelectorAll('.bar');
    var idx = bar ? Array.prototype.indexOf.call(all, bar) : -1;
    var i = idx === -1 ? (delta > 0 ? 0 : all.length - 1) : idx + delta;
    for (; i >= 0 && i < all.length; i += delta) {
      if (!skipped(all[i])) return all[i];
    }
    return null;
  }

  function step(delta) {
    var target = neighbour(activeBar, delta);
    if (!target) return;
    playFrom(target, 0, true);
    if (target.scrollIntoView) {
      target.scrollIntoView({ block: 'center', behavior: 'smooth' });
    }
    try { target.focus({ preventScroll: true }); } catch (err) { target.focus(); }
  }

  // ---- floating transport ----

  // The generated digest pages ship this markup in their HTML; likes.html
  // does not, and building it here rather than hand-copying it there keeps
  // the transport defined in exactly one place. Both call sites end up with
  // the same controls, and adding a third page costs nothing.
  function ensureChrome() {
    if (!document.body) return;
    if (!document.getElementById('yt-audio-host')) {
      var host = document.createElement('div');
      host.style.cssText =
        'position:fixed;left:-9999px;top:0;width:200px;height:113px;';
      host.innerHTML = '<div id="yt-audio-host"></div>';
      document.body.appendChild(host);
    }
    if (!document.getElementById('nowbar')) {
      var nb = document.createElement('div');
      nb.id = 'nowbar';
      nb.innerHTML =
        '<div class="nbseek" role="slider" aria-valuemin="0" aria-valuemax="100" ' +
        'aria-valuenow="0" aria-label="Seek in current track">' +
        '<div class="nbtrack"><div class="nbfill"></div></div></div>' +
        '<div class="nbrow"><div class="nbctrls">' +
        '<button type="button" data-step="-1" title="Previous track (p)" ' +
        'aria-label="Previous track">' + ICON_PREV + '</button>' +
        '<button type="button" data-toggle="1" title="Play / pause (space)" ' +
        'aria-label="Play or pause">' + ICON_PAUSE + '</button>' +
        '<button type="button" data-step="1" title="Next track (n)" ' +
        'aria-label="Next track">' + ICON_NEXT + '</button>' +
        '</div><span class="nowtitle"></span>' +
        '<span class="nbtime"></span></div>';
      document.body.appendChild(nb);
    }
  }

  ensureChrome();
  var nowbar = document.getElementById('nowbar');
  var nowtitle = nowbar ? nowbar.querySelector('.nowtitle') : null;

  function updateNowBar(bar) {
    if (!nowbar) return;
    if (!bar) { nowbar.classList.remove('show'); return; }
    nowbar.classList.add('show');
    if (nowtitle) {
      var li = bar.closest ? bar.closest('li.track') : null;
      var name = li ? li.querySelector('.tname') : null;
      nowtitle.textContent = name ? name.textContent : (bar.getAttribute('aria-label') || '');
    }
  }

  if (nowbar) {
    nowbar.addEventListener('click', function (ev) {
      var btn = ev.target.closest ? ev.target.closest('button') : null;
      if (btn) {
        ev.preventDefault();
        if (btn.getAttribute('data-toggle')) {
          if (activeBar) togglePlayPause(activeBar);
        } else {
          step(parseInt(btn.getAttribute('data-step'), 10) || 1);
        }
        return;
      }
      // Seeking from the bottom bar acts on whatever is currently playing,
      // so you can scrub without scrolling back to that record's row.
      var seek = ev.target.closest ? ev.target.closest('.nbseek') : null;
      if (seek && activeBar) {
        ev.preventDefault();
        playFrom(activeBar, fractionFromEvent(seek, ev));
      }
    });
  }

  // ---- unified dispatch: only one backend plays at a time ----

  // viaStep: reached by next/previous or auto-advance rather than picked
  // by hand. A track like that which turns out to be dead is skipped; one
  // you picked yourself just greys out.
  // Said whenever a track is started or picked up again: FILTER_JS stops
  // listening for BPMs then, since that needs the tab's sound to itself.
  function announcePlay() {
    try { document.dispatchEvent(new CustomEvent('digest:play')); } catch (err) {}
  }

  function playFrom(bar, fraction, viaStep) {
    announcePlay();
    lastPressAt = Date.now();
    // Where a track was started, not a jump within the one playing.
    if (bar !== activeBar) rememberPress(fraction);
    steppedTo = viaStep ? bar : null;
    var li = bar.closest ? bar.closest('li.track') : null;
    var tn = li ? li.querySelector('.tname') : null;
    pressLog = { t: performance.now(), how: '?', fromBar: fraction > 0.01,
                 name: tn ? tn.textContent : (bar.getAttribute('aria-label') || '') };
    var isAudio = !!bar.getAttribute('data-src');
    if (isAudio) {
      if (activeEngine === 'yt' && ytPlayer) { try { ytPlayer.pauseVideo(); } catch (err) {} }
      playAudioFrom(bar, fraction);
    } else {
      if (activeEngine === 'audio') { audioEl.pause(); }
      playYtFrom(bar, fraction);
    }
    updateNowBar(bar);
    // Moves the pool along to the tracks after this one, once the press
    // has had the connection to itself.
    pumpPreload();
  }

  function togglePlayPause(bar) {
    var isAudio = !!bar.getAttribute('data-src');
    var isActiveTrack = isAudio
      ? (activeEngine === 'audio' && activeSrc === bar.getAttribute('data-src'))
      : (activeEngine === 'yt' && activeVideoId === bar.getAttribute('data-yt'));
    if (!isActiveTrack) { playFrom(bar, 0); return; }
    swapPending = false;  // a pause this soon after a swap is the listener's, not a failure
    if (isAudio) {
      if (audioEl.paused) { announcePlay(); safePlay(); } else { audioEl.pause(); }
    } else if (ytPlayer) {
      var state = ytPlayer.getPlayerState();
      if (state === 1) { ytPlayer.pauseVideo(); } else { announcePlay(); ytPlayer.playVideo(); }
    }
  }

  function fractionFromEvent(bar, ev) {
    var rect = bar.getBoundingClientRect();
    var x = (ev.clientX !== undefined && ev.clientX !== 0) ? ev.clientX
          : (ev.changedTouches && ev.changedTouches[0] ? ev.changedTouches[0].clientX : rect.left);
    return Math.min(1, Math.max(0, (x - rect.left) / rect.width));
  }

  document.addEventListener('click', function (ev) {
    var btn = ev.target.closest ? ev.target.closest('button.ppbtn') : null;
    if (btn) {
      ev.preventDefault();
      var pbar = row(btn).querySelector('.bar');
      if (pbar) togglePlayPause(pbar);
      return;
    }
    if (ev.target.closest && ev.target.closest('a.ytlink')) return; // let it navigate
    var bar = ev.target.closest ? ev.target.closest('.bar') : null;
    if (bar) {
      ev.preventDefault();
      playFrom(bar, fractionFromEvent(bar, ev));
    }
  });

  // Start fetching before the press lands. A mouse comes to rest on a
  // control a few hundred ms before its button goes down, and the button
  // is down for another ~100ms before the click. Neither moment plays
  // anything -- that still takes the click.
  //
  // Mouse only. A finger gives no hover, and its pointerdown is also how
  // every scroll starts: fetching on that would spend mobile data on rows
  // that were only being flicked past.

  // The bar a play button or a bar belongs to; null anywhere else.
  function barUnder(target) {
    var el = target && target.closest ? target.closest('button.ppbtn, .bar') : null;
    var r = el ? row(el) : null;
    return r ? r.querySelector('.bar') : null;
  }

  function preloadAt(bar, target, x, lastMoment) {
    var onBar = target.closest('.bar');
    preload(bar, onBar ? fractionFromEvent(bar, { clientX: x }) : 0, lastMoment);
  }

  document.addEventListener('pointerdown', function (ev) {
    if (ev.pointerType !== 'mouse' || ev.button) return;
    var bar = barUnder(ev.target);
    if (!bar) return;
    clearTimeout(hoverTimer);
    preloadAt(bar, ev.target, ev.clientX, true);
  });

  document.addEventListener('pointermove', function (ev) {
    if (ev.pointerType !== 'mouse') return;
    clearTimeout(hoverTimer);
    var bar = barUnder(ev.target), target = ev.target, x = ev.clientX, now = Date.now();
    if (bar !== hoverBar) { hoverBar = bar; hoverEnterAt = now; }
    hoverAt = now;
    if (!bar) {
      // Off the controls again: hand the spare back to whatever plays
      // next, in case a row the pointer paused on borrowed it.
      hoverTimer = setTimeout(preloadNext, 1500);
      return;
    }
    // A row the spare does not have yet: fetch once the pointer has been
    // on its control for 100ms, still moving or not. That is long enough
    // to tell aiming at it from passing over it, and every ms waited
    // beyond that comes straight off the head start. Never within half a
    // second of the last one, though, so a slow sweep down the list cannot
    // turn into a burst of requests. A row it does have, from a different
    // point on the bar: only once the pointer has stopped there.
    var wait = spareBar === bar ? 150
      : Math.max(100 - (now - hoverEnterAt), 500 - (now - hoverFetchAt), 0);
    hoverTimer = setTimeout(function () {
      if (spareBar !== bar) hoverFetchAt = Date.now();
      preloadAt(bar, target, x, false);
    }, wait);
  });

  document.addEventListener('keydown', function (ev) {
    if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
    var t = ev.target;
    if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable)) return;

    // Next / previous work from anywhere on the page, so you can skip
    // through without first clicking a row to focus it. Deliberately NOT
    // bound to bare Up/Down arrows at this level -- those still need to
    // scroll the page normally.
    var k = ev.key.toLowerCase();
    if (k === 'n' || k === 'j' || ev.key === 'MediaTrackNext') {
      ev.preventDefault(); step(1); return;
    }
    if (k === 'p' || k === 'k' || ev.key === 'MediaTrackPrevious') {
      ev.preventDefault(); step(-1); return;
    }

    var el = document.activeElement;
    if (!el || !el.classList || !el.classList.contains('bar')) return;
    if (ev.key === ' ' || ev.key === 'Enter') {
      ev.preventDefault();
      togglePlayPause(el);
    } else if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
      // Only once a bar has focus, where arrow keys clearly belong to the
      // player rather than to scrolling the page.
      ev.preventDefault();
      step(ev.key === 'ArrowDown' ? 1 : -1);
    } else if (ev.key === 'ArrowRight' || ev.key === 'ArrowLeft') {
      ev.preventDefault();
      if (activeBar !== el) return;
      var delta = ev.key === 'ArrowRight' ? 5 : -5;
      if (activeEngine === 'audio') {
        audioEl.currentTime = Math.min(audioEl.duration || 1e9, Math.max(0, audioEl.currentTime + delta));
      } else if (activeEngine === 'yt' && ytPlayer) {
        var dur = ytPlayer.getDuration() || knownDuration(el);
        var cur = ytPlayer.getCurrentTime() || 0;
        ytPlayer.seekTo(Math.min(dur, Math.max(0, cur + delta)), true);
      }
    }
  });

  // Exported so likes.html can build identical track rows from the data
  // stored in likes.json. One definition of the markup, several pages --
  // a second hand-written copy over there would drift the moment either
  // the structure or the icons change. The click/keyboard handlers above
  // are delegated on document, so rows added later still work.
  window.DigestPlayer = {
    // Stop the track that plays, if any (FILTER_JS, before it listens for BPMs).
    pause: function () {
      swapPending = false;
      if (activeEngine === 'audio') { audioEl.pause(); }
      else if (activeEngine === 'yt' && ytPlayer) { try { ytPlayer.pauseVideo(); } catch (err) {} }
    },
    trackRowHtml: function (t) {
      var esc = function (s) {
        return String(s == null ? '' : s)
          .replace(/&/g, '&amp;').replace(/</g, '&lt;')
          .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
      };
      var title = String(t.title || 'Listen');
      var shown = title.length > 70 ? title.slice(0, 69).replace(/\\s+$/, '') + '\\u2026' : title;
      var dur = parseInt(t.dur, 10) || 0;
      var ytAttr = t.yt ? ' data-yt="' + esc(t.yt) + '"' : '';
      var srcAttr = t.src ? ' data-src="' + esc(t.src) + '"' : '';
      var link = t.yt
        ? '<a class="ytlink" href="https://www.youtube.com/watch?v=' + esc(t.yt) +
          '" target="_blank" rel="noopener noreferrer" title="Watch on YouTube" ' +
          'aria-label="Watch on YouTube">\\u2197</a>'
        : '';
      return '<li class="track"><div class="trow">' +
        '<button class="ppbtn" aria-label="Play ' + esc(shown) + '">' + ICON_PLAY + '</button>' +
        '<div class="bar" tabindex="0" role="slider" aria-valuemin="0" ' +
        'aria-valuemax="100" aria-valuenow="0" aria-label="' + esc(title) + '"' +
        ytAttr + srcAttr + ' data-dur="' + dur + '">' +
        '<div class="track"><div class="fill"></div></div></div>' +
        '<span class="time">0:00 / ' + (dur ? fmt(dur) : '--:--') + '</span>' +
        link + '</div><div class="tname">' + esc(shown) + '</div></li>';
    }
  };

  // The rows are all in the page by now (this script sits at the end of
  // it). MP3s can start straight away; YouTube waits for the main player.
  if (PRELOAD_ALL) {
    collectPreload();
    paintPreload();  // 0% from the start, even in a tab that waits until shown
    pumpPreload();
  }

  // The filter at the top of the page (FILTER_JS) changed which records
  // show: move the pool, the MP3 queue and the spare on to what can be
  // pressed now. Its first pass runs before this script, so the pool
  // starts out right without this.
  document.addEventListener('digest:filter', function () {
    if (PRELOAD_ALL) pumpPreload();
    preloadNext();
  });

  // Three cases, in order: the API is already loaded (its ready callback
  // fired before this script existed, so nothing will call ours -- warm up
  // directly); the page's <head> has the request in flight (leave it, our
  // onYouTubeIframeAPIReady above will fire); or nobody asked for it yet.
  if (window.YT && window.YT.Player) {
    ytApiReady = true;
    prewarm();
  } else if (!document.querySelector('script[src*="youtube.com/iframe_api"]')) {
    var tag = document.createElement('script');
    tag.src = 'https://www.youtube.com/iframe_api';
    document.head.appendChild(tag);
  }
})();
"""

# The filter at the top of a digest page: price, release year, and genres
# combined with AND / OR / NOT. It only sorts the records already on the
# page -- nothing is fetched -- and reads what each record shows:
#
#   price  the .price badge: "12.50 EUR" (Discogs, deejay.de), "€12.50"
#          (Yoyaku), "price on request" (clone.nl, which has no price)
#   year   data-year on the .rec (pages since this filter existed); on older
#          pages the last " - " part of a Discogs record's fine print, which
#          fineprint_text() puts there
#   genres the .tags line, ", "-joined by every source. Discogs and Yoyaku
#          put real genres/styles there; clone.nl and deejay.de the filter
#          words that matched their blurb.
#
# So changing how render_player_page prints those means checking FILTER_JS.
#
# Genres work in rules. A rule matches "any of", "all of" or "none of" its
# genres; the rules then combine with AND (all must hold) or OR (one is
# enough). That covers what a filter here is realistically asked to do:
# (Deep House OR Minimal) AND NOT (Tech House), or (House AND Disco) OR
# (Minimal AND Deep House).
#
# What you set is kept in localStorage, so the same filter applies to every
# day's page in that browser, with an on/off switch so it can be put aside
# without being lost. FILTER_EARLY_JS runs in <head> and keeps the records
# out of sight until FILTER_JS has sorted them, rather than showing all of
# them for a moment on a page with a filter set.
#
# Records the filter hides carry .dg-out; PLAYER_JS's skipped() passes them
# by for next / previous, rolling on and preloading, and the filter fires
# "digest:filter" after each change so the player moves its preloading on.
# FILTER_JS sits before the player script for the same reason: the player
# sees the first pass when it starts, instead of preloading tracks that are
# about to be hidden.
FILTER_CSS = """
html.dgf-wait .wrap > .rec, html.dgf-wait .wrap > h2 { display: none; }
html.dgf-wait .dgf::before {
  content: "Applying your filter\\2026"; color: #6f6f78; font-size: 13px;
}
.wrap > .dg-out { display: none !important; }
/* min-height keeps the records from jumping down when the bar fills in. */
.dgf { margin: -14px 0 22px; min-height: 33px; font-size: 13px; }
.dgf button { font-family: inherit; }
.dgf-bar { display: flex; align-items: center; gap: 8px; }
.dgf-toggle {
  flex: none; display: inline-flex; align-items: center; gap: 6px; cursor: pointer;
  background: transparent; color: #b4b4bb; font-size: 13px;
  border: 1px solid #26262b; border-radius: 6px; padding: 6px 10px 6px 11px;
}
.dgf-toggle:hover, .dgf-toggle[aria-expanded="true"] { color: #e8e8ea; border-color: #3a3a44; }
.dgf-toggle[aria-expanded="true"] { background: #16161a; }
.dgf-toggle svg { display: block; }
.dgf-toggle .dgf-chev { transition: transform .15s; }
.dgf-toggle[aria-expanded="true"] .dgf-chev { transform: rotate(180deg); }
.dgf-n {
  background: #6ea8ff; color: #0e0e10; border-radius: 9px; padding: 0 6px;
  font-size: 11px; font-weight: 700; line-height: 17px;
}
.dgf-n[hidden] { display: none; }
.dgf-summary {
  flex: 1 1 0; min-width: 0; color: #8a8a92;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.dgf-summary.off { text-decoration: line-through; color: #5f5f68; }
.dgf-count { flex: none; color: #8a8a92; font-variant-numeric: tabular-nums; }
.dgf-count b { color: #e8e8ea; }
.dgf-onoff {
  flex: none; cursor: pointer; font-size: 12px; font-weight: 600;
  border-radius: 12px; padding: 3px 10px; border: 1px solid #2f4f7a;
  background: #1b2a40; color: #cfe2ff;
}
.dgf-onoff[aria-pressed="false"] { background: transparent; border-color: #3a3a44; color: #8a8a92; }
.dgf-onoff[hidden] { display: none; }
.dgf-panel {
  margin-top: 10px; padding: 14px; border: 1px solid #26262b;
  border-radius: 8px; background: #121215;
}
.dgf-panel[hidden] { display: none; }
.dgf-sec + .dgf-sec { margin-top: 16px; padding-top: 14px; border-top: 1px solid #1c1c21; }
.dgf-sec h3 {
  margin: 0 0 9px; font-size: 12px; font-weight: 600; color: #8a8a92;
  text-transform: uppercase; letter-spacing: .08em;
}
.dgf-range { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; color: #8a8a92; }
.dgf-range label { display: inline-flex; align-items: center; gap: 5px; }
/* 16px: anything smaller makes iOS zoom the page in on focus. */
.dgf input[type="number"], .dgf input[type="search"] {
  background: #0e0e10; color: #e8e8ea; border: 1px solid #2c2c33; border-radius: 6px;
  padding: 5px 8px; font-family: inherit; font-size: 16px; width: 88px;
}
.dgf input[type="search"] { width: 100%; max-width: 320px; margin-top: 12px; }
.dgf input:focus { outline: none; border-color: #6ea8ff; }
.dgf-chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 9px; }
.dgf-chip, .dgf-tag {
  cursor: pointer; font-size: 12.5px; line-height: 1.3; border-radius: 14px;
  padding: 4px 10px; border: 1px solid transparent; background: #202027; color: #b4b4bb;
}
.dgf-chip:hover, .dgf-tag:hover { border-color: #3a3a44; color: #e8e8ea; }
.dgf-chip[aria-pressed="true"] { background: #1b2a40; color: #cfe2ff; border-color: #2f4f7a; }
.dgf-chip .c { color: #6f6f78; margin-left: 5px; font-variant-numeric: tabular-nums; }
.dgf-chip[aria-pressed="true"] .c { color: #8fb3e6; }
.dgf-palette.none .dgf-chip[aria-pressed="true"] { background: #2b1414; color: #f0b0b0; border-color: #6a2a2a; }
.dgf-check { display: flex; align-items: center; gap: 7px; margin-top: 9px; color: #9a9aa2; cursor: pointer; }
.dgf-check[hidden] { display: none; }
.dgf-check input { margin: 0; accent-color: #6ea8ff; }
.dgf-check .c { color: #6f6f78; }
.dgf-hint { color: #6f6f78; font-size: 12.5px; margin: 0; }
.dgf-rule {
  border: 1px solid #26262b; border-radius: 8px; padding: 8px 10px; cursor: pointer;
}
.dgf-rule.on { border-color: #2f4f7a; background: #131b26; cursor: default; }
.dgf-rulehead { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.dgf-seg { display: inline-flex; border: 1px solid #2c2c33; border-radius: 6px; overflow: hidden; }
.dgf-seg button {
  background: transparent; color: #9a9aa2; border: 0; cursor: pointer;
  padding: 4px 9px; font-size: 12.5px;
}
.dgf-seg button + button { border-left: 1px solid #2c2c33; }
.dgf-seg button:hover { color: #e8e8ea; }
.dgf-seg button[aria-pressed="true"] { background: #2c2c33; color: #e8e8ea; }
.dgf-rulecount { color: #6f6f78; font-size: 12px; flex: 1 1 auto; }
.dgf-x {
  background: transparent; border: 0; color: #6f6f78; cursor: pointer;
  font-size: 17px; line-height: 1; padding: 2px 4px; border-radius: 5px;
}
.dgf-x:hover { color: #e8e8ea; background: #202027; }
.dgf-ruletags { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
.dgf-tag { background: #1b2a40; color: #cfe2ff; }
.dgf-rule.none .dgf-tag { background: #2b1414; color: #f0b0b0; }
.dgf-tag span { opacity: .6; margin-left: 3px; }
.dgf-joiner {
  text-align: center; color: #e0af52; font-size: 11px; font-weight: 700;
  letter-spacing: .1em; margin: 5px 0;
}
.dgf-ruleactions { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; margin-top: 10px; }
.dgf-link {
  background: transparent; border: 0; padding: 0; cursor: pointer;
  color: #6ea8ff; font-size: 13px;
}
.dgf-link:hover { text-decoration: underline; }
.dgf-join { display: inline-flex; align-items: center; gap: 7px; color: #8a8a92; }
.dgf-join[hidden] { display: none; }
.dgf-formula { margin-top: 10px; color: #9a9aa2; font-size: 12.5px; line-height: 1.6; }
.dgf-formula b { color: #e0af52; font-weight: 700; }
.dgf-formula i { color: #e8e8ea; font-style: normal; }
.dgf-more[hidden] { display: none; }
.dgf-more { margin-top: 9px; }
.dgf-foot {
  display: flex; align-items: center; gap: 12px; flex-wrap: wrap;
  margin-top: 16px; padding-top: 12px; border-top: 1px solid #1c1c21;
}
.dgf-reset {
  cursor: pointer; font-size: 13px; color: #d4d4d8; background: #202027;
  border: 1px solid #2c2c33; border-radius: 6px; padding: 5px 11px;
}
.dgf-reset:hover { border-color: #3a3a44; color: #fff; }
.dgf-note { color: #5f5f68; font-size: 12px; }
.dgf-empty { color: #9a9aa2; margin: 14px 0 0; }
.dgf-empty[hidden] { display: none; }
/* "My labels": the one-tap switch in the bar, and per record the reason it
   is in (where you have the label from, or how it is related to yours). */
.dgf-mine {
  flex: none; display: inline-flex; align-items: center; gap: 6px; cursor: pointer;
  background: transparent; color: #b4b4bb; font-size: 13px;
  border: 1px solid #26262b; border-radius: 6px; padding: 6px 10px;
}
.dgf-mine:hover { color: #e8e8ea; border-color: #3a3a44; }
.dgf-mine[aria-pressed="true"] { background: #15261b; color: #bfe8c9; border-color: #2f6a43; }
.dgf-mine[hidden] { display: none; }
.dgf-mynote { margin-top: 9px; }
/* Hidden gems: gold, like the tag it puts on a record. */
.dgf-gem {
  flex: none; display: inline-flex; align-items: center; gap: 6px; cursor: pointer;
  background: transparent; color: #b4b4bb; font-size: 13px;
  border: 1px solid #26262b; border-radius: 6px; padding: 6px 10px;
}
.dgf-gem:hover { color: #e8e8ea; border-color: #3a3a44; }
.dgf-gem[aria-pressed="true"] { background: #2a2410; color: #f0d68a; border-color: #6b5a22; }
.dgf-gemrows {
  display: flex; flex-wrap: wrap; align-items: center; gap: 8px 10px;
  margin-top: 10px; color: #8a8a92;
}
.dgf-gemrows label { display: inline-flex; align-items: center; gap: 6px; }
.dgf .dgf-gemrows input[type="number"] { width: 72px; }
.dgf-gemnote { margin-top: 9px; }
/* Not interested: the bin by the heart (FILTER_JS puts it there), a record
   thrown out but shown again to restore it, and the note with Undo. */
.dg-acts { white-space: nowrap; }
button.trashbtn {
  display: inline-flex; align-items: center; vertical-align: middle;
  background: transparent; border: 0; cursor: pointer; font-family: inherit;
  color: #55555e; padding: 0 0 0 9px; line-height: 1;
}
button.trashbtn:hover { color: #e8e8ea; }
button.trashbtn:disabled { opacity: .5; cursor: default; }
button.trashbtn.restore { color: #6ea8ff; font-size: 12px; }
button.trashbtn.restore:hover { text-decoration: underline; }
.wrap > .rec.dg-trashed { opacity: .42; }
.wrap > .rec.dg-trashed:hover, .wrap > .rec.dg-trashed:focus-within { opacity: .85; }
.dgf-trashlink { font-size: inherit; color: #8a8a92; }
.dgf-trashlink[aria-pressed="true"] { color: #6ea8ff; }
.dg-toast {
  position: fixed; left: 50%; bottom: 16px; z-index: 70; max-width: min(560px, calc(100vw - 24px));
  transform: translate(-50%, 12px); opacity: 0; pointer-events: none;
  transition: opacity .18s, transform .18s;
  display: flex; align-items: center; gap: 14px; padding: 10px 12px 10px 14px;
  background: #1d1d23; border: 1px solid #33333b; border-radius: 8px;
  box-shadow: 0 6px 24px rgba(0,0,0,.5); color: #c9c9cf; font-size: 13px;
}
.dg-toast.show { opacity: 1; transform: translate(-50%, 0); pointer-events: auto; }
.dg-toast .t { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.dg-toast button {
  flex: none; background: transparent; border: 0; padding: 2px 4px; cursor: pointer;
  color: #6ea8ff; font: inherit; font-weight: 600;
}
/* No BPM yet: a button that measures it from the video itself, in this tab
   (FILTER_JS, "the BPM, measured in this tab"). Pulses while it is heard. */
button.dg-bpm { font-family: inherit; margin: 0; }
.dg-bpm.ask { cursor: pointer; color: #6e6e78; background: transparent; border-style: dashed; }
.dg-bpm.ask:hover, .dg-bpm.ask:focus-visible { color: #cfe2ff; border-color: #2f4f7a; outline: none; }
.dg-bpm.ask.tried { color: #55555e; }
.dg-bpm.ask.ear {
  color: #cfe2ff; border: 1px solid #2f4f7a; animation: dg-ear 1.1s ease-in-out infinite;
}
@keyframes dg-ear { 50% { opacity: .45; } }
/* How the measuring goes, with Stop: like the toast, but it stays. */
.dg-earbar {
  position: fixed; left: 50%; bottom: 16px; z-index: 69; max-width: min(620px, calc(100vw - 24px));
  transform: translate(-50%, 12px); opacity: 0; pointer-events: none;
  transition: opacity .18s, transform .18s;
  display: flex; align-items: center; gap: 12px; padding: 10px 10px 10px 14px;
  background: #16202e; border: 1px solid #2f4f7a; border-radius: 8px;
  box-shadow: 0 6px 24px rgba(0,0,0,.5); color: #cfe2ff; font-size: 13px;
}
.dg-earbar.show { opacity: 1; transform: translate(-50%, 0); pointer-events: auto; }
.dg-earbar .t { min-width: 0; line-height: 1.4; }
.dg-earbar button {
  flex: none; background: transparent; border: 0; padding: 2px 4px; cursor: pointer;
  color: #6ea8ff; font: inherit; font-weight: 600;
}
/* Haves & wants: two ranges, each with its name in front. */
.dgf-countrow { display: flex; align-items: center; gap: 10px; }
.dgf-countrow + .dgf-chips { margin-top: 7px; }
.dgf-chips + .dgf-countrow { margin-top: 12px; }
.dgf-countname { flex: none; width: 48px; color: #9a9aa2; }
.dgf-countnote { margin-top: 9px; }
/* inline-flex: only the tags themselves open the explanation, not the empty
   width beside them. */
.dg-why {
  display: inline-flex; flex-wrap: wrap; align-items: center; gap: 5px; max-width: 100%;
  margin: 0 0 7px; cursor: help; border-radius: 10px; outline: none;
}
.dg-why:focus-visible { box-shadow: 0 0 0 2px #3a6ea5; }
.dg-why[hidden] { display: none; }
.dg-tip {
  position: absolute; z-index: 60; box-sizing: border-box; max-width: 380px;
  background: #18181d; color: #cfcfd6; border: 1px solid #2e2e36; border-radius: 8px;
  padding: 10px 12px; font-size: 12.5px; line-height: 1.45;
  box-shadow: 0 10px 28px rgba(0, 0, 0, .5);
}
.dg-tip[hidden] { display: none; }
.dg-tip p { margin: 0; }
.dg-tip p + p { margin-top: 5px; }
.dg-tip b { color: #ececf0; font-weight: 600; }
.dg-tip .h { color: #ececf0; }
.dg-tip .m { color: #85858e; font-size: 11.5px; }
.dg-why span {
  font-size: 11.5px; line-height: 1.35; border-radius: 10px; padding: 2px 8px;
  background: #15261b; color: #bfe8c9;
}
.dg-why .lb { background: transparent; color: #8a8a92; padding: 2px 2px 2px 0; }
.dg-why .r { background: #1b2a40; color: #cfe2ff; }
.dg-why .f { background: #261d38; color: #d9c8ff; }
.dg-why .g { background: #2a2410; color: #f0d68a; }
.dg-tip .gm { color: #f0d68a; }
/* A track's tempo, in its row beside the time (bpm/<day>.json, see bpmLoaded).
   Blue when a BPM range is set and it is in it: the track that matched. */
.dg-bpm {
  flex: none; font-size: 10.5px; line-height: 16px; font-variant-numeric: tabular-nums;
  color: #a9a9b2; background: #19191e; border: 1px solid #26262c; border-radius: 8px;
  padding: 0 6px; white-space: nowrap; cursor: help;
}
.dg-bpm.shaky { color: #7c7c85; border-style: dashed; }
.dg-bpm.in { color: #cfe2ff; background: #1b2a40; border-color: #2f4f7a; }
.trow.errored .dg-bpm { opacity: .45; }
@media (max-width: 520px) {
  .dg-bpm { font-size: 10px; padding: 0 4px; }
  .dgf-summary { font-size: 12px; }
  .dgf-panel { padding: 12px 11px; }
  /* Three buttons fill a phone's width: what is set, and the count, go on
     a second line (the ::after is the line break). */
  .dgf { min-height: 62px; }
  .dgf-bar { flex-wrap: wrap; row-gap: 0; }
  .dgf-bar::after { content: ""; order: 1; flex-basis: 100%; height: 0; }
  .dgf-summary, .dgf-count, .dgf-onoff { order: 2; margin-top: 8px; }
}
"""

# In <head>, before the records are parsed: with a filter set, hide them
# until FILTER_JS has sorted them (it takes the class off as soon as it
# ran, however that went). The timeout is only for a page where it never
# runs at all.
FILTER_EARLY_JS = """
(function () {
  try {
    var s = JSON.parse(localStorage.getItem('digest.filter.v1') || 'null');
    // Records you threw out (FILTER_JS's trash) stay out of sight too.
    var trash = parseInt(localStorage.getItem('digest.trash.n') || '0', 10) > 0;
    if (!(s && s.live) && !trash) return;
    var root = document.documentElement;
    root.classList.add('dgf-wait');
    setTimeout(function () { root.classList.remove('dgf-wait'); }, 8000);
  } catch (err) {}
})();
"""

FILTER_JS = r"""
(function () {
  var KEY = 'digest.filter.v1';
  var root = document.documentElement;
  var wrap = document.querySelector('.wrap');

  function norm(s) { return String(s || '').toLowerCase().replace(/\s+/g, ' ').trim(); }

  function esc(s) {
    return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  function money(v) { return '€' + (v % 1 ? v.toFixed(2) : String(v)); }

  // ---- my labels ----
  //
  // labels.json (built on the owner's pc by labeldb/, see labeldb/README.md)
  // lists the labels from their Spotify house playlists, SoundCloud likes and
  // hearts here ("c"), their parent labels and sublabels ("f") and labels that
  // share artists with them on Discogs ("r"). Names are matched on a key that
  // labeldb.common.label_key computes the same way: no accents, punctuation,
  // Discogs "(2)", or trailing "Records"/"Music". Keep the two in step.
  var GENERIC = { records: 1, record: 1, recordings: 1, recording: 1, rec: 1, recs: 1,
                  music: 1, musique: 1, label: 1, ltd: 1, limited: 1, inc: 1, llc: 1,
                  bv: 1, gmbh: 1, uk: 1, us: 1, digital: 1, vinyl: 1 };
  var DISAMBIG = /\s*\(\d+\)\s*$/;

  // labeldb.common.norm_name, as words.
  function nameWords(s) {
    s = String(s || '').replace(DISAMBIG, '').trim();
    if (s.normalize) {
      s = s.normalize('NFKD').replace(/[\u0300-\u036f\u1ab0-\u1aff\u1dc0-\u1dff\u20d0-\u20ff\ufe20-\ufe2f]/g, '');
    }
    s = s.toLowerCase().replace(/&/g, ' and ').replace(/['\u2019]/g, '');
    return s.replace(/[^a-z0-9]+/g, ' ').trim().split(' ');
  }

  function nameKey(s) {
    var w = nameWords(s);
    while (w.length > 1 && GENERIC[w[w.length - 1]]) w.pop();
    if (w.length > 1 && w[0] === 'the') w.shift();
    return w.join(' ');
  }

  // Not a label at all: a white label, a self-release.
  var NOISE = /^(not on label|white label|unknown|unknown label|no label|none|self released|n a)$/;

  // null: still loading; false: not available; otherwise the parsed file.
  var LAB = null;
  var PRIO = { c: 0, f: 1, r: 2 };

  // A file at the site's root as seen from this page (archive pages are a
  // folder down), and where the Likes link says the site is, should they differ.
  function siteUrls(path) {
    var own = (/\/archive\//.test(location.pathname) ? '../' : '') + path;
    var likes = document.querySelector('.topnav a[href*="likes.html"]');
    var site = likes && likes.href ? likes.href.replace(/likes\.html.*$/, path) : '';
    return site && site !== new URL(own, location.href).href ? [own, site] : [own];
  }

  // The first of urls that answers with JSON ok() accepts; else false.
  function fetchJson(urls, ok, done) {
    (function next(i) {
      if (i >= urls.length || !window.fetch) { done(false); return; }
      fetch(urls[i], { cache: 'no-cache' }).then(function (res) {
        return res.ok ? res.json() : null;
      }).then(function (data) {
        if (data && ok(data)) done(data); else next(i + 1);
      }).catch(function () { next(i + 1); });
    })(0);
  }

  function loadLabels(done) {
    fetchJson(siteUrls('labels.json'), function (d) { return d.keys && d.labels; }, done);
  }

  // The record's label as the page wrote it: data-label on pages since this
  // existed, else the first part of the fine print ("Label - catno - year"),
  // unless that is all there is and it looks like a catalogue number (a shop
  // that gives no label). Yoyaku lists several labels with commas; the whole
  // line is tried too, for a label with a comma in its name.
  function readLabels(el) {
    var raw = el.getAttribute('data-label');
    if (raw == null) {
      var fp = el.querySelector('.fineprint');
      var first = fp && fp.firstChild;
      if (!first || first.nodeType !== 3) return [];
      var parts = first.nodeValue.replace(/[\s·]+$/, '').split(' - ');
      raw = parts[0].trim();
      if (parts.length === 1 && /\d/.test(raw) && !/\s/.test(raw)) return [];
    }
    raw = raw.trim();
    if (!raw) return [];
    var out = [raw];
    raw.split(/,\s+/).forEach(function (s) {
      s = s.trim();
      if (s && out.indexOf(s) === -1) out.push(s);
    });
    return out;
  }

  function sameText(a, b) { return String(a).trim().toLowerCase() === String(b).trim().toLowerCase(); }

  // Does this entry stand for the label the page names? An entry's exact
  // Discogs name is its "d", or its "n" when that is the same; "al" holds the
  // other names your own sources gave it; "x" marks one known by name only.
  // - A Discogs record names its label exactly: the entry has to be that very
  //   label (or carry that name from your sources), not a namesake such as
  //   "Release Records (15)" for "Release Records".
  // - Other shops give only the name. One of your own labels is trusted; a
  //   family or related label that several Discogs labels are named after
  //   ("am") is left out, since there is no telling which one it is.
  // - A key of one word left after dropping "Records", "Label", "UK" and the
  //   like ("black" from "Black Label Recs") needs the whole names to agree.
  function fits(entry, name, key, discogs) {
    var exact = entry.x ? null : entry.d || entry.n, al = entry.al || [], i;
    if (discogs && exact) {
      if (sameText(name, exact)) return true;
      for (i = 0; i < al.length; i++) if (sameText(name, al[i])) return true;
      return false;
    }
    if (entry.t === 'c' && !entry.x) return true;
    if (entry.am) return false;
    if (key.indexOf(' ') !== -1) return true;
    var full = nameWords(name).join(' ');
    if (nameWords(entry.n).join(' ') === full) return true;
    for (i = 0; i < al.length; i++) if (nameWords(al[i]).join(' ') === full) return true;
    return false;
  }

  // The best entry for a record: own labels before family before related.
  // A key can stand for several labels: they come best kind first.
  function findMine(names, discogs) {
    var best = null;
    for (var i = 0; i < names.length; i++) {
      if (NOISE.test(nameWords(names[i]).join(' '))) continue;
      var key = nameKey(names[i]), v = LAB.keys[key];
      var list = v == null ? [] : typeof v === 'number' ? [v] : v;
      for (var j = 0; j < list.length; j++) {
        var entry = LAB.labels[list[j]];
        if (!entry || !fits(entry, names[i], key, discogs)) continue;
        if (!best || PRIO[entry.t] < PRIO[best.entry.t]) best = { entry: entry, name: names[i] };
        break;
      }
    }
    return best;
  }

  function plural(v, one, many) { return v + ' ' + (v === 1 ? one : many); }

  // One row of small tags: the label, then where it comes from. Hovering the
  // row (or tapping it) opens the longer story, whyLong() below.
  function whyHtml(m) {
    var e = m.entry;
    function tag(cls, text) {
      return '<span' + (cls ? ' class="' + cls + '"' : '') + '>' + esc(text) + '</span>';
    }
    var out = tag('lb', e.n);
    if (e.t === 'c') {
      if (e.sp) out += tag('', 'Spotify ' + e.sp);
      if (e.sc) out += tag('', 'SoundCloud ' + e.sc);
      if (e.h) out += tag('', '♥ ' + e.h);
    } else if (e.t === 'f') {
      out += tag('f', (e.rel === 'sub' ? 'Sublabel of ' : 'Parent of ') + e.of);
    } else {
      out += tag('r', plural(e.a, 'artist', 'artists') + ' shared with ' + e.via);
    }
    // Shown by apply() while the record is a hidden gem (see isGem).
    return out + '<span class="g" hidden>◆ gem</span>';
  }

  // The own label an explanation names ("8 artists shared with Fresh Meat"):
  // of the labels under that key, the one of yours with that very name.
  function ownNamed(name) {
    var v = LAB.keys[nameKey(name)], list = v == null ? [] : typeof v === 'number' ? [v] : v;
    var first = null;
    for (var i = 0; i < list.length; i++) {
      var x = LAB.labels[list[i]];
      if (!x || x.t !== 'c') continue;
      if (sameText(x.n, name) || (x.d && sameText(x.d, name))) return x;
      first = first || x;
    }
    return first;
  }

  // The longer story behind a record's tags: which of your things put the
  // label in, for family and related labels how they connect to yours, and
  // how known the record and its label are.
  function whyLong(rec) {
    var m = rec.mine, e = m.entry, out = [];
    function p(html, cls) { out.push('<p' + (cls ? ' class="' + cls + '"' : '') + '>' + html + '</p>'); }
    function b(s) { return '<b>' + esc(s) + '</b>'; }
    function list(names) {
      names = names.map(esc);
      return names.length > 1 ? names.slice(0, -1).join(', ') + ' and ' + names[names.length - 1] : names[0];
    }
    function sources(x) {
      var s = [];
      if (x.sp) s.push(plural(x.sp, 'Spotify track', 'Spotify tracks'));
      if (x.sc) s.push(plural(x.sc, 'SoundCloud like', 'SoundCloud likes'));
      if (x.h) s.push(plural(x.h, 'heart', 'hearts') + ' here');
      return s.join(', ');
    }
    // "X is one of your labels: 26 Spotify tracks, 1 SoundCloud like."
    function yours(name) {
      var x = ownNamed(name);
      return x && sources(x) ? b(name) + ' is one of your labels: ' + sources(x) + '.' : '';
    }
    function itself(x) {
      return x.nr ? 'The label itself: ' + plural(x.nr, 'release', 'releases') + ' on Discogs, ' +
        Math.min(100, x.hd) + '% of them house or disco.' : '';
    }
    if (e.t === 'c') {
      p(b(e.n) + ' is one of your labels.', 'h');
      if (e.sp) {
        p('<b>Spotify</b>: ' + plural(e.sp, 'track', 'tracks') + ' on this label' +
          (e.pl ? ', in ' + e.pl + ' of your house playlists' : '') + '.');
      }
      if (e.sc) {
        var how = [], scm = e.scm || {};
        if (scm.acc) how.push(scm.acc + ' posted by the label’s own account');
        if (scm.rel) how.push(scm.rel + ' matched to its release on Discogs');
        if (scm.fld) how.push(scm.fld + ' with the label named on the track');
        p('<b>SoundCloud</b>: ' + plural(e.sc, 'like', 'likes') + (how.length ? ' (' + how.join(', ') + ')' : '') + '.');
      }
      if (e.h) p('<b>Here</b>: you gave a heart to ' + plural(e.h, 'record', 'records') + ' on this label.');
      if (e.y && e.y[0]) {
        p('First added ' + e.y[0] + (e.y[1] && e.y[1] !== e.y[0] ? ', most recently ' + e.y[1] : '') + '.', 'm');
      }
      if (e.x) p('Matched on the name alone: Discogs has more than one label called this.', 'm');
    } else if (e.t === 'f') {
      p(b(e.n) + ' is family of one of your labels.', 'h');
      p('Discogs lists it as ' + (e.rel === 'sub' ? 'a sublabel of ' : 'the parent label of ') + b(e.of) + '.');
      var y = yours(e.of);
      if (y) p(y);
    } else {
      p(b(e.n) + ' is related to your labels.', 'h');
      if (e.a === 1 && e.ex && e.ex.length) {
        p(b(e.ex[0]) + ' has released on both this label and ' + b(e.via) + '.');
      } else {
        p(plural(e.a, 'artist has', 'artists have') + ' released on both this label and ' + b(e.via) +
          (e.ex && e.ex.length ? ', among them ' + list(e.ex) : '') + '.');
      }
      var y2 = yours(e.via);
      if (y2) p(y2);
      if (e.s > e.a) p('In all, ' + e.s + ' of its artists also released on your labels.');
    }
    if (itself(e)) p(itself(e), 'm');
    var gem = gemStory(rec);
    if (gem) p(gem[0], gem[1]);
    if (m.name && m.name !== e.n && m.name !== e.d) {
      p('On this record the label reads “' + esc(m.name) + '”.', 'm');
    }
    return out.join('');
  }

  // How known the record is: its Discogs counts, and whether that (with the
  // size of its label) makes it a hidden gem.
  function gemStory(rec) {
    var counted = rec.have != null || rec.want != null;
    var counts = counted ? plural(rec.have || 0, 'person has', 'people have') + ' it on Discogs and ' +
      plural(rec.want || 0, 'wants', 'want') + ' it' : '';
    if (!isGem(rec)) return counted ? [counts.charAt(0).toUpperCase() + counts.slice(1) + '.', 'm'] : null;
    // The label's size is told just above, by itself().
    return ['<b class="gm">◆ Hidden gem</b>: ' + (counted ? 'only ' + counts
      : (labelSize(rec) ? 'a small label' : 'a label little is known about') +
        ', and this shop gives no Discogs counts') + '.', ''];
  }

  // ---- the longer story, on hover (mouse), focus (keyboard) or tap ----

  var tip = null, tipRow = null, tipPinned = false;

  function tipShow(row, pin) {
    var rec = recs[+row.getAttribute('data-i')];
    if (!rec || !rec.mine) return;
    if (!tip) {
      tip = document.createElement('div');
      tip.className = 'dg-tip';
      tip.id = 'dg-tip';
      tip.setAttribute('role', 'tooltip');
      document.body.appendChild(tip);
    }
    if (tipRow && tipRow !== row) tipRow.removeAttribute('aria-describedby');
    tip.innerHTML = whyLong(rec);
    tip.hidden = false;
    tipRow = row;
    tipPinned = !!pin;
    row.setAttribute('aria-describedby', 'dg-tip');
    // Under the tags, kept inside the window on a narrow phone.
    var view = document.documentElement.clientWidth, r = row.getBoundingClientRect();
    var w = Math.min(380, view - 16);
    tip.style.maxWidth = w + 'px';
    tip.style.left = (Math.max(8, Math.min(r.left, view - w - 8)) + window.pageXOffset) + 'px';
    tip.style.top = (r.bottom + 6 + window.pageYOffset) + 'px';
  }

  function tipHide() {
    if (tip) tip.hidden = true;
    if (tipRow) tipRow.removeAttribute('aria-describedby');
    tipRow = null;
    tipPinned = false;
  }

  function wireTips() {
    function rowOf(t) { return t && t.closest ? t.closest('.dg-why') : null; }
    document.addEventListener('pointerover', function (ev) {
      if (ev.pointerType !== 'mouse' || tipPinned) return;
      var row = rowOf(ev.target);
      if (row && row !== tipRow) tipShow(row, false);
    });
    document.addEventListener('pointerout', function (ev) {
      if (ev.pointerType !== 'mouse' || tipPinned || !tipRow) return;
      if (ev.relatedTarget && tipRow.contains(ev.relatedTarget)) return;
      if (rowOf(ev.target) === tipRow) tipHide();
    });
    // A tap (or click) keeps it open until the next tap, anywhere.
    document.addEventListener('click', function (ev) {
      var row = rowOf(ev.target);
      if (row) {
        if (row === tipRow && tipPinned) tipHide(); else tipShow(row, true);
      } else if (tipRow && !(tip && tip.contains(ev.target))) {
        tipHide();
      }
    });
    document.addEventListener('focusin', function (ev) {
      var row = rowOf(ev.target);
      if (row === ev.target && row !== tipRow) tipShow(row, false);
    });
    document.addEventListener('focusout', function (ev) {
      if (ev.target === tipRow && !tipPinned) tipHide();
    });
    document.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape') { tipHide(); return; }
      var row = rowOf(ev.target);
      if (row === ev.target && (ev.key === 'Enter' || ev.key === ' ')) {
        ev.preventDefault();
        if (tipPinned && row === tipRow) tipHide(); else tipShow(row, true);
      }
    });
    // Only a change of width moves things: on a phone the height changes all
    // the time while scrolling (the address bar folds away).
    var lastW = document.documentElement.clientWidth;
    window.addEventListener('resize', function () {
      var w = document.documentElement.clientWidth;
      if (w !== lastW) { lastW = w; tipHide(); }
    });
  }

  function mineAllowed(rec) {
    return !!rec.mine && (state.mine === 'related' || rec.mine.entry.t === 'c');
  }

  function labelsLoaded(data) {
    LAB = data || false;
    if (LAB) {
      recs.forEach(function (rec, i) {
        rec.mine = rec.labels.length ? findMine(rec.labels, rec.discogs) : null;
        if (!rec.mine) return;
        var why = document.createElement('div');
        why.className = 'dg-why';
        why.hidden = true;
        why.tabIndex = 0;
        why.setAttribute('role', 'button');
        why.setAttribute('data-i', String(i));
        why.innerHTML = whyHtml(rec.mine);
        var body = rec.el.querySelector('.body') || rec.el;
        body.insertBefore(why, body.firstChild);
        rec.why = why;
        rec.gemTag = why.querySelector('.g');
      });
      wireTips();
    }
    apply();
    if (!waiting()) root.classList.remove('dgf-wait');
  }

  // ---- tempo ----
  //
  // bpm/<day>.json, made in the daily run by track_bpm.py, has the tempo of
  // this page's tracks: measured from the shop's own clip, or (YouTube's
  // sound being out of the script's reach) from the 30-second preview Deezer
  // has of the same track. Keyed by YouTube id or clip URL:
  // [bpm, confidence, "s" (shop clip) or "d" (Deezer), "Artist – Title" (Deezer's)].
  // A YouTube track neither has can be measured from the video itself, in
  // this tab (see "the BPM, measured in this tab"): bpm_heard.json, for all
  // days, [bpm, confidence, "h", "YYYY-MM-DD"]. That one wins: it is the
  // track itself, where the day's file may have a stand-in.
  var BPM = null;          // null: loading; false: none for this page
  var HEARD = null;        // null: loading; else { bpm: {}, miss: {} }
  var SHAKY = 8;           // confidence below this: marked ≈
  var MONTHS = { jan: '01', feb: '02', mar: '03', apr: '04', may: '05', jun: '06',
                 jul: '07', aug: '08', sep: '09', oct: '10', nov: '11', dec: '12' };
  var bpmBands = [], bpmRange = null, unknownBpm = 0, tracksAll = 0, tracksBpm = 0;
  var tracksAsk = 0;       // YouTube tracks without a BPM, not yet tried here
  var askTags = {};        // video id -> its "BPM?" buttons

  // The page's day: from its address in archive/, else from its title
  // ("Record digest — 20 Dec 2026"), which the copy at the site's root has too.
  function pageDay() {
    var m = /\/archive\/(\d{4}-\d{2}-\d{2})\.html/.exec(location.pathname);
    if (m) return m[1];
    m = /(\d{1,2}) ([A-Za-z]{3}) (\d{4})\s*$/.exec(document.title);
    var mm = m && MONTHS[m[2].toLowerCase()];
    return mm ? m[3] + '-' + mm + '-' + (m[1].length < 2 ? '0' : '') + m[1] : null;
  }

  function loadBpm(done) {
    var day = pageDay();
    if (!day) { done(false); return; }
    fetchJson(siteUrls('bpm/' + day + '.json'), function (d) { return d.bpm; }, done);
  }

  function niceDate(s) {
    var m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s || '');
    var mon = 'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split(' ');
    return m ? parseInt(m[3], 10) + ' ' + mon[parseInt(m[2], 10) - 1] + ' ' + m[1] : String(s || '');
  }

  function bpmTitle(v) {
    var text = v[0].toFixed(1) + ' BPM, measured from ' + (v[2] === 's'
      ? 'the shop’s own clip of this track.'
      : v[2] === 'h'
        ? 'the video itself, played in a browser' + (v[3] ? ' on ' + niceDate(v[3]) : '') + '.'
        : 'Deezer’s 30-second preview of “' + (v[3] || 'the same track') + '”.');
    return v[1] < SHAKY ? text + ' The beat is hard to make out here, so it may be off ' +
      '(or half or double).' : text;
  }

  function bpmLoaded(data) {
    BPM = data || false;
    bpmShow();
  }

  function bpmIn() { return BPM !== null && HEARD !== null; }

  // Both files in: the pills, the filter's bands and counts. Again after
  // every BPM measured here.
  function bpmShow() {
    if (!bpmIn()) return;
    paintBpm();
    apply();
    if (!waiting()) root.classList.remove('dgf-wait');
  }

  function paintBpm() {
    var day = BPM && BPM.bpm || {}, heard = HEARD.bpm, missed = HEARD.miss;
    var bands = {}, lo = null, hi = null, hear = canHear();
    unknownBpm = 0; tracksAll = 0; tracksBpm = 0; tracksAsk = 0; askTags = {};
    recs.forEach(function (rec) {
      rec.bpmTags.forEach(function (x) { if (x.el.parentNode) x.el.parentNode.removeChild(x.el); });
      rec.askTags.forEach(function (el) { if (el.parentNode) el.parentNode.removeChild(el); });
      rec.bpms = []; rec.bpmTags = []; rec.askTags = [];
      var bars = rec.el.querySelectorAll('.bar[data-yt], .bar[data-src]'), seen = {};
      for (var i = 0; i < bars.length; i++) {
        tracksAll++;
        var yt = bars[i].getAttribute('data-yt'), key = yt || bars[i].getAttribute('data-src');
        var v = heard[key] || day[key], row = bars[i].parentNode, tag;
        if (v && v[0] > 0) {
          tracksBpm++;
          var b = Math.round(v[0]);
          rec.bpms.push(b);
          lo = lo == null ? b : Math.min(lo, b);
          hi = hi == null ? b : Math.max(hi, b);
          var band = Math.floor(b / 5) * 5;
          if (!seen[band]) { seen[band] = 1; bands[band] = (bands[band] || 0) + 1; }
          tag = document.createElement('span');
          tag.className = 'dg-bpm' + (v[1] < SHAKY ? ' shaky' : '');
          tag.textContent = (v[1] < SHAKY ? '≈' : '') + b + ' BPM';
          tag.title = bpmTitle(v);
          row.insertBefore(tag, row.querySelector('.time'));
          rec.bpmTags.push({ el: tag, b: b });
          continue;
        }
        // A video that won't play outside YouTube can't be measured here.
        var miss = yt && missed[yt];
        if (!yt || (miss && miss[1] === 'play')) continue;
        if (!miss) tracksAsk++;
        if (!hear) continue;
        tag = document.createElement('button');
        tag.type = 'button';
        tag.className = 'dg-bpm ask' + (miss ? ' tried' : '');
        tag.setAttribute('data-hear', yt);
        tag.textContent = miss ? 'no beat' : 'BPM?';
        tag.title = miss
          ? 'Measured in a browser' + (miss[0] ? ' on ' + niceDate(miss[0]) : '') + ': no clear ' +
            'beat (a beatless piece, or a loose one). Click to listen again, further into it.'
          : 'No BPM yet: there was no clip of this track to measure. Click to measure it from ' +
            'the video itself, here in this tab: Chrome asks to share the tab, and the page then ' +
            'plays the tracks without a BPM, silently, a few seconds each.';
        row.insertBefore(tag, row.querySelector('.time'));
        rec.askTags.push(tag);
        (askTags[yt] = askTags[yt] || []).push(tag);
      }
      if (!rec.bpms.length) unknownBpm++;
    });
    bpmBands = Object.keys(bands).map(Number).sort(function (a, b) { return a - b; })
      .map(function (d) { return { d: d, n: bands[d] }; });
    bpmRange = lo == null ? null : { lo: lo, hi: hi };
    var boxes = mount.querySelectorAll('[data-f^="bpm."][type="number"]');
    for (var j = 0; j < boxes.length; j++) {
      boxes[j].placeholder = bpmRange ? String(j ? bpmRange.hi : bpmRange.lo) : '';
    }
    earMark();
  }

  // A record with a track in the range; without a measured track, as
  // "unknown" says. With no BPM at all on this page there is nothing to go
  // on, so everything passes; while it loads, nothing does (the page waits).
  function bpmOk(rec) {
    if (!bpmIn()) return false;
    if (!tracksBpm) return true;
    if (!rec.bpms.length) return state.bpm.unknown;
    for (var i = 0; i < rec.bpms.length; i++) if (inRange(state.bpm, rec.bpms[i])) return true;
    return false;
  }

  function bpmWaiting() { return isLive() && rangeSet(state.bpm) && !bpmIn(); }

  // ---- not interested: the trash ----
  //
  // The bin by each record's heart throws it out: it goes from this page, from
  // every other day's page, and the daily run leaves it out of the mail and
  // the page from then on (drop_trashed in the Python). trash.json in docs/
  // holds them, written through likes.js with the same GitHub token as the
  // likes. A record counts as the same one when it shares any of these keys
  // with one in the trash, so another shop's copy goes as well:
  //   u: the listing's own address
  //   r: the Discogs release
  //   t: artist and title, without the format ("(12", EP)", "(12inch)", "(excl)")
  //   a: catalogue number and artist
  // A repress is the same music, so the artist and title take it along too.
  // record_keys() in the Python computes exactly these: change both or neither.
  var TRASH = null;       // null: loading; then url -> entry, {} when there is none
  var showTrash = false;  // the trashed records shown again, to restore one
  var TRASH_LOCAL = 'digest.trash.local';
  // How long a change made here outlasts the site's copy of trash.json:
  // GitHub Pages takes a minute or two to publish it, and caches it ten.
  var TRASH_GRACE = 20 * 60 * 1000;

  var ENTITY = /&(#x[0-9a-fA-F]+|#\d+|amp|quot|apos|lt|gt|nbsp);/g;
  var ENTITIES = { amp: '&', quot: '"', apos: "'", lt: '<', gt: '>', nbsp: ' ' };
  function unent(s) {
    return String(s == null ? '' : s).replace(ENTITY, function (m, name) {
      if (name.charAt(0) !== '#') return ENTITIES[name];
      return String.fromCodePoint(name.charAt(1) === 'x' ? parseInt(name.slice(2), 16)
                                                         : parseInt(name.slice(1), 10));
    });
  }
  function fold(s) {
    return unent(s).normalize('NFKD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
  }
  function words(s) { return fold(s).match(/[a-z0-9]+/g) || []; }
  function setOf(list) { var o = {}; list.forEach(function (w) { o[w] = 1; }); return o; }

  var FORMAT_WORDS = setOf(('inch lp ep cd cdr dvd vinyl single maxi promo comp re rp rm ' +
    'tp wl w lbl sil sti ora etch spe enh car mp mixed quad ltd excl exclusive reissue ' +
    'repress remastered remaster album mini rpm whi white label unofficial mono stereo dlx ' +
    'num smplr sampler test pressing cass file mp3 wav flac gat box set edition limited ' +
    'coloured colored clear marbled splatter gatefold gram heavyweight double triple pack ' +
    'picture pic etched sided hand stamped numbered copy copies only and s x lps eps cds ' +
    'prot club shape acetate lathe flexi red blue green yellow pink orange purple black gold ' +
    'silver grey gray transparent translucent').split(' '));
  var FORMAT_TOKEN = /^(\d+|\d+x|\d+x\d+|\d+x?(lp|cd|ep|inch)s?|\d+g|\d+rpm)$/;
  var TRAILING_BRACKET = /\s*[(\[]([^()\[\]]*)[)\]]\s*$/;
  var CONNECTORS = setOf('and feat ft featuring vs versus x presents pres the with meets'.split(' '));
  var VARIOUS = setOf(['various', 'various artists', 'va', 'v a', 'artists various']);
  var UNKNOWN_ARTISTS = setOf(['', 'unknown', 'unknown artist', 'anonymous', 'no artist']);
  var GENERIC_TITLES = setOf(['', 'untitled', 'unknown', 's t', 'st', 'ep', 'lp', 'remixes',
    'the remixes', 'sampler', 'various', 'tba', 'tbc', 'no title', 'unknown title']);

  function isFormat(inner) {
    var w = words(inner.replace(/"/g, ' inch '));
    return w.length > 0 && w.every(function (x) { return FORMAT_WORDS[x] || FORMAT_TOKEN.test(x); });
  }

  // "Artist - Title (12", EP)" -> the two keys, '' for one too vague to go on.
  function artistKey(artist) {
    var w = words(unent(artist).replace(/\s*\(\d+\)/g, '').replace(/\*/g, ' '));
    var all = w.join(' ');
    if (VARIOUS[all]) return 'various';
    if (UNKNOWN_ARTISTS[all]) return '';
    var keep = setOf(w.filter(function (x) { return !CONNECTORS[x]; }));
    return Object.keys(keep).sort().join(' ');
  }
  function titleKey(title) {
    for (var m = TRAILING_BRACKET.exec(title); m && isFormat(m[1]); m = TRAILING_BRACKET.exec(title)) {
      title = title.slice(0, m.index);
    }
    var w = words(title);
    if (w.length > 1 && w[w.length - 1] === 'ep') w.pop();
    var all = w.join(' ');
    return GENERIC_TITLES[all] ? '' : all;
  }
  function catnoKey(catno) {
    var key = words(unent(catno).trim().split(/,\s+/)[0]).join('');
    return key && key !== 'none' && /\d/.test(key) ? key : '';
  }

  function recordKeys(desc, url, rid, catno) {
    var keys = [];
    if (url) keys.push('u:' + url);
    if (rid) keys.push('r:' + rid);
    var text = unent(desc).trim(), cut = /\s+[-\u2013\u2014]\s+/.exec(text);
    var a = cut ? artistKey(text.slice(0, cut.index)) : '';
    var t = cut ? titleKey(text.slice(cut.index + cut[0].length)) : '';
    if (a && t) keys.push('t:' + a + '|' + t);
    var c = catnoKey(catno);
    if (c && a && a !== 'various') keys.push('a:' + c + '|' + a);
    return keys;
  }

  // The catalogue number: in the like payload on pages since the trash, else
  // out of the fine print ("Label - catno - year", "Label - catno", "catno").
  function readCatno(el, payload) {
    if (payload && typeof payload.catno === 'string') return payload.catno;
    var fp = el.querySelector('.fineprint');
    var first = fp && fp.firstChild;
    if (!first || first.nodeType !== 3) return '';
    var parts = first.nodeValue.replace(/[\s·]+$/, '').split(' - ').map(function (p) { return p.trim(); });
    if (payload && payload.release_id && parts.length > 1 && /^(19|20)\d\d$/.test(parts[parts.length - 1])) {
      parts.pop();
    }
    return parts.length === 1 ? parts[0] : parts.slice(1).join(' - ');
  }

  function readPayload(el) {
    var btn = el.querySelector('.likebtn[data-like-payload]');
    try { return JSON.parse(btn.getAttribute('data-like-payload')) || null; } catch (err) { return null; }
  }

  // What trash.json keeps of a record: enough to know it again anywhere.
  function trashEntry(rec) {
    var p = rec.payload || {}, link = rec.el.querySelector('.title a');
    var entry = {
      description: p.description || (link ? link.textContent : ''),
      url: p.url || (link ? link.getAttribute('href') : ''),
      store: p.store || '', catno: rec.catno || ''
    };
    if (p.release_id) entry.release_id = p.release_id;
    var day = pageDay();
    if (day) entry.date = day;
    return entry;
  }

  function entryKeys(e) { return recordKeys(e.description, e.url, e.release_id, e.catno); }

  // This browser's own changes of the last few minutes: they win over the
  // site's copy of trash.json, which may not have caught up with them yet.
  function trashLocal() {
    var raw = null;
    try { raw = JSON.parse(localStorage.getItem(TRASH_LOCAL) || 'null'); } catch (err) {}
    var now = Date.now(), out = { add: {}, del: {} };
    if (raw && typeof raw === 'object') {
      ['add', 'del'].forEach(function (k) {
        var m = raw[k] || {};
        for (var u in m) if (m[u] && now - (m[u].at || 0) < TRASH_GRACE) out[k][u] = m[u];
      });
    }
    return out;
  }
  // how: 'add' (thrown out here), 'del' (restored here) or '' (forget the
  // change: saving it failed, so the site's copy is right after all).
  function trashRemember(url, how, entry) {
    var local = trashLocal();
    delete local.add[url]; delete local.del[url];
    if (how === 'add') local.add[url] = { at: Date.now(), entry: entry };
    else if (how === 'del') local.del[url] = { at: Date.now() };
    try {
      localStorage.setItem(TRASH_LOCAL, JSON.stringify(local));
      // FILTER_EARLY_JS keeps the page out of sight while trash.json loads
      // when there is any: no thrown-out record shows for a moment first.
      localStorage.setItem('digest.trash.n', String(Object.keys(TRASH || {}).length));
    } catch (err) {}
  }

  function loadTrash(done) {
    fetchJson(siteUrls('trash.json'), function (d) { return typeof d === 'object'; }, done);
  }

  function trashLoaded(data) {
    var site = data && typeof data === 'object' && !Array.isArray(data) ? data : {};
    var local = trashLocal();
    TRASH = {};
    for (var u in site) if (site[u] && typeof site[u] === 'object' && !local.del[u]) TRASH[u] = site[u];
    for (var v in local.add) TRASH[v] = local.add[v].entry;
    try { localStorage.setItem('digest.trash.n', String(Object.keys(TRASH).length)); } catch (err) {}
    markTrash();
    apply();
    if (!waiting()) root.classList.remove('dgf-wait');
  }

  // rec.trashed: the urls of the trash entries that hide it (perhaps another
  // shop's copy, or two of them), null when none does.
  function markTrash() {
    var bad = {};
    for (var u in TRASH || {}) {
      entryKeys(TRASH[u]).forEach(function (k) { (bad[k] = bad[k] || []).push(u); });
    }
    recs.forEach(function (rec) {
      var by = {};
      rec.keys.forEach(function (k) { (bad[k] || []).forEach(function (v) { by[v] = 1; }); });
      var urls = Object.keys(by);
      rec.trashed = urls.length ? urls : null;
      paintBin(rec);
    });
  }

  // Only worth keeping the page hidden for when this browser has seen a
  // trash before (FILTER_EARLY_JS goes by the same number).
  var trashKnown = 0;
  try { trashKnown = parseInt(localStorage.getItem('digest.trash.n') || '0', 10) || 0; } catch (err) {}
  function trashWaiting() { return TRASH === null && trashKnown > 0; }
  function waiting() { return mineWaiting() || bpmWaiting() || trashWaiting(); }
  function trashedCount() {
    var n = 0;
    for (var i = 0; i < recs.length; i++) if (recs[i].trashed) n++;
    return n;
  }

  var ICON_BIN = '<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true" ' +
    'focusable="false"><path fill="currentColor" d="M9 3h6l1 2h4v2H4V5h4zm-3 6h12l-1 12H7z' +
    'm4 2v8h1.5v-8zm3.5 0v8H15v-8z"/></svg>';

  // The bin goes next to the heart; on a thrown-out record shown again it
  // says Restore instead.
  function addBins() {
    recs.forEach(function (rec) {
      var meta = rec.el.querySelector('.meta');
      if (!meta || rec.bin) return;
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'trashbtn';
      // Heart and bin as one, so a narrow screen wraps them together.
      var heart = meta.querySelector('.likebtn'), both = document.createElement('span');
      both.className = 'dg-acts';
      if (heart) { meta.insertBefore(both, heart); both.appendChild(heart); }
      else meta.appendChild(both);
      both.appendChild(btn);
      rec.bin = btn;
      paintBin(rec);
    });
  }

  function paintBin(rec) {
    var btn = rec.bin;
    if (!btn) return;
    if (rec.trashed) {
      btn.innerHTML = 'Restore';
      btn.classList.add('restore');
      btn.title = 'You threw this out' + (rec.trashed.indexOf((rec.payload || {}).url) === -1
        ? ' (another shop’s copy of it)' : '') + '. Restore it here and in future digests.';
      btn.setAttribute('aria-label', 'Restore this record');
    } else {
      btn.innerHTML = ICON_BIN;
      btn.classList.remove('restore');
      btn.title = 'Not interested: hide this record here, on the other days’ pages and in ' +
        'future digests, also when another shop lists it';
      btn.setAttribute('aria-label', 'Not interested: hide this record');
    }
  }

  function settingsHref() {
    var link = document.querySelector('.topnav a[href*="settings.html"]');
    return link ? link.href : 'settings.html';
  }

  function onBin(ev) {
    var btn = ev.target.closest ? ev.target.closest('.trashbtn') : null;
    if (!btn) return;
    ev.preventDefault();
    var rec = null;
    for (var i = 0; i < recs.length; i++) if (recs[i].bin === btn) { rec = recs[i]; break; }
    if (!rec || btn.disabled || TRASH === null) return;
    var api = window.DigestLikes;
    if (!api || !api.getToken || !api.getToken()) {
      btn.title = 'Connect on the Settings page to keep a trash across your devices';
      window.open(settingsHref(), '_blank', 'noopener');
      return;
    }
    if (!api.trashItem) {
      // likes.js from before the trash, still in the browser's cache.
      alert('This page still has an older copy of its scripts. Reload it and try again.');
      return;
    }
    if (rec.trashed) restore(rec.trashed, btn); else throwOut(rec, btn);
  }

  // One write at a time, in order: an Undo straight after a throw must not
  // read trash.json before the throw is in it.
  var trashQueue = Promise.resolve();
  function queued(fn) {
    var p = trashQueue.then(fn);
    trashQueue = p.catch(function () {});
    return p;
  }

  function throwOut(rec, btn) {
    var entry = trashEntry(rec), url = entry.url;
    if (!url) return;
    TRASH = Object.assign({}, TRASH);
    TRASH[url] = entry;
    trashRemember(url, 'add', entry);
    markTrash(); apply();
    toast('Thrown out: ' + entry.description, 'Undo', function () { restore([url], null); });
    if (btn) btn.disabled = true;
    queued(function () { return window.DigestLikes.trashItem(entry); }).catch(function (err) {
      TRASH = Object.assign({}, TRASH);
      delete TRASH[url];
      trashRemember(url, '');
      markTrash(); apply();
      trashFailed(err);
    }).then(function () { if (btn) btn.disabled = false; });
  }

  function restore(urls, btn) {
    var entries = {};
    TRASH = Object.assign({}, TRASH);
    urls.forEach(function (u) {
      entries[u] = TRASH[u];
      delete TRASH[u];
      trashRemember(u, 'del');
    });
    markTrash(); apply();
    if (btn) btn.disabled = true;
    queued(function () { return window.DigestLikes.untrashItems(urls); }).catch(function (err) {
      TRASH = Object.assign({}, TRASH);
      urls.forEach(function (u) {
        if (entries[u]) TRASH[u] = entries[u];
        trashRemember(u, '');
      });
      markTrash(); apply();
      trashFailed(err);
    }).then(function () { if (btn) btn.disabled = false; });
  }

  function trashFailed(err) {
    var msg = err && err.message || String(err);
    alert(/HTTP 403/.test(msg) || /Resource not accessible/i.test(msg)
      ? 'Could not save this: the connected token may not write to the repository. Go to ' +
        'Settings, forget the token, and make a new one with Contents: Read and write.'
      : 'Could not save this: ' + msg);
  }

  var toastEl = null, toastTimer = null;
  function toast(text, action, onAction) {
    if (!toastEl) {
      toastEl = document.createElement('div');
      toastEl.className = 'dg-toast';
      toastEl.setAttribute('role', 'status');
      document.body.appendChild(toastEl);
      toastEl.addEventListener('click', function (ev) {
        if (!ev.target.closest('button')) return;
        var fn = toastEl.onAction;
        hideToast();
        if (fn) fn();
      });
    }
    toastEl.innerHTML = '<span class="t">' + esc(text) + '</span>' +
      (action ? '<button type="button">' + esc(action) + '</button>' : '');
    toastEl.onAction = onAction;
    // Above the player's bar at the bottom, when that is up.
    var bar = document.getElementById('nowbar');
    toastEl.style.bottom = (bar && bar.classList.contains('show') ? bar.offsetHeight + 12 : 16) + 'px';
    toastEl.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(hideToast, 7000);
  }
  function hideToast() {
    clearTimeout(toastTimer);
    if (toastEl) { toastEl.classList.remove('show'); toastEl.onAction = null; }
  }

  // ---- tempoOf(): track_bpm.py's tempo(), in JavaScript ----
  //
  // Step for step the same measurement, so a BPM measured in this tab means
  // what one from the daily run means; checked against the Python on the
  // same audio (same BPM, confidence within 0.1). y: mono samples at 22050
  // Hz. speed: how much faster than normal they were played (2: everything
  // came twice as fast, so the onset envelope's steps are twice as long in
  // the music's own time). Returns [bpm, confidence] or null.
  var TSR = 22050, THOP = 128, TNFFT = 1024, TPAD = 1 << 18;
  var TMIN_SECONDS = 8, TMIN_CONFIDENCE = 4;
  var THARMONICS = [[1, 1.0], [2, 0.7], [3, 0.3], [4, 0.5]];
  var tGrid = null, tPrior = null, tWindow = null, fftCache = {};

  function tempoSetup() {
    if (tGrid) return;
    // np.arange(70.0, 180.0, 0.05) value for value: numpy fills an arange
    // in as start + i * (its second value - start).
    var n = Math.ceil((180.0 - 70.0) / 0.05), d = (70.0 + 0.05) - 70.0;
    tGrid = new Float64Array(n);
    tPrior = new Float64Array(n);
    for (var i = 0; i < n; i++) {
      tGrid[i] = i === 0 ? 70.0 : i === 1 ? 70.0 + 0.05 : 70.0 + i * d;
      var l = Math.log2(tGrid[i] / 122.0) / 0.35;
      tPrior[i] = Math.exp(-0.5 * (l * l));
    }
    // np.hanning(1024).astype(np.float32)
    tWindow = new Float32Array(TNFFT);
    for (var k = 0; k < TNFFT; k++) {
      tWindow[k] = 0.5 + 0.5 * Math.cos(Math.PI * (1 - TNFFT + 2 * k) / (TNFFT - 1));
    }
  }

  function fftTables(n) {
    if (fftCache[n]) return fftCache[n];
    var bits = Math.round(Math.log2(n)), rev = new Uint32Array(n);
    for (var i = 1; i < n; i++) rev[i] = (rev[i >> 1] >> 1) | ((i & 1) << (bits - 1));
    var cos = new Float64Array(n >> 1), sin = new Float64Array(n >> 1);
    for (var k = 0; k < n >> 1; k++) {
      cos[k] = Math.cos(2 * Math.PI * k / n);
      sin[k] = Math.sin(2 * Math.PI * k / n);
    }
    return (fftCache[n] = { rev: rev, cos: cos, sin: sin });
  }

  // re and im (a power of two long) become their discrete Fourier transform.
  function fft(re, im) {
    var n = re.length, t = fftTables(n), rev = t.rev, cos = t.cos, sin = t.sin, x;
    for (var i = 0; i < n; i++) {
      var j = rev[i];
      if (j > i) {
        x = re[i]; re[i] = re[j]; re[j] = x;
        x = im[i]; im[i] = im[j]; im[j] = x;
      }
    }
    for (var size = 2; size <= n; size <<= 1) {
      var half = size >> 1, step = n / size;
      for (var s = 0; s < n; s += size) {
        for (var k = 0, w = 0; k < half; k++, w += step) {
          var a = s + k, b = a + half, wr = cos[w], wi = sin[w];
          var xr = re[b] * wr + im[b] * wi, xi = im[b] * wr - re[b] * wi;
          re[b] = re[a] - xr; im[b] = im[a] - xi;
          re[a] += xr; im[a] += xi;
        }
      }
    }
  }

  function rise(now, before) {
    var s = 0;
    for (var k = 0; k < now.length; k++) if (now[k] > before[k]) s += now[k] - before[k];
    return s;
  }

  // onset_envelope(): how much new sound starts in each step, the rise of the
  // log spectrum summed over frequencies, minus its slow drift.
  function onsetEnvelope(y, speed) {
    var N = TNFFT, H = THOP, B = N / 2 + 1;
    var n = 1 + Math.floor((y.length - N) / H);
    if (n < 2) return new Float64Array(0);
    var flux = new Float64Array(n - 1);
    var re = new Float64Array(N), im = new Float64Array(N);
    var last = new Float64Array(B), a = new Float64Array(B), b = new Float64Array(B), swap;
    // Two frames to a transform: one as its real part, the next as its imaginary.
    for (var f = 0; f < n; f += 2) {
      var two = f + 1 < n, o1 = f * H, o2 = o1 + H, i, k;
      for (i = 0; i < N; i++) {
        re[i] = Math.fround(y[o1 + i] * tWindow[i]);  // float32, as numpy has it
        im[i] = two ? Math.fround(y[o2 + i] * tWindow[i]) : 0;
      }
      fft(re, im);
      for (k = 0; k < B; k++) {
        var r = k ? N - k : 0;
        var ar = (re[k] + re[r]) / 2, ai = (im[k] - im[r]) / 2;
        var br = (im[k] + im[r]) / 2, bi = (re[r] - re[k]) / 2;
        a[k] = Math.log1p(100 * Math.sqrt(ar * ar + ai * ai));
        b[k] = Math.log1p(100 * Math.sqrt(br * br + bi * bi));
      }
      if (f > 0) flux[f - 1] = rise(a, last);
      if (two) { flux[f] = rise(b, a); swap = last; last = b; b = swap; }
      else { swap = last; last = a; a = swap; }
    }
    var K = Math.floor(0.5 * TSR / THOP / speed) | 1, half = (K - 1) / 2, L = flux.length;
    var env = new Float64Array(L), w = 1 / K;
    for (var t = 0; t < L; t++) {
      var lo = Math.max(0, t - half), hi = Math.min(L - 1, t + half), sum = 0;
      for (var m = lo; m <= hi; m++) sum += flux[m] * w;
      env[t] = flux[t] > sum ? flux[t] - sum : 0;
    }
    return env;
  }

  // Python's round(x, 1): to the nearest tenth, a tie to the even one.
  function round1(x) {
    var n = Math.round(x * 20);
    if (n % 2 && n % 5 === 0 && n / 20 === x) {
      var lo = Math.floor(x * 10);
      return (lo % 2 ? lo + 1 : lo) / 10;
    }
    return Number(x.toFixed(1));
  }

  function tempoOf(y, speed) {
    speed = speed || 1;
    tempoSetup();
    if (y.length * speed < TSR * TMIN_SECONDS) return null;
    var env = onsetEnvelope(y, speed), L = env.length, mean = 0, any = false, i;
    for (i = 0; i < L; i++) { mean += env[i]; if (env[i]) any = true; }
    if (!any) return null;
    mean /= L;
    var re = new Float64Array(TPAD), im = new Float64Array(TPAD);
    for (i = 0; i < L && i < TPAD; i++) re[i] = env[i] - mean;
    fft(re, im);
    var S = TPAD / 2 + 1, spec = new Float64Array(S);
    for (i = 0; i < S; i++) spec[i] = Math.sqrt(re[i] * re[i] + im[i] * im[i]);
    // Spectrum bin k is k * rate / TPAD beats a second of the music.
    var rate = TSR / THOP / speed;
    function hz(k) { return k * rate / TPAD; }
    function at(x) {  // np.interp(x, hz, spec)
      var j = Math.floor(x * TPAD / rate);
      if (j < 0) return spec[0];
      if (j >= S - 1) return spec[S - 1];
      while (j > 0 && hz(j) > x) j--;
      while (j < S - 2 && hz(j + 1) <= x) j++;
      var xj = hz(j);
      if (xj === x) return spec[j];
      return (spec[j + 1] - spec[j]) / (hz(j + 1) - xj) * (x - xj) + spec[j];
    }
    var G = tGrid.length, strength = new Float64Array(G), scored = new Float64Array(G), g;
    for (g = 0; g < G; g++) {
      var s = 0;
      for (var h = 0; h < THARMONICS.length; h++) {
        s += THARMONICS[h][1] * at(tGrid[g] / 60.0 * THARMONICS[h][0]);
      }
      strength[g] = s;
      scored[g] = s * tPrior[g];
    }
    var best = 0;
    for (g = 1; g < G; g++) if (scored[g] > scored[best]) best = g;
    // The exact spot without the nudge, which leans a peak towards 122.
    var lo = Math.max(0, best - 12), hi = Math.min(G, best + 13), j = lo;
    for (g = lo + 1; g < hi; g++) if (strength[g] > strength[j]) j = g;
    var sorted = Array.prototype.slice.call(scored).sort(function (p, q) { return p - q; });
    var median = G % 2 ? sorted[(G - 1) / 2] : (sorted[G / 2 - 1] + sorted[G / 2]) / 2;
    return [round1(tGrid[j]), round1(scored[best] / median)];
  }

  // From the tab's rate (48000 mostly) to the 22050 the tempo is measured
  // at: windowed sinc, cut off below the new Nyquist so nothing folds back.
  var SINC_TAPS = 16, SINC_RES = 256, sincTable = null, sincCut = 0;
  function resampleTo(x, from, to) {
    if (from === to) return x;
    var ratio = from / to, n = Math.floor(x.length / ratio), y = new Float32Array(n);
    var cut = Math.min(1, to / from) * 0.92;  // of the input's Nyquist
    if (!sincTable || sincCut !== cut) {
      sincCut = cut;
      sincTable = new Float64Array(SINC_TAPS * SINC_RES + 2);
      for (var i = 0; i < sincTable.length; i++) {
        var t = i / SINC_RES, a = Math.PI * cut * t;
        var w = 0.42 + 0.5 * Math.cos(Math.PI * t / SINC_TAPS) + 0.08 * Math.cos(2 * Math.PI * t / SINC_TAPS);
        sincTable[i] = t >= SINC_TAPS ? 0 : cut * (t ? Math.sin(a) / a : 1) * w;
      }
    }
    for (var o = 0; o < n; o++) {
      var p = o * ratio, c = Math.floor(p), s = 0;
      for (var m = Math.max(0, c - SINC_TAPS + 1), e = Math.min(x.length - 1, c + SINC_TAPS); m <= e; m++) {
        var d = Math.abs(p - m) * SINC_RES, k = Math.floor(d);
        s += x[m] * (sincTable[k] + (sincTable[k + 1] - sincTable[k]) * (d - k));
      }
      y[o] = s;
    }
    return y;
  }
  // ---- end of tempoOf() ----

  // ---- the BPM, measured in this tab ----
  //
  // A YouTube video's sound never reaches this page's script: the player is
  // youtube.com's own page inside this one, and the browser keeps the two
  // apart. What a page can do is ask to share its own tab, sound included,
  // the way a video call shares a screen (Chrome and Edge on a computer).
  // So a track the daily run found no BPM for gets one here: the page plays
  // it in a hidden player, silent for you (the sound of a shared tab can be
  // kept from the speakers while it is shared), listens, and measures it
  // with tempoOf() above.
  //
  // - Only the video itself counts: sound is used while its player says it
  //   plays that very video, past where it was sent, at the length the page
  //   knows for it. An ad in front of it, or a stall, doesn't pass.
  // - EAR_PLAYERS players take turns: while one is heard, the next ones load
  //   muted and wait at their starting point, past any ad, so the next track
  //   is heard straight away. A tab is one mix of sound, so only one track
  //   can be heard at a time; working out its tempo overlaps the next one.
  // - At double speed (EAR_SPEED; ?speed=1 for normal), the tempo halved
  //   again: a player keeps the pitch when it speeds up, so the beat is the
  //   same beat, only closer together. Tried on 24 shop clips sped up that
  //   way: all 24 the same BPM as at normal speed (within 0.1), in a third
  //   less time. The confidence comes out lower, so more of them listen on to
  //   EAR_MOST. A second try (a "no beat" pressed) goes at normal speed, from
  //   further into the track.
  // - From 30% into the track (past the intro): EAR_FIRST seconds of music,
  //   on to EAR_MOST when the beat is hard to make out.
  // - What was measured goes into this browser at once (HEARD_LOCAL) and,
  //   through likes.js and the same connection as the hearts, into
  //   docs/bpm_heard.json, which every device reads.
  var EAR_SPEED = (function () {
    var m = /[?&]speed=(1|1\.5|2)(?:&|$)/.exec(location.search);
    return m ? parseFloat(m[1]) : 2;
  })();
  var EAR_FIRST = 12, EAR_MOST = 24;  // seconds of music
  var EAR_PLAYERS = 3;
  var EAR_WAIT = 45000;               // a video that doesn't get going in this long is skipped
  var EAR_SKIP = 0.5;                 // seconds left off the start of each stretch heard
  var EAR_HOST = /[?&]yt=www/.test(location.search)
    ? 'https://www.youtube.com' : 'https://www.youtube-nocookie.com';
  var HEARD_LOCAL = 'digest.bpm.heard';
  var HEARD_KEEP = 120;               // days bpm_heard.json keeps a track
  var ear = null;                     // the round of measuring, while it runs
  var heardDirty = 0;                 // measured here, not yet in bpm_heard.json
  var tapUrl = null, earEl = null, earHideTimer = null;

  // The tap: the shared tab's sound as mono blocks of 4096 samples, each with
  // the number of its last sample, so that a gap shows.
  var TAP_SRC =
    'registerProcessor("digest-tap", class extends AudioWorkletProcessor {' +
    ' constructor() { super(); this.b = new Float32Array(4096); this.n = 0; }' +
    ' process(inputs) {' +
    '  var ch = inputs[0];' +
    '  if (ch && ch.length) {' +
    '   var l = ch[0], r = ch[ch.length > 1 ? 1 : 0];' +
    '   for (var i = 0; i < l.length; i++) {' +
    '    this.b[this.n++] = (l[i] + r[i]) / 2;' +
    '    if (this.n === 4096) {' +
    '     this.port.postMessage({ t: currentFrame + i, d: this.b }, [this.b.buffer]);' +
    '     this.b = new Float32Array(4096); this.n = 0;' +
    '    }' +
    '   }' +
    '  }' +
    '  return true;' +
    ' }' +
    '});';

  function canHear() {
    var md = navigator.mediaDevices, ua = navigator.userAgentData;
    if (!md || !md.getDisplayMedia || !window.AudioWorkletNode || !window.isSecureContext) return false;
    // Chrome and Edge on a computer share a tab's sound; Firefox and Safari
    // don't, and a phone can't share a tab at all.
    if (!ua || ua.mobile) return false;
    return (ua.brands || []).some(function (b) { return /Chromium/.test(b.brand); });
  }

  function earMinutes(n) {
    var m = Math.round(n * (EAR_FIRST / EAR_SPEED * 1.3 + 1.5) / 60);
    return m < 1 ? 'under a minute' : m + ' minute' + (m === 1 ? '' : 's');
  }

  function today() {
    var d = new Date();
    return d.getFullYear() + '-' + ('0' + (d.getMonth() + 1)).slice(-2) + '-' + ('0' + d.getDate()).slice(-2);
  }

  // ---- what was heard: bpm_heard.json and this browser's own ----
  //
  // { "v": 1, "bpm": { id: [bpm, confidence, "h", "YYYY-MM-DD"] },
  //   "miss": { id: ["YYYY-MM-DD", "beat" | "play"] } }
  // A miss: no clear beat in what was heard, or a video that won't play
  // outside YouTube. HEARD_LOCAL has the same, plus when each was saved.

  function heardLocal() {
    var raw = null, out = { bpm: {}, miss: {}, saved: {} };
    try { raw = JSON.parse(localStorage.getItem(HEARD_LOCAL) || 'null'); } catch (err) {}
    if (raw && typeof raw === 'object') {
      ['bpm', 'miss', 'saved'].forEach(function (k) {
        if (raw[k] && typeof raw[k] === 'object') out[k] = raw[k];
      });
    }
    return out;
  }
  function heardKeep(local) {
    try { localStorage.setItem(HEARD_LOCAL, JSON.stringify(local)); } catch (err) {}
  }
  function heardUnsaved(local) {
    var n = 0;
    ['bpm', 'miss'].forEach(function (k) { for (var id in local[k]) if (!local.saved[id]) n++; });
    return n;
  }

  function loadHeard(done) {
    fetchJson(siteUrls('bpm_heard.json'), function (d) {
      return d && typeof d.bpm === 'object' && typeof d.miss === 'object';
    }, done);
  }

  // The site's copy, with this browser's own on top: those may not be in it
  // yet (or anywhere, without a connection).
  function heardLoaded(data) {
    var local = heardLocal(), now = Date.now();
    HEARD = { bpm: Object.assign({}, data && data.bpm), miss: Object.assign({}, data && data.miss) };
    ['bpm', 'miss'].forEach(function (k) {
      for (var id in local[k]) {
        // Saved a while ago: the site's copy has it by now.
        if (local.saved[id] && now - local.saved[id] > 30 * 60000) {
          delete local[k][id];
          delete local.saved[id];
          continue;
        }
        HEARD[k][id] = local[k][id];
        delete HEARD[k === 'bpm' ? 'miss' : 'bpm'][id];
      }
    });
    heardKeep(local);
    heardDirty = heardUnsaved(local);
    bpmShow();
  }

  // One track measured here: v is [bpm, confidence, "h", date], or for a
  // miss [date, "beat" | "play"].
  function heardAdd(id, v, isMiss) {
    var local = heardLocal(), k = isMiss ? 'miss' : 'bpm', other = isMiss ? 'bpm' : 'miss';
    local[k][id] = v;
    delete local[other][id];
    delete local.saved[id];
    heardKeep(local);
    HEARD[k][id] = v;
    delete HEARD[other][id];
    heardDirty++;
  }

  function heardConnected() {
    var api = window.DigestLikes;
    return !!(api && api.saveHeard && api.getToken && api.getToken());
  }

  // Into bpm_heard.json for every device: what this browser measured and
  // hasn't saved yet. Resolves true when it wrote, false with nothing to
  // write or no connection.
  function heardSave() {
    if (!heardDirty || !heardConnected()) return Promise.resolve(false);
    var local = heardLocal(), bpm = {}, miss = {}, ids = [], id;
    for (id in local.bpm) if (!local.saved[id]) { bpm[id] = local.bpm[id]; ids.push(id); }
    for (id in local.miss) if (!local.saved[id]) { miss[id] = local.miss[id]; ids.push(id); }
    heardDirty = 0;
    if (!ids.length) return Promise.resolve(false);
    return queued(function () {
      return window.DigestLikes.saveHeard(bpm, miss, HEARD_KEEP);
    }).then(function () {
      var now = heardLocal(), t = Date.now();
      ids.forEach(function (i) { if (now.bpm[i] || now.miss[i]) now.saved[i] = t; });
      heardKeep(now);
      return true;
    }, function (err) {
      heardDirty += ids.length;
      throw err;
    });
  }

  // ---- the round of measuring ----

  function trackName(bar) {
    var li = bar.closest ? bar.closest('li.track') : null, name = li && li.querySelector('.tname');
    return name ? name.textContent.trim() : (bar.getAttribute('aria-label') || '');
  }

  // The YouTube tracks without a BPM, in the order to measure them: the one
  // pressed and the rest of its record first, then the page from the top,
  // the records on show before the ones the filter hides. Not one tried here
  // before unless pressed, not one that won't play, not a thrown-out record.
  function earItems(first) {
    var day = BPM && BPM.bpm || {}, out = [], seen = {};
    function add(bar, pressed) {
      var id = bar.getAttribute('data-yt'), miss = id && HEARD.miss[id];
      if (!id || seen[id] || HEARD.bpm[id] || (day[id] && day[id][0] > 0)) return;
      if (bar.parentNode.classList.contains('errored')) return;
      if (miss && (!pressed || miss[1] === 'play')) return;
      seen[id] = 1;
      out.push({ key: id, bar: bar, n: out.length, again: !!miss, name: trackName(bar),
                 dur: parseInt(bar.getAttribute('data-dur'), 10) || 0, at: 0 });
    }
    function addRec(rec) {
      var bars = rec.el.querySelectorAll('.bar[data-yt]');
      for (var i = 0; i < bars.length; i++) add(bars[i], false);
    }
    var own = first && first.closest ? first.closest('.rec') : null;
    if (first) add(first, true);
    recs.forEach(function (rec) { if (rec.el === own) addRec(rec); });
    [false, true].forEach(function (hidden) {
      recs.forEach(function (rec) {
        if (!rec.trashed && rec.el.classList.contains('dg-out') === hidden) addRec(rec);
      });
    });
    return out;
  }

  function onAsk(ev) {
    var tag = ev.target.closest ? ev.target.closest('.dg-bpm[data-hear]') : null;
    if (!tag) return;
    ev.preventDefault();
    var bar = tag.parentNode.querySelector('.bar[data-yt]');
    if (bar) earBegin(bar);
  }

  // A track pressed while a round runs: next in line.
  function earFirst(bar) {
    var e = ear, id = bar.getAttribute('data-yt'), item = null, i;
    for (i = 0; i < e.queue.length; i++) {
      if (e.queue[i].key === id) { item = e.queue.splice(i, 1)[0]; break; }
    }
    var busy = e.slots.filter(function (s) { return s.item && s.item.key === id; });
    if (busy.length) { busy[0].item.n = -1; earPump(); return; }
    if (!item) {
      var more = earItems(bar);
      if (!more.length || more[0].key !== id) return;
      item = more[0];
      e.total++;
    }
    item.n = -1;
    e.queue.unshift(item);
    earPump();
  }

  function earBegin(bar) {
    if (ear) { if (bar) earFirst(bar); return; }
    if (!canHear() || !bpmIn()) return;
    if (!window.YT || !window.YT.Player) {
      earSay('The YouTube player hasn’t loaded yet. Try again in a moment.', { hide: 6000 });
      return;
    }
    var queue = earItems(bar);
    if (!queue.length) return;
    var md = navigator.mediaDevices, handle = 'digest-' + Math.random().toString(36).slice(2);
    // Lets the page check that the tab shared is this one.
    try { md.setCaptureHandleConfig({ handle: handle, permittedOrigins: [location.origin] }); } catch (err) {}
    var ctx;
    try { ctx = new AudioContext(); } catch (err) { return; }
    var e = ear = { queue: queue, total: queue.length, done: 0, found: 0, beatless: 0, skipped: 0,
                    unplayable: 0, ctx: ctx, rate: ctx.sampleRate, slots: [], listening: null,
                    stream: null, box: null, timer: null, started: 0, loud: false };
    earPaint();
    var asked;
    try {
      asked = md.getDisplayMedia({
        video: { displaySurface: 'browser', frameRate: 1, width: 320, height: 180 },
        audio: { suppressLocalAudioPlayback: true, echoCancellation: false,
                 noiseSuppression: false, autoGainControl: false },
        preferCurrentTab: true, selfBrowserSurface: 'include', surfaceSwitching: 'exclude',
        systemAudio: 'exclude', monitorTypeSurfaces: 'exclude'
      });
    } catch (err) { asked = Promise.reject(err); }
    asked.then(function (stream) {
      if (ear !== e) { stream.getTracks().forEach(function (t) { t.stop(); }); return; }
      e.stream = stream;
      var audio = stream.getAudioTracks()[0], video = stream.getVideoTracks()[0], other = false;
      if (video && video.getCaptureHandle && md.setCaptureHandleConfig) {
        var h = null;
        try { h = video.getCaptureHandle(); } catch (err) {}
        other = !h || h.handle !== handle;
      }
      if (video) video.stop();  // only the sound is wanted
      if (other) throw new Error('other');
      if (!audio) throw new Error('mute');
      var set = audio.getSettings ? audio.getSettings() : {};
      e.loud = set.suppressLocalAudioPlayback === false;
      audio.addEventListener('ended', function () {
        if (ear === e) earStop('Stopped measuring: the tab is no longer shared.');
      });
      if (!tapUrl) tapUrl = URL.createObjectURL(new Blob([TAP_SRC], { type: 'application/javascript' }));
      return ctx.audioWorklet.addModule(tapUrl).then(function () {
        if (ear !== e) return;
        var src = ctx.createMediaStreamSource(new MediaStream([audio]));
        var tap = new AudioWorkletNode(ctx, 'digest-tap',
          { numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1] });
        var hush = ctx.createGain();
        hush.gain.value = 0;  // keeps the tap running; nothing goes back out
        src.connect(tap);
        tap.connect(hush);
        hush.connect(ctx.destination);
        tap.port.onmessage = earChunk;
        // The page's own track would be heard along: it stops.
        if (window.DigestPlayer && window.DigestPlayer.pause) window.DigestPlayer.pause();
        e.box = document.createElement('div');
        e.box.style.cssText = 'position:fixed;left:-9999px;top:260px;width:200px;';
        document.body.appendChild(e.box);
        e.started = Date.now();
        for (var i = 0; i < EAR_PLAYERS; i++) e.slots.push(earSlot(e));
        e.timer = setInterval(earTick, 500);
        earPaint();
      });
    }).catch(function (err) {
      if (ear !== e) return;
      var msg = err && err.message, name = err && err.name;
      earStop(msg === 'other' ? 'That was another tab or window. Start again and share this tab.'
        : msg === 'mute' ? 'Chrome didn’t pass on the tab’s sound. Start again and leave “Also share ' +
          'tab audio” on.'
        : name === 'NotAllowedError' ? 'Not measured: sharing the tab was turned down.'
        : 'Measuring here didn’t work (' + (msg || name || err) + ').');
    });
  }

  function earSlot(e) {
    var host = document.createElement('div');
    e.box.appendChild(host);
    var slot = { player: null, up: false, item: null, phase: 'idle', since: 0, run: null,
                 busy: false, tried: false, final: false, speed: 1 };
    slot.player = new YT.Player(host, {
      host: EAR_HOST, height: '113', width: '200',
      playerVars: { playsinline: 1, controls: 0, disablekb: 1, rel: 0, modestbranding: 1, mute: 1 },
      events: {
        onReady: function () { if (ear === e) { slot.up = true; earPump(); } },
        onStateChange: function (ev) { if (ear === e) earState(slot, ev.data); },
        onError: function (ev) {
          // 100: gone; 101 and 150: its owner allows no playing outside YouTube.
          if (ear === e && slot.item) {
            earDrop(slot, ev.data === 100 || ev.data === 101 || ev.data === 150 ? 'play' : null);
          }
        },
        onAutoplayBlocked: function () {
          if (ear === e && slot.phase === 'listening') {
            earStop('Chrome didn’t let the page play the tracks. Click somewhere on the page and ' +
              'start again.');
          }
        }
      }
    });
    return slot;
  }

  // Load the item muted, from 30% in (past an intro; a second try 60%).
  function earLoad(slot, item) {
    var d = item.dur;
    item.at = d >= 60 ? Math.round(d * (item.again ? 0.6 : 0.3)) : d >= 30 ? 10 : 0;
    slot.item = item;
    slot.phase = 'loading';
    slot.since = Date.now();
    try {
      slot.player.mute();
      slot.player.loadVideoById({ videoId: item.key, startSeconds: item.at });
    } catch (err) { earDrop(slot, null); }
  }

  // The player plays the item's own video, from where it was sent: not an
  // ad in front of it (another length), not before its start.
  function earOwn(slot) {
    var p = slot.player, item = slot.item, st, cur, dur, vid;
    if (!item) return false;
    try {
      st = p.getPlayerState(); cur = p.getCurrentTime(); dur = p.getDuration();
      vid = (p.getVideoData() || {}).video_id;
    } catch (err) { return false; }
    if (st !== 1 || vid !== item.key || !(cur >= item.at - 2)) return false;
    return !(item.dur && dur && Math.abs(dur - item.dur) > Math.max(4, item.dur * 0.05));
  }

  function earState(slot, st) {
    if (!slot.item) return;
    if (slot.phase === 'loading' && st === 1) earHold(slot);
    else if (st === 0) {  // the end of the video
      if (slot.phase === 'listening') earAnalyse(slot, true);
      else if (slot.phase === 'loading') {
        // Sent past its end (the page had its length wrong): once more from the start.
        if (slot.item.at > 0) { slot.item.dur = 0; earLoad(slot, slot.item); }
        else earDrop(slot, 'play');
      }
    }
  }

  // There, past any ad: it waits at its start until it is its turn.
  function earHold(slot) {
    if (!earOwn(slot)) return;
    try { slot.player.pauseVideo(); } catch (err) {}
    slot.phase = 'held';
    earPump();
  }

  function earPump() {
    var e = ear;
    if (!e || !e.slots.length) return;
    if (!e.listening) {
      var next = null, now = Date.now();
      e.slots.forEach(function (s) {
        if (s.phase === 'held' && (!next || s.item.n < next.item.n)) next = s;
      });
      // The track pressed goes first, worth a few seconds' wait while it loads.
      var pressed = e.slots.some(function (s) {
        return s.phase === 'loading' && s.item.n <= 0 && now - s.since < 8000 &&
          (!next || s.item.n < next.item.n);
      });
      if (next && !pressed) earListen(next);
    }
    e.slots.forEach(function (s) {
      if (ear === e && s.up && s.phase === 'idle' && e.queue.length) earLoad(s, e.queue.shift());
    });
    if (ear !== e) return;
    if (!e.listening && !e.queue.length && e.slots.every(function (s) { return s.phase === 'idle'; })) {
      earStop(null);
      return;
    }
    earPaint();
  }

  function earListen(slot) {
    ear.listening = slot;
    slot.phase = 'listening';
    slot.since = Date.now();
    slot.run = null; slot.busy = false; slot.tried = false; slot.final = false;
    // A second try goes at normal speed: the surest way.
    slot.speed = slot.item.again ? 1 : EAR_SPEED;
    try {
      slot.player.setPlaybackRate(slot.speed);
      slot.player.unMute();
      slot.player.setVolume(100);
      slot.player.playVideo();
    } catch (err) { earDrop(slot, null); }
  }

  // A block of the tab's sound: kept while the item's own video plays.
  function earChunk(ev) {
    var e = ear, slot = e && e.listening;
    if (!slot || !slot.item) return;
    var d = ev.data.d, t = ev.data.t, run = slot.run, speed = 1;
    try { speed = slot.player.getPlaybackRate() || 1; } catch (err) {}
    var own = earOwn(slot);
    // One stretch: the video itself, without a gap, at one speed.
    if (!own || !run || t - run.t !== d.length || speed !== run.speed) {
      slot.run = run = own ? { parts: [], n: 0, t: t, speed: speed } : null;
      if (!own) return;
    }
    run.parts.push(d);
    run.n += d.length;
    run.t = t;
    var music = (run.n / e.rate - EAR_SKIP) * run.speed;
    if (!slot.busy && music >= (slot.tried ? EAR_MOST : EAR_FIRST)) earAnalyse(slot, false);
  }

  function earAnalyse(slot, final) {
    var e = ear, run = slot.run, item = slot.item;
    if (!e || !item) return;
    if (slot.busy) { if (final) slot.final = true; return; }
    var skip = Math.round(EAR_SKIP * e.rate);
    if (!run || (run.n - skip) / e.rate * run.speed < TMIN_SECONDS) {
      if (final) earDone(slot, null);
      return;
    }
    var y = new Float32Array(run.n), o = 0, speed = run.speed;
    run.parts.forEach(function (p) { y.set(p, o); o += p.length; });
    y = y.subarray(skip);
    var music = y.length / e.rate * speed;
    slot.busy = true;
    // Worked out while the sound goes on coming in.
    setTimeout(function () {
      if (ear !== e || slot.item !== item) return;
      var r = tempoOf(resampleTo(y, e.rate, TSR), speed);
      slot.busy = false;
      if (r && r[1] >= SHAKY) earDone(slot, r);
      else if (final || slot.final || music >= EAR_MOST - 1) {
        earDone(slot, r && r[1] >= TMIN_CONFIDENCE ? r : null);
      } else slot.tried = true;  // listen on, to EAR_MOST
    }, 0);
  }

  function earFree(slot) {
    try { slot.player.pauseVideo(); slot.player.mute(); } catch (err) {}
    if (ear && ear.listening === slot) ear.listening = null;
    slot.item = null; slot.phase = 'idle'; slot.run = null; slot.busy = false; slot.final = false;
  }

  function earDone(slot, r) {
    var e = ear, item = slot.item;
    earFree(slot);
    if (r) { heardAdd(item.key, [r[0], r[1], 'h', today()], false); e.found++; }
    else { heardAdd(item.key, [today(), 'beat'], true); e.beatless++; }
    e.done++;
    bpmShow();
    if (heardDirty >= 6) heardSave().catch(function () {});
    earPump();
  }

  // A video that didn't work out. why 'play': it won't play outside YouTube,
  // kept as a miss. null: it didn't get going (or something broke), only
  // skipped this time.
  function earDrop(slot, why) {
    var e = ear, item = slot.item;
    earFree(slot);
    if (!e || !item) return;
    if (why) { heardAdd(item.key, [today(), why], true); e.unplayable++; bpmShow(); }
    else e.skipped++;
    e.done++;
    earPump();
  }

  function earTick() {
    var e = ear;
    if (!e) return;
    var now = Date.now();
    if (!e.slots.some(function (s) { return s.up; })) {
      if (now - e.started > 30000) earStop('The YouTube players didn’t start. Reload the page and try again.');
      return;
    }
    e.slots.forEach(function (s) {
      if (ear !== e || !s.item) return;
      if (s.phase === 'loading') {
        if (earOwn(s)) earHold(s);
        else if (now - s.since > EAR_WAIT) earDrop(s, null);
      } else if (s.phase === 'listening' && !s.busy && now - s.since > EAR_WAIT + EAR_MOST * 1000) {
        var music = s.run ? (s.run.n / e.rate - EAR_SKIP) * s.run.speed : 0;
        if (music >= TMIN_SECONDS) earAnalyse(s, true); else earDrop(s, null);
      }
    });
    // One waiting for the pressed track: on, once that has had its time.
    if (ear === e && !e.listening) earPump();
  }

  function earSummary(e) {
    var parts = [];
    if (e.found) parts.push(e.found + ' BPM' + (e.found === 1 ? '' : 's'));
    if (e.beatless) parts.push(e.beatless + ' without a clear beat');
    if (e.unplayable) parts.push(e.unplayable + ' that won’t play outside YouTube');
    if (e.skipped) parts.push(e.skipped + ' that didn’t start (tried again next time)');
    return parts.length ? 'Measured: ' + parts.join(', ') + '.' : 'Nothing measured.';
  }

  // The end of a round: finished (msg null), stopped, or it couldn't start.
  function earStop(msg) {
    var e = ear;
    if (!e) return;
    ear = null;
    clearInterval(e.timer);
    if (e.stream) e.stream.getTracks().forEach(function (t) { t.stop(); });
    try { e.ctx.close(); } catch (err) {}
    e.slots.forEach(function (s) { try { s.player.destroy(); } catch (err) {} });
    if (e.box && e.box.parentNode) e.box.parentNode.removeChild(e.box);
    earMark();
    var text = msg ? msg + (e.done ? ' ' + earSummary(e) : '') : earSummary(e);
    if (!e.found && !e.beatless && !e.unplayable) { earSay(text, { hide: 12000 }); return; }
    if (!heardConnected()) {
      earSay(text + ' Kept in this browser; connect on the Settings page to have them on your ' +
        'other devices too.', { settings: true, hide: 20000 });
      return;
    }
    earSay(text + ' Saving…', {});
    heardSave().then(function () {
      if (!ear) earSay(text + ' Saved, for all your devices.', { hide: 10000 });
    }, function (err) {
      var m = err && err.message || String(err);
      if (!ear) {
        earSay(text + ' Couldn’t save them for your other devices: ' + (/HTTP 403|Resource not accessible/i.test(m)
          ? 'the connected token may not write to the repository (make one with Contents: Read ' +
            'and write).' : m), { settings: true, hide: 30000 });
      }
    });
  }

  function earPaint() {
    var e = ear;
    if (!e) return;
    var item = e.listening && e.listening.item;
    earSay(!e.slots.length
      ? 'Share this tab to measure ' + e.total + ' track' + (e.total === 1 ? '' : 's') + '…'
      : 'Listening for BPMs · ' + e.done + ' of ' + e.total + ' · ' +
        (item ? item.name : 'loading the next one…') +
        (e.loud ? ' (this browser plays it out loud)' : ''), { stop: true });
    earMark();
  }

  // The "BPM?" of the track being heard pulses and says so.
  function earMark() {
    var now = ear && ear.listening && ear.listening.item ? ear.listening.item.key : null;
    for (var id in askTags) {
      askTags[id].forEach(function (tag) {
        var on = id === now;
        if (on === tag.classList.contains('ear')) return;
        tag.classList.toggle('ear', on);
        tag.textContent = on ? 'listening…' : tag.classList.contains('tried') ? 'no beat' : 'BPM?';
      });
    }
  }

  function earSay(text, opts) {
    if (!earEl) {
      earEl = document.createElement('div');
      earEl.className = 'dg-earbar';
      earEl.setAttribute('role', 'status');
      document.body.appendChild(earEl);
      earEl.addEventListener('click', function (ev) {
        var b = ev.target.closest ? ev.target.closest('button') : null;
        var what = b && b.getAttribute('data-ear');
        if (what === 'stop') earStop('Stopped.');
        else if (what === 'settings') window.open(settingsHref(), '_blank', 'noopener');
        else if (what === 'close') earEl.classList.remove('show');
      });
    }
    var html = '<span class="t">' + esc(text) + '</span>' +
      (opts.settings ? '<button type="button" data-ear="settings">Settings</button>' : '') +
      (opts.stop ? '<button type="button" data-ear="stop">Stop</button>'
        : '<button type="button" data-ear="close" aria-label="Close">×</button>');
    // Only when it says something new: a Stop rebuilt mid-click would miss the click.
    if (earEl.getAttribute('data-was') !== html) {
      earEl.innerHTML = html;
      earEl.setAttribute('data-was', html);
    }
    // Above the player's bar at the bottom, when that is up.
    var bar = document.getElementById('nowbar');
    earEl.style.bottom = (bar && bar.classList.contains('show') ? bar.offsetHeight + 12 : 16) + 'px';
    earEl.classList.add('show');
    clearTimeout(earHideTimer);
    if (opts.hide) earHideTimer = setTimeout(function () { earEl.classList.remove('show'); }, opts.hide);
  }

  // ---- reading the page ----

  // Rough, and only so that a seller pricing in another currency still
  // sorts sensibly against a euro amount. Every store on these pages so
  // far prices in euros; a currency missing here counts as "no price".
  var RATES = { EUR: 1, USD: 0.9, GBP: 1.15, CHF: 1.05, JPY: 0.006 };
  var SYMBOLS = { '€': 'EUR', '$': 'USD', '£': 'GBP', '¥': 'JPY' };

  function readPrice(el) {
    var badge = el.querySelector('.meta .price');
    var text = badge ? badge.textContent.replace(/ /g, ' ') : '';
    var m = /(\d+(?:[.,]\d+)?)/.exec(text);
    if (!m) return null;  // "price on request"
    var code = /\b([A-Z]{3})\b/.exec(text);
    var sym = /[€$£¥]/.exec(text);
    var cur = code ? code[1] : sym ? SYMBOLS[sym[0]] : 'EUR';
    var rate = RATES[cur];
    var value = parseFloat(m[1].replace(',', '.'));
    return rate && isFinite(value) ? Math.round(value * rate * 100) / 100 : null;
  }

  // A Discogs listing, rather than one of the other shops: its label is the
  // exact Discogs name, and it has Have/Want counts.
  function fromDiscogs(el) {
    var link = el.querySelector('.title a');
    return !!link && /discogs\.com/.test(link.getAttribute('href') || '');
  }

  // "Have 1,234 · Want 56" in the fine print: Discogs listings only.
  function readCounts(el) {
    var c = el.querySelector('.fineprint .community');
    var text = c ? c.textContent : '';
    function n(word) {
      var m = new RegExp(word + '\\s+([\\d,.]+)').exec(text);
      return m ? parseInt(m[1].replace(/[,.]/g, ''), 10) : null;
    }
    return { have: n('Have'), want: n('Want') };
  }

  function readYear(el) {
    if (el.hasAttribute('data-year')) {
      var y = parseInt(el.getAttribute('data-year'), 10);
      return y > 1800 ? y : null;
    }
    // Older pages: only a Discogs record's fine print ends in its year
    // ("Label - catno - 1995"); for the shops that last part is a catno.
    if (!fromDiscogs(el)) return null;
    var fp = el.querySelector('.fineprint');
    var first = fp && fp.firstChild;
    if (!first || first.nodeType !== 3) return null;
    var parts = first.nodeValue.replace(/[\s·]+$/, '').split(' - ');
    var last = parts[parts.length - 1].trim();
    return /^(19|20)\d\d$/.test(last) ? parseInt(last, 10) : null;
  }

  // The one Discogs genre with commas of its own.
  var FOLK = 'Folk, World, & Country';

  function readTags(el) {
    var line = el.querySelector('.tags');
    var text = line ? line.textContent.trim() : '';
    if (!text || text === 'untagged' || text === 'new arrival') return [];
    var out = [];
    if (text.indexOf(FOLK) !== -1) { out.push(FOLK); text = text.split(FOLK).join(','); }
    var parts = text.split(',');
    for (var i = 0; i < parts.length; i++) {
      var t = parts[i].trim();
      if (t) out.push(t);
    }
    return out;
  }

  function readPage() {
    var recs = [], sections = [], current = null;
    for (var el = wrap.firstElementChild; el; el = el.nextElementSibling) {
      if (el.tagName === 'H2') {
        var text = el.firstChild && el.firstChild.nodeType === 3 ? el.firstChild : null;
        current = { h2: el, text: text, base: text ? text.nodeValue : '', recs: [] };
        sections.push(current);
        continue;
      }
      if (!el.classList.contains('rec')) continue;
      var counts = readCounts(el), payload = readPayload(el), link = el.querySelector('.title a');
      var rec = { el: el, price: readPrice(el), year: readYear(el), tags: {}, ok: true,
                  labels: readLabels(el), discogs: fromDiscogs(el), mine: null, why: null,
                  gemTag: null, have: counts.have, want: counts.want, bpms: [], bpmTags: [], askTags: [],
                  payload: payload, catno: readCatno(el, payload), trashed: null, bin: null };
      rec.keys = recordKeys(payload ? payload.description : (link ? link.textContent : ''),
                            payload ? payload.url : (link ? link.getAttribute('href') : ''),
                            payload ? payload.release_id : null, rec.catno);
      var names = readTags(el);
      for (var i = 0; i < names.length; i++) rec.tags[norm(names[i])] = names[i];
      recs.push(rec);
      if (current) current.recs.push(rec);
    }
    return { recs: recs, sections: sections };
  }

  // ---- what is set ----

  var MODES = [['any', 'any of'], ['all', 'all of'], ['none', 'none of']];

  // mine: '' (off), 'mine' (only labels you collect) or 'related' (those,
  // their parent labels and sublabels, and labels sharing their artists).
  // mineLast is what the Personal button turns back on.
  // gem: Hidden gems, records few people know (see isGem). have, want and
  // label are the most allowed (null: any); unknown lets records without
  // Discogs counts through.
  var GEM_DEFAULT = { have: 100, want: 100, label: 100 };

  function blank() {
    return { v: 1, on: true, mine: '', mineLast: 'related',
             gem: { on: false, have: GEM_DEFAULT.have, want: GEM_DEFAULT.want,
                    label: GEM_DEFAULT.label, unknown: true },
             price: { min: null, max: null, unknown: true },
             year: { min: null, max: null, unknown: true },
             bpm: { min: null, max: null, unknown: true },
             have: { min: null, max: null, unknown: true },
             want: { min: null, max: null, unknown: true, more: false },
             genre: { join: 'and', rules: [] } };
  }

  function num(v) {
    if (typeof v === 'string') v = v.trim() === '' ? NaN : parseFloat(v.replace(',', '.'));
    return typeof v === 'number' && isFinite(v) ? v : null;
  }

  function load() {
    var s = blank(), raw = null;
    try { raw = JSON.parse(localStorage.getItem(KEY) || 'null'); } catch (err) {}
    if (!raw || typeof raw !== 'object') return s;
    s.on = raw.on !== false;
    s.mine = raw.mine === 'mine' || raw.mine === 'related' ? raw.mine : '';
    s.mineLast = raw.mineLast === 'mine' ? 'mine' : 'related';
    var gm = raw.gem || {};
    s.gem.on = gm.on === true;
    s.gem.unknown = gm.unknown !== false;
    ['have', 'want', 'label'].forEach(function (k) {
      // Emptied on purpose is null (any); never set is the default.
      if (k in gm) s.gem[k] = num(gm[k]);
    });
    ['price', 'year', 'bpm', 'have', 'want'].forEach(function (k) {
      var r = raw[k] || {};
      s[k] = { min: num(r.min), max: num(r.max), unknown: r.unknown !== false };
    });
    // One box says whether records without Discogs counts stay: both ranges follow it.
    s.want.unknown = s.have.unknown;
    s.want.more = (raw.want || {}).more === true;
    var g = raw.genre || {};
    s.genre.join = g.join === 'or' ? 'or' : 'and';
    (Array.isArray(g.rules) ? g.rules : []).forEach(function (r) {
      if (!r || !Array.isArray(r.tags)) return;
      var tags = [];
      r.tags.forEach(function (t) {
        var k = t && norm(t.k);
        if (k && !tags.some(function (x) { return x.k === k; })) {
          tags.push({ k: k, label: String(t.label || k) });
        }
      });
      if (tags.length) {
        s.genre.rules.push({ mode: r.mode === 'all' || r.mode === 'none' ? r.mode : 'any', tags: tags });
      }
    });
    return s;
  }

  function rangeSet(r) { return r.min != null || r.max != null || !r.unknown; }
  function liveRules() { return state.genre.rules.filter(function (r) { return r.tags.length; }); }
  function hasCriteria() {
    return !!state.mine || state.gem.on || rangeSet(state.price) || rangeSet(state.year) ||
      rangeSet(state.bpm) || rangeSet(state.have) || rangeSet(state.want) || state.want.more ||
      liveRules().length > 0;
  }
  function isLive() { return state.on && hasCriteria(); }

  function save() {
    state.live = isLive();
    try { localStorage.setItem(KEY, JSON.stringify(state)); } catch (err) {}
  }

  // ---- matching ----

  function inRange(r, v) {
    if (v == null) return r.unknown;
    var lo = r.min, hi = r.max;
    if (lo != null && hi != null && lo > hi) { var t = lo; lo = hi; hi = t; }
    return (lo == null || v >= lo) && (hi == null || v <= hi);
  }

  function ruleOk(rule, rec) {
    var hits = 0;
    for (var i = 0; i < rule.tags.length; i++) if (rec.tags[rule.tags[i].k]) hits++;
    if (rule.mode === 'all') return hits === rule.tags.length;
    if (rule.mode === 'none') return hits === 0;
    return hits > 0;
  }

  function genreOk(rec, rules) {
    if (!rules.length) return true;
    var any = state.genre.join === 'or';
    for (var i = 0; i < rules.length; i++) {
      if (ruleOk(rules[i], rec) === any) return any;
    }
    return !any;
  }

  // While labels.json is on its way nothing passes Personal (the page waits,
  // and the player preloads nothing it would hide a moment later); without
  // the file Personal cannot judge anything, so it lets everything through.
  function mineOk(rec) {
    if (!state.mine || LAB === false) return true;
    return LAB !== null && mineAllowed(rec);
  }

  // Hidden gems wait for labels.json too: it holds the size of the labels.
  function mineWaiting() { return isLive() && (!!state.mine || state.gem.on) && LAB === null; }

  // ---- hidden gems ----

  // Releases of the record's label on Discogs, when labels.json knows them.
  function labelSize(rec) { return rec.mine && rec.mine.entry.nr ? rec.mine.entry.nr : null; }

  // A record few people know: at most so many people have it and want it on
  // Discogs, on a label with at most so many releases. Shops other than
  // Discogs give no counts: those records count when "unknown" is ticked. A
  // label labels.json has no size for counts as small: little being known
  // about it is just what a hidden gem has.
  function isGem(rec) {
    var g = state.gem, nr = labelSize(rec);
    if (rec.have == null && rec.want == null) {
      if (!g.unknown) return false;
    } else if ((g.have != null && rec.have != null && rec.have > g.have) ||
               (g.want != null && rec.want != null && rec.want > g.want)) {
      return false;
    }
    return g.label == null || nr == null || nr <= g.label;
  }

  function gemOk(rec) { return LAB !== null && isGem(rec); }

  function matches(rec, rules) {
    if (!mineOk(rec)) return false;
    if (state.gem.on && !gemOk(rec)) return false;
    if (rangeSet(state.price) && !inRange(state.price, rec.price)) return false;
    if (rangeSet(state.year) && !inRange(state.year, rec.year)) return false;
    if (rangeSet(state.bpm) && !bpmOk(rec)) return false;
    if (rangeSet(state.have) && !inRange(state.have, rec.have)) return false;
    if (rangeSet(state.want) && !inRange(state.want, rec.want)) return false;
    if (state.want.more && !wantedMore(rec)) return false;
    return genreOk(rec, rules);
  }

  // More people looking for it than owning it: sought after, and often scarce.
  // A record without Discogs counts goes with the "without counts" box.
  function wantedMore(rec) {
    if (rec.have == null && rec.want == null) return state.have.unknown;
    return (rec.want || 0) > (rec.have || 0);
  }

  // ---- the page itself ----

  var data, recs, sections, state, mount, els, active = 0, showAll = false;
  var tagList = [], tagByKey = {}, decades = [], priceRange = null;
  var unknownPrice = 0, unknownYear = 0, unknownCounts = 0, thisYear = new Date().getFullYear();
  var countMax = { have: 0, want: 0 };

  function start() {
    data = readPage();
    recs = data.recs; sections = data.sections;
    mount = document.getElementById('dgfilter');
    if (!recs.length) {
      if (mount) mount.parentNode.removeChild(mount);
      return;
    }
    if (!mount) {
      mount = document.createElement('div');
      mount.id = 'dgfilter';
      mount.className = 'dgf';
      var sub = wrap.querySelector('.sub');
      wrap.insertBefore(mount, sub ? sub.nextSibling : wrap.firstChild);
    }
    summarisePage();
    state = load();
    active = Math.max(0, state.genre.rules.length - 1);
    build();
    addBins();
    document.addEventListener('click', onBin);
    document.addEventListener('click', onAsk);
    // Pressing play needs the tab's sound back: listening stops.
    document.addEventListener('digest:play', function () {
      if (ear) earStop('Stopped measuring: you started a track. What was measured is kept.');
    });
    // Whatever was measured and not yet saved, before the page goes away.
    document.addEventListener('visibilitychange', function () {
      if (document.hidden) heardSave().catch(function () {});
    });
    apply();
    loadLabels(labelsLoaded);
    loadBpm(bpmLoaded);
    loadHeard(heardLoaded);
    loadTrash(trashLoaded);
  }

  function summarisePage() {
    var counts = {}, byDecade = {}, lo = null, hi = null;
    recs.forEach(function (rec) {
      for (var k in rec.tags) {
        var c = counts[k] || (counts[k] = { k: k, n: 0, names: {} });
        c.n++;
        c.names[rec.tags[k]] = (c.names[rec.tags[k]] || 0) + 1;
      }
      if (rec.price == null) unknownPrice++;
      else { lo = lo == null ? rec.price : Math.min(lo, rec.price); hi = hi == null ? rec.price : Math.max(hi, rec.price); }
      if (rec.year == null) unknownYear++;
      else { var d = Math.floor(rec.year / 10) * 10; byDecade[d] = (byDecade[d] || 0) + 1; }
      if (rec.have == null && rec.want == null) unknownCounts++;
      if (rec.have != null) countMax.have = Math.max(countMax.have, rec.have);
      if (rec.want != null) countMax.want = Math.max(countMax.want, rec.want);
    });
    for (var k in counts) {
      // Shown the way most of the page writes it, capitals first: clone.nl's
      // "house" and Discogs' "House" are one genre here.
      var names = Object.keys(counts[k].names).sort(function (a, b) {
        var ca = a !== a.toLowerCase(), cb = b !== b.toLowerCase();
        return ca !== cb ? (ca ? -1 : 1) : counts[k].names[b] - counts[k].names[a];
      });
      counts[k].label = names[0];
      tagList.push(counts[k]);
      tagByKey[k] = counts[k];
    }
    tagList.sort(function (a, b) { return b.n - a.n || (a.label < b.label ? -1 : 1); });
    decades = Object.keys(byDecade).map(Number).sort(function (a, b) { return b - a; })
      .map(function (d) { return { d: d, n: byDecade[d] }; });
    priceRange = lo == null ? null : { lo: Math.floor(lo), hi: Math.ceil(hi) };
  }

  function label(t) { return tagByKey[t.k] ? tagByKey[t.k].label : t.label; }

  var ICON_FILTER = '<svg viewBox="0 0 24 24" width="13" height="13" aria-hidden="true" ' +
    'focusable="false"><path fill="currentColor" d="M3 4h18l-7 8.5V19l-4 2v-8.5z"/></svg>';
  var ICON_CHEV = '<svg class="dgf-chev" viewBox="0 0 24 24" width="12" height="12" ' +
    'aria-hidden="true" focusable="false"><path fill="currentColor" d="M7 9l5 6 5-6z"/></svg>';
  var ICON_SPARK = '<svg viewBox="0 0 24 24" width="13" height="13" aria-hidden="true" ' +
    'focusable="false"><path fill="currentColor" d="M12 2l2.6 7.4L22 12l-7.4 2.6L12 22l-2.6-7.4L2 12l7.4-2.6z"/></svg>';
  var ICON_GEM = '<svg viewBox="0 0 24 24" width="13" height="13" aria-hidden="true" ' +
    'focusable="false"><path fill="currentColor" d="M7 3h10l5 6.5L12 21 2 9.5z"/></svg>';

  function gemInput(key, label) {
    return '<input type="number" inputmode="numeric" min="0" step="1" data-f="gem.' + key +
      '" placeholder="any" aria-label="' + label + '">';
  }

  var RANGE_NAMES = { bpm: 'BPM', have: 'haves', want: 'wants' };

  function rangeInputs(key, unit, step) {
    function box(which, ph) {
      return '<label>' + (unit ? '<span>' + unit + '</span>' : '') +
        '<input type="number" inputmode="' + (key === 'price' ? 'decimal' : 'numeric') +
        '" min="0" step="' + step + '" data-f="' +
        key + '.' + which + '" placeholder="' + ph + '" aria-label="' +
        (which === 'min' ? 'Lowest ' : 'Highest ') + (RANGE_NAMES[key] || key) + '"></label>';
    }
    // The page's own lowest and highest, as a hint of what is there (the
    // tempo's come in with bpm/<day>.json, see bpmLoaded).
    var lo, hi;
    if (key === 'price') { lo = priceRange ? priceRange.lo : ''; hi = priceRange ? priceRange.hi : ''; }
    else if (key === 'year') { lo = decades.length ? decades[decades.length - 1].d : ''; hi = thisYear; }
    else if (key === 'have' || key === 'want') { lo = 0; hi = countMax[key] || ''; }
    else { lo = ''; hi = ''; }
    return '<div class="dgf-range">' + box('min', lo) + '<span>to</span>' +
      box('max', hi) + '</div>';
  }

  function build() {
    mount.innerHTML =
      '<div class="dgf-bar">' +
        '<button type="button" class="dgf-toggle" aria-expanded="false" aria-controls="dgf-panel">' +
          ICON_FILTER + '<span>Filter</span><span class="dgf-n" hidden></span>' + ICON_CHEV +
        '</button>' +
        '<button type="button" class="dgf-mine" aria-pressed="false" ' +
          'title="Only records on your labels, with the reason on each">' +
          ICON_SPARK + '<span>Personal</span></button>' +
        '<button type="button" class="dgf-gem" aria-pressed="false" ' +
          'title="Only records few people have or want, on small labels">' +
          ICON_GEM + '<span>Gems</span></button>' +
        '<span class="dgf-summary"></span>' +
        '<span class="dgf-count" aria-live="polite"></span>' +
        '<button type="button" class="dgf-onoff" hidden></button>' +
      '</div>' +
      '<div class="dgf-panel" id="dgf-panel" hidden>' +
        '<section class="dgf-sec"><h3>Personal</h3>' +
          '<span class="dgf-seg" data-seg="mine"><button type="button" data-v="">Off</button>' +
          '<button type="button" data-v="mine">My labels</button>' +
          '<button type="button" data-v="related">+ related</button></span>' +
          '<p class="dgf-hint dgf-mynote"></p>' +
        '</section>' +
        '<section class="dgf-sec"><h3>Hidden gems</h3>' +
          '<span class="dgf-seg" data-seg="gem"><button type="button" data-v="">Off</button>' +
          '<button type="button" data-v="on">On</button></span>' +
          '<div class="dgf-gemrows">' +
            '<label>At most ' + gemInput('have', 'Most haves') + ' haves</label>' +
            '<label>and ' + gemInput('want', 'Most wants') + ' wants on Discogs,</label>' +
            '<label>on a label with at most ' + gemInput('label', 'Most releases of the label') +
              ' releases</label>' +
          '</div>' +
          '<label class="dgf-check" data-unknown="gem"><input type="checkbox" data-f="gem.unknown">' +
          '<span>Also records without Discogs counts</span><span class="c"></span></label>' +
          '<p class="dgf-hint dgf-gemnote"></p>' +
        '</section>' +
        '<section class="dgf-sec"><h3>Haves &amp; wants</h3>' +
          '<div class="dgf-countrow"><span class="dgf-countname">Haves</span>' +
            rangeInputs('have', '', '1') + '</div>' +
          '<div class="dgf-chips" data-chips="have"></div>' +
          '<div class="dgf-countrow"><span class="dgf-countname">Wants</span>' +
            rangeInputs('want', '', '1') + '</div>' +
          '<div class="dgf-chips" data-chips="want"></div>' +
          '<label class="dgf-check" data-unknown="have"><input type="checkbox" data-f="have.unknown">' +
          '<span>Also records without Discogs counts</span><span class="c"></span></label>' +
          '<p class="dgf-hint dgf-countnote">Only Discogs listings have these: haves are the people ' +
            'who own the record, wants the people looking for it. More wants than haves usually ' +
            'means it is sought after and hard to find.</p>' +
        '</section>' +
        '<section class="dgf-sec"><h3>Price</h3>' + rangeInputs('price', '€', 'any') +
          '<div class="dgf-chips" data-chips="price"></div>' +
          '<label class="dgf-check" data-unknown="price"><input type="checkbox" data-f="price.unknown">' +
          '<span>Also records without a price</span><span class="c"></span></label>' +
        '</section>' +
        '<section class="dgf-sec"><h3>Release year</h3>' + rangeInputs('year', '', '1') +
          '<div class="dgf-chips" data-chips="year"></div>' +
          '<label class="dgf-check" data-unknown="year"><input type="checkbox" data-f="year.unknown">' +
          '<span>Also records without a year</span><span class="c"></span></label>' +
        '</section>' +
        '<section class="dgf-sec"><h3>BPM</h3>' + rangeInputs('bpm', '', '1') +
          '<div class="dgf-chips" data-chips="bpm"></div>' +
          '<label class="dgf-check" data-unknown="bpm"><input type="checkbox" data-f="bpm.unknown">' +
          '<span>Also records without a BPM</span><span class="c"></span></label>' +
          '<p class="dgf-hint dgf-bpmnote"></p>' +
        '</section>' +
        '<section class="dgf-sec"><h3>Genres &amp; styles</h3>' +
          '<div class="dgf-rules"></div>' +
          '<div class="dgf-ruleactions">' +
            '<button type="button" class="dgf-link" data-act="add">+ Add a rule</button>' +
            '<span class="dgf-join" hidden>Rules combine with ' +
              '<span class="dgf-seg" data-seg="join"><button type="button" data-v="and">AND</button>' +
              '<button type="button" data-v="or">OR</button></span></span>' +
          '</div>' +
          '<div class="dgf-formula"></div>' +
          '<input type="search" class="dgf-find" placeholder="Find a genre or style" ' +
            'aria-label="Find a genre or style">' +
          '<div class="dgf-chips dgf-palette"></div>' +
          '<button type="button" class="dgf-link dgf-more" data-act="more" hidden></button>' +
        '</section>' +
        '<div class="dgf-foot">' +
          '<button type="button" class="dgf-reset" data-act="reset">Clear all</button>' +
          '<button type="button" class="dgf-link" data-act="undo" hidden>Undo</button>' +
          '<span class="dgf-note">Kept in this browser, and used on every day’s page.</span>' +
        '</div>' +
      '</div>' +
      '<p class="dgf-empty" hidden>Nothing on this page matches the filter. ' +
        '<button type="button" class="dgf-link" data-act="off">Show everything</button></p>';
    els = {
      toggle: mount.querySelector('.dgf-toggle'), n: mount.querySelector('.dgf-n'),
      summary: mount.querySelector('.dgf-summary'), count: mount.querySelector('.dgf-count'),
      onoff: mount.querySelector('.dgf-onoff'), panel: mount.querySelector('.dgf-panel'),
      rules: mount.querySelector('.dgf-rules'), join: mount.querySelector('.dgf-join'),
      formula: mount.querySelector('.dgf-formula'), find: mount.querySelector('.dgf-find'),
      palette: mount.querySelector('.dgf-palette'), more: mount.querySelector('.dgf-more'),
      empty: mount.querySelector('.dgf-empty'), undo: mount.querySelector('[data-act="undo"]'),
      mine: mount.querySelector('.dgf-mine'), mineSeg: mount.querySelector('[data-seg="mine"]'),
      mynote: mount.querySelector('.dgf-mynote'),
      gem: mount.querySelector('.dgf-gem'), gemSeg: mount.querySelector('[data-seg="gem"]'),
      gemnote: mount.querySelector('.dgf-gemnote'), bpmnote: mount.querySelector('.dgf-bpmnote')
    };
    mount.addEventListener('click', onClick);
    mount.addEventListener('input', onInput);
    mount.addEventListener('change', onInput);
    mount.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape' && !els.panel.hidden) { openPanel(false); els.toggle.focus(); }
    });
  }

  function openPanel(open) {
    els.panel.hidden = !open;
    els.toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
  }

  // ---- reacting to the controls ----

  // What "Clear all" threw away, until the next change: a combination of
  // rules is work to put back together after a slip of the finger.
  var typing = null, undoState = null;

  function onInput(ev) {
    var t = ev.target;
    if (t === els.find) { renderPalette(); return; }
    var f = t.getAttribute('data-f');
    if (!f) return;
    undoState = null;
    var parts = f.split('.'), group = state[parts[0]];
    // Changing what makes a gem means you want to see them.
    if (parts[0] === 'gem') { group.on = true; state.on = true; }
    if (parts[1] === 'unknown') {
      group.unknown = t.checked;
      // Haves and wants share the one box: a record has both counts or neither.
      if (parts[0] === 'have') state.want.unknown = t.checked;
      apply();
      return;
    }
    group[parts[1]] = num(t.value);
    // Typing "1" on the way to "15" should not empty the page first.
    clearTimeout(typing);
    typing = setTimeout(apply, ev.type === 'change' ? 0 : 350);
  }

  function onClick(ev) {
    var t = ev.target;
    var btn = t.closest ? t.closest('button') : null;
    var rule = t.closest ? t.closest('.dgf-rule') : null;
    var ri = rule ? parseInt(rule.getAttribute('data-rule'), 10) : -1;
    if (!btn) {
      if (rule && ri !== active) { active = ri; render(); }
      return;
    }
    var act = btn.getAttribute('data-act');
    if (btn === els.toggle) { openPanel(els.panel.hidden); return; }
    if (act === 'more') { showAll = !showAll; renderPalette(); return; }
    if (act === 'trash') { showTrash = !showTrash; apply(); return; }
    if (act === 'hear') { earBegin(null); return; }
    if (act === 'undo') {
      if (undoState) state = undoState;
      undoState = null;
      active = Math.max(0, state.genre.rules.length - 1);
      syncInputs(true); apply(); return;
    }
    var keep = null;
    if (act === 'reset') {
      keep = hasCriteria() ? JSON.parse(JSON.stringify(state)) : null;
      state = blank(); active = 0; showAll = false; els.find.value = '';
      syncInputs(true);
    }
    undoState = keep;
    if (act === 'reset') { apply(); return; }
    if (btn === els.onoff) { state.on = !state.on; apply(); return; }
    if (act === 'off') { state.on = false; apply(); return; }
    if (btn === els.mine) {
      if (state.mine && state.on) state.mine = '';
      else { state.mine = state.mineLast; state.on = true; }
      apply();
      return;
    }
    if (btn === els.gem) {
      if (state.gem.on && state.on) state.gem.on = false;
      else { state.gem.on = true; state.on = true; }
      apply();
      return;
    }
    if (act === 'add') {
      var rules = state.genre.rules;
      if (!rules.length || rules[rules.length - 1].tags.length) rules.push({ mode: 'any', tags: [] });
      active = rules.length - 1;
      render();
      return;
    }
    var seg = btn.parentNode && btn.parentNode.getAttribute('data-seg');
    if (seg === 'join') { state.genre.join = btn.getAttribute('data-v'); apply(); return; }
    if (seg === 'mine') {
      state.mine = btn.getAttribute('data-v');
      if (state.mine) { state.mineLast = state.mine; state.on = true; }
      apply();
      return;
    }
    if (seg === 'gem') {
      state.gem.on = btn.getAttribute('data-v') === 'on';
      if (state.gem.on) state.on = true;
      apply();
      return;
    }
    if (seg === 'mode' && ri !== -1) {
      state.genre.rules[ri].mode = btn.getAttribute('data-v');
      active = ri;
      apply();
      return;
    }
    if (btn.hasAttribute('data-del')) {
      state.genre.rules.splice(ri, 1);
      active = Math.max(0, Math.min(active > ri ? active - 1 : active, state.genre.rules.length - 1));
      apply();
      return;
    }
    if (btn.hasAttribute('data-untag')) {
      var k = btn.getAttribute('data-untag');
      var r = state.genre.rules[ri];
      r.tags = r.tags.filter(function (x) { return x.k !== k; });
      active = ri;
      apply();
      return;
    }
    if (btn.hasAttribute('data-tag')) { toggleTag(btn.getAttribute('data-tag')); return; }
    if (btn.hasAttribute('data-pmax')) {
      var v = parseFloat(btn.getAttribute('data-pmax'));
      var same = state.price.max === v && state.price.min == null;
      state.price.min = null; state.price.max = same ? null : v;
      syncInputs(true); apply(); return;
    }
    if (btn.hasAttribute('data-ymin')) {
      var lo = parseInt(btn.getAttribute('data-ymin'), 10);
      var hiAttr = btn.getAttribute('data-ymax');
      var hi = hiAttr ? parseInt(hiAttr, 10) : null;
      var on = state.year.min === lo && state.year.max === hi;
      state.year.min = on ? null : lo; state.year.max = on ? null : hi;
      syncInputs(true); apply(); return;
    }
    if (btn.hasAttribute('data-bmin')) {
      var bl = parseInt(btn.getAttribute('data-bmin'), 10);
      var bh = parseInt(btn.getAttribute('data-bmax'), 10);
      var band = state.bpm.min === bl && state.bpm.max === bh;
      state.bpm.min = band ? null : bl; state.bpm.max = band ? null : bh;
      syncInputs(true); apply(); return;
    }
    if (btn.hasAttribute('data-hmax')) {
      var hm = parseInt(btn.getAttribute('data-hmax'), 10);
      var few = state.have.max === hm && state.have.min == null;
      state.have.min = null; state.have.max = few ? null : hm;
      syncInputs(true); apply(); return;
    }
    if (btn.hasAttribute('data-wmin')) {
      var wm = parseInt(btn.getAttribute('data-wmin'), 10);
      var many = state.want.min === wm && state.want.max == null;
      state.want.max = null; state.want.min = many ? null : wm;
      syncInputs(true); apply(); return;
    }
    if (btn.hasAttribute('data-wmore')) { state.want.more = !state.want.more; apply(); return; }
  }

  function toggleTag(k) {
    var rules = state.genre.rules;
    if (!rules.length) { rules.push({ mode: 'any', tags: [] }); active = 0; }
    var r = rules[Math.min(active, rules.length - 1)];
    var had = r.tags.some(function (x) { return x.k === k; });
    r.tags = had ? r.tags.filter(function (x) { return x.k !== k; })
                 : r.tags.concat([{ k: k, label: tagByKey[k] ? tagByKey[k].label : k }]);
    apply();
  }

  function syncInputs(force) {
    var inputs = mount.querySelectorAll('input[data-f]');
    for (var i = 0; i < inputs.length; i++) {
      var p = inputs[i].getAttribute('data-f').split('.'), v = state[p[0]][p[1]];
      if (p[1] === 'unknown') { inputs[i].checked = v; continue; }
      if (!force && inputs[i] === document.activeElement) continue;
      inputs[i].value = v == null ? '' : String(v);
    }
  }

  // ---- applying it ----

  function apply() {
    clearTimeout(typing);
    tipHide();
    var live = isLive(), rules = liveRules(), shown = 0, kept = 0;
    // Nothing left to show again: the next record thrown out simply goes.
    if (showTrash && !trashedCount()) showTrash = false;
    for (var i = 0; i < recs.length; i++) {
      // Thrown out is out, filter or no filter; shown again only to restore it.
      recs[i].ok = !recs[i].trashed && (!live || matches(recs[i], rules));
      if (recs[i].ok) shown++;
      if (!recs[i].trashed) kept++;
    }
    for (var j = 0; j < recs.length; j++) {
      var bin = !!recs[j].trashed;
      recs[j].el.classList.toggle('dg-out', !(recs[j].ok || (showTrash && bin)));
      recs[j].el.classList.toggle('dg-trashed', bin);
    }
    // The reason tags show while Personal is filtering, on what it let through.
    var why = live && !!state.mine && !!LAB;
    // With a BPM range set, the tracks in it light up: which one on the record matched.
    var tempo = live && rangeSet(state.bpm) && (state.bpm.min != null || state.bpm.max != null);
    for (var w = 0; w < recs.length; w++) {
      if (recs[w].why) recs[w].why.hidden = !(why && recs[w].ok && mineAllowed(recs[w]));
      if (recs[w].gemTag) recs[w].gemTag.hidden = !isGem(recs[w]);
      for (var b = 0; b < recs[w].bpmTags.length; b++) {
        var bt = recs[w].bpmTags[b];
        bt.el.classList.toggle('in', tempo && inRange(state.bpm, bt.b));
      }
    }
    sections.forEach(function (s) {
      // n: what the filter lets through; all: what is not thrown out.
      var n = 0, all = 0, seen = 0;
      for (var k = 0; k < s.recs.length; k++) {
        if (s.recs[k].ok) n++;
        if (!s.recs[k].trashed) all++;
        if (!s.recs[k].el.classList.contains('dg-out')) seen++;
      }
      s.h2.classList.toggle('dg-out', s.recs.length > 0 && seen === 0);
      if (s.text) {
        var count = live && n !== all ? n + '/' + all : String(all);
        s.text.nodeValue = count === String(s.recs.length) ? s.base
          : s.base.replace(/(\d+)(\s*)$/, count + '$2');
      }
    });
    save();
    render(shown);
    try {
      document.dispatchEvent(new CustomEvent('digest:filter',
        { detail: { shown: shown, total: kept } }));
    } catch (err) {}
  }

  function render(shown) {
    if (shown === undefined) {
      shown = 0;
      for (var i = 0; i < recs.length; i++) if (recs[i].ok) shown++;
    }
    var live = isLive(), set = hasCriteria();
    var parts = summaryParts();
    els.n.hidden = !parts.length;
    els.n.textContent = String(parts.length);
    els.summary.textContent = parts.length ? parts.join(' · ') : 'price, year, BPM, genres';
    els.summary.classList.toggle('off', set && !state.on);
    els.summary.title = els.summary.textContent;
    var busy = mineWaiting() || bpmWaiting();
    var gone = trashedCount(), kept = recs.length - gone;
    els.count.innerHTML = busy ? (mineWaiting() ? 'loading your labels…' : 'loading the BPM…') :
      (live ? '<b>' + shown + '</b> of ' + kept : kept + ' record' + (kept === 1 ? '' : 's')) +
      (gone ? ' · <button type="button" class="dgf-link dgf-trashlink" data-act="trash" ' +
        'aria-pressed="' + (showTrash ? 'true' : 'false') + '" title="' + (showTrash
          ? 'Hide the records you threw out again'
          : 'Show the records you threw out, to restore one') + '">' +
        (showTrash ? 'hide the ' + gone + ' thrown out' : gone + ' thrown out') + '</button>' : '');
    els.onoff.hidden = !set;
    els.onoff.textContent = state.on ? 'On' : 'Off';
    els.onoff.setAttribute('aria-pressed', state.on ? 'true' : 'false');
    els.onoff.title = state.on ? 'Turn the filter off (keeps what is set)' : 'Turn the filter back on';
    els.empty.hidden = busy || !(live && shown === 0);
    els.undo.hidden = !undoState;
    renderMine();
    renderGem();
    renderBpm();
    renderChips();
    renderRules();
    renderPalette();
    syncInputs(false);
  }

  function renderMine() {
    // Without labels.json on the site there is nothing to be personal with.
    els.mine.hidden = LAB === false && !state.mine;
    els.mine.setAttribute('aria-pressed', state.mine && state.on ? 'true' : 'false');
    var segs = els.mineSeg.querySelectorAll('button');
    for (var s = 0; s < segs.length; s++) {
      segs[s].setAttribute('aria-pressed', segs[s].getAttribute('data-v') === state.mine ? 'true' : 'false');
    }
    if (LAB === null) { els.mynote.textContent = 'Loading your labels…'; return; }
    if (LAB === false) {
      els.mynote.textContent = 'No label list on this site yet: it is made on your pc ' +
        '(labeldb, see its README) and published as labels.json.';
      return;
    }
    var own = 0, rel = 0;
    for (var i = 0; i < recs.length; i++) {
      if (!recs[i].mine) continue;
      if (recs[i].mine.entry.t === 'c') own++; else rel++;
    }
    var c = LAB.count || {}, f = LAB.from || {};
    els.mynote.innerHTML =
      'On this page: <b>' + own + '</b> on your labels, <b>' + rel + '</b> on related ones. ' +
      'Your labels (' + (c.collection || 0) + ') come from ' + (f.spotify_playlists || 0) +
      ' Spotify house playlists, ' + (f.soundcloud_likes || 0) + ' SoundCloud likes and your ♥ here; ' +
      'related (' + ((c.family || 0) + (c.related || 0)) + ') are their parent labels and sublabels, ' +
      'and labels that share artists with them on Discogs.' +
      (LAB.built ? ' Updated ' + esc(LAB.built) + '.' : '') +
      ' Point at (or tap) the tags on a record for the full reason.';
  }

  function renderGem() {
    els.gem.setAttribute('aria-pressed', state.gem.on && state.on ? 'true' : 'false');
    var segs = els.gemSeg.querySelectorAll('button');
    for (var s = 0; s < segs.length; s++) {
      var on = segs[s].getAttribute('data-v') === 'on';
      segs[s].setAttribute('aria-pressed', on === state.gem.on ? 'true' : 'false');
    }
    var n = 0, mine = 0;
    if (LAB !== null) {
      for (var i = 0; i < recs.length; i++) {
        if (!isGem(recs[i])) continue;
        n++;
        if (recs[i].mine) mine++;
      }
    }
    els.gemnote.innerHTML = (LAB === null ? 'Counting… ' : 'On this page: <b>' + n + '</b>' +
      (LAB ? ', <b>' + mine + '</b> of them on your labels or related ones' : '') + '. ') +
      'Haves are the people who own a record on Discogs, wants the people looking for it: few ' +
      'of both, on a small label, means few know it. A label your list has no size for counts ' +
      'as small, since little is known about it. Turn Personal on as well for the gems on your ' +
      'labels and related ones.';
  }

  function renderBpm() {
    if (!bpmIn()) { els.bpmnote.textContent = 'Loading the BPM…'; return; }
    var n = tracksAsk, them = n === 1 ? 'it' : 'them', ask = '';
    if (n && canHear()) {
      ask = ' <b>' + n + '</b> YouTube track' + (n === 1 ? ' has' : 's have') + ' none: ' +
        '<button type="button" class="dgf-link" data-act="hear">measure ' + them + ' here</button>, ' +
        'from the video itself. Chrome asks to share this tab; the page then plays ' + them +
        ' silently, about ' + earMinutes(n) + ' in all, and listens.';
    } else if (n) {
      ask = ' The ' + n + ' YouTube track' + (n === 1 ? '' : 's') + ' without one can be ' +
        'measured from the video itself in Chrome or Edge on a computer.';
    }
    if (!tracksBpm && BPM === false) {
      els.bpmnote.innerHTML = 'No BPM measured for this page yet: they are added by the ' +
        'daily run (track_bpm.py), a few minutes after the page itself.' + ask;
      return;
    }
    els.bpmnote.innerHTML = 'On this page <b>' + tracksBpm + '</b> of ' + tracksAll +
      ' tracks have a BPM. It is measured from the shop’s own clip, else from the ' +
      '30-second preview Deezer has of the same track, else from the video itself, played ' +
      'here in a browser. ≈ marks a shaky reading. Point at a BPM to see what was measured.' + ask;
  }

  function bpmText() {
    var r = state.bpm, lo = r.min, hi = r.max, t = '';
    if (lo != null && hi != null) t = Math.min(lo, hi) + '–' + Math.max(lo, hi) + ' BPM';
    else if (lo != null) t = '≥ ' + lo + ' BPM';
    else if (hi != null) t = '≤ ' + hi + ' BPM';
    if (!r.unknown) t = t ? t + ' (measured)' : 'BPM measured';
    return t;
  }

  function summaryParts() {
    var out = [];
    if (state.mine) out.push(state.mine === 'related' ? 'my labels + related' : 'my labels');
    if (state.gem.on) out.push('hidden gems');
    var p = rangeText(state.price, money, 'priced');
    if (p) out.push(p);
    var y = rangeText(state.year, String, 'year known');
    if (y) out.push(y);
    var b = bpmText();
    if (b) out.push(b);
    var c = countsText();
    if (c) out.push(c);
    var rules = liveRules();
    if (rules.length) out.push(formula(rules, false));
    return out;
  }

  // "≤ 50 haves, wants > haves": one part for both counts, as they share the box.
  function countsText() {
    var out = [];
    [['have', 'haves'], ['want', 'wants']].forEach(function (k) {
      var r = state[k[0]], lo = r.min, hi = r.max;
      if (lo != null && hi != null) out.push(Math.min(lo, hi) + '–' + Math.max(lo, hi) + ' ' + k[1]);
      else if (lo != null) out.push('≥ ' + lo + ' ' + k[1]);
      else if (hi != null) out.push('≤ ' + hi + ' ' + k[1]);
    });
    if (state.want.more) out.push('wants > haves');
    var t = out.join(', ');
    if (!state.have.unknown) t = t ? t + ' (Discogs)' : 'Discogs counts only';
    return t;
  }

  function rangeText(r, fmt, knownOnly) {
    var lo = r.min, hi = r.max, t = '';
    if (lo != null && hi != null) t = fmt(Math.min(lo, hi)) + '–' + fmt(Math.max(lo, hi));
    else if (lo != null) t = '≥ ' + fmt(lo);
    else if (hi != null) t = '≤ ' + fmt(hi);
    if (!r.unknown) t = t ? t + ' (' + knownOnly + ')' : knownOnly + ' only';
    return t;
  }

  function formula(rules, rich) {
    function op(word) { return rich ? ' <b>' + word + '</b> ' : ' ' + word + ' '; }
    function name(t) { return rich ? '<i>' + esc(label(t)) + '</i>' : label(t); }
    var text = rules.map(function (r) {
      var names = r.tags.map(name);
      var inner = names.join(op(r.mode === 'all' ? 'AND' : 'OR'));
      if (names.length > 1 && (rules.length > 1 || r.mode === 'none')) inner = '(' + inner + ')';
      return r.mode === 'none' ? (rich ? '<b>NOT</b> ' : 'NOT ') + inner : inner;
    });
    return text.join(op(state.genre.join === 'or' ? 'OR' : 'AND'));
  }

  function chip(attrs, text, pressed, count) {
    return '<button type="button" class="dgf-chip" ' + attrs + ' aria-pressed="' +
      (pressed ? 'true' : 'false') + '">' + text +
      (count != null ? '<span class="c">' + count + '</span>' : '') + '</button>';
  }

  function renderChips() {
    var priceBox = mount.querySelector('[data-chips="price"]');
    var maxes = [10, 15, 20, 30, 50].filter(function (v) {
      return !priceRange || v < priceRange.hi || v === 10;
    });
    priceBox.innerHTML = priceRange ? maxes.map(function (v) {
      var n = 0;
      for (var i = 0; i < recs.length; i++) if (recs[i].price != null && recs[i].price <= v) n++;
      return chip('data-pmax="' + v + '"', '≤ ' + money(v),
        state.price.min == null && state.price.max === v, n);
    }).join('') : '';
    var yearBox = mount.querySelector('[data-chips="year"]');
    var recent = 0;
    for (var i = 0; i < recs.length; i++) if (recs[i].year != null && recs[i].year >= thisYear - 1) recent++;
    var yearChips = recent ? [chip('data-ymin="' + (thisYear - 1) + '"', (thisYear - 1) + ' or later',
      state.year.min === thisYear - 1 && state.year.max == null, recent)] : [];
    decades.forEach(function (d) {
      yearChips.push(chip('data-ymin="' + d.d + '" data-ymax="' + (d.d + 9) + '"', d.d + 's',
        state.year.min === d.d && state.year.max === d.d + 9, d.n));
    });
    yearBox.innerHTML = yearChips.join('');
    // Tempo in steps of five, as far as this page has them.
    mount.querySelector('[data-chips="bpm"]').innerHTML = bpmBands.map(function (d) {
      return chip('data-bmin="' + d.d + '" data-bmax="' + (d.d + 4) + '"', d.d + '–' + (d.d + 4),
        state.bpm.min === d.d && state.bpm.max === d.d + 4, d.n);
    }).join('');
    // Haves: few of them; wants: many, as far as this page goes. Plus the
    // records more people want than have.
    var haveBox = mount.querySelector('[data-chips="have"]');
    var wantBox = mount.querySelector('[data-chips="want"]');
    var counted = recs.length - unknownCounts;
    haveBox.innerHTML = counted ? [10, 25, 50, 100, 250].filter(function (v) {
      return v < countMax.have || v === 10;
    }).map(function (v) {
      var n = 0;
      for (var i = 0; i < recs.length; i++) if (recs[i].have != null && recs[i].have <= v) n++;
      return chip('data-hmax="' + v + '"', '≤ ' + v, state.have.min == null && state.have.max === v, n);
    }).join('') : '';
    var more = 0;
    for (var m = 0; m < recs.length; m++) {
      if (recs[m].have != null && recs[m].want != null && recs[m].want > recs[m].have) more++;
    }
    wantBox.innerHTML = counted ? [50, 100, 250, 500, 1000].filter(function (v) {
      return v <= countMax.want || v === 50;
    }).map(function (v) {
      var n = 0;
      for (var i = 0; i < recs.length; i++) if (recs[i].want != null && recs[i].want >= v) n++;
      return chip('data-wmin="' + v + '"', '≥ ' + v, state.want.max == null && state.want.min === v, n);
    }).concat([chip('data-wmore="1"', 'More wants than haves', state.want.more, more)]).join('') : '';
    [['price', unknownPrice], ['year', unknownYear], ['gem', unknownCounts],
     ['have', unknownCounts], ['bpm', bpmIn() && tracksBpm ? unknownBpm : 0]].forEach(function (u) {
      var box = mount.querySelector('[data-unknown="' + u[0] + '"]');
      // Without any of them on the page there is nothing to include or not.
      box.hidden = !u[1] && state[u[0]].unknown;
      box.querySelector('.c').textContent = '(' + u[1] + ')';
    });
  }

  function renderRules() {
    var rules = state.genre.rules;
    if (!rules.length) {
      els.rules.innerHTML = '<p class="dgf-hint">Tap a genre below to start. A rule matches ' +
        '<i>any of</i>, <i>all of</i> or <i>none of</i> its genres; add more rules and ' +
        'choose whether all of them must hold (AND) or one is enough (OR).</p>';
    } else {
      var joiner = '<div class="dgf-joiner">' + (state.genre.join === 'or' ? 'OR' : 'AND') + '</div>';
      els.rules.innerHTML = rules.map(function (r, i) {
        var n = 0;
        if (r.tags.length) for (var j = 0; j < recs.length; j++) if (ruleOk(r, recs[j])) n++;
        var tags = r.tags.map(function (t) {
          return '<button type="button" class="dgf-tag" data-untag="' + esc(t.k) + '" title="Remove">' +
            esc(label(t)) + '<span aria-hidden="true">×</span></button>';
        }).join('');
        return (i ? joiner : '') +
          '<div class="dgf-rule ' + r.mode + (i === active ? ' on' : '') + '" data-rule="' + i + '">' +
            '<div class="dgf-rulehead">' +
              '<span class="dgf-seg" data-seg="mode">' + MODES.map(function (m) {
                return '<button type="button" data-v="' + m[0] + '" aria-pressed="' +
                  (r.mode === m[0] ? 'true' : 'false') + '">' + m[1] + '</button>';
              }).join('') + '</span>' +
              '<span class="dgf-rulecount">' + (r.tags.length ? n + ' on this page' : '') + '</span>' +
              '<button type="button" class="dgf-x" data-del="1" aria-label="Remove this rule" ' +
                'title="Remove this rule">×</button>' +
            '</div>' +
            '<div class="dgf-ruletags">' + (tags || '<span class="dgf-hint">' +
              (i === active ? 'Tap genres below to add them here.' : 'Empty — tap to select it.') +
              '</span>') + '</div>' +
          '</div>';
      }).join('');
    }
    els.join.hidden = rules.length < 2;
    var segs = els.join.querySelectorAll('button');
    for (var s = 0; s < segs.length; s++) {
      segs[s].setAttribute('aria-pressed', segs[s].getAttribute('data-v') === state.genre.join ? 'true' : 'false');
    }
    var live = liveRules();
    els.formula.innerHTML = live.length ? 'Shows records with ' + formula(live, true) : '';
  }

  function renderPalette() {
    var q = norm(els.find.value);
    var rule = state.genre.rules[active];
    var inRule = {};
    if (rule) rule.tags.forEach(function (t) { inRule[t.k] = true; });
    var list = tagList.filter(function (t) { return !q || t.k.indexOf(q) !== -1; });
    var limit = showAll || q ? list.length : 30;
    els.palette.classList.toggle('none', !!rule && rule.mode === 'none');
    els.palette.innerHTML = list.slice(0, limit).map(function (t) {
      return chip('data-tag="' + esc(t.k) + '"', esc(t.label), inRule[t.k], t.n);
    }).join('') || '<span class="dgf-hint">No genre on this page matches that.</span>';
    els.more.hidden = q !== '' || list.length <= 30;
    els.more.textContent = showAll ? 'Show fewer' : 'Show all ' + list.length;
  }

  // Last, once every var above has its value. Whatever happens in here,
  // the records come back into view -- unless Personal is waiting for
  // labels.json, in which case labelsLoaded() does that (and the timeout in
  // FILTER_EARLY_JS, should the file never answer).
  var started = false;
  try {
    if (wrap) start();
    started = true;
  } catch (err) {
    if (window.console) console.error('[digest] filter:', err);
  }
  if (!started || !state || !waiting()) root.classList.remove('dgf-wait');
})();
"""


def write_player_assets(docs_dir: str) -> None:
    """Write the player CSS/JS as shared assets under docs/assets/.

    The generated digest pages keep their own inlined copy: they are
    self-contained archive documents, and inlining sidesteps any
    relative-path difference between /archive/ and the site root.
    likes.html is a hand-written static file that no run regenerates, so
    it loads these instead -- which keeps one source of truth for the
    player rather than a second copy that drifts the moment either side
    changes.
    """
    if not docs_dir:
        return
    assets = os.path.join(docs_dir, "assets")
    os.makedirs(assets, exist_ok=True)
    with open(os.path.join(assets, "player.css"), "w", encoding="utf-8") as handle:
        handle.write(PLAYER_CSS)
    with open(os.path.join(assets, "player.js"), "w", encoding="utf-8") as handle:
        handle.write(player_js())


def player_js() -> str:
    """PLAYER_JS with the icon placeholders filled in.

    The icons live in one place (the ICON_* constants) and are used from
    two: the initial HTML, and the JS that swaps play for pause. Keeping
    them as placeholders substituted here means those two can't drift --
    an f-string is not an option because PLAYER_JS is full of JS braces.
    """
    return (PLAYER_JS
            .replace("__ICON_PLAY__", ICON_PLAY)
            .replace("__ICON_PAUSE__", ICON_PAUSE)
            .replace("__ICON_PREV__", ICON_PREV)
            .replace("__ICON_NEXT__", ICON_NEXT))


def archive_links(directory: str, current_stamp: str) -> list[str]:
    """Dated pages already in the archive, newest first, minus today's.

    Without this the older pages are unreachable unless you still have the
    email that linked to them.
    """
    if not os.path.isdir(directory):
        return []
    stamps = []
    for name in os.listdir(directory):
        match = ARCHIVE_NAME_RE.match(name)
        if match and match.group(1) != current_stamp:
            stamps.append(match.group(1))
    return sorted(stamps, reverse=True)


def render_player_page(sections, cutoff: datetime, genres: list[str],
                       stats: dict, generated: datetime,
                       archive: list[str] | None = None,
                       base_url: str = "") -> str:
    """A standalone web page with a click-to-seek play bar per track.

    This is the thing the email cannot be: a real page, so it can run script
    and drive a player. The email links here.

    base_url matters because this same HTML is written to two different
    places: docs/archive/<date>.html, and a copy of today's page at
    docs/index.html (so the bare site URL shows something). A link like
    href="2026-08-17.html" is only correct from inside archive/ -- copied
    into docs/ root it silently points one directory too high. Passing
    base_url makes every internal link absolute instead, so both copies of
    the page work identically regardless of where they end up on disk.
    """
    e = html.escape
    filter_text = ", ".join(genres) if genres else "everything (no filter)"
    total = sum(len(items) for _, items, _ in sections)

    def archive_href(stamp: str) -> str:
        return f"{base_url}/archive/{stamp}.html" if base_url else f"{stamp}.html"

    likes_href = f"{base_url}/likes.html" if base_url else "likes.html"
    settings_href = f"{base_url}/settings.html" if base_url else "settings.html"

    out = [
        '<!doctype html><html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<meta name="robots" content="noindex, nofollow">',
        # Get the YouTube player's dependencies moving during HTML parse
        # rather than when the inline player script finally runs, at the end
        # of a document that is mostly track rows and routinely over 200KB.
        # preconnect covers the DNS + TLS handshakes (www.youtube.com serves
        # the API and the embed, s.ytimg.com the widget script, i.ytimg.com
        # the thumbnails); the async script means the API is usually loaded
        # before the player asks for it. See the comment above PLAYER_JS.
        # The players themselves load from youtube-nocookie.com (YT_HOST in
        # PLAYER_JS); www.youtube.com still serves the API script.
        '<link rel="preconnect" href="https://www.youtube-nocookie.com">',
        '<link rel="preconnect" href="https://www.youtube.com">',
        '<link rel="preconnect" href="https://s.ytimg.com">',
        '<link rel="preconnect" href="https://i.ytimg.com">',
        '<script src="https://www.youtube.com/iframe_api" async></script>',
        f'<title>Record digest &mdash; {e(generated.strftime("%d %b %Y"))}</title>',
        # The filter's own CSS, and the bit of it that has to run before the
        # records are parsed -- see the comment above FILTER_CSS.
        f'<style>{PLAYER_CSS}</style><style>{FILTER_CSS}</style>'
        f'<script>{FILTER_EARLY_JS}</script></head><body>',
        # Single shared, hidden audio engine -- see the comment above PLAYER_JS.
        # Positioned off-screen rather than display:none, because a fully
        # unrendered iframe is more likely to be blocked from playing by
        # mobile browsers' autoplay heuristics.
        '<div style="position:fixed;left:-9999px;top:0;width:200px;height:113px;">'
        '<div id="yt-audio-host"></div></div>',
        # The transport itself is built by the player's own ensureChrome(),
        # so its markup lives in exactly one place and every page that loads
        # the player gets an identical one.
        '<div class="wrap">',
        f'<div class="topnav">'
        f'<a href="{e(likes_href)}">{ICON_HEART} Likes</a>'
        f'<a href="{e(settings_href)}">{ICON_SETTINGS} Settings</a>'
        # Filled in by the player as it preloads every track; also what
        # tells the player this page wants everything preloaded.
        '<span id="preload" class="preload" hidden>'
        '<span class="pfill"></span><span class="plabel"></span></span></div>',
        '<h1>New on Discogs</h1>',
        f'<p class="sub">{total} record(s) listed since '
        f'{e(cutoff.strftime("%a %d %b %Y, %H:%M"))} UTC &middot; {e(filter_text)}</p>',
    ]

    if not sections:
        out.append('<p class="none">No new matching listings.</p>')
    else:
        # Where FILTER_JS builds its bar (price / year / genres).
        out.append('<div id="dgfilter" class="dgf"></div>')

    shown_recs = 0
    for store, items, genre_label in sections:
        note = (
            f' <span style="color:#6f6f78;font-weight:normal;font-size:12px;">'
            f'&mdash; filter: {e(genre_label)}</span>'
            if genre_label is not None else ''
        )
        out.append(f'<h2>{e(store)} &middot; {len(items)}{note}</h2>')
        for item in items:
            # Eager, not lazy: these are small (60px) thumbnails, and lazy
            # loading meant anything below the fold only started fetching
            # once scrolled near -- felt like images loading "on click"
            # rather than as soon as the page opens. Except far down a very
            # long page: 773 covers at once (2026-10-29) only stand in line
            # with the tracks being preloaded. The browser still starts a
            # lazy one well before it scrolls into view.
            shown_recs += 1
            lazy = ' loading="lazy" decoding="async"' if shown_recs > THUMBS_EAGER else ''
            thumb = (f'<img src="{e(item["thumb"])}"{lazy} alt="">'
                     if item.get("thumb") else '<img alt="">')

            # Same reasoning as the email: price gets weight, condition/format
            # become badges, label/catno drops to fine print -- rather than
            # one undifferentiated middot-joined line.
            condition_text = item["condition"]
            if item.get("sleeve") and item["sleeve"] != item["condition"]:
                condition_text += f' / {item["sleeve"]} sleeve'
            meta_html = (
                f'<span class="price">{e(item["price"])}</span>'
                f'<span class="badge">{e(condition_text)}</span>'
            )
            if item.get("formats"):
                meta_html += f'<span class="badge format">{e(", ".join(item["formats"]))}</span>'
            if item.get("vinyl_only"):
                meta_html += '<span class="badge vinylonly">&#9733; Vinyl Only</span>'
            if item.get("stock_note"):
                stock_class = "preorder" if item.get("stock_status") == "preorder" else "outofstock"
                meta_html += f'<span class="badge {stock_class}">{e(item["stock_note"])}</span>'

            fine_parts = []
            if fineprint_text(item):
                fine_parts.append(e(fineprint_text(item)))
            if community_text(item):
                fine_parts.append(f'<span class="community">{e(community_text(item))}</span>')
            fine_html = ""
            if fine_parts:
                fine_html = f'<div class="fineprint">{" &middot; ".join(fine_parts)}</div>'

            tracklist_html = ""
            if item.get("tracklist"):
                rows = []
                for t in item["tracklist"]:
                    name = (f'{e(t["artist"])} &ndash; {e(t["title"])}'
                            if t.get("artist") else e(t["title"]))
                    rows.append(
                        f'<li><span class="pos">{e(t.get("pos") or "")}</span>'
                        f'<span class="tt">{name}</span>'
                        f'<span class="tdur">{e(t.get("dur") or "")}</span></li>'
                    )
                tracklist_html = ('<ol class="tracklist" aria-label="Tracklist">'
                                  + "".join(rows) + '</ol>')

            tracks = []
            for video in (item.get("videos") or []):
                # Two kinds of playable track share this markup: Discogs
                # releases carry a YouTube id (video["yt"]); clone.nl items
                # carry a direct MP3 URL (video["src"]) instead. Exactly one
                # of the two is set, and it decides which data-* attribute
                # the row gets -- PLAYER_JS picks the backend from that.
                yt_id = video.get("yt")
                audio_src = video.get("src")
                if not yt_id and not audio_src:
                    continue
                title = video["title"]
                if len(title) > 70:
                    title = title[:69].rstrip() + "…"
                dur = video.get("dur") or 0

                if yt_id:
                    engine_attr = f'data-yt="{e(yt_id)}"'
                    watch_url = f"https://www.youtube.com/watch?v={yt_id}"
                    watch_link = (
                        f'<a class="ytlink" href="{e(watch_url)}" target="_blank" '
                        f'rel="noopener noreferrer" title="Watch on YouTube" '
                        f'aria-label="Watch {e(title)} on YouTube">&#8599;</a>'
                    )
                else:
                    engine_attr = f'data-src="{e(audio_src)}"'
                    watch_link = ""

                tracks.append(
                    '<li class="track"><div class="trow">'
                    f'<button class="ppbtn" aria-label="Play {e(title)}">{ICON_PLAY}</button>'
                    '<div class="bar" tabindex="0" role="slider" aria-valuemin="0" '
                    f'aria-valuemax="100" aria-valuenow="0" aria-label="{e(video["title"])}" '
                    f'{engine_attr} data-dur="{dur}">'
                    '<div class="track"><div class="fill"></div></div></div>'
                    f'<span class="time">0:00 / {fmt_mmss(dur) if dur else "--:--"}</span>'
                    + watch_link +
                    '</div>'
                    f'<div class="tname">{e(title)}</div></li>'
                )

            if tracks:
                track_html = '<ul class="tracks">' + "".join(tracks) + '</ul>'
            else:
                track_html = (
                    f'<p class="none">No clips attached &mdash; '
                    f'<a class="buy" style="margin:0" '
                    f'href="{e(youtube_search_url(item["description"]))}">'
                    'search YouTube</a></p>'
                )

            like_payload = json.dumps({
                "description": item["description"],
                "price": item["price"],
                "url": item["url"],
                "store": store,
                # For the trash (FILTER_JS): with artist it knows the record
                # again at another shop. Older pages read it off the fine print.
                "catno": item.get("catno") or "",
                "thumb": item.get("thumb", ""),
                "formats": item.get("formats") or [],
                # Enough to rebuild playable bars on the likes page. Trimmed
                # to the four fields the player actually reads -- the full
                # video dicts would bloat both this attribute and likes.json
                # for no gain, since "uri" is derivable from yt/src.
                "videos": [
                    {"title": v.get("title", ""), "yt": v.get("yt"),
                     "src": v.get("src"), "dur": v.get("dur") or 0}
                    for v in (item.get("videos") or [])
                ],
                # What is on the record and Have/Want, so the likes page can
                # show them too. Discogs releases only -- other sources have
                # neither. release_id lets a later script refresh the counts.
                **({"tracklist": item["tracklist"]} if item.get("tracklist") else {}),
                **{key: item[key] for key in ("have", "want", "release_id")
                   if isinstance(item.get(key), int)},
            }, ensure_ascii=False)
            like_btn = (
                '<button class="likebtn" type="button" aria-label="Like" '
                f'aria-pressed="false" data-like-key="{e(item["url"])}" '
                f'data-like-payload="{e(like_payload)}">&#9825;</button>'
            )

            # data-year and data-label are for the page filter: the release
            # year (empty when unknown: every source but Discogs) and the
            # label as the shop names it, which Personal looks up in
            # labels.json. Older pages have to read both out of the fine print.
            label_attr = item.get("label_name")
            if label_attr is None:
                label_attr = item.get("label") or ""
            out.append(
                f'<div class="rec" data-year="{e(str(item.get("year") or ""))}" '
                f'data-label="{e(label_attr)}">'
                + thumb + '<div class="body">'
                f'<div class="title"><a href="{e(item["url"])}">'
                f'{e(item["description"])}</a></div>'
                f'<div class="meta">{meta_html}'
                f'<a class="buy" href="{e(item["url"])}">{e(buy_button_label(item["url"]))} &rarr;</a>'
                + like_btn + '</div>'
                + fine_html +
                f'<div class="tags">{e(item["tags"])}</div>'
                + tracklist_html + track_html + '</div></div>'
            )

    if stats.get("unchecked"):
        out.append(f'<p class="none">{stats["unchecked"]} listing(s) left '
                   'unchecked &mdash; a store bulk-listed.</p>')

    footer = [
        f'<footer>Generated {e(generated.strftime("%d %b %Y %H:%M"))} UTC. '
        'Tap a bar to play from that point; only one track plays at a time. '
        'The arrow opens the original video on YouTube.'
    ]
    if archive:
        links = " &middot; ".join(
            f'<a href="{e(archive_href(stamp))}">{e(stamp)}</a>' for stamp in archive[:14]
        )
        footer.append(f'<div style="margin-top:10px;">Earlier: {links}</div>')
    footer.append('</footer>')
    out.append("".join(footer))
    # Always included, not gated on base_url, because the like buttons
    # above are always rendered -- gating this would leave those buttons
    # present but silently inert (no handler wired up) whenever
    # PAGES_BASE_URL is unset, e.g. during local testing.
    assets_href = f"{base_url}/assets/likes.js" if base_url else "assets/likes.js"
    # DIGEST_DATE is the date in this page's archive name. likes.js stores it
    # with every like made here, so the Likes page can say which mail a
    # record was liked from -- docs/index.html, a copy of this page, has no
    # date in its own name to fall back on.
    likes_script = (
        f'<script>window.DIGEST_BASE_URL={json.dumps(base_url)};'
        f'window.DIGEST_DATE={json.dumps(generated.strftime("%Y-%m-%d"))};</script>'
        f'<script src="{e(assets_href)}"></script>'
    )
    # The filter goes first, so the player already sees which records it
    # hides when it starts preloading (see the comment above FILTER_CSS).
    out.append(f'</div><script>{FILTER_JS}</script><script>{player_js()}</script>'
               f'{likes_script}</body></html>')
    return "\n".join(out)


ARCHIVE_NAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.html$")


def prune_archive(directory: str, keep_days: int, today: datetime) -> int:
    """Delete dated player pages older than keep_days. Returns how many went.

    Only touches files matching YYYY-MM-DD.html, so index.html and anything
    else in the directory is left alone. File mtimes are useless here because
    a fresh git checkout resets them, so the date comes from the name.
    """
    if keep_days <= 0 or not os.path.isdir(directory):
        return 0

    oldest = (today - timedelta(days=keep_days)).date()
    removed = 0
    for name in os.listdir(directory):
        match = ARCHIVE_NAME_RE.match(name)
        if not match:
            continue
        try:
            stamp = datetime.strptime(match.group(1), "%Y-%m-%d").date()
        except ValueError:
            continue
        if stamp < oldest:
            try:
                os.remove(os.path.join(directory, name))
                removed += 1
            except OSError as exc:
                LOG.warning("Could not remove old archive page %s: %s", name, exc)
    return removed


def load_deejay_seen(path: str) -> dict[str, str]:
    """article id -> first-seen ISO timestamp, from the previous run.

    Missing or corrupt file both mean "nothing seen yet" rather than an
    error -- the very first run, and any recovery after manually deleting
    the file, should just work rather than crash.
    """
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        LOG.warning("Could not read %s (%s) - treating as empty", path, exc)
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items()}


def save_deejay_seen(path: str, seen: dict[str, str], keep_days: int, today: datetime) -> None:
    """Write the seen-id map back, dropping entries older than keep_days so
    the file doesn't grow forever. An entry with an unparseable timestamp is
    kept rather than dropped -- corrupt data about *whether* something was
    seen should not make it visible again by accident."""
    if not path:
        return
    oldest = today - timedelta(days=keep_days)
    pruned = {}
    for article_id, ts in seen.items():
        parsed = parse_posted(ts)
        if parsed is None or parsed >= oldest:
            pruned[article_id] = ts
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(pruned, handle, indent=2, sort_keys=True)
        handle.write("\n")


Section = tuple[str, list[dict], "str | None"]


def load_today_sections(path: str, today_stamp: str) -> list[Section]:
    """Sections already published for today, so a second same-day run adds
    to the page rather than replacing it.

    Observed live: a manual run and a very-late-firing scheduled run landed
    18 minutes apart on the same day. The scheduled one found 0 NEW listings
    -- correctly, since the seen-tracking had already marked everything the
    manual run found as shown -- but it still overwrote the published page
    with an empty one, silently erasing what the manual run had just put up.
    Returns [] if the file is missing, unreadable, or from a previous day
    (today's page should start fresh then, not carry over stale content).
    """
    if not path or not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return []
    if data.get("date") != today_stamp:
        return []
    return [(s["store"], s["items"], s.get("genre_label")) for s in data.get("sections", [])]


def save_today_sections(path: str, today_stamp: str, sections: list[Section]) -> None:
    if not path:
        return
    data = {
        "date": today_stamp,
        "sections": [
            {"store": store, "items": items, "genre_label": label}
            for store, items, label in sections
        ],
    }
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False)


def merge_sections(existing: list[Section], new: list[Section]) -> list[Section]:
    """Combine today's already-published sections with this run's matches,
    grouped by store, existing items first. The seen-id tracking upstream
    guarantees the same *listing* can't come back, but a second copy of the
    same release listed between two same-day runs can -- keep_best_copies
    folds those together here too."""
    by_store: dict[str, list[dict]] = {}
    labels: dict[str, str | None] = {}
    order: list[str] = []
    for store, items, label in existing + new:
        if store not in by_store:
            order.append(store)
            by_store[store] = []
        by_store[store].extend(items)
        labels[store] = label
    return [(store, keep_best_copies(by_store[store]), labels[store]) for store in order]


# ---------------------------------------------------------------------------
# Not interested: the trash
# ---------------------------------------------------------------------------
#
# The bin by each record on a digest page (FILTER_JS) puts it in
# docs/trash.json, url -> {description, url, store, catno, release_id, ...},
# written from the browser like likes.json. A record in the trash stays out
# of the mail and the page from then on, also when another shop lists it:
# it counts as the same record when it shares one of these keys with a
# record in the trash --
#   u: the listing's own address
#   r: the Discogs release
#   t: artist and title, the format left off ("(12", EP)", "(12inch)", "(excl)")
#   a: catalogue number and artist
# Label and catalogue number alone were tried and are not enough: RED - RED 007
# and Red Records - RED007 are two different records. A repress is the same
# music, so artist and title take it along too.
#
# recordKeys() in FILTER_JS computes exactly the same keys, to hide the
# records on the pages already published: change both or neither.

TRASH_ENTITY_RE = re.compile(r"&(#x[0-9a-fA-F]+|#\d+|amp|quot|apos|lt|gt|nbsp);")
TRASH_ENTITIES = {"amp": "&", "quot": '"', "apos": "'", "lt": "<", "gt": ">", "nbsp": " "}
TRASH_FORMAT_WORDS = frozenset("""
inch lp ep cd cdr dvd vinyl single maxi promo comp re rp rm tp wl w lbl sil sti ora etch
spe enh car mp mixed quad ltd excl exclusive reissue repress remastered remaster album mini
rpm whi white label unofficial mono stereo dlx num smplr sampler test pressing cass file mp3
wav flac gat box set edition limited coloured colored clear marbled splatter gatefold gram
heavyweight double triple pack picture pic etched sided hand stamped numbered copy copies
only and s x lps eps cds prot club shape acetate lathe flexi red blue green yellow pink orange
purple black gold silver grey gray transparent translucent
""".split())
TRASH_FORMAT_TOKEN_RE = re.compile(r"^(\d+|\d+x|\d+x\d+|\d+x?(lp|cd|ep|inch)s?|\d+g|\d+rpm)$")
TRASH_BRACKET_RE = re.compile(r"\s*[(\[]([^()\[\]]*)[)\]]\s*$")
TRASH_CONNECTORS = frozenset("and feat ft featuring vs versus x presents pres the with meets".split())
TRASH_VARIOUS = frozenset({"various", "various artists", "va", "v a", "artists various"})
TRASH_UNKNOWN_ARTISTS = frozenset({"", "unknown", "unknown artist", "anonymous", "no artist"})
TRASH_GENERIC_TITLES = frozenset({"", "untitled", "unknown", "s t", "st", "ep", "lp", "remixes",
                                  "the remixes", "sampler", "various", "tba", "tbc", "no title",
                                  "unknown title"})


def _unent(text) -> str:
    def one(match: re.Match) -> str:
        name = match.group(1)
        if name.startswith("#x"):
            return chr(int(name[2:], 16))
        if name.startswith("#"):
            return chr(int(name[1:]))
        return TRASH_ENTITIES[name]
    return TRASH_ENTITY_RE.sub(one, "" if text is None else str(text))


def _fold_words(text) -> list[str]:
    """Lower-case a-z/0-9 words, accents off, HTML entities resolved."""
    folded = unicodedata.normalize("NFKD", _unent(text))
    folded = re.sub(r"[\u0300-\u036f]", "", folded).lower()
    return re.findall(r"[a-z0-9]+", folded)


def _is_format(inner: str) -> bool:
    found = _fold_words(inner.replace('"', " inch "))
    return bool(found) and all(w in TRASH_FORMAT_WORDS or TRASH_FORMAT_TOKEN_RE.match(w)
                               for w in found)


def trash_artist_key(artist: str) -> str:
    found = _fold_words(re.sub(r"\s*\(\d+\)", "", _unent(artist)).replace("*", " "))
    joined = " ".join(found)
    if joined in TRASH_VARIOUS:
        return "various"
    if joined in TRASH_UNKNOWN_ARTISTS:
        return ""
    return " ".join(sorted(set(w for w in found if w not in TRASH_CONNECTORS)))


def trash_title_key(title: str) -> str:
    while True:
        match = TRASH_BRACKET_RE.search(title)
        if not match or not _is_format(match.group(1)):
            break
        title = title[:match.start()]
    found = _fold_words(title)
    if len(found) > 1 and found[-1] == "ep":
        found = found[:-1]
    joined = " ".join(found)
    return "" if joined in TRASH_GENERIC_TITLES else joined


def trash_catno_key(catno) -> str:
    first = re.split(r",\s+", _unent(catno).strip())[0]
    key = "".join(_fold_words(first))
    return key if key and key != "none" and re.search(r"\d", key) else ""


def record_keys(description, url, release_id, catno) -> set[str]:
    """The keys a record is known by across shops (see the comment above)."""
    keys = set()
    if url:
        keys.add(f"u:{url}")
    if release_id:
        keys.add(f"r:{release_id}")
    text = _unent(description).strip()
    cut = re.search(r"\s+[-\u2013\u2014]\s+", text)
    artist = trash_artist_key(text[:cut.start()]) if cut else ""
    title = trash_title_key(text[cut.end():]) if cut else ""
    if artist and title:
        keys.add(f"t:{artist}|{title}")
    number = trash_catno_key(catno)
    if number and artist and artist != "various":
        keys.add(f"a:{number}|{artist}")
    return keys


def item_keys(item: dict) -> set[str]:
    return record_keys(item.get("description"), item.get("url"), item.get("release_id"),
                       item.get("catno"))


def load_trash_keys(path: str) -> set[str]:
    """Every key of every record in docs/trash.json; empty when there is none."""
    trash = load_json_file(path, {})
    keys: set[str] = set()
    if not isinstance(trash, dict):
        LOG.warning("%s is not a JSON object - ignoring it", path)
        return keys
    for url, entry in trash.items():
        if not isinstance(entry, dict):
            continue
        keys |= record_keys(entry.get("description"), entry.get("url") or url,
                            entry.get("release_id"), entry.get("catno"))
    return keys


def drop_trashed(sections: list[Section], trash_keys: set[str]) -> tuple[list[Section], int]:
    """The sections without the records in the trash, and how many went. A
    store left with nothing is left out altogether."""
    if not trash_keys:
        return sections, 0
    out: list[Section] = []
    dropped = 0
    for store, items, label in sections:
        kept = [item for item in items if not (item_keys(item) & trash_keys)]
        dropped += len(items) - len(kept)
        if kept:
            out.append((store, kept, label))
    return out, dropped


# ---------------------------------------------------------------------------
# Likes: is each liked record still available?
# ---------------------------------------------------------------------------

# The statuses written to docs/likes_status.json, in the order likes.html
# shows them. The first three are the same vocabulary as the digest's own
# stock badges.
#   in_stock      orderable now
#   preorder      orderable, not on the shelf yet (pre-order, back order)
#   out_of_stock  the shop still lists it, but it can't be ordered
#   gone          the listing or page no longer exists: a Discogs listing
#                 that sold or was taken down, a shop page that now 404s
DISCOGS_LISTING_RE = re.compile(r"discogs\.com/sell/item/(\d+)")
CLONE_ITEM_RE = re.compile(r"clone\.nl/item(\d+)\.html")


def like_source(url: str) -> str:
    """Which checker a liked URL belongs to, "" for one none of them know."""
    host = urlparse(url).netloc.lower()
    if DISCOGS_LISTING_RE.search(url):
        return "discogs"
    if host.endswith("deejay.de"):
        return "deejay"
    if host.endswith("clone.nl") and CLONE_ITEM_RE.search(url):
        return "clone"
    if host.endswith("yoyaku.io"):
        return "yoyaku"
    return ""


def discogs_listing_price(listing: dict) -> str:
    """The seller's own asking price, e.g. "7.00 EUR", the way the digest and
    likes.json show it. `price` is converted to the viewer's currency (USD
    without a token); `original_price` is what the seller actually set."""
    original = listing.get("original_price") or {}
    try:
        return f'{float(original["value"]):.2f} {original.get("curr_abbr") or ""}'.strip()
    except (KeyError, TypeError, ValueError):
        return format_price(listing)


def discogs_token_ok(api: Discogs) -> bool:
    """Whether Discogs accepts the token, so a listing it then refuses to
    show can be read as "not for sale any more" rather than "bad token"."""
    try:
        api.get("/oauth/identity")
        return True
    except DiscogsError as exc:
        LOG.warning("[likes] could not confirm the Discogs token (%s) - listings "
                    "Discogs refuses to show are left as they were, not marked gone", exc)
        return False


def check_discogs_like(api: Discogs, url: str, token_ok: bool) -> dict | None:
    """Availability of one liked Discogs listing. Raises DiscogsError when
    Discogs could not be asked, so the caller can stop after a few."""
    listing_id = DISCOGS_LISTING_RE.search(url).group(1)
    try:
        listing = api.get(f"/marketplace/listings/{listing_id}")
    except DiscogsError as exc:
        if exc.status == 404:
            # Discogs' own message: "Item not found. It may have been deleted."
            return {"status": "gone", "note": "Listing removed"}
        # Seen live 2026-11-05: without a token, liked listings that are no
        # longer for sale answer 401 while still-for-sale ones from the same
        # seller answer 200 -- a sold listing is only shown to its buyer and
        # seller. With a token Discogs has just accepted, 401/403 can only
        # mean the same thing.
        if exc.status in (401, 403) and token_ok:
            return {"status": "gone", "note": "No longer for sale"}
        # Anything else counts as a failed check, so a token Discogs keeps
        # refusing stops the Discogs likes after a few rather than all.
        raise
    if listing.get("status") == "For Sale":
        return {"status": "in_stock", "note": "", "price": discogs_listing_price(listing)}
    # Only reached when Discogs does show it: "Sold", "Draft", "Expired"...
    return {"status": "gone",
            "note": "Sold" if listing.get("status") == "Sold" else "No longer for sale"}


def shop_price(text: str, currency: str = "EUR") -> str:
    """"15,99" or "1.015,00" (European notation) -> "15.99 EUR"."""
    try:
        return f'{float(text.replace(".", "").replace(",", ".")):.2f} {currency}'
    except ValueError:
        return ""


def check_deejay_like(url: str, user_agent: str) -> dict | None:
    """Availability of one liked deejay.de item. Raises FeedError when the
    page could not be fetched (but not for a 404: that means it's gone)."""
    try:
        page = http_get_text(url, user_agent, **ITEM_FETCH_KW)
    except FeedError as exc:
        if exc.status in (404, 410):
            return {"status": "gone", "note": "No longer listed"}
        raise
    status, note = deejay_page_stock(page)
    if not status:
        LOG.warning("[likes] no stock information on %s (%d bytes)", url, len(page))
        return None
    # No price: see deejay_page_stock. The one saved with the like stands.
    return {"status": status, "note": note}


def check_clone_like(url: str, user_agent: str) -> dict | None:
    """Availability of one liked clone.nl item; same contract as above."""
    item_id = CLONE_ITEM_RE.search(url).group(1)
    try:
        page = http_get_text(url, user_agent, **ITEM_FETCH_KW)
    except FeedError as exc:
        if exc.status in (404, 410):
            return {"status": "gone", "note": "No longer listed"}
        raise
    # Unlike the digest, a page without the status cell is "unknown" here,
    # not "in stock": a Cloudflare interstitial has no status cell either,
    # and calling that in stock would be a guess.
    match = CLONE_STATUS_RE.search(page)
    status, note = classify_clone_stock(match.group(1)) if match else ("", "")
    if not status:
        LOG.warning("[likes] no stock information on %s (%d bytes)", url, len(page))
        return None
    price_match = re.search(CLONE_PRICE_RE.format(id=item_id), page)
    return {"status": status, "note": note,
            "price": shop_price(price_match.group(1)) if price_match else ""}


def check_yoyaku_likes(urls: list[str], user_agent: str,
                       api_base: str = YOYAKU_API_BASE) -> dict[str, dict]:
    """url -> availability for liked yoyaku.io releases.

    One Store API request for all of them, looked up by the slug in the
    liked URL. yoyaku.io sometimes renames a release and redirects the old
    address (seen live: ...-ftj021/ -> ...-ftj02/), so a slug that isn't
    found costs one more request to follow that redirect. A like missing
    from the result was not found and stays as it was.
    """
    def slug_of(link: str) -> str:
        return urlparse(link).path.rstrip("/").rsplit("/", 1)[-1]

    def lookup(slugs: list[str]) -> dict[str, dict]:
        found: dict[str, dict] = {}
        for start in range(0, len(slugs), 50):
            chunk = ",".join(quote(s) for s in slugs[start:start + 50])
            url = f"{api_base}/wc/store/v1/products?per_page=100&slug={chunk}"
            for entry in yoyaku_get_json(url, user_agent, **ITEM_FETCH_KW) or []:
                if isinstance(entry, dict) and entry.get("slug"):
                    found[str(entry["slug"])] = entry
        return found

    def availability(entry: dict) -> dict:
        categories = [str(c.get("name") or "") for c in entry.get("categories") or []
                      if isinstance(c, dict)]
        status, note = yoyaku_stock(entry.get("is_in_stock"), categories)
        # e.g. "Estimated arrival: November 2026" on a Forthcoming release.
        arrival = str((entry.get("stock_availability") or {}).get("text") or "").strip()
        if status == "preorder" and arrival:
            note = f"{note} — {arrival[:1].lower()}{arrival[1:]}"
        price = yoyaku_price(entry.get("prices") or {})
        return {"status": status, "note": note,
                "price": "" if price == "price on request" else price}

    by_slug = {slug_of(u): u for u in urls}
    found = lookup(list(by_slug))
    results: dict[str, dict] = {}
    for slug, url in by_slug.items():
        if slug in found:
            results[url] = availability(found[slug])
            continue
        try:
            final_slug = slug_of(http_get(url, user_agent, **ITEM_FETCH_KW).url)
        except FeedError as exc:
            if exc.status in (404, 410):
                results[url] = {"status": "gone", "note": "No longer listed"}
            else:
                LOG.warning("[likes] could not check %s: %s", url, exc)
            continue
        moved = lookup([final_slug]).get(final_slug) if final_slug != slug else None
        if moved:
            results[url] = availability(moved)
        else:
            LOG.warning("[likes] %s is still online but not in yoyaku.io's API", url)
    return results


def refresh_likes_status(likes: dict, previous: dict | None, api: Discogs,
                         user_agent: str, now: datetime,
                         max_items: int = LIKES_CHECK_MAX_ITEMS) -> dict:
    """Check every like again and return the new docs/likes_status.json.

    A like that couldn't be checked keeps what was known before, with its
    old `checked` time, so likes.html can say how old that is: a shop that
    blocks this runner is never reported as sold out. Likes that are no
    longer in likes.json are dropped. `since` is when the status last
    changed and `prev` what it was before, so the page can tell "back in
    stock" from "in stock".
    """
    now_iso = now.isoformat()
    old_items = (previous or {}).get("items") or {}
    items = {url: old_items[url] for url in likes if url in old_items}

    # Never-checked first, then longest-unchecked.
    order = sorted((u for u in likes if like_source(u)),
                   key=lambda u: (items.get(u) or {}).get("checked") or "")[:max(max_items, 0)]
    by_source: dict[str, list[str]] = {}
    for url in order:
        by_source.setdefault(like_source(url), []).append(url)

    def apply(url: str, found: dict) -> None:
        old = items.get(url) or {}
        entry = {"status": found["status"], "note": found.get("note") or "", "checked": now_iso}
        if old.get("status") == found["status"]:
            entry["since"] = old.get("since") or now_iso
            if old.get("prev"):
                entry["prev"] = old["prev"]
        else:
            entry["since"] = now_iso
            if old.get("status"):
                entry["prev"] = old["status"]
        price = found.get("price") or (old.get("price") if found["status"] != "gone" else "")
        if price:
            entry["price"] = price
        items[url] = entry

    checked = unknown = failed = skipped = 0
    token_ok = discogs_token_ok(api) if by_source.get("discogs") else False
    checks = {
        "discogs": lambda url: check_discogs_like(api, url, token_ok),
        "deejay": lambda url: check_deejay_like(url, user_agent),
        "clone": lambda url: check_clone_like(url, user_agent),
    }
    for source, check in checks.items():
        consecutive_failures = 0
        for url in by_source.get(source, []):
            # Same circuit breaker as the digest's per-item fetches: a few
            # failures in a row means this runner can't reach the shop.
            if consecutive_failures >= ITEM_FETCH_GIVE_UP_AFTER:
                skipped += 1
                continue
            try:
                found = check(url)
                consecutive_failures = 0
            except (DiscogsError, FeedError) as exc:
                failed += 1
                consecutive_failures += 1
                LOG.warning("[likes] could not check %s: %s", url, exc)
                if consecutive_failures >= ITEM_FETCH_GIVE_UP_AFTER:
                    LOG.warning("[likes] %d %s checks failed in a row - leaving the "
                                "rest as they were this run", consecutive_failures, source)
            else:
                if found:
                    apply(url, found)
                    checked += 1
                else:
                    unknown += 1
            if source != "discogs":
                time.sleep(0.5)  # the Discogs client paces itself; shops get this

    yoyaku_urls = by_source.get("yoyaku", [])
    if yoyaku_urls:
        try:
            results = check_yoyaku_likes(yoyaku_urls, user_agent)
        except FeedError as exc:
            LOG.warning("[likes] could not check yoyaku.io: %s", exc)
            failed += len(yoyaku_urls)
        else:
            for url, found in results.items():
                apply(url, found)
            checked += len(results)
            unknown += len(yoyaku_urls) - len(results)

    tally: dict[str, int] = {}
    for entry in items.values():
        tally[entry["status"]] = tally.get(entry["status"], 0) + 1
    LOG.info("Likes: %d checked this run (%d without an answer, %d failed, %d skipped). "
             "Now %d in stock, %d pre-order, %d out of stock, %d gone, %d not known yet.",
             checked, unknown, failed, skipped,
             tally.get("in_stock", 0), tally.get("preorder", 0),
             tally.get("out_of_stock", 0), tally.get("gone", 0), len(likes) - len(items))
    return {"updated": now_iso, "items": items}


# ---------------------------------------------------------------------------
# SoundCloud likes + Discogs sellers (files written by the browser extension)
# ---------------------------------------------------------------------------

# "Can I order it right now?" -- a pre-order counts: you can place it today.
BUYABLE_STATES = {"in", "preorder"}


def load_json_file(path: str, default):
    """A JSON file from docs/, or `default` when it's missing or unreadable.
    Never raises: a broken extension file must not cost you the email."""
    if not path or not os.path.isfile(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError) as exc:
        LOG.warning("Could not read %s: %s", path, exc)
        return default


def save_json_file(path: str, data) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, sort_keys=True)


def parse_iso(value) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def soundcloud_stock_events(likes: dict, seen: dict, now: datetime,
                            keep_days: int = SOUNDCLOUD_SEEN_KEEP_DAYS):
    """What changed since the last run, per liked release.

    `seen` maps "<release key>|<shop key>|<shop url>" to the state this script
    saw last time. A release is reported when a shop row became orderable
    ("in" or "preorder") having been something else -- sold out, upcoming --
    or when it's orderable on a row seen for the first time (a new like, or
    a shop the extension only just found it at).

    Deliberately NOT reported:
      * anything on the very first run: there is nothing to compare with
        yet, so "came in stock" would really mean "is in stock" for all of
        them. That run returns `first_run=True` and the email lists what's
        orderable today once, as a baseline, instead;
      * a row whose previous state was "unknown" (a failed read): no
        information is not the same as "was sold out";
      * a failed read now ("unknown") -- it also never overwrites what was
        seen before, so tomorrow's real state is compared with real data.

    Returns (events, new_seen, first_run, buyable_now). `events` has one entry
    per release, with every shop that became orderable.
    """
    first_run = not seen
    today = now.strftime("%Y-%m-%d")
    known_releases = {key.split("|", 1)[0] for key in seen}
    new_seen: dict[str, dict] = {}
    events: dict[str, dict] = {}
    buyable_now: list[dict] = []

    for release in likes.get("releases") or []:
        rkey = str(release.get("key") or "")
        if not rkey:
            continue
        orderable_shops = []
        for shop in release.get("shops") or []:
            row = f"{rkey}|{shop.get('key')}|{shop.get('url')}"
            state = str(shop.get("state") or "unknown")
            prev = seen.get(row)
            if state == "unknown":
                if prev:
                    new_seen[row] = prev
                continue
            new_seen[row] = {"state": state, "date": today}
            if state not in BUYABLE_STATES:
                continue
            orderable_shops.append(shop)
            if first_run:
                continue
            if prev is None:
                kind = "new_like" if rkey not in known_releases else "new_shop"
            elif prev.get("state") not in BUYABLE_STATES and prev.get("state") != "unknown":
                kind = "restock"
            else:
                continue
            event = events.setdefault(rkey, {"release": release, "shops": [], "kind": kind})
            event["shops"].append({**shop, "prev": (prev or {}).get("state")})
            # A real restock outranks "new" if one release has both.
            if kind == "restock":
                event["kind"] = "restock"
        if orderable_shops:
            buyable_now.append({"release": release, "shops": orderable_shops})

    # Rows missing from this file (a release you unliked, or a half-written
    # snapshot) are kept for a while: if they come back tomorrow they must
    # not look brand new.
    cutoff = (now - timedelta(days=keep_days)).strftime("%Y-%m-%d")
    for row, value in seen.items():
        if row not in new_seen and str((value or {}).get("date") or "") >= cutoff:
            new_seen[row] = value

    order = {"restock": 0, "new_like": 1, "new_shop": 2}
    ordered = sorted(events.values(), key=lambda ev: (order[ev["kind"]],
                     str(ev["release"].get("artist") or "").lower()))
    return ordered, new_seen, first_run, buyable_now


def sellers_summary(data: dict | None, seen: dict, now: datetime,
                    max_age_hours: int = SELLERS_MAX_AGE_HOURS):
    """The extension's sellers scan, ready to render, plus the updated memory
    of which seller/record pairs were already in an earlier email (those get
    no "new" badge). Returns (None, seen) when there is no data at all."""
    if not data:
        return None, seen
    updated = parse_iso(data.get("updated"))
    age_hours = (now - updated).total_seconds() / 3600 if updated else None
    first = not seen
    today = now.strftime("%Y-%m-%d")
    new_seen: dict[str, str] = {}
    sellers = []
    for seller in data.get("sellers") or []:
        items = []
        for item in seller.get("items") or []:
            pair = f"{seller.get('name')}|{item.get('url') or item.get('release')}"
            items.append({**item, "is_new": not first and pair not in seen})
            new_seen[pair] = today
        sellers.append({**seller, "items": items,
                        "is_new": not first and not any(
                            key.split("|", 1)[0] == seller.get("name") for key in seen)})
    info = {
        "updated": updated,
        "age_hours": age_hours,
        "stale": age_hours is None or age_hours > max_age_hours,
        "country": data.get("country") or "",
        "min": data.get("min") or 2,
        "checked": data.get("checked") or 0,
        "total": data.get("total") or 0,
        "failed": data.get("failed") or 0,
        "aborted": data.get("aborted"),
        "sellers_in_country": data.get("sellers_in_country") or 0,
        "sellers": sellers,
    }
    return info, new_seen


def euro(price, currency: str | None = None) -> str:
    try:
        value = float(price)
    except (TypeError, ValueError):
        return ""
    symbol = {"EUR": "€", "GBP": "£", "USD": "$"}.get((currency or "EUR").upper(), (currency or "") + " ")
    return f"{symbol}{value:.2f}".replace(".", ",") if symbol == "€" else f"{symbol}{value:.2f}"


STATE_NL = {"in": "op voorraad", "preorder": "pre-order", "upcoming": "binnenkort",
            "out": "uitverkocht", "backorder": "nabestelling", "unknown": "onbekend"}
KIND_NL = {"restock": "op voorraad gekomen", "new_like": "nieuwe like, meteen leverbaar",
           "new_shop": "nu ook hier te koop"}


def render_extras_html(extras: dict | None, e) -> list[str]:
    """The personal blocks at the top of the email: what came in stock from
    your SoundCloud likes, and Discogs sellers with several of them. In
    Dutch, like the extension they come from."""
    out: list[str] = []
    if not extras:
        return out
    box = ('margin:0 0 22px;padding:14px 16px;border-radius:8px;'
           'background:#f4f8ff;border:1px solid #d6e4ff;')
    small = 'color:#777;font-size:12px;'

    sc = extras.get("soundcloud")
    if sc and (sc["events"] or sc["first_run"]):
        out.append(f'<div style="{box}">')
        if sc["events"]:
            shown = sc["events"][:SOUNDCLOUD_MAX_ITEMS]
            out.append('<h2 style="font-size:16px;margin:0 0 10px;">&#127911; Uit je '
                       f'SoundCloud-likes: op voorraad gekomen ({len(sc["events"])})</h2>')
            for event in shown:
                out.append(soundcloud_event_html(event["release"], event["shops"],
                                                 KIND_NL[event["kind"]], e))
            if len(sc["events"]) > len(shown):
                out.append(f'<p style="{small}">En nog {len(sc["events"]) - len(shown)} '
                           '&mdash; zie de release finder.</p>')
        else:
            out.append('<h2 style="font-size:16px;margin:0 0 6px;">&#127911; Je SoundCloud-likes '
                       'worden vanaf nu gevolgd</h2>')
            out.append(f'<p style="margin:0 0 10px;{small}">{sc["tracked"]} releases. Vanaf morgen '
                       'staat hier alleen wat er <b>nieuw</b> op voorraad is gekomen. Dit is wat '
                       'er vandaag al te bestellen is:</p>')
            for entry in sc["buyable_now"][:SOUNDCLOUD_MAX_ITEMS]:
                out.append(soundcloud_event_html(entry["release"], entry["shops"], "nu leverbaar", e))
        out.append('</div>')

    sellers = extras.get("sellers")
    if sellers:
        out.append(f'<div style="{box}background:#fbf8f2;border-color:#eadfc8;">')
        out.append('<h2 style="font-size:16px;margin:0 0 6px;">&#128230; Discogs-verkopers in '
                   f'{e(sellers["country"])} met {sellers["min"]}+ van je platen</h2>')
        when = sellers["updated"].strftime("%d-%m %H:%M") + " UTC" if sellers["updated"] else "onbekend"
        note = (f'{sellers["checked"]} van {sellers["total"]} platen bekeken op {e(when)} &middot; '
                f'{sellers["sellers_in_country"]} verkoper(s) in {e(sellers["country"])}')
        if sellers["failed"]:
            note += f' &middot; {sellers["failed"]} niet gelukt'
        if sellers["aborted"]:
            note += f' &middot; {e(sellers["aborted"])}'
        out.append(f'<p style="margin:0 0 10px;{small}">{note}</p>')
        if sellers["stale"]:
            out.append('<p style="margin:0 0 10px;color:#8a5a00;font-size:13px;">Let op: deze '
                       'uitkomst is ouder dan een paar dagen &mdash; de check draait in Chrome en '
                       'die stond waarschijnlijk uit.</p>')
        if not sellers["sellers"]:
            out.append(f'<p style="margin:0;font-size:14px;">Geen verkoper met '
                       f'{sellers["min"]} of meer.</p>')
        for seller in sellers["sellers"]:
            rating = ""
            if seller.get("rating") is not None:
                rating = f' &middot; {seller["rating"]:g}%'
                if seller.get("ratings"):
                    rating += f' ({seller["ratings"]})'
            badge = (' <span style="background:#e6f4ea;color:#1e7b34;font-size:11px;'
                     'font-weight:700;padding:2px 7px;border-radius:9px;">nieuw</span>'
                     if seller.get("is_new") else "")
            out.append(f'<p style="margin:10px 0 4px;"><a href="{e(seller.get("url") or "")}" '
                       f'style="color:#0b5fff;text-decoration:none;font-weight:700;">'
                       f'{e(seller.get("name") or "")}</a> &middot; {len(seller["items"])} platen'
                       f'<span style="{small}">{rating}</span>{badge}</p>')
            rows = []
            for item in seller["items"]:
                price = euro(item.get("price"), item.get("currency"))
                extra = f' &middot; {e(item["media"])}' if item.get("media") else ""
                new = (' <b style="color:#1e7b34;font-size:11px;">nieuw</b>'
                       if item.get("is_new") and not seller.get("is_new") else "")
                rows.append(f'<li style="margin:0 0 3px;"><a href="{e(item.get("url") or "")}" '
                            f'style="color:#111;text-decoration:none;">{e(item.get("artist") or "")} '
                            f'&ndash; {e(item.get("title") or "")}</a> '
                            f'<b>{e(price)}</b><span style="{small}">{extra}</span>{new}</li>')
            out.append('<ul style="margin:0 0 6px 18px;padding:0;font-size:14px;">'
                       + "".join(rows) + '</ul>')
        out.append('</div>')
    return out


def soundcloud_event_html(release: dict, shops: list[dict], kind_text: str, e) -> str:
    """One liked release: cover, artist - title, where to buy, and the
    SoundCloud track you liked it for (so you can hear why)."""
    title = f'{release.get("artist") or ""} - {release.get("title") or ""}'.strip(" -")
    first_url = (shops[0].get("url") if shops else "") or release.get("discogs") or ""
    thumb = ""
    if release.get("cover"):
        thumb = ('<td width="56" style="padding:0 12px 0 0;vertical-align:top;">'
                 f'<a href="{e(first_url)}"><img src="{e(release["cover"])}" width="52" height="52" '
                 'alt="" style="display:block;border-radius:4px;background:#eee;"></a></td>')
    shop_bits = []
    for shop in shops:
        state = STATE_NL.get(str(shop.get("state")), str(shop.get("state")))
        price = euro(shop.get("price"), shop.get("currency"))
        was = STATE_NL.get(str(shop.get("prev")), "") if shop.get("prev") else ""
        shop_bits.append(
            f'<a href="{e(shop.get("url") or "")}" style="display:inline-block;background:#111;'
            'color:#fff;text-decoration:none;font-size:12px;font-weight:600;padding:4px 9px;'
            f'border-radius:4px;margin:0 6px 4px 0;">{e(shop.get("name") or "winkel")}'
            f'{(" &middot; " + e(price)) if price else ""}</a>'
            f'<span style="color:#777;font-size:12px;margin-right:10px;">{e(state)}'
            f'{(" (was " + e(was) + ")") if was else ""}</span>'
        )
    liked = release.get("liked") or []
    liked_html = ""
    if liked:
        links = []
        for track in liked[:3]:
            label = e(track.get("title") or "track")
            links.append(f'<a href="{e(track["url"])}" style="color:#ff5500;text-decoration:none;">'
                         f'{label}</a>' if track.get("url") else label)
        liked_html = (f'<div style="color:#777;font-size:12px;margin-top:2px;">Geliket: '
                      + " &middot; ".join(links) + '</div>')
    fine = " - ".join(str(p) for p in (release.get("label"), release.get("catno"),
                                         release.get("year")) if p)
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" '
        'style="width:100%;margin:0 0 12px;"><tr>' + thumb +
        '<td style="vertical-align:top;">'
        f'<div style="font-weight:600;">{e(title)} '
        f'<span style="color:#1e7b34;font-size:12px;font-weight:600;">&middot; {e(kind_text)}</span></div>'
        + (f'<div style="color:#999;font-size:11.5px;">{e(fine)}</div>' if fine else "")
        + f'<div style="margin-top:5px;">{"".join(shop_bits)}</div>'
        + liked_html +
        '</td></tr></table>'
    )


def render_extras_text(extras: dict | None) -> list[str]:
    lines: list[str] = []
    if not extras:
        return lines
    sc = extras.get("soundcloud")
    if sc and sc["events"]:
        header = f"UIT JE SOUNDCLOUD-LIKES: OP VOORRAAD GEKOMEN ({len(sc['events'])})"
        lines += [header, "-" * len(header)]
        for event in sc["events"][:SOUNDCLOUD_MAX_ITEMS]:
            release = event["release"]
            lines.append(f"  {release.get('artist')} - {release.get('title')} ({KIND_NL[event['kind']]})")
            for shop in event["shops"]:
                price = euro(shop.get("price"), shop.get("currency"))
                lines.append(f"    {shop.get('name')}{(' ' + price) if price else ''}: {shop.get('url')}")
        lines.append("")
    elif sc and sc["first_run"]:
        lines += [f"Je SoundCloud-likes worden vanaf nu gevolgd ({sc['tracked']} releases).",
                  f"Nu al leverbaar: {len(sc['buyable_now'])}.", ""]
    sellers = extras.get("sellers")
    if sellers:
        header = f"DISCOGS-VERKOPERS IN {sellers['country'].upper()} MET {sellers['min']}+ VAN JE PLATEN"
        lines += [header, "-" * len(header)]
        if sellers["stale"]:
            lines.append("  (let op: deze uitkomst is ouder dan een paar dagen)")
        if not sellers["sellers"]:
            lines.append(f"  Geen verkoper met {sellers['min']} of meer "
                         f"({sellers['checked']} van {sellers['total']} platen bekeken).")
        for seller in sellers["sellers"]:
            lines.append(f"  {seller.get('name')} ({len(seller['items'])} platen): {seller.get('url')}")
            for item in seller["items"]:
                price = euro(item.get("price"), item.get("currency"))
                lines.append(f"    {item.get('artist')} - {item.get('title')} {price}")
        lines.append("")
    return lines


def render_html(sections, cutoff: datetime, genres: list[str], stats: dict,
                player_url: str = "", extras: dict | None = None) -> str:
    e = html.escape
    filter_text = ", ".join(genres) if genres else "everything (no filter)"

    out = [
        '<div style="font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;'
        'font-size:15px;line-height:1.45;color:#111;max-width:680px;margin:0 auto;">',
    ]
    # Personal first: a record you already liked that you can buy now is the
    # most actionable thing in the whole email.
    out += render_extras_html(extras, e)
    out += [
        '<h1 style="font-size:20px;margin:0 0 4px;">New on Discogs</h1>',
        f'<p style="margin:0 0 20px;color:#666;font-size:13px;">'
        f'Listed since {e(cutoff.strftime("%a %d %b %Y, %H:%M"))} UTC &middot; '
        f'filter: {e(filter_text)}</p>',
    ]

    # The email itself can never play audio, so point at the page that can.
    if player_url and sections:
        out.append(
            f'<p style="margin:0 0 24px;"><a href="{e(player_url)}" '
            'style="display:inline-block;background:#111;color:#fff;'
            'text-decoration:none;font-size:14px;font-weight:600;'
            'padding:11px 18px;border-radius:6px;">'
            '&#127911; Open the player</a>'
            '<span style="color:#888;font-size:12px;display:block;margin-top:6px;">'
            'Play every track and save likes from one page &mdash; an e-mail '
            'can\'t do either of those on its own.'
            '</span></p>'
        )

    if not sections:
        out.append(
            '<p style="background:#f5f5f5;padding:14px;border-radius:6px;">'
            'No new matching listings today.</p>'
        )
    else:
        for store, items, genre_label in sections:
            note = (
                f' <span style="color:#888;font-weight:normal;font-size:11px;">'
                f'&mdash; filter: {e(genre_label)}</span>'
                if genre_label is not None else ''
            )
            out.append(
                f'<h2 style="font-size:16px;margin:26px 0 10px;padding-bottom:6px;'
                f'border-bottom:2px solid #111;">{e(store)} '
                f'<span style="color:#888;font-weight:normal;">({len(items)})</span>{note}</h2>'
            )
            for item in items:
                # Clicking the sleeve plays the record where possible, since
                # that is the thing you most want to do with a new listing.
                videos = item.get("videos") or []
                play_target = playlist_url(videos) or (videos[0]["uri"] if videos else "")

                thumb = ""
                if item["thumb"]:
                    image = (
                        f'<img src="{e(item["thumb"])}" width="60" height="60" alt="" '
                        f'style="display:block;border-radius:4px;background:#eee;">'
                    )
                    if play_target:
                        image = (f'<a href="{e(play_target)}" '
                                 f'style="text-decoration:none;">{image}</a>')
                    thumb = (
                        '<td width="64" style="padding:0 12px 0 0;vertical-align:top;">'
                        f'{image}</td>'
                    )

                # Price is the thing a reader scans for first, so it gets its
                # own weight; condition/format become small badges rather than
                # running text; label/catno drops to visibly lighter fine
                # print. All three were the same grey/size before, which made
                # the whole line read as one undifferentiated blob.
                price_html = (
                    f'<span style="font-size:15px;font-weight:700;color:#111;'
                    f'margin-right:7px;">{e(item["price"])}</span>'
                )
                condition_text = item["condition"]
                if item["sleeve"] and item["sleeve"] != item["condition"]:
                    condition_text += f' / {item["sleeve"]} sleeve'
                badge = ('display:inline-block;font-size:11px;font-weight:600;'
                         'padding:3px 8px;border-radius:10px;margin:0 5px 4px 0;')
                meta = price_html + (
                    f'<span style="{badge}background:#f0f0f0;color:#555;">'
                    f'{e(condition_text)}</span>'
                )
                if item.get("formats"):
                    meta += (
                        f'<span style="{badge}background:#eef4ff;color:#3a5f9e;">'
                        f'{e(", ".join(item["formats"]))}</span>'
                    )
                if item.get("vinyl_only"):
                    # A distinct gold accent so it reads as a step up from
                    # the neutral format badge, not just a repeat of "Vinyl".
                    meta += (
                        f'<span style="{badge}background:#fff4d6;color:#8a6d00;'
                        f'font-weight:700;">&#9733; Vinyl Only</span>'
                    )
                if item.get("stock_note"):
                    # Not-yet-available is the thing most worth flagging
                    # clearly -- amber for "coming soon", muted red for
                    # genuinely sold out, both visually distinct from the
                    # neutral condition/format badges above.
                    stock_bg, stock_fg = (
                        ("#fdf0d5", "#8a5a00") if item.get("stock_status") == "preorder"
                        else ("#fde8e8", "#a33")
                    )
                    meta += (
                        f'<span style="{badge}background:{stock_bg};color:{stock_fg};">'
                        f'{e(item["stock_note"])}</span>'
                    )

                fine_parts = []
                if fineprint_text(item):
                    fine_parts.append(e(fineprint_text(item)))
                if community_text(item):
                    fine_parts.append(f'<span style="color:#666;white-space:nowrap;">'
                                      f'{e(community_text(item))}</span>')
                catno = ""
                if fine_parts:
                    catno = (f'<div style="color:#999;font-size:11.5px;margin-top:5px;">'
                             f'{" &middot; ".join(fine_parts)}</div>')

                # Plain lines with <br>, not a list or a table: survives every
                # mail client's CSS stripping and still lines up well enough.
                tracklist = ""
                if item.get("tracklist"):
                    lines = []
                    for t in item["tracklist"]:
                        name = (f'{e(t["artist"])} &ndash; {e(t["title"])}'
                                if t.get("artist") else e(t["title"]))
                        pos = (f'<span style="color:#999;display:inline-block;'
                               f'min-width:26px;">{e(t["pos"])}</span> ' if t.get("pos") else "")
                        dur = (f' <span style="color:#999;">{e(t["dur"])}</span>'
                               if t.get("dur") else "")
                        lines.append(pos + name + dur)
                    tracklist = ('<div style="margin-top:6px;color:#444;font-size:12px;'
                                 'line-height:1.55;">' + "<br>".join(lines) + '</div>')

                out.append(
                    '<table role="presentation" cellpadding="0" cellspacing="0" border="0" '
                    'style="width:100%;margin:0 0 20px;"><tr>'
                    + thumb +
                    '<td style="vertical-align:top;">'
                    f'<a href="{e(item["url"])}" '
                    f'style="color:#0b5fff;text-decoration:none;font-weight:600;">'
                    f'{e(item["description"])}</a>'
                    f'<div style="margin-top:5px;">{meta}</div>'
                    + catno +
                    f'<div style="color:#888;font-size:12px;">{e(item["tags"])}</div>'
                    + tracklist + listen_html(item, e) +
                    '</td></tr></table>'
                )

    if stats.get("unchecked"):
        out.append(
            '<p style="margin-top:24px;padding:10px;background:#fffbe6;'
            'border-left:3px solid #d90;font-size:13px;color:#7a5c00;">'
            f'A store bulk-listed today: {stats["unchecked"]} listing(s) were left '
            'unchecked after this run hit its lookup budget. Narrow '
            'LOOKBACK_HOURS, or raise MAX_RELEASE_LOOKUPS.</p>'
        )

    if stats["failed_sellers"]:
        out.append(
            '<p style="margin-top:24px;padding:10px;background:#fff4f4;'
            'border-left:3px solid #c00;font-size:13px;color:#900;">'
            'Could not check: ' + e(", ".join(stats["failed_sellers"])) +
            '. See the GitHub Actions log.</p>'
        )

    out.append(
        f'<p style="margin-top:28px;color:#999;font-size:12px;border-top:1px solid #eee;'
        f'padding-top:10px;">{stats["considered"]} new listing(s) seen, '
        f'{stats["matched"]} matched.</p></div>'
    )
    return "\n".join(out)


def render_text(sections, cutoff: datetime, genres: list[str], stats: dict,
                player_url: str = "", extras: dict | None = None) -> str:
    """Plain-text alternative. Improves deliverability and keeps the mail
    readable in clients that block HTML."""
    filter_text = ", ".join(genres) if genres else "everything (no filter)"
    lines = render_extras_text(extras) + [
        "NEW ON DISCOGS",
        f'Listed since {cutoff.strftime("%a %d %b %Y, %H:%M")} UTC',
        f"Filter: {filter_text}",
        "",
    ]
    if player_url and sections:
        lines += [f"Play them all here: {player_url}", ""]
    if not sections:
        lines.append("No new matching listings today.")
    for store, items, genre_label in sections:
        header = f"{store} ({len(items)})"
        if genre_label is not None:
            header += f" -- filter: {genre_label}"
        lines.append(header)
        lines.append("-" * len(header))
        for item in items:
            year = f" ({item['year']})" if item.get("year") else ""
            lines.append(f"  {item['description']}{year}")
            lines.append(f"    {item['price']} | {item['condition']} | {item['tags']}")
            if community_text(item):
                lines.append(f"    {community_text(item)}")
            for track in item.get("tracklist") or []:
                lines.append(f"      {track_text(track)}")
            lines.append(f"    {item['url']}")
            videos = item.get("videos") or []
            playlist = playlist_url(videos)
            if playlist:
                lines.append(f"    Play all {len(videos)}: {playlist}")
            elif videos:
                lines.append(f"    Listen: {videos[0]['uri']}")
        lines.append("")
    if stats.get("unchecked"):
        lines.append(f"NOTE: {stats['unchecked']} listing(s) left unchecked - "
                     f"lookup budget spent (a store bulk-listed).")
    if stats["failed_sellers"]:
        lines.append(f"Could not check: {', '.join(stats['failed_sellers'])}")
    lines.append(f"{stats['considered']} new listing(s) seen, {stats['matched']} matched.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------

def send_email(subject: str, html_body: str, text_body: str) -> None:
    """Send via any SMTP provider. Port 465 uses implicit SSL, anything else
    (587, 25) connects plain and upgrades with STARTTLS."""
    host = os.environ["SMTP_HOST"]
    port = env_int("SMTP_PORT", 465)
    user = os.environ["SMTP_USER"]
    password = os.environ["SMTP_PASS"]
    mail_from = env_str("MAIL_FROM", user)
    recipients = [r.strip() for r in os.environ["MAIL_TO"].split(",") if r.strip()]

    if not recipients:
        raise RuntimeError("MAIL_TO did not contain any email address")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = mail_from
    msg["To"] = ", ".join(recipients)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid()
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    LOG.info("Sending to %s via %s:%s", ", ".join(recipients), host, port)
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=HTTP_TIMEOUT) as server:
            server.login(user, password)
            server.send_message(msg, from_addr=mail_from, to_addrs=recipients)
    else:
        with smtplib.SMTP(host, port, timeout=HTTP_TIMEOUT) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(user, password)
            server.send_message(msg, from_addr=mail_from, to_addrs=recipients)
    LOG.info("Email sent.")


def require_env(names: list[str]) -> None:
    missing = [n for n in names if not os.environ.get(n, "").strip()]
    if missing:
        raise SystemExit(
            "Missing required environment variable(s): " + ", ".join(missing) +
            "\nSet them as GitHub repo secrets (Settings > Secrets and variables > "
            "Actions), or export them locally. See README.md."
        )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="Build the digest but print it instead of emailing. "
                             "Needs only DISCOGS_TOKEN.")
    parser.add_argument("--out", metavar="FILE",
                        help="Also write the HTML digest to this file.")
    parser.add_argument("--player-dir", metavar="DIR",
                        help="Write the playable web page into this directory as "
                             "<YYYY-MM-DD>.html, then prune older dated pages.")
    parser.add_argument("--keep-days", type=int, default=ARCHIVE_KEEP_DAYS,
                        metavar="N",
                        help=f"Days of dated player pages to keep "
                             f"(default {ARCHIVE_KEEP_DAYS}).")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )

    dry_run = args.dry_run or env_flag("DRY_RUN")

    require_env(["DISCOGS_TOKEN"])
    if not dry_run:
        require_env(["SMTP_HOST", "SMTP_USER", "SMTP_PASS", "MAIL_TO"])

    sellers = env_sellers("SELLERS", SELLERS)
    genres = env_csv_list("GENRES_INCLUDE", GENRES_INCLUDE)
    formats = env_csv_list("FORMATS_INCLUDE", FORMATS_INCLUDE)
    genres_by_store = env_genres_by_store("GENRES_BY_STORE", GENRES_BY_STORE)
    clone_rss_enabled = env_flag("CLONE_RSS_ENABLED", CLONE_RSS_ENABLED)
    clone_audio_max_items = env_int("CLONE_AUDIO_MAX_ITEMS", CLONE_AUDIO_MAX_ITEMS)
    deejay_enabled = env_flag("DEEJAY_ENABLED", DEEJAY_ENABLED)
    deejay_max_items = env_int("DEEJAY_MAX_ITEMS", DEEJAY_MAX_ITEMS)
    deejay_discogs_max_items = env_int(
        "DEEJAY_DISCOGS_LOOKUP_MAX_ITEMS", DEEJAY_DISCOGS_LOOKUP_MAX_ITEMS
    )
    deejay_stock_max_items = env_int(
        "DEEJAY_STOCK_CHECK_MAX_ITEMS", DEEJAY_STOCK_CHECK_MAX_ITEMS
    )
    yoyaku_enabled = env_flag("YOYAKU_ENABLED", YOYAKU_ENABLED)
    yoyaku_max_items = env_int("YOYAKU_MAX_ITEMS", YOYAKU_MAX_ITEMS)
    yoyaku_audio_max_items = env_int("YOYAKU_AUDIO_MAX_ITEMS", YOYAKU_AUDIO_MAX_ITEMS)
    lookback = env_int("LOOKBACK_HOURS", LOOKBACK_HOURS)
    if lookback <= 0:
        LOG.warning("LOOKBACK_HOURS must be positive - using %s", LOOKBACK_HOURS)
        lookback = LOOKBACK_HOURS
    soundcloud_enabled = env_flag("SOUNDCLOUD_ENABLED", SOUNDCLOUD_ENABLED)
    sellers_enabled = env_flag("SELLERS_ENABLED", SELLERS_ENABLED)
    sellers_max_age = env_int("SELLERS_MAX_AGE_HOURS", SELLERS_MAX_AGE_HOURS)

    if not sellers:
        raise SystemExit("No sellers configured - nothing to check.")

    cutoff = datetime.now(timezone.utc) - timedelta(hours=lookback)
    LOG.info("Lookback %sh (cutoff %s UTC)", lookback, cutoff.strftime("%Y-%m-%d %H:%M"))
    LOG.info("Genre filter: %s", ", ".join(genres) if genres else "(none - keeping everything)")
    LOG.info("Format filter: %s", ", ".join(formats) if formats else "(none - keeping everything)")
    for override_user, override_genres in genres_by_store.items():
        LOG.info("  per-store override for %s: %s", override_user,
                 ", ".join(override_genres) if override_genres else "(none - keeping everything)")
    LOG.info("Sellers: %s", ", ".join(sellers))
    LOG.info("Caps: %d page(s)/seller (%d listings), %d release lookup(s)/run",
             env_int("MAX_PAGES", MAX_PAGES), env_int("MAX_PAGES", MAX_PAGES) * PER_PAGE,
             env_int("MAX_RELEASE_LOOKUPS", MAX_RELEASE_LOOKUPS))
    LOG.info("Extra sources: clone.nl RSS %s (audio for up to %d item(s)), "
             "deejay.de scrape %s, yoyaku.io API %s (audio for up to %d item(s))",
             "on" if clone_rss_enabled else "off", clone_audio_max_items,
             "on" if deejay_enabled else "off",
             "on" if yoyaku_enabled else "off", yoyaku_audio_max_items)

    user_agent = env_str("USER_AGENT", USER_AGENT)
    api = Discogs(
        os.environ["DISCOGS_TOKEN"].strip(),
        user_agent,
        env_int("MAX_RELEASE_LOOKUPS", MAX_RELEASE_LOOKUPS),
        env_int("MAX_VIDEOS_PER_RELEASE", MAX_VIDEOS_PER_RELEASE),
        env_int("MAX_PAGES", MAX_PAGES),
    )

    # Computed here rather than after build_digest, because it doubles as
    # the "now" fed into the deejay.de seen-state below -- one timestamp for
    # the whole run rather than a second, separately-drifted one.
    generated = datetime.now(timezone.utc)
    stamp = generated.strftime("%Y-%m-%d")

    # Explicit "already shown" tracking, one file per source, all using the
    # same git-as-state pattern: deejay.de needs this because it has no
    # per-item posted date to filter on at all (see the DEEJAY_* comments
    # near the top); Discogs sellers and clone.nl's RSS feed DO have a
    # lookback window, but that alone lets the same item land in two
    # consecutive digests purely because the windows overlap -- these two
    # seen-files close that gap for them too. Only meaningful when docs/ is
    # actually being written -- a run with no --player-dir has nowhere to
    # persist the updated state, so nothing here is loaded or saved.
    docs_dir = os.path.dirname(args.player_dir.rstrip("/\\")) or "." if args.player_dir else ""
    deejay_seen_path = os.path.join(docs_dir, "deejay_seen.json") if docs_dir else ""
    discogs_seen_path = os.path.join(docs_dir, "discogs_seen.json") if docs_dir else ""
    clone_seen_path = os.path.join(docs_dir, "clone_seen.json") if docs_dir else ""
    yoyaku_seen_path = os.path.join(docs_dir, "yoyaku_seen.json") if docs_dir else ""
    # Separate from the seen-id files above: those dedup which items get
    # matched, this accumulates what's actually been PUBLISHED today, so a
    # second same-day run (a manual one, or a scheduled trigger that fired
    # hours late) adds to today's page instead of replacing it.
    today_sections_path = os.path.join(docs_dir, "today_sections.json") if docs_dir else ""

    deejay_seen = load_deejay_seen(deejay_seen_path)
    discogs_seen = load_deejay_seen(discogs_seen_path)
    clone_seen = load_deejay_seen(clone_seen_path)
    yoyaku_seen = load_deejay_seen(yoyaku_seen_path)
    if docs_dir:
        LOG.info(
            "Already-shown ids loaded: %d deejay.de, %d Discogs, %d clone.nl RSS, "
            "%d yoyaku.io",
            len(deejay_seen), len(discogs_seen), len(clone_seen), len(yoyaku_seen),
        )

    started = time.monotonic()
    sections, stats = build_digest(
        api, sellers, cutoff, genres, formats, genres_by_store,
        user_agent=user_agent,
        clone_rss_enabled=clone_rss_enabled,
        clone_audio_max_items=clone_audio_max_items,
        deejay_enabled=deejay_enabled,
        deejay_max_items=deejay_max_items,
        deejay_discogs_max_items=deejay_discogs_max_items,
        deejay_stock_max_items=deejay_stock_max_items,
        yoyaku_enabled=yoyaku_enabled,
        yoyaku_max_items=yoyaku_max_items,
        yoyaku_audio_max_items=yoyaku_audio_max_items,
        deejay_seen=deejay_seen,
        discogs_seen=discogs_seen,
        clone_seen=clone_seen,
        yoyaku_seen=yoyaku_seen,
        now=generated,
    )
    elapsed = time.monotonic() - started

    # Records thrown out on a digest page stay out, here and at every other
    # shop (see "Not interested: the trash" above). Still marked as seen
    # above, so they don't come back once taken out of the trash either.
    trash_keys = load_trash_keys(os.path.join(docs_dir, "trash.json")) if docs_dir else set()
    sections, trashed = drop_trashed(sections, trash_keys)
    if trashed:
        stats["matched"] -= trashed
        LOG.info("%d record(s) left out: in the trash", trashed)

    LOG.info(
        "Done in %.0fs: %d new listing(s) seen, %d matched, across %d store(s). "
        "%d API request(s).",
        elapsed, stats["considered"], stats["matched"], len(sections), api.request_count,
    )
    if stats["unchecked"]:
        LOG.warning(
            "%d listing(s) left unchecked - the release-lookup budget ran out. "
            "A store bulk-listed. Lower LOOKBACK_HOURS or raise MAX_RELEASE_LOOKUPS.",
            stats["unchecked"],
        )

    player_url = ""
    base_url = env_str("PAGES_BASE_URL", "").rstrip("/")
    if base_url:
        player_url = f"{base_url}/archive/{stamp}.html"

    if args.player_dir:
        try:
            os.makedirs(args.player_dir, exist_ok=True)
            # Refreshed every run so likes.html can never end up loading a
            # player older than the one the digest pages ship with.
            write_player_assets(docs_dir)

            # Prune first, so the "earlier digests" nav only lists pages that
            # still exist after this run.
            removed = prune_archive(args.player_dir, args.keep_days, generated)
            if removed:
                LOG.info("Pruned %d archived page(s) older than %d days",
                         removed, args.keep_days)

            # The player page shows everything published TODAY, not just this
            # run's own matches -- so a same-day rerun (manual, or a schedule
            # that fired hours late) adds to the page instead of replacing
            # it. The email below still reports only this run's own new
            # matches; those are two legitimately different things, not the
            # same data shown twice.
            today_before = load_today_sections(today_sections_path, stamp)
            # What an earlier run today published may have been thrown out since.
            today_before, _ = drop_trashed(today_before, trash_keys)
            today_combined = merge_sections(today_before, sections)
            save_today_sections(today_sections_path, stamp, today_combined)
            if today_before and len(today_combined) != len(sections):
                LOG.info("Combined with %d section(s) already published today (%d total)",
                         len(today_before), len(today_combined))

            earlier = archive_links(args.player_dir, stamp)
            page_path = os.path.join(args.player_dir, f"{stamp}.html")

            # Belt-and-braces on top of the accumulator above: never replace
            # an existing page with an empty one. The accumulator alone can't
            # cover the case where its file is missing or was reset -- e.g.
            # the first run after this shipped, where a good page was already
            # published earlier today but there was no record of it yet.
            # Publishing "nothing" over something is never the better outcome.
            page_exists = os.path.isfile(page_path) and os.path.getsize(page_path) > 0
            if not today_combined and page_exists:
                LOG.info("Nothing to show this run, but %s already has a page - keeping it",
                         stamp)
            else:
                with open(page_path, "w", encoding="utf-8") as handle:
                    handle.write(render_player_page(
                        today_combined, cutoff, genres, stats, generated, earlier, base_url
                    ))
                LOG.info("Wrote player page to %s (%d earlier page(s) linked)",
                         page_path, len(earlier))

            if deejay_seen_path:
                save_deejay_seen(deejay_seen_path, stats["deejay_seen"],
                                 DEEJAY_SEEN_KEEP_DAYS, generated)
            if discogs_seen_path:
                save_deejay_seen(discogs_seen_path, stats["discogs_seen"],
                                 DEEJAY_SEEN_KEEP_DAYS, generated)
            if clone_seen_path:
                save_deejay_seen(clone_seen_path, stats["clone_seen"],
                                 DEEJAY_SEEN_KEEP_DAYS, generated)
            if yoyaku_seen_path:
                save_deejay_seen(yoyaku_seen_path, stats["yoyaku_seen"],
                                 DEEJAY_SEEN_KEEP_DAYS, generated)
            if docs_dir:
                LOG.info(
                    "Already-shown ids now remembered: %d deejay.de, %d Discogs, "
                    "%d clone.nl RSS, %d yoyaku.io",
                    len(stats["deejay_seen"]), len(stats["discogs_seen"]),
                    len(stats["clone_seen"]), len(stats["yoyaku_seen"]),
                )
        except OSError as exc:
            # A failed page must not cost you the email.
            LOG.error("Could not write the player page: %s", exc)
            player_url = ""

    if player_url:
        LOG.info("Player page will be at %s", player_url)
    elif args.player_dir:
        LOG.warning("PAGES_BASE_URL is not set - the email will have no player link")

    # Is each liked record still available? See LIKES_STATUS_ENABLED near the
    # top. Runs on dry runs too: it only describes the shops, it doesn't mark
    # anything as already reported.
    if docs_dir and env_flag("LIKES_STATUS_ENABLED", LIKES_STATUS_ENABLED):
        liked = load_json_file(os.path.join(docs_dir, "likes.json"), {})
        if isinstance(liked, dict) and liked:
            likes_status_path = os.path.join(docs_dir, "likes_status.json")
            try:
                save_json_file(likes_status_path, refresh_likes_status(
                    liked, load_json_file(likes_status_path, {}), api, user_agent,
                    generated, env_int("LIKES_CHECK_MAX_ITEMS", LIKES_CHECK_MAX_ITEMS),
                ))
            except Exception as exc:
                # Anything at all: this is extra information on the Likes
                # page, never worth losing the email or the publish over.
                LOG.error("Could not refresh the likes' availability: %s", exc)

    # The browser extension's files (see SOUNDCLOUD_ENABLED near the top).
    # Read from docs/, compared with this script's own memory of last time.
    # That memory is only updated on a real send: a dry run must not swallow
    # tomorrow's "came in stock" by marking it as already reported.
    extras: dict = {}
    sc_seen_path = os.path.join(docs_dir, "soundcloud_seen.json") if docs_dir else ""
    sellers_seen_path = os.path.join(docs_dir, "discogs_sellers_seen.json") if docs_dir else ""
    sc_new_seen = sellers_new_seen = None
    if docs_dir and soundcloud_enabled:
        likes = load_json_file(os.path.join(docs_dir, "soundcloud_likes.json"), None)
        if likes and likes.get("releases"):
            events, sc_new_seen, first_run, buyable_now = soundcloud_stock_events(
                likes, load_json_file(sc_seen_path, {}), generated
            )
            extras["soundcloud"] = {
                "events": events,
                "first_run": first_run,
                "buyable_now": buyable_now,
                "tracked": len(likes["releases"]),
            }
            LOG.info("SoundCloud likes: %d release(s) tracked, %d came in stock%s",
                     len(likes["releases"]), len(events),
                     " (first run - baseline only)" if first_run else "")
        else:
            LOG.info("SoundCloud likes: no docs/soundcloud_likes.json from the extension yet")
    if docs_dir and sellers_enabled:
        data = load_json_file(os.path.join(docs_dir, "discogs_sellers.json"), None)
        info, sellers_new_seen = sellers_summary(
            data, load_json_file(sellers_seen_path, {}), generated, sellers_max_age
        )
        if info:
            extras["sellers"] = info
            LOG.info("Discogs sellers: %d with %d+ record(s), scan from %s%s",
                     len(info["sellers"]), info["min"], info["updated"],
                     " (stale)" if info["stale"] else "")
        else:
            LOG.info("Discogs sellers: no docs/discogs_sellers.json from the extension yet")

    html_body = render_html(sections, cutoff, genres, stats, player_url, extras)
    text_body = render_text(sections, cutoff, genres, stats, player_url, extras)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(html_body)
        LOG.info("Wrote HTML digest to %s", args.out)

    subject = (
        f"Record digest - {stats['matched']} new"
        if stats["matched"]
        else "Record digest - nothing new"
    )
    sc_events = (extras.get("soundcloud") or {}).get("events") or []
    if sc_events:
        # The thing you'd open the mail for, so it goes in the subject too.
        subject += f" - {len(sc_events)} SoundCloud-like(s) op voorraad"
    subject += f" - {datetime.now(timezone.utc).strftime('%d %b %Y')}"

    if dry_run:
        LOG.info("Dry run - not sending email. Subject would be: %s", subject)
        print("\n" + text_body)
    else:
        try:
            send_email(subject, html_body, text_body)
        except (smtplib.SMTPException, OSError) as exc:
            LOG.error("Sending the email failed: %s", exc)
            return 1
        # Only now that the mail is out: remember what was reported.
        try:
            if sc_new_seen is not None:
                save_json_file(sc_seen_path, sc_new_seen)
            if sellers_new_seen is not None and extras.get("sellers"):
                save_json_file(sellers_seen_path, sellers_new_seen)
        except OSError as exc:
            LOG.error("Could not save the SoundCloud/sellers memory: %s", exc)

    # Non-zero exit if any store could not be checked, so the run shows red
    # in GitHub Actions and you actually notice -- except deejay.de, which
    # has repeatedly failed with a connect timeout from Actions specifically
    # while reachable in under a second from elsewhere, then recovered on
    # its own a run or two later with no action taken. That pattern -- a
    # few failures, then fine again -- is what DEEJAY_SOFT_FAIL exists for:
    # still an ERROR in the log and still shown in the digest as "Could not
    # check", just not something to page you over every time it happens.
    #
    # clone.nl's RSS feed gets the same treatment via CLONE_RSS_SOFT_FAIL:
    # its Cloudflare has answered Actions with 403 for days on end, and a red
    # run there also skips the publish step (dead player link, lost seen-ids).
    soft = set()
    if env_flag("DEEJAY_SOFT_FAIL", DEEJAY_SOFT_FAIL):
        soft.add("deejay.de")
    if env_flag("CLONE_RSS_SOFT_FAIL", CLONE_RSS_SOFT_FAIL):
        soft.add("clone.nl RSS")
    hard_failures = [s for s in stats["failed_sellers"] if s not in soft]
    if hard_failures:
        LOG.error("Failed sellers: %s", ", ".join(hard_failures))
        return 1
    if stats["failed_sellers"]:
        LOG.warning("Not failing the run for: %s (soft-fail is on for these sources)",
                   ", ".join(stats["failed_sellers"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())

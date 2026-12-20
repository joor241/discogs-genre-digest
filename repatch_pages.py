#!/usr/bin/env python3
"""Bring the published day pages up to date with the generator's player and filter.

Every day page under docs/ carries its own copy of the player and the filter
(see render_player_page), so a change to either only reaches pages written
after it. This rewrites the parts of each page that come from code -- the
<head> around the title, the place of the filter bar, and the scripts at the
end -- and leaves the records themselves alone.

    python repatch_pages.py           # docs/index.html and docs/archive/*.html
    python repatch_pages.py --check   # only say which pages would change

Line endings: this checkout may hold the pages with CRLF (core.autocrlf), the
generator writes LF. Pages are compared and patched as LF and written back the
way they were found.
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

import discogs_genre_digest as dgd

DOCS = Path(__file__).resolve().parent / "docs"
MOUNT = '<div id="dgfilter" class="dgf"></div>'
LIKES_SCRIPT = "<script>window.DIGEST_BASE_URL="
NO_RECORDS = '<p class="none">No new matching listings.</p>'


def code_parts() -> tuple[str, str, str]:
    """(head before <title>, head after </title> up to <body>, scripts after the
    footer) as the generator writes them today, taken from a page it renders."""
    now = datetime.now(timezone.utc)
    item = {"description": "Artist - Title", "price": "10.00 EUR", "condition": "New",
            "url": "https://www.discogs.com/sell/item/1", "tags": "House", "thumb": "",
            "videos": []}
    page = dgd.render_player_page([("Shop", [item], None)], now, [], {}, now, [], base_url="")
    pre = page[:page.index("<title>")]
    post = page[page.index("</title>") + len("</title>"):page.index("<body>") + len("<body>")]
    tail = page[page.rindex("</footer>\n") + len("</footer>\n"):]
    return pre, post, tail[:tail.index(LIKES_SCRIPT)]


def patch(text: str, parts: tuple[str, str, str]) -> str:
    pre, post, scripts = parts
    t0, t1 = text.index("<title>"), text.index("</title>") + len("</title>")
    body = text.index("<body>", t1) + len("<body>")
    text = pre + text[t0:t1] + post + text[body:]
    if MOUNT not in text and NO_RECORDS not in text:
        sub = text.index('<p class="sub">')
        end = text.index("</p>", sub) + len("</p>")
        text = text[:end] + "\n" + MOUNT + text[end:]
    foot = text.rindex("</footer>\n") + len("</footer>\n")
    likes = text.index(LIKES_SCRIPT, foot)
    return text[:foot] + scripts + text[likes:]


def records(text: str) -> str:
    """The part of a page that is data, not code: from the title to the footer."""
    text = text.replace("\n" + MOUNT, "")
    return text[text.index("<title>"):text.index("</title>")] + \
        text[text.index('<div class="wrap">'):text.rindex("</footer>")]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="change nothing, only report")
    args = ap.parse_args(argv)
    parts = code_parts()
    pages = [DOCS / "index.html"] + sorted((DOCS / "archive").glob("*.html"))
    changed = 0
    for path in pages:
        if not dgd.ARCHIVE_NAME_RE.match(path.name) and path.name != "index.html":
            continue
        raw = path.read_bytes().decode("utf-8")
        crlf = "\r\n" in raw
        text = raw.replace("\r\n", "\n")
        try:
            new = patch(text, parts)
        except ValueError:
            print(f"  overgeslagen (onbekende opbouw): {path.relative_to(DOCS)}")
            continue
        if records(new) != records(text):
            raise SystemExit(f"{path.name}: the records would change -- stopping")
        if patch(new, parts) != new:
            raise SystemExit(f"{path.name}: patching twice gives something else -- stopping")
        if new == text:
            continue
        changed += 1
        print(f"  {'zou bijwerken' if args.check else 'bijgewerkt'}: {path.relative_to(DOCS)}")
        if not args.check:
            path.write_bytes((new.replace("\n", "\r\n") if crlf else new).encode("utf-8"))
    print(f"{changed} van {len(pages)} pagina's {'verouderd' if args.check else 'bijgewerkt'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

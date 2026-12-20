"""SoundCloud: every track you liked, with whatever it says about its label.

    python -m labeldb.soundcloud [--user 401391636]

Uses SoundCloud's public api-v2 with the same client id its own website uses
(found in its JavaScript, the way playbar does it). Your likes are public, so no
login is needed. Writes labeldb/data/soundcloud_likes.json.

Optionally also reads what the release finder in your Chrome extension already
matched to Discogs (its scan is stored in Chrome's extension storage); that gives
a Discogs label for a few hundred likes. Missing or unreadable: skipped.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .common import DATA, load_json, log, save_json

SC_USER = os.environ.get("LABELDB_SC_USER", "401391636")
LIKES_JSON = DATA / "soundcloud_likes.json"
RF_JSON = DATA / "release_finder_scan.json"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

# The release finder's Chrome storage (extension "bandcamp track sorter").
EXT_ID = os.environ.get("LABELDB_RF_EXTENSION", "alkahklaampiiahdpmidfdhblcgkidpo")
CHROME_PROFILE = os.environ.get("LABELDB_CHROME_PROFILE", "Default")
READ_LDB = Path(os.environ.get(
    "LABELDB_READ_LDB", r"C:\Users\joork\Documents\bandcamp track sorter\tests-clone\read-ldb.js"))


def http_get(url: str) -> str:
    for attempt in range(6):
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json, text/html"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                wait = float(e.headers.get("Retry-After") or 0) or 15 * (attempt + 1)
                log(f"  SoundCloud {e.code}, {wait:.0f} s wachten")
                time.sleep(wait)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"SoundCloud gaf geen antwoord op {url.split('?')[0]}")


def client_id() -> str:
    page = http_get("https://soundcloud.com/")
    for src in reversed(re.findall(r'src="(https://a-v2\.sndcdn\.com/assets/[^"]+\.js)"', page)):
        try:
            m = re.search(r'client_id:"([a-zA-Z0-9]{20,})"', http_get(src))
        except Exception:
            continue
        if m:
            return m.group(1)
    raise RuntimeError("Kon SoundCloud's client_id niet vinden")


def compact(like: dict) -> dict | None:
    t = like.get("track") or {}
    if not t.get("id"):
        return None
    pm = t.get("publisher_metadata") or {}
    user = t.get("user") or {}
    return {
        "id": t["id"],
        "liked_at": like.get("created_at") or "",
        "title": t.get("title") or "",
        "artist": pm.get("artist") or "",
        "uploader": user.get("username") or "",
        "uploader_permalink": (user.get("permalink") or "").lower(),
        "label_name": (t.get("label_name") or "").strip(),
        "publisher": (pm.get("publisher") or "").strip(),
        "p_line": (pm.get("p_line") or "").strip(),
        "c_line": (pm.get("c_line") or "").strip(),
        "release_title": pm.get("release_title") or pm.get("album_title") or "",
        "isrc": pm.get("isrc") or "",
        "description": (t.get("description") or "")[:800],
        "purchase_url": t.get("purchase_url") or "",
        "genre": t.get("genre") or "",
        "tags": t.get("tag_list") or "",
        "permalink_url": t.get("permalink_url") or "",
    }


def fetch_likes(user: str) -> list[dict]:
    cid = client_id()
    url = (f"https://api-v2.soundcloud.com/users/{user}/track_likes"
           f"?limit=200&linked_partitioning=1&client_id={cid}")
    out, pages = [], 0
    while url and pages < 100:
        data = json.loads(http_get(url))
        for like in data.get("collection") or []:
            c = compact(like)
            if c:
                out.append(c)
        nxt = data.get("next_href")
        url = (nxt + ("&" if "?" in nxt else "?") + f"client_id={cid}") if nxt else None
        pages += 1
        time.sleep(0.5)
    return out


def read_release_finder() -> dict:
    """SoundCloud track id -> Discogs release id, from the release finder's scan."""
    src = Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "User Data" / \
        CHROME_PROFILE / "Local Extension Settings" / EXT_ID
    if not src.is_dir() or not READ_LDB.is_file() or not shutil.which("node"):
        return {}
    with tempfile.TemporaryDirectory() as tmp:
        copy, outdir = Path(tmp) / "ldb", Path(tmp) / "out"
        copy.mkdir()
        outdir.mkdir()
        for f in src.iterdir():
            if f.suffix in (".ldb", ".log"):
                shutil.copy2(f, copy / f.name)
        subprocess.run(["node", str(READ_LDB), str(copy), str(outdir), "releaseFinderScanV1"],
                       capture_output=True, timeout=300)
        scan = load_json(outdir / "releaseFinderScanV1.json", {}) or {}
    out = {}
    for card in (scan.get("releases") or {}).values():
        d = (card.get("sources") or {}).get("discogs") or {}
        if not d.get("id"):
            continue
        for sc_id in card.get("scIds") or []:
            out[str(sc_id)] = {"release_id": int(d["id"]), "label": d.get("label") or "",
                               "catno": d.get("catno") or ""}
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--user", default=SC_USER, help="je SoundCloud-gebruikers-id")
    args = ap.parse_args(argv)
    likes = fetch_likes(args.user)
    save_json(LIKES_JSON, {"fetched": int(time.time()), "user": args.user, "likes": likes})
    with_label = sum(1 for x in likes if x["label_name"] or x["publisher"] or x["p_line"])
    log(f"SoundCloud: {len(likes)} likes, {with_label} met een label- of uitgeversveld")
    try:
        rf = read_release_finder()
    except Exception as e:  # optional source: never fatal
        log(f"release finder niet te lezen ({e}); overgeslagen")
        rf = {}
    if rf:
        save_json(RF_JSON, rf)
        log(f"release finder: {len(rf)} SoundCloud-nummers aan een Discogs-release gekoppeld")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

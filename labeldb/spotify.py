"""Spotify: your playlists, and the label of every track in the ones you select.

Reads through the Spotify desktop app you are logged in to, via its debug port
9223 (the playbar shortcut starts Spotify with it). No developer app, no password:
it borrows the app's own session for the same internal addresses the app uses.
The public Web API is no option -- it answers that session with 429 straight away.

    python -m labeldb.spotify playlists   # list all playlists, (re)write the selection file
    python -m labeldb.spotify tracks      # labels of every track in the selected playlists

Which playlists count is decided in labeldb/spotify-playlists.txt: [x] counts,
[ ] does not. The first run pre-selects house playlists on name; your edits are
kept on later runs. New playlists get a guess, marked "nieuw".
"""
from __future__ import annotations

import argparse
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

from .common import DATA, HERE, load_json, log, save_json

CDP_LIST = "http://127.0.0.1:9223/json"
SPCLIENT = "https://spclient.wg.spotify.com"
SELECTION = HERE / "spotify-playlists.txt"
ROOTLIST_JSON = DATA / "spotify_rootlist.json"
PLAYLIST_CACHE = DATA / "spotify_playlist_cache.json"
TRACK_CACHE = DATA / "spotify_track_cache.json"
TRACKS_JSON = DATA / "spotify_tracks.json"
B62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"


def b62_to_hex(s: str) -> str:
    n = 0
    for ch in s:
        n = n * 62 + B62.index(ch)
    return f"{n:032x}"


class SpotifyError(RuntimeError):
    pass


class Session:
    """The desktop app's own request headers, captured from its network traffic.
    Refreshed automatically when the token expires (about once an hour)."""

    def __init__(self, wait_s: int = 240):
        self.wait_s = wait_s
        self.headers: dict = {}
        self.lock = threading.Lock()
        self.user = ""
        self._min_gap = 0.08          # ~12 requests/s at most, all threads together
        self._next_at = 0.0
        self.refresh()

    def refresh(self) -> None:
        import websocket  # websocket-client

        try:
            targets = json.load(urllib.request.urlopen(CDP_LIST, timeout=5))
        except OSError as e:
            raise SpotifyError(
                "Spotify luistert niet op poort 9223. Sluit Spotify en open het via de "
                "Spotify-snelkoppeling (die van playbar), dan opnieuw proberen.") from e
        page = next((t for t in targets if t.get("type") == "page"
                     and "xpui" in t.get("url", "")), None)
        if not page:
            raise SpotifyError("Geen Spotify-venster gevonden op poort 9223.")
        ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=5,
                                         suppress_origin=True)
        try:
            ws.send(json.dumps({"id": 1, "method": "Network.enable", "params": {}}))
            ws.send(json.dumps({"id": 2, "method": "Runtime.evaluate", "params": {
                "expression": "Object.keys(localStorage).map(k => k.split(':')[0])"
                              ".find(k => /^[a-z0-9]{20,}$/.test(k)) || ''",
                "returnByValue": True}}))
            found: dict = {}
            start = time.time()
            end = start + self.wait_s
            reloaded = False
            while time.time() < end and "authorization" not in found:
                # An idle Spotify can go minutes without a request to read along
                # with. Refreshing the window (not the app: playback goes on)
                # makes it fetch your library straight away.
                if not reloaded and time.time() - start > 15:
                    ws.send(json.dumps({"id": 3, "method": "Page.reload", "params": {}}))
                    reloaded = True
                try:
                    msg = json.loads(ws.recv())
                except websocket.WebSocketTimeoutException:
                    continue
                if msg.get("id") == 2:
                    self.user = (msg.get("result", {}).get("result", {}) or {}).get("value") or self.user
                if msg.get("method") in ("Network.requestWillBeSent",
                                         "Network.requestWillBeSentExtraInfo"):
                    p = msg["params"]
                    h = (p.get("request") or {}).get("headers") or p.get("headers") or {}
                    low = {k.lower(): v for k, v in h.items()}
                    if low.get("authorization", "").lower().startswith("bearer "):
                        found = {k: v for k, v in low.items() if k in (
                            "authorization", "client-token", "app-platform",
                            "spotify-app-version")}
        finally:
            ws.close()
        if "authorization" not in found:
            raise SpotifyError("Spotify deed binnen %d s geen verzoek waarin ik kon "
                               "meelezen. Klik iets aan in Spotify en probeer opnieuw." % self.wait_s)
        self.headers = found

    def get(self, path: str):
        url = path if path.startswith("http") else SPCLIENT + path
        refreshed = False
        for attempt in range(8):
            with self.lock:
                wait = self._next_at - time.time()
                self._next_at = max(time.time(), self._next_at) + self._min_gap
                headers = dict(self.headers)
            if wait > 0:
                time.sleep(wait)
            headers["Accept"] = "application/json"
            req = urllib.request.Request(url, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code == 401 and not refreshed:
                    with self.lock:
                        log("Spotify-sessie verlopen, opnieuw meelezen...")
                        self.refresh()
                    refreshed = True
                    continue
                if e.code == 404:
                    return None
                if e.code == 429 or e.code >= 500:
                    delay = float(e.headers.get("Retry-After") or 0) or min(60, 2 ** attempt)
                    with self.lock:
                        self._next_at = max(self._next_at, time.time() + delay)
                    time.sleep(delay)
                    continue
                raise SpotifyError(f"HTTP {e.code} op {url.split('?')[0]}") from e
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                time.sleep(min(30, 2 ** attempt))
        raise SpotifyError(f"Geen antwoord van Spotify op {url.split('?')[0]}")


# --- playlists ------------------------------------------------------------------

def fetch_rootlist(s: Session) -> list[dict]:
    """Every playlist in your library, in order, with the folder it sits in."""
    user = s.user
    if not user:
        raise SpotifyError("Kon je Spotify-gebruikersnaam niet vinden.")
    data = s.get(f"/playlist/v2/user/{user}/rootlist"
                 "?decorate=revision,attributes,length,owner,timestamp&from=0&length=10000")
    contents = (data or {}).get("contents") or {}
    items, metas = contents.get("items") or [], contents.get("metaItems") or []
    folders: list[str] = []
    out = []
    for i, it in enumerate(items):
        uri = it.get("uri", "")
        if uri.startswith("spotify:start-group:"):
            name = urllib.parse.unquote_plus(uri.split(":", 3)[3]) if uri.count(":") >= 3 else ""
            folders.append(name)
            continue
        if uri.startswith("spotify:end-group:"):
            if folders:
                folders.pop()
            continue
        if not uri.startswith("spotify:playlist:"):
            continue
        meta = metas[i] if i < len(metas) else {}
        out.append({
            "id": uri.rsplit(":", 1)[1],
            "name": ((meta.get("attributes") or {}).get("name") or "").strip(),
            "owner": meta.get("ownerUsername") or "",
            "own": (meta.get("ownerUsername") or "") == user,
            "length": meta.get("length") or 0,
            "revision": meta.get("revision") or "",
            "folder": " / ".join(f for f in folders if f),
            "added": int((it.get("attributes") or {}).get("timestamp") or 0),
        })
    return out


# Pre-selection on name only. Deliberately broad for house and its neighbours,
# deliberately strict for anything that names another genre.
HOUSE_WORDS = re.compile(
    r"\b(house|deep|tech|minimal|minimale|rominimal|romanian|micro|microhouse|"
    r"garage|ukg|2[- ]?step|speed ?garage|groove|grooves|jackin|jacking|disco|nu ?disco|"
    r"italo|acid|afro|dub|dubby|lo[- ]?fi house|electro|breaks|club|dj|set|mix|"
    r"warm ?up|after|afterparty|underground|vinyl|records|label|dance|rave|"
    r"loft|ade|dekmantel|panorama|fabric|berghain|trip|hypnotic|rolling|bassline|"
    r"funky|soulful|chicago|detroit|balearic|leftfield|electronic|elektronisch)\b", re.I)
OTHER_GENRE = re.compile(
    r"\b(hip ?hop|rap|trap|drill|r ?&? ?b|rnb|pop|rock|metal|punk|indie|jazz|blues|"
    r"country|folk|classical|klassiek|piano|lofi beats|lo-fi beats|study|focus|sleep|"
    r"slaap|kids|kinder|kerst|christmas|xmas|carnaval|carnival|schlager|levenslied|"
    r"nederlandstalig|reggaeton|latin|salsa|bachata|kpop|k-pop|anime|soundtrack|"
    r"podcast|audiobook|workout|gym|hardstyle|hardcore|gabber|dnb|drum ?(and|&|n) ?bass|"
    r"dubstep|psytrance|trance|edm|bigroom|big room|top ?40|top ?100|hits|oldies|"
    r"80s|90s|00s|ballad|acoustic|akoestisch|singer)\b", re.I)


def guess_house(p: dict) -> tuple[bool, str]:
    text = f"{p['name']} {p['folder']}"
    other = OTHER_GENRE.search(text)
    house = HOUSE_WORDS.search(text)
    if house and not other:
        return True, f"naam: '{house.group(0).lower()}'"
    if other and not house:
        return False, f"naam: '{other.group(0).lower()}'"
    if house and other:
        return False, f"twijfel: '{house.group(0).lower()}' en '{other.group(0).lower()}'"
    return False, "naam zegt niets"


LINE = re.compile(r"^\s*\[(?P<mark>[ xX])\]\s*(?P<rest>.*?)\s*\|\s*(?P<id>[0-9A-Za-z]{22})\s*$")


def read_selection() -> dict[str, bool]:
    try:
        text = SELECTION.read_text(encoding="utf-8-sig")
    except OSError:
        return {}
    out = {}
    for line in text.splitlines():
        m = LINE.match(line)
        if m:
            out[m.group("id")] = m.group("mark").lower() == "x"
    return out


def write_selection(playlists: list[dict], previous: dict[str, bool]) -> dict[str, int]:
    lines = [
        "# Spotify-playlists voor de labeldatabase van de digest.",
        "# [x] = telt mee, [ ] = telt niet mee. Zet of haal het kruisje weg, sla op,",
        "# en draai daarna:  python -m labeldb.spotify tracks",
        "# Bij de eerste keer gekozen op naam (house en aanverwant). Jouw keuzes",
        "# blijven bij een volgende run staan; nieuwe playlists krijgen een gok (nieuw).",
        "# Achter de | staat de Spotify-id: laat die staan.",
        "",
    ]
    stats = {"x": 0, "leeg": 0, "nieuw": 0}
    by_folder: dict[str, list[dict]] = {}
    for p in playlists:
        by_folder.setdefault(p["folder"] or "(geen map)", []).append(p)
    for folder, ps in by_folder.items():
        lines.append(f"## {folder}")
        for p in ps:
            if p["id"] in previous:
                on, why = previous[p["id"]], ""
            else:
                on, why = guess_house(p)
                if previous:
                    why = "nieuw, " + why
                    stats["nieuw"] += 1
            stats["x" if on else "leeg"] += 1
            owner = "" if p["own"] else f"  (van {p['owner']})"
            note = f"  -- {why}" if why else ""
            name = p["name"].replace("|", "/")
            lines.append(f"[{'x' if on else ' '}] {name}  ({p['length']} nrs){owner}{note}  | {p['id']}")
        lines.append("")
    SELECTION.write_text("\n".join(lines), encoding="utf-8")
    return stats


def cmd_playlists(args) -> None:
    s = Session()
    pls = fetch_rootlist(s)
    save_json(ROOTLIST_JSON, {"user": s.user, "fetched": int(time.time()), "playlists": pls}, indent=1)
    stats = write_selection(pls, read_selection())
    log(f"{len(pls)} playlists ({sum(p['own'] for p in pls)} van jezelf), "
        f"{stats['x']} aangevinkt, {stats['leeg']} niet"
        + (f", {stats['nieuw']} nieuw" if stats["nieuw"] else ""))
    log(f"Keuze staat in {SELECTION}")


# --- tracks ---------------------------------------------------------------------

def fetch_playlist_items(s: Session, pid: str) -> list[dict]:
    items, start = [], 0
    while True:
        data = s.get(f"/playlist/v2/playlist/{pid}?decorate=revision,attributes,length,owner,timestamp"
                     f"&from={start}&length=500")
        contents = (data or {}).get("contents") or {}
        batch = contents.get("items") or []
        for it in batch:
            a = it.get("attributes") or {}
            items.append({"uri": it.get("uri", ""), "added": int(a.get("timestamp") or 0)})
        total = (data or {}).get("length") or 0
        start += len(batch)
        if not batch or start >= total:
            return items


def track_info(s: Session, tid: str) -> dict | None:
    t = s.get(f"/metadata/4/track/{b62_to_hex(tid)}?market=from_token")
    if not t:
        return None
    album = t.get("album") or {}
    date = album.get("date") or {}
    isrc = next((x.get("id") for x in t.get("external_id") or [] if x.get("type") == "isrc"), "")
    return {
        "title": t.get("name") or "",
        "artists": [a.get("name") for a in t.get("artist") or [] if a.get("name")],
        "album": album.get("name") or "",
        "album_artists": [a.get("name") for a in album.get("artist") or [] if a.get("name")],
        "label": (album.get("label") or "").strip(),
        "year": date.get("year"),
        "isrc": isrc,
    }


def cmd_tracks(args) -> None:
    """Fetch every playlist, not just the ticked ones: which ones are house is
    decided afterwards on their content (labeldb.select), and the selection
    file only filters at build time. Spotify's own generated playlists (Your Top
    Songs, DJ, Blends) are skipped: they are not your choices."""
    root = load_json(ROOTLIST_JSON)
    if not root:
        raise SpotifyError("Eerst: python -m labeldb.spotify playlists")
    pls = [p for p in root["playlists"] if p["owner"] != "spotify"]
    s = Session()
    pcache = load_json(PLAYLIST_CACHE, {}) or {}
    tcache = load_json(TRACK_CACHE, {}) or {}

    # 1. contents per playlist (cached by revision: unchanged playlists cost nothing)
    log(f"{len(pls)} playlists ophalen...")
    for i, p in enumerate(pls, 1):
        c = pcache.get(p["id"])
        if not c or c.get("revision") != p["revision"] or args.refresh:
            pcache[p["id"]] = {"revision": p["revision"], "items": fetch_playlist_items(s, p["id"])}
        if i % 25 == 0:
            save_json(PLAYLIST_CACHE, pcache)
            log(f"  {i}/{len(pls)} playlists")
    save_json(PLAYLIST_CACHE, pcache)

    # 2. metadata per unique track (cached forever: a track's label does not change)
    ids = []
    for p in pls:
        for it in pcache[p["id"]]["items"]:
            if it["uri"].startswith("spotify:track:"):
                ids.append(it["uri"].rsplit(":", 1)[1])
    todo = sorted({t for t in ids if t not in tcache})
    log(f"{len(set(ids))} unieke nummers, {len(todo)} nog op te halen")
    done = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = {pool.submit(track_info, s, t): t for t in todo}
        for f in as_completed(futs):
            t = futs[f]
            try:
                tcache[t] = f.result() or {"missing": True}
            except SpotifyError as e:
                log(f"  {t}: {e}")
            done += 1
            if done % 500 == 0:
                save_json(TRACK_CACHE, tcache)
                log(f"  {done}/{len(todo)} nummers")
    save_json(TRACK_CACHE, tcache)

    # 3. one row per (playlist, track)
    rows = []
    for p in pls:
        for it in pcache[p["id"]]["items"]:
            if not it["uri"].startswith("spotify:track:"):
                continue
            tid = it["uri"].rsplit(":", 1)[1]
            info = tcache.get(tid) or {}
            if info.get("missing"):
                continue
            rows.append({"playlist_id": p["id"], "playlist": p["name"], "added": it["added"],
                         "track_id": tid, **info})
    save_json(TRACKS_JSON, {"fetched": int(time.time()), "playlists": len(pls), "rows": rows})
    labels = {r["label"] for r in rows if r.get("label")}
    log(f"klaar: {len(rows)} nummers uit {len(pls)} playlists, {len(labels)} verschillende labels")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("playlists", help="alle playlists ophalen en de keuzelijst bijwerken")
    t = sub.add_parser("tracks", help="labels van de nummers in de gekozen playlists")
    t.add_argument("--refresh", action="store_true", help="playlists opnieuw ophalen, ook als ze niet veranderd zijn")
    args = ap.parse_args(argv)
    try:
        {"playlists": cmd_playlists, "tracks": cmd_tracks}[args.cmd](args)
    except SpotifyError as e:
        log(f"FOUT: {e}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

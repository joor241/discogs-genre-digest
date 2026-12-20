"""Build docs/labels.json: the labels you already collect, plus related labels.

    python -m labeldb.build            # build and write docs/labels.json
    python -m labeldb.build --report   # also print the playlist and label tables

Three kinds of label end up in the file, each with the reason the page shows:
  collection  in your Spotify house playlists, SoundCloud likes or digest hearts
              ("Spotify 12 · SoundCloud 3 · ♥ 1")
  family      parent label or sublabel of one of those, per Discogs
  related     shares artists with your labels on Discogs
              ("4 artists with Quirk")

Which Spotify playlists count: labeldb/spotify-playlists.txt. This step first
works out per playlist how much of it is house (from the Discogs export: the
styles of each track's label and artist) and ticks the house ones. A tick you
set or removed yourself is never overwritten.
"""
from __future__ import annotations

import argparse
import json
import math
import pickle
import re
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone

import numpy as np

from .common import (DATA, DERIVED, DOCS, is_noise_label, label_key, load_json, log,
                     norm_name, save_json, strip_disambig)
from . import spotify as sp_mod

OUT = DOCS / "labels.json"
AUTO_JSON = DATA / "spotify_auto_selection.json"

# A playlist counts as house when at least this share of its tracks is.
HOUSE_PLAYLIST_SHARE = 0.5
# A track counts as house when its label's or artist's Discogs releases are.
HOUSE_TRACK_SHARE = 0.35
# Related labels: at least this many different shared artists, and mostly
# house/disco themselves.
RELATED_MIN_ARTISTS = 2
RELATED_MIN_DANCE_SHARE = 0.3
RELATED_MAX = 1500
FAMILY_MIN_RELEASES = 3
# Small labels, where the hidden gems are: too little on Discogs for the
# rules above (3 releases, 2 shared artists). For a label this small one
# shared artist is enough, if that artist is not on every label, and the
# label has to be mostly house or disco. Ranked by the share of its artists
# that are yours: 1 of 3 beats 2 of 40.
SMALL_RELEASES = 50
SMALL_MIN_DANCE_SHARE = 0.5
SMALL_ARTIST_MAX_LABELS = 30
SMALL_MAX = 2500
# A label of yours this big that is hardly house or disco is a major or a
# catch-all (Columbia, Atlantic, Virgin: Spotify names them for many a house
# reissue). It would match every pop 12" in the shops, so it is left out.
BROAD_MIN_RELEASES = 500
BROAD_MAX_DANCE_SHARE = 0.2


# --- Discogs lookups -------------------------------------------------------------

class Discogs:
    def __init__(self):
        t0 = time.time()
        with open(DERIVED / "labels.pkl", "rb") as f:
            self.labels: dict = pickle.load(f)
        lc = np.load(DERIVED / "label_counts.npz")
        self.l_n, self.l_elec, self.l_house, self.l_disco = lc["n"], lc["elec"], lc["house"], lc["disco"]
        self.l_y0, self.l_y1 = lc["y0"], lc["y1"]
        ac = np.load(DERIVED / "artist_counts.npz")
        self.a_n, self.a_elec, self.a_house, self.a_disco = ac["n"], ac["elec"], ac["house"], ac["disco"]
        pairs = np.load(DERIVED / "pairs.npy")
        # Separate contiguous int64 columns. searchsorted with a Python int on
        # the int32 file copies the whole column to int64 on every call: 3.8 ms
        # instead of 5 us, which made this step take many minutes.
        pairs = pairs.astype(np.int64)
        by_label = pairs[np.argsort(pairs[:, 0], kind="stable")]
        by_artist = pairs[np.argsort(pairs[:, 1], kind="stable")]
        self.bl_key = np.ascontiguousarray(by_label[:, 0])
        self.bl_val = np.ascontiguousarray(by_label[:, 1])
        self.ba_key = np.ascontiguousarray(by_artist[:, 1])
        self.ba_val = np.ascontiguousarray(by_artist[:, 0])
        self.n_pairs = len(pairs)
        self.wanted = load_json(DERIVED / "wanted.json", {}) or {}
        info = load_json(DERIVED / "dump_info.json", {}) or {}
        self.dump_date = info.get("date", "")
        # name keys -> ids, electronic only (that is where the digest lives)
        self.label_keys: dict[str, list[int]] = defaultdict(list)
        for lid, rec in self.labels.items():
            if lid < len(self.l_elec) and self.l_elec[lid]:
                self.label_keys[label_key(rec[0])].append(lid)
        self.artist_name: dict[int, str] = {}
        self.artist_keys: dict[str, list[int]] = defaultdict(list)
        # newline="\n": a few names hold a carriage return, which the default
        # mode would take for the end of the line.
        with open(DERIVED / "artist_names.tsv", encoding="utf-8", newline="\n") as f:
            for line in f:
                aid_s, _, name = line.rstrip("\n").partition("\t")
                if not aid_s.isdigit():
                    continue
                aid = int(aid_s)
                name = name.replace("\r", " ")
                self.artist_name[aid] = name
                self.artist_keys[norm_name(name)].append(aid)
        # SoundCloud account -> label, from the label's own links on Discogs
        self.sc_label: dict[str, int] = {}
        for lid, rec in self.labels.items():
            for sc in rec[3]:
                old = self.sc_label.get(sc)
                if old is None or self.elec(lid) > self.elec(old):
                    self.sc_label[sc] = lid
        log(f"Discogs-gegevens geladen ({len(self.labels):,} labels, {len(pairs):,} paren, "
            f"{time.time() - t0:.0f} s)")

    def _get(self, arr, i):
        return int(arr[i]) if 0 <= i < len(arr) else 0

    def elec(self, lid):
        return self._get(self.l_elec, lid)

    def artist_releases(self, aid):
        return self._get(self.a_n, aid)

    def name(self, lid):
        return self.labels.get(lid, ("",))[0]

    def label_artists(self, lid) -> np.ndarray:
        lo, hi = np.searchsorted(self.bl_key, lid, "left"), np.searchsorted(self.bl_key, lid, "right")
        return self.bl_val[lo:hi]

    def artist_labels(self, aid) -> np.ndarray:
        lo, hi = np.searchsorted(self.ba_key, aid, "left"), np.searchsorted(self.ba_key, aid, "right")
        return self.ba_val[lo:hi]

    def _names_on(self, lid) -> set[str]:
        """Normalised names of everyone who released on this label (cached)."""
        cache = self.__dict__.setdefault("_names_cache", {})
        got = cache.get(lid)
        if got is None:
            got = cache[lid] = {norm_name(self.artist_name.get(int(a), ""))
                                for a in self.label_artists(lid)}
        return got

    def label_share(self, lid) -> tuple[int, float, float]:
        n = self._get(self.l_n, lid)
        if not n:
            return 0, 0.0, 0.0
        return n, self._get(self.l_house, lid) / n, self._get(self.l_disco, lid) / n

    def artist_share(self, artist_name: str) -> tuple[int, float, float]:
        best = None
        for aid in self.artist_keys.get(norm_name(artist_name), []):
            n = self._get(self.a_n, aid)
            if best is None or n > best[0]:
                best = (n, self._get(self.a_house, aid) / max(n, 1), self._get(self.a_disco, aid) / max(n, 1))
        return best or (0, 0.0, 0.0)

    def resolve(self, raw: str, artists: set[str] | None = None) -> tuple[int, str]:
        """Discogs label id for a label name seen elsewhere, and how sure:
        'artist' (one of the track's artists released on it), 'unique' (only
        one electronic label with that name), 'name' (several; the biggest)."""
        cands = self.label_keys.get(label_key(raw), [])
        if not cands:
            return 0, ""
        if artists:
            want = {norm_name(a) for a in artists if a}
            best, best_hits = 0, 0
            for lid in cands:
                names = self._names_on(lid)
                hits = len(want & names)
                if hits > best_hits or (hits == best_hits and hits and self.elec(lid) > self.elec(best)):
                    best, best_hits = lid, hits
            if best_hits:
                return best, "artist"
        if len(cands) == 1:
            return cands[0], "unique"
        return max(cands, key=self.elec), "name"


# --- label names out of free text -------------------------------------------------

_PLINE = re.compile(r"^\s*(?:\(?[pc℗©]\)?|phonographic copyright|copyright)?\s*(?:\d{4}\s*)?", re.I)
_LICENSE = re.compile(r"\b(?:under (?:exclusive )?licen[cs]e (?:to|from)|distributed by|"
                      r"a division of|marketed by|all rights reserved)\b.*$", re.I)


def label_from_line(text: str) -> str:
    """'(P) 2024 Quirk Records under exclusive licence to X' -> 'Quirk Records'."""
    if not text:
        return ""
    s = _PLINE.sub("", text.strip())
    s = _LICENSE.sub("", s).strip(" .,-–;:")
    return s if 2 <= len(s) <= 60 else ""


# --- playlists: how much of each is house ------------------------------------------

def track_kind(d: Discogs, label: str, artists: list[str], cache: dict) -> str:
    """'house', 'disco', 'other' or '?' (Discogs does not know it)."""
    key = (label, tuple(artists))
    if key in cache:
        return cache[key]
    evid = []
    if label and not is_noise_label(label, artists):
        lid, how = d.resolve(label, set(artists))
        if lid and how != "name":
            n, h, dsc = d.label_share(lid)
            if n >= 3:
                evid.append((math.log2(1 + n), h, dsc))
    for a in artists[:3]:
        n, h, dsc = d.artist_share(a)
        if n >= 2:
            evid.append((math.log2(1 + n) * 0.7, h, dsc))
    if not evid:
        kind = "?"
    else:
        w = sum(e[0] for e in evid)
        h = sum(e[0] * e[1] for e in evid) / w
        dsc = sum(e[0] * e[2] for e in evid) / w
        kind = "house" if h >= HOUSE_TRACK_SHARE else "disco" if dsc >= HOUSE_TRACK_SHARE else "other"
    cache[key] = kind
    return kind


def classify_playlists(d: Discogs, rows: list[dict], root: dict) -> dict[str, dict]:
    cache: dict = {}
    per: dict[str, Counter] = defaultdict(Counter)
    seen = set()
    for r in rows:
        k = (r["playlist_id"], r["track_id"])
        if k in seen:
            continue
        seen.add(k)
        per[r["playlist_id"]][track_kind(d, r.get("label", ""), r.get("artists") or [], cache)] += 1
    out = {}
    for p in root["playlists"]:
        c = per.get(p["id"], Counter())
        total = sum(c.values())
        out[p["id"]] = {"total": total, "house": c["house"], "disco": c["disco"],
                        "other": c["other"], "unknown": c["?"],
                        "share": c["house"] / total if total else 0.0}
    return out


def update_selection(root: dict, stats: dict[str, dict]) -> dict[str, bool]:
    """Re-tick playlists on content, keeping every choice the user made by hand."""
    current = sp_mod.read_selection()
    auto_before = load_json(AUTO_JSON, {}) or {}
    auto_now, chosen = {}, {}
    lines_reason = {}
    for p in root["playlists"]:
        if p["owner"] == "spotify":
            continue
        s = stats.get(p["id"]) or {"total": 0, "share": 0, "house": 0, "disco": 0}
        guess = s["total"] >= 3 and s["share"] >= HOUSE_PLAYLIST_SHARE
        auto_now[p["id"]] = guess
        manual = p["id"] in current and p["id"] in auto_before and current[p["id"]] != auto_before[p["id"]]
        chosen[p["id"]] = current[p["id"]] if manual else guess
        if s["total"]:
            why = f"{round(100 * s['share'])}% house"
            disco = round(100 * s["disco"] / s["total"])
            if disco:
                why += f", {disco}% disco"
            why += f" (van {s['total']} nrs)"
        else:
            why = "geen nummers"
        lines_reason[p["id"]] = ("zelf gekozen; " if manual else "") + why
    save_json(AUTO_JSON, auto_now)
    write_selection_file(root, chosen, lines_reason)
    return chosen


def write_selection_file(root: dict, chosen: dict[str, bool], reason: dict[str, str]) -> None:
    lines = [
        "# Spotify-playlists voor de labeldatabase van de digest.",
        "# [x] = telt mee, [ ] = telt niet mee. Zet of haal een kruisje weg, sla op en",
        "# draai daarna:  python -m labeldb.build",
        "# Aangevinkt op inhoud: het deel van de nummers dat house is (volgens Discogs:",
        "# de stijlen van het label en de artiest). Jouw eigen kruisjes blijven staan.",
        "# Achter de | staat de Spotify-id: laat die staan.",
        "",
    ]
    ps = [p for p in root["playlists"] if p["owner"] != "spotify"]
    ps.sort(key=lambda p: (not chosen.get(p["id"]), -(p["length"] or 0)))
    lines.append("## Telt mee")
    header_done = False
    for p in ps:
        on = chosen.get(p["id"], False)
        if not on and not header_done:
            lines += ["", "## Telt niet mee"]
            header_done = True
        name = p["name"].replace("|", "/")
        owner = "" if p["own"] else f"  (van {p['owner']})"
        lines.append(f"[{'x' if on else ' '}] {name}{owner}  -- {reason.get(p['id'], '')}  | {p['id']}")
    sp_mod.SELECTION.write_text("\n".join(lines) + "\n", encoding="utf-8")


# --- collecting your labels ---------------------------------------------------------

class Collection:
    def __init__(self, d: Discogs):
        self.d = d
        self.items: dict[str, dict] = {}       # "id:123" or "key:quirk" -> entry

    def add(self, raw: str, source: str, when: float, artists: list[str],
            lid: int = 0, item_id: str = "", group: str = "", method: str = "") -> None:
        """group: the playlist a Spotify track sits in; method: how a
        SoundCloud like was tied to this label. Both only for the explanation
        on the page."""
        raw = (raw or "").strip()
        if not raw and not lid:
            return
        if raw and is_noise_label(raw, artists):
            return
        how = "discogs" if lid else ""
        guess = 0
        if not lid and raw:
            lid, how = self.d.resolve(raw, set(artists))
            if how == "name":          # a guess between namesakes: keep it by name
                guess, lid = lid, 0
        if lid and self.d.name(lid).lower().startswith("not on label"):
            return
        k = f"id:{lid}" if lid else f"key:{label_key(raw)}"
        e = self.items.get(k)
        if not e:
            e = self.items[k] = {"lid": lid, "name": self.d.name(lid) if lid else raw,
                                 "aliases": set(), "src": defaultdict(set),
                                 "first": None, "last": None, "guess": 0,
                                 "groups": set(), "methods": defaultdict(set)}
        if group:
            e["groups"].add(group)
        if method:
            e["methods"][method].add(item_id)
        # The biggest namesake, only to tell whether the name is a major's.
        if guess and not e["guess"]:
            e["guess"] = guess
        if raw:
            e["aliases"].add(raw)
        e["src"][source].add(item_id or f"{raw}|{when}")
        if when:
            e["first"] = when if e["first"] is None else min(e["first"], when)
            e["last"] = when if e["last"] is None else max(e["last"], when)


def iso_to_ts(s: str) -> float:
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def discogs_release_labels(d: Discogs, rid: int) -> list[tuple[int, str]]:
    w = d.wanted.get(str(rid))
    if w:
        return [(int(x[0]), x[1]) for x in w.get("labels") or []]
    # Newer than the export: ask the API (no token needed for this).
    req = urllib.request.Request(f"https://api.discogs.com/releases/{rid}", headers={
        "User-Agent": "DiscogsGenreDigest-labeldb/1.0 +https://github.com/joor241/discogs-genre-digest"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode("utf-8"))
        time.sleep(2.5)  # 25 requests a minute without a token
        return [(int(x.get("id") or 0), x.get("name") or "") for x in data.get("labels") or []]
    except (urllib.error.URLError, ValueError, TimeoutError):
        return []


def collect(d: Discogs, chosen: dict[str, bool]) -> tuple[Collection, dict]:
    col = Collection(d)
    stats = Counter()
    # Spotify
    tracks = load_json(sp_mod.TRACKS_JSON, {}) or {}
    # Every row, also a track that sits in several playlists: it counts once
    # (by track id), but each playlist it is in is remembered.
    seen = set()
    for r in tracks.get("rows") or []:
        if not chosen.get(r["playlist_id"]):
            continue
        stats["spotify_rows"] += 1
        seen.add(r["track_id"])
        col.add(r.get("label", ""), "sp", (r.get("added") or 0) / 1000,
                (r.get("artists") or []) + (r.get("album_artists") or []),
                item_id=r["track_id"], group=r["playlist_id"])
    stats["spotify_tracks"] = len(seen)
    stats["spotify_playlists"] = sum(1 for v in chosen.values() if v)
    # SoundCloud
    sc = load_json(DATA / "soundcloud_likes.json", {}) or {}
    rf = load_json(DATA / "release_finder_scan.json", {}) or {}
    for like in sc.get("likes") or []:
        stats["soundcloud"] += 1
        when = iso_to_ts(like.get("liked_at", ""))
        artists = [a for a in (like.get("artist"), like.get("uploader")) if a]
        iid = str(like["id"])
        lid = d.sc_label.get(like.get("uploader_permalink", ""))
        if lid:
            col.add("", "sc", when, artists, lid=lid, item_id=iid, method="acc")
            stats["sc_by_account"] += 1
            continue
        m = rf.get(iid)
        if m:
            labs = [x for x in discogs_release_labels(d, m["release_id"])
                    if x[0] and not x[1].lower().startswith("not on label")]
            if labs:
                col.add(labs[0][1], "sc", when, artists, lid=labs[0][0], item_id=iid, method="rel")
                stats["sc_by_release_finder"] += 1
                continue
        raw = like.get("label_name") or like.get("publisher") or \
            label_from_line(like.get("p_line", "")) or label_from_line(like.get("c_line", ""))
        if raw and not is_noise_label(raw, artists):
            col.add(raw, "sc", when, artists, item_id=iid, method="fld")
            stats["sc_by_field"] += 1
    # Hearts on digest pages
    likes = load_json(DOCS / "likes.json", {}) or {}
    for url, v in likes.items():
        stats["hearts"] += 1
        rid = v.get("release_id")
        when = iso_to_ts(v.get("liked_at", "")) if isinstance(v.get("liked_at"), str) else \
            (v.get("liked_at") or 0) / (1000 if (v.get("liked_at") or 0) > 1e11 else 1)
        if not rid:
            continue
        labs = [x for x in discogs_release_labels(d, int(rid))
                if x[0] and not x[1].lower().startswith("not on label")]
        if labs:
            col.add(labs[0][1], "h", when, [], lid=labs[0][0], item_id=url)
            stats["hearts_with_label"] += 1
    return col, dict(stats)


# --- related labels and family --------------------------------------------------------

MAX_ARTIST_LABELS = 150   # an artist on more labels than this connects everything


def related(d: Discogs, core: dict[int, float]) -> dict[int, dict]:
    """Labels that share artists with yours, best first.

    Every artist gets the summed weight of your labels they released on; a
    label scores the weights of its artists, each divided by log2(2 + the
    number of labels that artist is on) (someone on every label says little),
    and the total divided by the square root of its own number of artists (a
    huge label shares someone with everybody). Done on whole arrays: per label
    and artist in Python this took minutes."""
    lab, art = d.bl_key, d.bl_val
    n_art = int(art.max()) + 1
    n_lab = int(lab.max()) + 1
    size = np.bincount(lab, minlength=n_lab)  # artists per label (pairs are unique)
    core_ids = np.fromiter(core.keys(), dtype=np.int64)
    in_core = np.isin(lab, core_ids)
    # Your label's weight is spread over its artists: one artist of a small
    # label you love says more than one of Spinnin's thousand.
    weight_of = {k: w / math.sqrt(max(1, int(size[k]))) for k, w in core.items()}
    W = np.zeros(n_art)
    np.add.at(W, art[in_core], np.array([weight_of[int(x)] for x in lab[in_core]]))
    deg = np.bincount(art, minlength=n_art)
    aw = np.where((W > 0) & (deg <= MAX_ARTIST_LABELS), W / np.log2(2 + deg), 0.0)
    contrib = aw[art]
    keep = (contrib > 0) & ~in_core
    score = np.bincount(lab[keep], weights=contrib[keep], minlength=n_lab)
    shared = np.bincount(lab[keep], minlength=n_lab)   # pairs are unique: distinct artists
    # Shared artists who are on few labels: one of them ties a small label to yours.
    specific = np.bincount(lab[keep & (deg[art] <= SMALL_ARTIST_MAX_LABELS)], minlength=n_lab)
    releases = np.zeros(n_lab, dtype=np.int64)
    m = min(n_lab, len(d.l_n))
    releases[:m] = d.l_n[:m]
    core_set = set(core)

    def describe(c: int) -> dict | None:
        name = d.name(c)
        if not name or name.lower().startswith("not on label") or is_noise_label(name):
            return None
        via: Counter = Counter()
        via_artists: dict[int, list[int]] = defaultdict(list)
        for a in d.label_artists(c).tolist():
            if aw[a] > 0:
                for k in d.artist_labels(a).tolist():
                    if k in core_set:
                        via[k] += 1
                        via_artists[k].append(a)
        if not via:
            return None
        # Named after the label of yours it shares the most artists with: the
        # tag on the page says "N artists shared with X", so N should be the
        # best example there is.
        best_k = max(via, key=lambda k: (via[k], weight_of[k]))
        # A few of those artists for the explanation, the busiest first: the
        # names you are most likely to know.
        examples = sorted(via_artists[best_k], key=lambda a: -d.artist_releases(a))
        return {"score": float(score[c]), "artists": int(shared[c]), "via": best_k,
                "via_n": via[best_k],
                "examples": [strip_disambig(d.artist_name[a]) for a in examples
                             if d.artist_name.get(a)][:3]}

    out = {}
    cands = np.nonzero(shared >= RELATED_MIN_ARTISTS)[0]
    rank = score[cands] / np.sqrt(np.maximum(1, size[cands]))
    log(f"verwant: {len(cands)} kandidaten met {RELATED_MIN_ARTISTS}+ gedeelde artiesten")
    for c in cands[np.argsort(-rank, kind="stable")].tolist():
        if len(out) >= RELATED_MAX:
            break
        n, h, dsc = d.label_share(c)
        if d.elec(c) < 3 or h + dsc < RELATED_MIN_DANCE_SHARE:
            continue
        r = describe(c)
        if r:
            out[c] = r
    main = len(out)

    small = np.nonzero((releases >= 1) & (releases <= SMALL_RELEASES) &
                       ((shared >= RELATED_MIN_ARTISTS) | (specific >= 1)))[0]
    rank = score[small] / np.maximum(1, size[small])
    log(f"kleine labels: {len(small)} kandidaten")
    for c in small[np.argsort(-rank, kind="stable")].tolist():
        if len(out) - main >= SMALL_MAX:
            break
        if c in out:
            continue
        n, h, dsc = d.label_share(c)
        if d.elec(c) < 1 or h + dsc < SMALL_MIN_DANCE_SHARE:
            continue
        r = describe(c)
        if r:
            out[c] = r
    log(f"verwant: {main} gewone en {len(out) - main} kleine labels")
    return out


def family(d: Discogs, core: set[int]) -> dict[int, dict]:
    """Parent labels and sublabels of yours, if they put out house or disco
    themselves: the parent of a small house imprint is often a major or a
    distributor, and the sublabels of a major are everything."""
    out = {}
    for k in core:
        rec = d.labels.get(k)
        if not rec:
            continue
        parent, subs = rec[1], rec[2]
        cands = ([(parent, "parent")] if parent else []) + [(s, "sub") for s in subs]
        for c, rel in cands:
            if c in core or c in out:
                continue
            name = d.name(c)
            if not name or is_noise_label(name):
                continue
            # A sublabel with only a release or two counts too (that is where
            # the unknown ones are), if what little it has is house or disco.
            n, h, dsc = d.label_share(c)
            el = d.elec(c)
            if el >= FAMILY_MIN_RELEASES:
                if h + dsc < RELATED_MIN_DANCE_SHARE:
                    continue
            elif el < 1 or h + dsc < SMALL_MIN_DANCE_SHARE:
                continue
            out[c] = {"rel": rel, "of": k}
    return out


# --- writing docs/labels.json -----------------------------------------------------

def display(name: str) -> str:
    return strip_disambig(name)


def discogs_name(d: Discogs, lid: int) -> dict:
    """The exact Discogs name, only where it differs from the display name:
    "Quirk (2)". The page uses it to tell namesakes apart; written out for
    every label it would make the file a quarter bigger for nothing."""
    name = d.name(lid)
    return {"d": name} if name != display(name) else {}


def month(ts: float | None) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m") if ts else ""


def build(report: bool = False) -> dict:
    d = Discogs()
    root = load_json(sp_mod.ROOTLIST_JSON, {}) or {}
    tracks = load_json(sp_mod.TRACKS_JSON, {}) or {}
    chosen: dict[str, bool] = {}
    pstats = {}
    if root and tracks:
        pstats = classify_playlists(d, tracks.get("rows") or [], root)
        chosen = update_selection(root, pstats)
        log(f"playlists: {sum(chosen.values())} van {len(chosen)} tellen mee (house, op inhoud)")
    col, stats = collect(d, chosen)
    log(f"jouw labels: {len(col.items)}; familie en verwante labels zoeken...")

    entries: list[dict] = []
    # One key can stand for several labels ("Eightball Records" and
    # "Eightball Records Digital"): the page tries them in turn, best kind
    # first, and on a Discogs record takes the one with the exact name.
    keys: dict[str, list[int]] = defaultdict(list)
    prio = {"c": 0, "f": 1, "r": 2}

    def put_key(k: str, idx: int) -> None:
        if k and idx not in keys[k]:
            keys[k].append(idx)

    def size_of(c: int) -> dict:
        """The label itself on Discogs: releases, and the share house or disco.
        The page's Hidden gems choice reads the size."""
        n, h, dsc = d.label_share(c)
        # A release can be both house and disco: capped, it is still a share.
        return {"nr": n, "hd": round(100 * min(1.0, h + dsc))} if n else {}

    def ambiguous(c: int) -> dict:
        """"am": several electronic labels on Discogs go by this name. A shop
        that gives only the name cannot say which, so the page then leaves a
        family or related label out (an own label it keeps)."""
        return {"am": 1} if len(d.label_keys.get(label_key(d.name(c)), ())) > 1 else {}

    core_w: dict[int, float] = {}
    broad: list[str] = []
    for e in sorted(col.items.values(), key=lambda e: -sum(len(v) for v in e["src"].values())):
        n_sp, n_sc, n_h = len(e["src"]["sp"]), len(e["src"]["sc"]), len(e["src"]["h"])
        if e["lid"] or e["guess"]:
            n, h, dsc = d.label_share(e["lid"] or e["guess"])
            if n >= BROAD_MIN_RELEASES and h + dsc < BROAD_MAX_DANCE_SHARE:
                broad.append(f"{display(e['name'])} ({n:,} releases, {h + dsc:.0%} house/disco, "
                             f"sp={n_sp} sc={n_sc} h={n_h})")
                continue
        entry = {"n": display(e["name"]), "t": "c"}
        if e["lid"]:
            entry.update(discogs_name(d, e["lid"]))
            entry.update(size_of(e["lid"]))
        else:
            entry["x"] = 1           # known by name only, not tied to one Discogs label
        for k_, v in (("sp", n_sp), ("sc", n_sc), ("h", n_h)):
            if v:
                entry[k_] = v
        # For the explanation on hover: in how many playlists, and how the
        # SoundCloud likes were tied to the label (acc: the uploader is the
        # label's own account on Discogs, rel: the release finder matched the
        # track to a Discogs release, fld: the track's own label field).
        if e["groups"]:
            entry["pl"] = len(e["groups"])
        if e["methods"]:
            entry["scm"] = {m: len(ids) for m, ids in e["methods"].items()}
        if e["first"]:
            entry["y"] = [month(e["first"]), month(e["last"])]
        # The names your own sources gave it, where they differ: Spotify's
        # "Eightball Records" is tied to Discogs' "Eightball Records
        # Digital", and a Discogs record on "Eightball Records" is yours too.
        seen_names = {entry["n"].lower(), (entry.get("d") or "").lower()}
        al = sorted({a for a in e["aliases"] if a.lower() not in seen_names}, key=str.lower)[:5]
        if al:
            entry["al"] = al
        entries.append(entry)
        idx = len(entries) - 1
        put_key(label_key(e["name"]), idx)
        for a in e["aliases"]:
            put_key(label_key(a), idx)
        if e["lid"]:
            core_w[e["lid"]] = core_w.get(e["lid"], 0) + math.log2(1 + n_sp + 2 * n_sc + 3 * n_h)

    fam = family(d, set(core_w))
    log(f"familie: {len(fam)} parent- en sublabels")
    for c, f in fam.items():
        entries.append({"n": display(d.name(c)), **discogs_name(d, c), "t": "f", "rel": f["rel"],
                        "of": display(d.name(f["of"])), **size_of(c), **ambiguous(c)})
        put_key(label_key(d.name(c)), len(entries) - 1)

    rel = related(d, core_w)
    for c, r in rel.items():
        if c in fam:
            continue
        entries.append({"n": display(d.name(c)), **discogs_name(d, c), "t": "r",
                        "via": display(d.name(r["via"])), "a": r["via_n"], "s": r["artists"],
                        "ex": r["examples"], **size_of(c), **ambiguous(c)})
        put_key(label_key(d.name(c)), len(entries) - 1)

    counts = Counter(e["t"] for e in entries)
    # Best kind first; a single label is written as its number, not a list.
    keys = {k: (v[0] if len(v) == 1 else sorted(v, key=lambda i: prio[entries[i]["t"]])[:6])
            for k, v in keys.items()}
    out = {
        "v": 1,
        "built": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "dump": d.dump_date,
        "from": {"spotify_playlists": stats.get("spotify_playlists", 0),
                 "spotify_tracks": stats.get("spotify_tracks", 0),
                 "soundcloud_likes": stats.get("soundcloud", 0),
                 "hearts": stats.get("hearts", 0)},
        "count": {"collection": counts["c"], "family": counts["f"], "related": counts["r"]},
        "labels": entries,
        "keys": keys,
    }
    save_json(OUT, out, compact=True)
    log(f"docs/labels.json: {counts['c']} van jezelf, {counts['f']} familie, "
        f"{counts['r']} verwant, {len(keys)} zoeksleutels")
    log(f"bronnen: {json.dumps(stats)}")
    log(f"te breed, weggelaten: {len(broad)} labels")
    if report:
        print_report(root, pstats, chosen, entries)
        print("\n== Te breed (majors e.d.), niet als jouw label gebruikt ==")
        for b in broad[:40]:
            print(f"  {b}")
    return out


def print_report(root, pstats, chosen, entries) -> None:
    print("\n== Playlists (telt mee) ==")
    for p in sorted(root.get("playlists") or [], key=lambda p: -(pstats.get(p["id"], {}).get("total", 0))):
        s = pstats.get(p["id"])
        if s and chosen.get(p["id"]):
            print(f"  {s['share']:4.0%} house  {s['total']:5d} nrs  {p['name'][:60]}")
    print("\n== Grootste niet meegetelde playlists ==")
    rest = [p for p in root.get("playlists") or [] if not chosen.get(p["id"]) and p["id"] in pstats]
    for p in sorted(rest, key=lambda p: -pstats[p["id"]]["total"])[:25]:
        s = pstats[p["id"]]
        print(f"  {s['share']:4.0%} house  {s['disco'] / max(1, s['total']):4.0%} disco  "
              f"{s['total']:5d} nrs  ?={s['unknown']:4d}  {p['name'][:50]}")
    print("\n== Top 40 labels van jezelf ==")
    for e in [e for e in entries if e["t"] == "c"][:40]:
        print(f"  {e['n'][:40]:40s} sp={e.get('sp', 0):3d} sc={e.get('sc', 0):3d} "
              f"h={e.get('h', 0):2d}  {e.get('y', '')}")
    print("\n== Top 25 verwant ==")
    for e in [e for e in entries if e["t"] == "r"][:25]:
        print(f"  {e['n'][:40]:40s} via {e['via']} ({e['a']} artiesten, {e['s']} totaal)")
    print("\n== Familie (eerste 15) ==")
    for e in [e for e in entries if e["t"] == "f"][:15]:
        print(f"  {e['n'][:40]:40s} {e['rel']} van {e['of']}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--report", action="store_true")
    args = ap.parse_args(argv)
    build(report=args.report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

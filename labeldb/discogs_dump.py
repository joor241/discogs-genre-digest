"""Turn the Discogs monthly export (data.discogs.com, CC0) into small lookup files.

    python -m labeldb.discogs_dump [--date 20261201]

Reads  <DUMP_DIR>/discogs_<date>_labels.xml.gz    (88 MB)
       <DUMP_DIR>/discogs_<date>_releases.xml.gz  (10.6 GB)
Writes <DUMP_DIR>/derived/ :
  labels.pkl        id -> (name, parent id, sublabel ids, soundcloud names, bandcamp hosts)
  label_counts.npz  per label id: releases, electronic, house, disco, first/last year
  artist_counts.npz per artist id: releases, electronic, house, disco
  artist_names.tsv  artist id <tab> name (everyone credited as main artist)
  pairs.npy         (label id, artist id) for every electronic release: "who released where"
  wanted.json       full label/artist info for the release ids in wanted_ids.json

The release file is streamed once (about half an hour); nothing of it is kept.
"""
from __future__ import annotations

import argparse
import gzip
import html
import pickle
import re
import time
from pathlib import Path

import numpy as np

from .common import DATA, DERIVED, DOCS, DUMP_DIR, load_json, log, save_json

# --- styles -----------------------------------------------------------------------
# "House family" is what the digest is about. Minimal and UK garage count; garage
# rock does not.
HOUSE_EXTRA = {"minimal", "minimal techno", "microhouse", "micro house", "uk garage",
               "speed garage", "bassline", "uk funky"}


def is_house_style(s: str) -> bool:
    s = s.lower()
    return ("house" in s and "rock" not in s) or s in HOUSE_EXTRA


def is_disco_style(s: str) -> bool:
    s = s.lower()
    return "disco" in s or s == "boogie"


# --- labels file --------------------------------------------------------------------
LBL_SPLIT = b"\n<label><id>"
L_NAME = re.compile(rb"^(\d+)</id><name>([^<]*)</name>")
L_PARENT = re.compile(rb'<parentLabel id="(\d+)">')
L_SUBS = re.compile(rb"<sublabels>(.*?)</sublabels>", re.S)
L_SUB = re.compile(rb'<label id="(\d+)">')
L_URL = re.compile(rb"<url>([^<]*)</url>")
SC_URL = re.compile(r"soundcloud\.com/([A-Za-z0-9_-]+)", re.I)
BC_URL = re.compile(r"([a-z0-9-]+)\.bandcamp\.com", re.I)


def parse_labels(path: Path) -> dict:
    out = {}
    buf = b""
    t0 = time.time()
    with gzip.open(path, "rb") as g:
        while True:
            chunk = g.read(32 << 20)
            if chunk:
                buf += chunk
                cut = buf.rfind(LBL_SPLIT)
                if cut <= 0:
                    continue
                block, buf = buf[:cut], buf[cut:]
            else:
                block, buf = buf, b""
            for rec in block.split(LBL_SPLIT):
                m = L_NAME.match(rec)
                if not m:
                    continue
                lid = int(m.group(1))
                name = html.unescape(m.group(2).decode("utf-8", "replace"))
                p = L_PARENT.search(rec)
                subs = L_SUBS.search(rec)
                sub_ids = tuple(int(x) for x in L_SUB.findall(subs.group(1))) if subs else ()
                sc, bc = set(), set()
                for u in L_URL.findall(rec):
                    u = u.decode("utf-8", "replace")
                    for x in SC_URL.findall(u):
                        if x.lower() not in ("pages", "search", "discover", "stream", "you"):
                            sc.add(x.lower())
                    for x in BC_URL.findall(u):
                        bc.add(x.lower())
                out[lid] = (name, int(p.group(1)) if p else 0, sub_ids, tuple(sorted(sc)), tuple(sorted(bc)))
            if not chunk:
                break
    log(f"labels: {len(out):,} in {time.time() - t0:.0f} s")
    return out


# --- releases file ------------------------------------------------------------------
REL_SPLIT = b'\n<release id="'
R_ARTISTS = re.compile(rb"<artists>(.*?)</artists>", re.S)
R_ARTIST = re.compile(rb"<artist><id>(\d+)</id><name>([^<]*)</name>")
R_LABEL = re.compile(rb'<label name="([^"]*)" catno="([^"]*)" id="(\d+)"')
R_GENRES = re.compile(rb"<genres>(.*?)</genres>", re.S)
R_STYLES = re.compile(rb"<styles>(.*?)</styles>", re.S)
R_TAG = re.compile(rb">([^<]+)</")
R_YEAR = re.compile(rb"<released>(\d{4})")
R_TITLE = re.compile(rb"</artists><title>([^<]*)</title>")
R_MASTER = re.compile(rb"<master_id[^>]*>(\d+)</master_id>")
SKIP_ARTISTS = {194, 355, 118760}       # Various, Unknown Artist, No Artist


class Grow:
    """A numpy array per column that grows when an id is larger than its size."""

    def __init__(self, cols: dict, size: int = 1 << 22):
        self.a = {k: np.zeros(size, dtype=dt) for k, dt in cols.items()}

    def ensure(self, i: int) -> None:
        n = len(next(iter(self.a.values())))
        if i < n:
            return
        while n <= i:
            n *= 2
        for k, v in self.a.items():
            w = np.zeros(n, dtype=v.dtype)
            w[: len(v)] = v
            self.a[k] = w


def parse_releases(path: Path, wanted: set[int], out_dir: Path) -> None:
    lab = Grow({"n": np.uint32, "elec": np.uint32, "house": np.uint32, "disco": np.uint32,
                "y0": np.uint16, "y1": np.uint16})
    art = Grow({"n": np.uint32, "elec": np.uint32, "house": np.uint32, "disco": np.uint32},
               size=1 << 24)
    pairs_l: list[np.ndarray] = []
    pl, pa = [], []
    names: dict[int, str] = {}
    found: dict[str, dict] = {}
    n_rel = n_elec = 0
    t0 = last = time.time()
    raw = path.stat().st_size
    buf = b""
    with open(path, "rb") as fh, gzip.GzipFile(fileobj=fh) as g:
        while True:
            chunk = g.read(64 << 20)
            if chunk:
                buf += chunk
                cut = buf.rfind(REL_SPLIT)
                if cut <= 0:
                    continue
                block, buf = buf[:cut], buf[cut:]
            else:
                block, buf = buf, b""
            for rec in block.split(REL_SPLIT):
                q = rec.find(b'"')
                if q <= 0 or not rec[:q].isdigit():
                    continue
                rid = int(rec[:q])
                n_rel += 1
                gm = R_GENRES.search(rec)
                genres = R_TAG.findall(gm.group(1)) if gm else []
                elec = b"Electronic" in genres
                sm = R_STYLES.search(rec)
                styles = [s.decode("utf-8", "replace") for s in R_TAG.findall(sm.group(1))] if sm else []
                house = any(is_house_style(s) for s in styles)
                disco = any(is_disco_style(s) for s in styles)
                am = R_ARTISTS.search(rec)
                arts = R_ARTIST.findall(am.group(1)) if am else []
                aids = []
                for aid_b, nm in arts:
                    aid = int(aid_b)
                    if aid in SKIP_ARTISTS:
                        continue
                    aids.append(aid)
                    art.ensure(aid)
                    A = art.a
                    A["n"][aid] += 1
                    if elec:
                        A["elec"][aid] += 1
                        if aid not in names:
                            names[aid] = html.unescape(nm.decode("utf-8", "replace"))
                    if house:
                        A["house"][aid] += 1
                    if disco:
                        A["disco"][aid] += 1
                ym = R_YEAR.search(rec)
                year = int(ym.group(1)) if ym else 0
                lids = []
                for lname, catno, lid_b in R_LABEL.findall(rec):
                    lid = int(lid_b)
                    if lid in lids:
                        continue
                    lids.append(lid)
                    lab.ensure(lid)
                    L = lab.a
                    L["n"][lid] += 1
                    if elec:
                        L["elec"][lid] += 1
                    if house:
                        L["house"][lid] += 1
                    if disco:
                        L["disco"][lid] += 1
                    if year and 1900 < year < 2100:
                        if not L["y0"][lid] or year < L["y0"][lid]:
                            L["y0"][lid] = year
                        if year > L["y1"][lid]:
                            L["y1"][lid] = year
                    if elec:
                        for aid in aids:
                            pl.append(lid)
                            pa.append(aid)
                if elec:
                    n_elec += 1
                if rid in wanted:
                    tm = R_TITLE.search(rec)
                    mm = R_MASTER.search(rec)
                    found[str(rid)] = {
                        "title": html.unescape(tm.group(1).decode("utf-8", "replace")) if tm else "",
                        "artists": [[int(a), html.unescape(n.decode("utf-8", "replace"))] for a, n in arts],
                        "labels": [[int(i), html.unescape(n.decode("utf-8", "replace")),
                                    html.unescape(c.decode("utf-8", "replace"))]
                                   for n, c, i in R_LABEL.findall(rec)],
                        "styles": styles, "year": year,
                        "master": int(mm.group(1)) if mm else 0,
                    }
                if len(pl) >= 2_000_000:
                    pairs_l.append(np.array([pl, pa], dtype=np.int32).T)
                    pl, pa = [], []
            now = time.time()
            if now - last > 60:
                last = now
                done = fh.tell() / raw
                eta = (now - t0) / max(done, 1e-6) * (1 - done)
                log(f"  {done:5.1%}  {n_rel:,} releases, {n_elec:,} electronic, "
                    f"nog ~{eta / 60:.0f} min")
            if not chunk:
                break
    if pl:
        pairs_l.append(np.array([pl, pa], dtype=np.int32).T)
    pairs = np.unique(np.concatenate(pairs_l), axis=0) if pairs_l else np.zeros((0, 2), np.int32)
    out_dir.mkdir(parents=True, exist_ok=True)
    np.save(out_dir / "pairs.npy", pairs)
    np.savez(out_dir / "label_counts.npz", **lab.a)
    np.savez(out_dir / "artist_counts.npz", **art.a)
    with open(out_dir / "artist_names.tsv", "w", encoding="utf-8", newline="\n") as f:
        for aid, nm in names.items():
            f.write(f"{aid}\t{nm.replace(chr(9), ' ').replace(chr(10), ' ')}\n")
    save_json(out_dir / "wanted.json", found)
    log(f"releases: {n_rel:,} ({n_elec:,} electronic), {len(pairs):,} label-artist pairs, "
        f"{len(found)} of {len(wanted)} wanted releases, {time.time() - t0:.0f} s")


def wanted_ids() -> set[int]:
    """Releases whose labels the build looks up: SoundCloud likes the release
    finder matched to Discogs, and records hearted on the digest. Anything
    newer than the export the build asks the Discogs API for instead."""
    ids = {int(x) for x in (load_json(DERIVED / "wanted_ids.json", []) or [])}
    for m in (load_json(DATA / "release_finder_scan.json", {}) or {}).values():
        if isinstance(m, dict) and m.get("release_id"):
            ids.add(int(m["release_id"]))
    for v in (load_json(DOCS / "likes.json", {}) or {}).values():
        if isinstance(v, dict) and isinstance(v.get("release_id"), int):
            ids.add(v["release_id"])
    save_json(DERIVED / "wanted_ids.json", sorted(ids))
    return ids


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", default="20261201", help="date in the export's file names (yyyymmdd)")
    ap.add_argument("--only", choices=["labels", "releases"])
    args = ap.parse_args(argv)
    lab_path = DUMP_DIR / f"discogs_{args.date}_labels.xml.gz"
    rel_path = DUMP_DIR / f"discogs_{args.date}_releases.xml.gz"
    DERIVED.mkdir(parents=True, exist_ok=True)
    if args.only in (None, "labels"):
        labels = parse_labels(lab_path)
        with open(DERIVED / "labels.pkl", "wb") as f:
            pickle.dump(labels, f, protocol=pickle.HIGHEST_PROTOCOL)
    if args.only in (None, "releases"):
        parse_releases(rel_path, wanted_ids(), DERIVED)
    save_json(DERIVED / "dump_info.json", {"date": args.date, "built": int(time.time())})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

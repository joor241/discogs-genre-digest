#!/usr/bin/env python3
"""Measure the tempo (BPM) of the tracks on the digest's day pages.

    python track_bpm.py                  # the pages of the last 2 days
    python track_bpm.py --days 7         # the last week
    python track_bpm.py docs/archive/2026-12-17.html
    python track_bpm.py --budget 600     # start no new track after 10 minutes

Every playable row on a page is a YouTube video or a shop's own MP3 clip.

- A shop clip is measured itself.
- A YouTube video can't be: its sound is out of a script's reach, and
  downloading it is against YouTube's terms. So the track is looked up on
  Deezer (public search API, no key) and the 30-second preview Deezer has for
  nearly every track is measured instead. Only a result whose artist and
  title both fit counts, and a remix only stands in for that same remix.

The audio stays in memory: the clip goes into ffmpeg and comes out as samples.
The tempo is the pulse the onsets (where sounds start) repeat at most strongly,
looked for between 70 and 180 BPM with a nudge towards house tempo, so a 124
BPM track is not called 62 or 248.

Results go to docs/bpm/<day>.json, one per day page, which the page's filter
script reads: it shows the BPM on each track and can filter on it. A track that
was found nowhere is looked for again when it turns up on a page MISS_RETRY_DAYS
later. Files of pages that are gone are deleted.

ffmpeg: the one on PATH, else the one the imageio-ffmpeg package brings along
(GitHub's runners have no ffmpeg of their own).
"""
from __future__ import annotations

import argparse
import concurrent.futures
import html
import json
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent
DOCS = ROOT / "docs"
ARCHIVE = DOCS / "archive"
OUT = DOCS / "bpm"
PAGE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.html$")
PAYLOAD_RE = re.compile(r'data-like-payload="([^"]*)"')

UA = "digest-bpm/1.0"
DEEZER = "https://api.deezer.com"
# Deezer allows 50 requests per 5 seconds; this stays well under it.
DEEZER_PER_SECOND = 8
MISS_RETRY_DAYS = 14
# Shop clips can be whole tracks: the first 1.5 MB is plenty (and the first
# minute of that is all that gets measured: past a beatless intro).
CLIP_BYTES = 1_500_000
CLIP_SECONDS = 60
MIN_SECONDS = 8
# Below this the pulse barely stands out (a beatless piece, a loose live
# take): no BPM is better than a made-up one. Up to SHAKY the page marks it ≈.
MIN_CONFIDENCE = 4.0

# ---------------------------------------------------------------- the tempo

SR = 22050
HOP = 128
NFFT = 1024
PAD = 1 << 18
# The pulse itself, and its multiples: a beat at 124 BPM also makes onsets
# at 248 (the off-beat hats) and 496 (sixteenths).
HARMONICS = ((1, 1.0), (2, 0.7), (3, 0.3), (4, 0.5))
GRID = np.arange(70.0, 180.0, 0.05)
# Between two readings an octave apart (62 or 124, 124 or 248) the one nearer
# 122 wins unless the other is clearly stronger: these pages are house,
# disco, techno and the like.
PRIOR = np.exp(-0.5 * (np.log2(GRID / 122.0) / 0.35) ** 2)
WINDOW = np.hanning(NFFT).astype(np.float32)


def onset_envelope(y: np.ndarray) -> np.ndarray:
    """How much new sound starts in each 6 ms step: the rise of the log
    spectrum, summed over frequencies, minus its slow drift."""
    n = 1 + (len(y) - NFFT) // HOP
    flux = np.empty(max(0, n - 1), dtype=np.float64)
    prev = None
    step = 512
    for s in range(0, n, step):
        idx = np.arange(NFFT)[None, :] + HOP * np.arange(s, min(n, s + step))[:, None]
        mag = np.abs(np.fft.rfft(y[idx] * WINDOW, axis=1))
        lm = np.log1p(100.0 * mag)
        if prev is not None:
            lm = np.vstack([prev, lm])
        d = np.maximum(0.0, np.diff(lm, axis=0)).sum(axis=1)
        start = s - 1 if prev is not None else 0
        flux[start:start + len(d)] = d
        prev = lm[-1:]
    k = int(0.5 * SR / HOP) | 1
    trend = np.convolve(flux, np.ones(k) / k, mode="same")
    return np.maximum(0.0, flux - trend)


def tempo(y: np.ndarray) -> tuple[float, float] | None:
    """(BPM, confidence) of mono audio at SR, or None for too little audio.

    Confidence is how far the winning pulse stands above a typical one: below
    about 8 the reading is shaky (often a beatless or very loose piece)."""
    if len(y) < SR * MIN_SECONDS:
        return None
    env = onset_envelope(y)
    if not env.any():
        return None
    spec = np.abs(np.fft.rfft(env - env.mean(), n=PAD))
    hz = np.arange(len(spec)) * (SR / HOP) / PAD
    strength = np.zeros_like(GRID)
    for k, w in HARMONICS:
        strength += w * np.interp(GRID / 60.0 * k, hz, spec)
    scored = strength * PRIOR
    i = int(np.argmax(scored))
    # The exact spot without the nudge, which leans a peak towards 122.
    lo, hi = max(0, i - 12), min(len(GRID), i + 13)
    j = lo + int(np.argmax(strength[lo:hi]))
    return round(float(GRID[j]), 1), round(float(scored[i] / np.median(scored)), 1)


_ffmpeg: str | None = None


def ffmpeg() -> str:
    global _ffmpeg
    if _ffmpeg is None:
        exe = shutil.which("ffmpeg")
        if not exe:
            try:
                import imageio_ffmpeg  # type: ignore
                exe = imageio_ffmpeg.get_ffmpeg_exe()
            except Exception as exc:  # noqa: BLE001
                raise SystemExit(f"No ffmpeg: put it on PATH or pip install imageio-ffmpeg ({exc})")
        _ffmpeg = exe
    return _ffmpeg


def decode(data: bytes) -> np.ndarray:
    p = subprocess.run([ffmpeg(), "-v", "error", "-i", "pipe:0", "-t", str(CLIP_SECONDS),
                        "-ac", "1", "-ar", str(SR), "-f", "f32le", "pipe:1"],
                       input=data, capture_output=True, timeout=90)
    return np.frombuffer(p.stdout, dtype=np.float32)


# ---------------------------------------------------------------- the web

class Pace:
    """At most `rate` calls a second, over all threads."""

    def __init__(self, rate: float):
        self.gap = 1.0 / rate
        self.lock = threading.Lock()
        self.next = 0.0

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            at = max(now, self.next)
            self.next = at + self.gap
        if at > now:
            time.sleep(at - now)


PACE = Pace(DEEZER_PER_SECOND)


def fetch(url: str, limit: int | None = None, timeout: float = 30) -> bytes:
    headers = {"User-Agent": UA}
    if limit:
        headers["Range"] = f"bytes=0-{limit - 1}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return res.read(limit) if limit else res.read()


class Gone(Exception):
    """Deezer can't be asked right now (network, or the quota won't clear)."""


def deezer(path: str, **params) -> dict:
    url = f"{DEEZER}/{path}" + ("?" + urllib.parse.urlencode(params) if params else "")
    for attempt in range(5):
        PACE.wait()
        try:
            data = json.loads(fetch(url).decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            if attempt == 4:
                raise Gone(str(exc)) from exc
            time.sleep(2 + attempt * 2)
            continue
        err = data.get("error") if isinstance(data, dict) else None
        if err:
            if err.get("code") == 4:  # "Quota limit exceeded"
                time.sleep(5)
                continue
            return {}
        return data
    raise Gone("quota")


# ---------------------------------------------------------------- the words

INVISIBLE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")


def fold(s: str) -> str:
    """Lower case ASCII words: no accents, no punctuation."""
    s = unicodedata.normalize("NFKD", html.unescape(s or ""))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = s.replace("&", " and ").replace("'", "").replace("\u2019", "")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


STOP = {"the", "a", "an", "and", "of", "de", "la", "le", "el", "der", "die", "das"}


def words(s: str) -> set[str]:
    w = set(fold(s).split())
    return (w - STOP) or w


# Artist and title, or title and version, are written with a dash between
# spaces. A dash inside a word ("Hi-Tech") is part of it.
SEP = re.compile(r"\s+[-\u2013\u2014\u2012\u2015]+\s*|\s*[-\u2013\u2014\u2012\u2015]+\s+")
BRACKET = re.compile(r"[\(\[\{]([^\(\)\[\]\{\}]*)[\)\]\}]")
# What a video title has in brackets that is not about the music.
NOISE = re.compile(r"""^(?:
    (?:19|20)\d\d(?:\s.*)?|(?:.*\s)?(?:19|20)\d\d|
    hq|hd|4k|uhd|\d{3,4}p|official(?:\s.*)?|(?:.*\s)?video|(?:.*\s)?audio|
    (?:.*\s)?visuali[sz]er|lyrics?(?:\s.*)?|(?:.*\s)?vinyl(?:\s.*)?|(?:.*\s)?rip|
    full(?:\s.*)?|premiere|exclusive|promo(?:\s.*)?|free(?:\s.*)?|out\snow(?:\s.*)?|
    clip|snippet|preview|teaser|unreleased|re\s?up(?:load)?|explicit|clean|mono|stereo|
    (?:\d{4}\s)?remaster(?:ed)?(?:\s.*)?|(?:.*\s)?records?|(?:.*\s)?recordings?|
    (?:.*\s)?label|(?:.*\s)?music|12|12\s?inch|7\s?inch|lp|ep|single|album\sversion|
    side\s[ab12]|[a-h]\d{0,2}|[a-z]{1,8}\s?\d{1,5}[a-z]?|
    (?:feat|ft|featuring)\b.*
)$""", re.X)
# A track position in front of a title: "A1 ", "B2. ", "3 - ", "A1: ", "A. ".
# A lone letter only with punctuation: "A Love Supreme" keeps its "A".
POSITION = re.compile(r"^\s*(?:(?:[A-Ha-h]\d{1,2}|\d{1,2})(?:\s*[.:)\]]\s*|\s+-\s+|\s+)|"
                      r"[A-Ha-h](?:\s*[.:)\]]\s*|\s+-\s+))(?=\S)")
TRAILING = re.compile(r"\s+(?:HQ|HD|4K|\(?(?:19|20)\d\d\)?|full\s+version.*|vinyl.*|"
                      r"12\"?|official.*)$", re.I)
# "feat. Somebody" up to a bracket or a dash: "Mirage feat. Denise - Message"
# keeps its title.
FEAT = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+[^()\[\]]*?"
                  r"(?=\s*[(\[]|\s+[-\u2013\u2014]\s+|$)", re.I)
VERSION_WORD = re.compile(r"\b(?:re)?mix|rmx|edit|dub|rework|version|interpretation|"
                          r"treatment|bootleg|reshape|remake|refix|retouch|vip\b|^original$")
GENERIC = {"original", "mix", "mixed", "version", "edit", "remix", "remixed", "rmx", "extended",
           "club", "radio", "vocal", "instrumental", "inst", "dub", "main", "album", "single",
           "long", "short", "full", "re", "rework", "reworked", "remastered", "remaster", "12",
           "7", "inch", "special", "alternate", "alternative", "alt", "acapella", "accapella",
           "bonus", "beats", "beat", "reprise", "part", "pt", "1", "2", "3", "4", "ii", "iii",
           "s", "vip", "live", "demo", "late", "night", "deep", "house", "disco", "reedit",
           "the", "a", "and", "of", "my", "own", "his", "her", "their", "new", "mixes",
           "remixes", "interpretation", "treatment", "bootleg", "reshape", "remake", "refix",
           "retouch", "early", "late", "morning", "afternoon", "mid", "midnight", "piano",
           "percapella", "tool", "tools", "drum", "drums", "rhythm", "groove", "underground"}


def drop_noise(s: str) -> str:
    """Brackets that say nothing about the music, and trailing extras like
    "- VINYL" or "HQ", taken out."""
    s = INVISIBLE.sub("", s)  # Discogs' names can carry a left-to-right mark
    s = re.sub(r"\*+[^*]*\*+", " ", s)  # "**HQ Audio**"
    s = BRACKET.sub(lambda m: " " if NOISE.match(fold(m.group(1))) else m.group(0), s)
    s = re.sub(r"\s+", " ", s).strip(" -\u2013\u2014|/")
    while True:  # "... [1999] HQ Vinyl": one at a time, from the end
        t = TRAILING.sub("", s).strip(" -\u2013\u2014|/")
        if t == s:
            return s
        s = t


def split_version(title: str) -> tuple[str, str]:
    """("Rain", "Kerri Chandler Remix") from "Rain (Kerri Chandler Remix)" or
    "Rain - Kerri Chandler Remix". Brackets without a version word are part
    of the title: "Overture (Rocking With)"."""
    version = []

    def keep(m: re.Match) -> str:
        if VERSION_WORD.search(fold(m.group(1))):
            version.append(m.group(1))
            return " "
        return m.group(0)

    base = BRACKET.sub(keep, title)
    parts = SEP.split(base, maxsplit=1)
    if len(parts) == 2 and VERSION_WORD.search(fold(parts[1])):
        base = parts[0]
        version.append(parts[1])
    elif len(parts) == 2 and TAIL_NOISE.search(fold(parts[1])):
        base = parts[0]  # "Steam Roller - UC Music 309 1998 Classic House"
    base = BRACKET.sub(" ", base)  # the rest of the brackets: not for searching
    return re.sub(r"\s+", " ", base).strip(), " ".join(version).strip()


# After a title's dash, what is not part of it: a catalogue number, a year, a label.
TAIL_NOISE = re.compile(r"\b\d{3,}\b|\b(?:music|records?|recordings|label|classic|vinyl|hq|hd|"
                        r"official|video|audio|full|promo|premiere)\b")


def remixer(version: str) -> str:
    """Who made this version, if it names someone: "kerri chandler" for
    "Kerri Chandler Remix", "" for "Original Mix" or "Dub"."""
    if not VERSION_WORD.search(fold(version)):
        return ""
    version = re.sub(r"['\u2019]s\b", "", version)  # "MK's Dub" is MK's
    return " ".join(w for w in fold(version).split() if w not in GENERIC)


def same_remixer(a: str, b: str) -> bool:
    if not a or not b:
        return a == b
    return artist_fits(set(a.split()), set(b.split()))


def clean_artist(s: str) -> str:
    s = INVISIBLE.sub("", html.unescape(s or ""))
    s = re.sub(r"\s*\(\d+\)", "", s)        # Discogs' "(2)"
    return s.replace("*", "").strip()


ARTIST_SPLIT = re.compile(r"\s*(?:,|&|/|\+|\bfeaturing\b|\bfeat\b\.?|\bft\b\.?|\bvs\b\.?|"
                          r"\bpresents\b|\bpres\b\.|\band\b|\bwith\b)\s*", re.I)
VARIOUS = {"various", "various artists", "va", "unknown artist", "unknown"}


def artist_names(s: str) -> list[str]:
    s = clean_artist(s)
    if not s or fold(s) in VARIOUS:
        return []
    out = [s] + [p for p in ARTIST_SPLIT.split(s) if p and p.strip()]
    return [p.strip() for p in out if fold(p)]


def artist_fits(cand: set[str], known: set[str]) -> bool:
    if not cand or not known:
        return False
    if cand == known:
        return True
    small, big = (cand, known) if len(cand) <= len(known) else (known, cand)
    if small <= big:
        return len(small) >= 2 or len(next(iter(small))) >= 5
    return len(cand & known) / len(cand | known) >= 0.6


def title_fits(cand: set[str], want: set[str]) -> bool:
    if not cand or not want:
        return False
    if cand == want:
        return True
    small, big = (cand, want) if len(cand) <= len(want) else (want, cand)
    if small <= big and (len(small) >= 2 or len(big) <= 2):
        return len(small) / len(big) >= 0.5
    return len(cand & want) / len(cand | want) >= 0.75


def mmss(s: str) -> int:
    m = re.match(r"^\s*(?:(\d+):)?(\d+):(\d\d)\s*$", s or "")
    if not m:
        return 0
    return int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + int(m.group(3))


# ---------------------------------------------------------------- one row

class Want:
    """What a row is, as far as the page says: who, what, which version."""

    def __init__(self, rec: dict, video: dict):
        self.rec = rec
        self.key = video.get("yt") or video.get("src")
        self.src = video.get("src")
        self.dur = int(video.get("dur") or 0)
        rec_artists = []
        desc = html.unescape(rec.get("description") or "")
        parts = SEP.split(desc, maxsplit=1)
        if len(parts) == 2:
            rec_artists = artist_names(parts[0])
        title = drop_noise(html.unescape(video.get("title") or ""))
        title = FEAT.sub("", title)
        artist = ""
        # Shop clips are named "Artist - Release - 3 Track"; YouTube videos
        # mostly "Artist - Track", sometimes "Track - Artist", or "A1 Track".
        bits = [b for b in SEP.split(title) if b.strip()]
        if self.src and len(bits) >= 3:
            artist, title = bits[0], " - ".join(bits[2:])
        elif len(bits) >= 2:
            left, right = bits[0], " - ".join(bits[1:])
            if POSITION.sub("", left + " x") == "x" or re.fullmatch(r"[A-Ha-h]\d{0,2}|\d{1,2}", left.strip()):
                title = right
            elif self._is_artist(right, rec_artists) and not self._is_artist(left, rec_artists):
                artist, title = right, left
            elif TAIL_NOISE.search(fold(right)) and not self._is_artist(left, rec_artists):
                title = left  # "Steam Roller - UC Music 309 1998 Classic House"
            else:
                artist, title = left, right
        title = POSITION.sub("", title)
        # A shop clip of a track credited to someone else: "3 Brennan - Satellite"
        # (but "3 Satellite - Dub Mix" is a version).
        inner = [b for b in SEP.split(title) if b.strip()]
        if self.src and len(inner) == 2 and not VERSION_WORD.search(fold(inner[1])):
            artist, title = inner
        # "My Peace Of Heaven / Ten City": the artist after a slash.
        halves = [h.strip() for h in title.split(" / ")]
        if len(halves) == 2:
            known = rec_artists + artist_names(artist)
            if self._is_artist(halves[1], known):
                title = halves[0]
            elif self._is_artist(halves[0], known):
                title = halves[1]
        base, version = split_version(title)
        # The tracklist names the track more cleanly than a video title, and
        # its length is the track's own, not the video's. Only when one track
        # fits: "Nervous Breakdown" on a 12" with an original and a remix of it
        # could be either.
        fits = self._from_tracklist(base)
        if len(fits) > 1 and version:
            mine = remixer(version)
            fits = [t for t in fits
                    if same_remixer(mine, remixer(split_version(html.unescape(t.get("title") or ""))[1]))]
        self.track = fits[0] if len(fits) == 1 else None
        if self.track:
            tbase, tver = split_version(html.unescape(self.track.get("title") or ""))
            # Only a tracklist title the video's title holds: "The Morning
            # After - Reprise" is not what a video called "The Morning After" is.
            if not words(tbase) <= words(base):
                self.track = None
        if self.track:
            base, version = tbase or base, version or tver
            if self.track.get("artist"):
                artist = artist or self.track["artist"]
            self.dur = mmss(self.track.get("dur") or "") or self.dur
        self.title = title
        self.base = base
        self.version = version
        self.artists = artist_names(artist) + rec_artists
        if self.track and self.track.get("artist"):
            self.artists += artist_names(self.track["artist"])
        # "Robbie Rivera Presents Rhythm Bangers" is searched as Robbie Rivera.
        lead = (artist_names(artist) or rec_artists or [""])[0]
        self.query_artist = re.sub(r"\s+(?:feat\.?|ft\.?|featuring|presents|pres\.)\s+.*$", "",
                                   lead, flags=re.I)

    @staticmethod
    def _is_artist(text: str, known: list[str]) -> bool:
        w = words(text)
        return any(artist_fits(w, words(k)) for k in known)

    def _from_tracklist(self, base: str) -> list[dict]:
        """The tracklist entries that fit best (more than one: a tie)."""
        want = words(base)
        best, score = [], 0.0
        for t in self.rec.get("tracklist") or []:
            tb, _ = split_version(html.unescape(t.get("title") or ""))
            w = words(tb)
            if want and w and title_fits(w, want):
                s = len(w & want) / len(w | want)
                if s > score:
                    best, score = [t], s
                elif s == score:
                    best.append(t)
        return best

    def judge(self, cand: dict) -> int | None:
        """How well a Deezer result fits; None when it is another track."""
        if not cand.get("preview"):
            return None
        cartist = words((cand.get("artist") or {}).get("name") or "")
        if not any(artist_fits(cartist, words(a)) for a in self.artists):
            return None
        cbase = cand.get("title_short") or cand.get("title") or ""
        cver = (cand.get("title_version") or "").strip()
        b, v = split_version(cbase)
        cbase, cver = b, (cver + " " + v).strip()
        if not title_fits(words(cbase), words(self.base)):
            return None
        score = 1 if words(cbase) == words(self.base) else 0
        mine, theirs = remixer(self.version), remixer(cver)
        if mine and theirs:
            score += 3 if same_remixer(mine, theirs) else -3
        elif mine or theirs:
            score -= 2
        d, cd = self.dur, int(cand.get("duration") or 0)
        if d and cd:
            rel = abs(d - cd) / max(d, cd)
            score += 2 if rel <= 0.04 else 1 if rel <= 0.10 else -1 if rel > 0.35 else 0
        return score

    def queries(self) -> list[str]:
        mix = remixer(self.version)
        first = " ".join(x for x in (self.query_artist, self.base, mix) if x)
        out = [first]
        if mix:
            out.append(" ".join(x for x in (self.query_artist, self.base) if x))
        return out


class Measurer:
    def __init__(self):
        self.searches: dict[str, list] = {}
        self.previews: dict[int, tuple | None] = {}
        self.lock = threading.Lock()
        self.clip_failures = 0

    def search(self, q: str) -> list:
        if q not in self.searches:
            self.searches[q] = deezer("search", q=q, limit=20).get("data") or []
        return self.searches[q]

    def preview_tempo(self, cand: dict):
        tid = cand["id"]
        if tid not in self.previews:
            try:
                y = decode(fetch(cand["preview"]))
            except (urllib.error.URLError, TimeoutError, OSError, subprocess.SubprocessError) as exc:
                raise Gone(f"preview {tid}: {exc}") from exc  # not "not found": try again later
            self.previews[tid] = tempo(y)
        return self.previews[tid]

    def row(self, want: Want):
        """[bpm, confidence, "s"] from the shop's clip, [bpm, confidence, "d",
        "Artist – Title"] from Deezer, or None: looked for, not found."""
        if want.src:
            try:
                t = tempo(decode(fetch(want.src, limit=CLIP_BYTES)))
                if t and t[1] >= MIN_CONFIDENCE:
                    return [t[0], t[1], "s"]
            except (urllib.error.URLError, TimeoutError, OSError, subprocess.SubprocessError):
                with self.lock:
                    self.clip_failures += 1
        if not want.base:
            return None
        best, score = None, None
        for q in want.queries():
            for cand in self.search(q):
                s = want.judge(cand)
                if s is not None and s >= 0 and (score is None or s > score):
                    best, score = cand, s
            if best:
                break
        if not best:
            return None
        t = self.preview_tempo(best)
        if not t or t[1] < MIN_CONFIDENCE:
            return None
        name = f'{best["artist"]["name"]} \u2013 {best.get("title") or ""}'
        return [t[0], t[1], "d", name]


# ---------------------------------------------------------------- the pages

def page_rows(path: Path) -> list[Want]:
    text = path.read_text(encoding="utf-8")
    out, seen = [], set()
    for m in PAYLOAD_RE.finditer(text):
        try:
            rec = json.loads(html.unescape(m.group(1)))
        except ValueError:
            continue
        for v in rec.get("videos") or []:
            key = v.get("yt") or v.get("src")
            if key and key not in seen:
                seen.add(key)
                out.append(Want(rec, v))
    return out


def load_day(day: str) -> dict:
    path = OUT / f"{day}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    return {"v": 1, "day": day, "bpm": data.get("bpm") or {}, "miss": data.get("miss") or {}}


def save_day(data: dict) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    data["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    path = OUT / f"{data['day']}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text + "\n", encoding="utf-8")
    tmp.replace(path)


def prune() -> int:
    gone = 0
    for f in OUT.glob("*.json"):
        if not (ARCHIVE / f"{f.stem}.html").exists():
            f.unlink()
            gone += 1
    return gone


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pages", nargs="*", help="day pages (default: the newest --days)")
    ap.add_argument("--days", type=int, default=2, help="how many of the newest pages (default 2)")
    ap.add_argument("--budget", type=float, default=0, help="seconds after which no new track is started")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--redo", action="store_true", help="measure again what is already known")
    ap.add_argument("--retry-misses", action="store_true",
                    help="look again for what was not found, however recently")
    args = ap.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)

    if args.pages:
        pages = [Path(p).resolve() for p in args.pages]
    else:
        pages = sorted((p for p in ARCHIVE.glob("*.html") if PAGE_RE.match(p.name)), reverse=True)[:args.days]
    today = date.today()
    retry_before = (today - timedelta(days=MISS_RETRY_DAYS)).isoformat()

    # Everything measured before, on any day: a track on several pages is
    # measured once.
    known, missed = {}, {}
    for f in OUT.glob("*.json") if OUT.exists() else []:
        d = load_day(f.stem)
        known.update(d["bpm"])
        for k, when in d["miss"].items():
            missed[k] = max(when, missed.get(k, ""))

    days, todo = {}, []
    for path in pages:
        m = PAGE_RE.match(path.name)
        if not m:
            print(f"  skipped (not a day page): {path}")
            continue
        day = m.group(1)
        data = days[day] = load_day(day)
        rows = page_rows(path)
        reused = 0
        for want in rows:
            k = want.key
            if not args.redo and k in data["bpm"]:
                continue
            if not args.redo and k in known:
                data["bpm"][k] = known[k]
                reused += 1
                continue
            if not (args.redo or args.retry_misses) and missed.get(k, "") >= retry_before:
                data["miss"][k] = missed[k]
                continue
            todo.append((day, want))
        print(f"{day}: {len(rows)} tracks, {len(data['bpm'])} with a BPM "
              f"({reused} from other days), {len(data['miss'])} not found before")

    # One measurement per key, even when two pages share it.
    unique: dict[str, tuple[str, Want]] = {}
    for day, want in todo:
        unique.setdefault(want.key, (day, want))
    print(f"to measure: {len(unique)} tracks")
    if not unique:
        for d in days.values():
            save_day(d)
        gone = prune()
        if gone:
            print(f"removed {gone} file(s) of pages that are gone")
        return 0

    ffmpeg()
    meas = Measurer()
    started = time.monotonic()
    deadline = started + args.budget if args.budget else None
    results: dict[str, object] = {}
    done = found = gone_wrong = 0
    last_save = time.monotonic()

    def work(want: Want):
        if deadline and time.monotonic() > deadline:
            return "late"
        try:
            return meas.row(want)
        except Gone:
            return "error"

    def store():
        for day, want in todo:
            r = results.get(want.key)
            if r is None and want.key not in results:
                continue
            if isinstance(r, list):
                days[day]["bpm"][want.key] = r
                days[day]["miss"].pop(want.key, None)
            elif r is None:
                days[day]["bpm"].pop(want.key, None)  # --redo found it no longer
                days[day]["miss"][want.key] = today.isoformat()
        for d in days.values():
            save_day(d)

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(work, w): k for k, (_, w) in unique.items()}
        for fut in concurrent.futures.as_completed(futures):
            k = futures[fut]
            try:
                r = fut.result()
            except Exception as exc:  # noqa: BLE001 -- one odd track must not stop the rest
                print(f"  ! {k}: {exc!r}")
                r = "error"
            if r in ("late", "error"):
                gone_wrong += r == "error"
                continue
            results[k] = r
            done += 1
            found += isinstance(r, list)
            if done % 50 == 0:
                el = time.monotonic() - started
                print(f"  {done}/{len(unique)} measured, {found} with a BPM, {el:.0f}s")
            if time.monotonic() - last_save > 60:
                store()
                last_save = time.monotonic()
    store()
    el = time.monotonic() - started
    late = len(unique) - done - gone_wrong
    print(f"done in {el:.0f}s: {done} looked at, {found} with a BPM"
          + (f", {meas.clip_failures} shop clip(s) unreachable (Deezer tried instead)" if meas.clip_failures else "")
          + (f", {gone_wrong} failed (Deezer unreachable), left for next time" if gone_wrong else "")
          + (f", {late} left for next time (budget)" if late > 0 else ""))
    gone = prune()
    if gone:
        print(f"removed {gone} file(s) of pages that are gone")
    return 0


if __name__ == "__main__":
    sys.exit(main())

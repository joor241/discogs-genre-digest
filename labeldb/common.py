"""Shared paths, JSON helpers and label-name normalisation for labeldb."""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
import unicodedata
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
DOCS = REPO / "docs"
# Raw collected data (your playlists, likes, caches). Personal, so never committed:
# the repo is public. Only the summary in docs/labels.json is published.
DATA = Path(os.environ.get("LABELDB_DATA", str(HERE / "data")))
# The Discogs monthly export lives outside the repo (10+ GB).
DUMP_DIR = Path(os.environ.get("LABELDB_DUMP_DIR", r"C:\Users\joork\discogs-data"))
DERIVED = DUMP_DIR / "derived"


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def load_json(path: Path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path: Path, data, indent=None, compact: bool = False) -> None:
    """Write atomically, so an interrupted run never leaves half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=indent,
                      separators=(",", ":") if compact else None)
            if indent:
                f.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


# --- label names ----------------------------------------------------------------

_DISAMBIG = re.compile(r"\s*\(\d+\)\s*$")          # Discogs: "Quirk (2)"
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
# Words that shops and streaming services add or drop at will:
# "SlapFunk Records" on Discogs is "Slapfunk" on a shop.
_GENERIC_TAIL = {"records", "record", "recordings", "recording", "rec", "recs",
                 "music", "musique", "label", "ltd", "limited", "inc", "llc",
                 "bv", "gmbh", "uk", "us", "digital", "vinyl"}


def strip_disambig(name: str) -> str:
    return _DISAMBIG.sub("", name or "").strip()


def norm_name(name: str) -> str:
    """Lowercase, no accents, no punctuation, no Discogs "(2)"."""
    s = unicodedata.normalize("NFKD", strip_disambig(name))
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    s = s.replace("&", " and ").replace("'", "").replace("\u2019", "")
    return _NON_ALNUM.sub(" ", s).strip()


def label_key(name: str) -> str:
    """Matching key: norm_name without trailing generic words ("records", ...).
    Never strips down to nothing: "Music Records" stays "music"."""
    words = norm_name(name).split()
    while len(words) > 1 and words[-1] in _GENERIC_TAIL:
        words.pop()
    if len(words) > 1 and words[0] == "the":
        words = words[1:]
    return " ".join(words)


# Labels that say nothing about taste: distribution services, self-releases and
# placeholders. Checked on the normalised name.
_NOISE = [
    re.compile(r"\brecords dk\d*$"),            # DistroKid: "1234567 Records DK"
    re.compile(r"^\d+ records dk"),
    re.compile(r"^not on label\b"),              # Discogs self-release
    re.compile(r"^(self released|self release|selfreleased|independent|independant|"
               r"no label|none|n a|unknown|unknown label|white label|unsigned|"
               r"various|various artists|private press|private)$"),
    re.compile(r"\b(distrokid|tunecore|cd baby|cdbaby|amuse io|routenote|"
               r"ditto music|united masters|unitedmasters|soundrop|landr)\b"),
]


def is_noise_label(name: str, artists: list[str] | None = None) -> bool:
    n = norm_name(name)
    if not n or len(n) < 2:
        return True
    if any(p.search(n) for p in _NOISE):
        return True
    # A label that is just the artist's own name is a self-release.
    for a in artists or []:
        an = norm_name(a)
        if an and (n == an or label_key(name) == an):
            return True
    return False

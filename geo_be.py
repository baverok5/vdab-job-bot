"""Distance from home (Zwijndrecht) to a job's place, from the job's location text.

be_places.json maps a normalised Belgian place name (Dutch, French and English
spellings of the big cities) to [lat, lng]; it was built from the public
jief/zipcode-belgium list. Distances are straight-line km: about 1.3x that by road.
"""
import json
import math
import os
import re
import unicodedata

HOME = (51.2306, 4.3189)          # Zwijndrecht
_PLACES = None
# Place names that are also ordinary words in a location or title string.
_STOP = {"as", "ham", "spa", "lot", "peer", "hal", "on", "op", "orp", "aye", "ave",
         "net", "rance", "hoves", "nil", "eke", "ere", "belgium", "belgie", "region",
         "flemish", "walloon", "brabant", "remote", "hybrid", "area", "metropolitan"}
_REGIO_RX = re.compile(r"\b(?:regio|omgeving|in|te|op|near|rond)\s+([a-z][a-z\- ]{2,30})", re.I)


def _norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def _places():
    global _PLACES
    if _PLACES is None:
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "be_places.json")
        try:
            with open(p, encoding="utf-8") as f:
                _PLACES = json.load(f)
        except (OSError, ValueError):
            _PLACES = {}
    return _PLACES


def place_of(text):
    """(name, (lat, lng)) of the first Belgian place named in `text`, or None.
    Each comma-separated part is tried on its own, longest word run first."""
    P = _places()
    for part in re.split(r"[,;/|()\n]", text or ""):
        words = _norm(part).split()
        for n in range(min(4, len(words)), 0, -1):
            for i in range(len(words) - n + 1):
                name = " ".join(words[i:i + n])
                if name in P and name not in _STOP and len(name) >= 3:
                    return name, tuple(P[name])
    return None


def km_between(a, b):
    (la1, lo1), (la2, lo2) = a, b
    p = math.pi / 180
    h = (math.sin((la2 - la1) * p / 2) ** 2
         + math.cos(la1 * p) * math.cos(la2 * p) * math.sin((lo2 - lo1) * p / 2) ** 2)
    return 2 * 6371 * math.asin(math.sqrt(h))


def km_from_home(location="", title=""):
    """Straight-line km from Zwijndrecht, rounded, or None when no place is known.
    The title is only used through 'regio Gent' style phrases (VDAB titles)."""
    hit = place_of(location)
    if not hit and title:
        for m in _REGIO_RX.finditer(_norm(title)):
            hit = place_of(m.group(1).split(" en ")[0])
            if hit:
                break
    return round(km_between(HOME, hit[1])) if hit else None

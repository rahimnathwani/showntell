"""Dictionary access, phoneme helpers, word list loading, and numeric units."""

from __future__ import annotations

import bisect
import functools
import importlib.resources
import json
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path

WORDS_FILE = Path(__file__).parent.parent / "data" / "words.txt"


@dataclass
class Spoken:
    text: str
    # (spoken_start, spoken_end, display_start, display_end), in order, covering both strings
    segs: list[tuple[int, int, int, int]] = field(default_factory=list)
    # parallel to segs: True where the display text was copied as is. When missing, a segment
    # whose spoken and display lengths match counts as copied.
    copied: list[bool] = field(default_factory=list)

    def is_copied(self, k: int) -> bool:
        if k < len(self.copied):
            return self.copied[k]
        sa, sb, da, db = self.segs[k]
        return sb - sa == db - da

    def to_display(self, a: int, b: int) -> tuple[int, int]:
        """Display range for the spoken range [a, b). Inside copied text the map is exact; a
        word inside a rewrite maps to everything the rewrite stands for."""
        if not self.segs:
            return a, b
        starts = [s[0] for s in self.segs]
        i = max(0, bisect.bisect_right(starts, a) - 1)
        j = max(0, bisect.bisect_right(starts, max(a, b - 1)) - 1)
        sa, _sb, da, _db = self.segs[i]
        ta, _tb, ea, eb = self.segs[j]
        d0 = da + (a - sa) if self.is_copied(i) else da
        d1 = ea + (b - ta) if self.is_copied(j) else eb
        return d0, max(d0, d1)


class _Builder:
    def __init__(self) -> None:
        self.parts: list[str] = []
        self.segs: list[tuple[int, int, int, int]] = []
        self.copied: list[bool] = []
        self.n = 0

    def add(self, spoken: str, d0: int, d1: int, copied: bool = False) -> None:
        if not spoken and d0 == d1:
            return
        self.parts.append(spoken)
        self.segs.append((self.n, self.n + len(spoken), d0, d1))
        self.copied.append(copied)
        self.n += len(spoken)

    def build(self) -> Spoken:
        return Spoken("".join(self.parts), self.segs, self.copied)


# -- misaki's dictionary ----------------------------------------------------------------------

_lock = threading.Lock()
_dicts: tuple[dict, dict] | None = None


def warm() -> None:
    """Load misaki's dictionary and the word list now (about 60 ms) rather than on first use."""
    _dictionary()
    _word_list()


def _dictionary() -> tuple[dict, dict]:
    """misaki's US gold and silver dictionaries, word -> phonemes (or {tag: phonemes})."""
    global _dicts
    if _dicts is None:
        with _lock:
            if _dicts is None:
                try:
                    data = importlib.resources.files("misaki.data")
                    gold = json.loads(data.joinpath("us_gold.json").read_text(encoding="utf-8"))
                    silver = json.loads(data.joinpath("us_silver.json").read_text(encoding="utf-8"))
                except Exception:  # no misaki: nothing can be checked, so leave every word to the voice
                    gold, silver = {}, {}
                _dicts = (gold, silver)
    return _dicts


def _lookup(word: str, silver: bool = True) -> str | None:
    """misaki's phonemes for a dictionary word, trying the case variants misaki tries."""
    dicts = _dictionary()[: 2 if silver else 1]
    for w in (word, word.lower(), word.capitalize()):
        for d in dicts:
            v = d.get(w)
            if isinstance(v, dict):
                v = v.get("DEFAULT")
            if v:
                return v
    return None


def _stems(w: str):
    """Stems misaki tries for an inflected word: -s, -es, -ies, -'s, -ed, -d, -ing."""
    if w.endswith("'s"):
        yield w[:-2]
    if len(w) > 2 and w.endswith("s") and not w.endswith("ss"):
        yield w[:-1]
    if len(w) > 4 and w.endswith("es") and not w.endswith("ies"):
        yield w[:-2]
    if len(w) > 4 and w.endswith("ies"):
        yield w[:-3] + "y"
    if len(w) > 3 and w.endswith("d") and not w.endswith("dd"):
        yield w[:-1]
    if len(w) > 4 and w.endswith("ed") and not w.endswith("eed"):
        yield w[:-2]
    if len(w) > 4 and w.endswith("ing"):
        yield w[:-3]
        yield w[:-3] + "e"
        if len(w) > 5 and re.search(r"([bcdgklmnprstvz])\1ing$|cking$", w):
            yield w[:-4]


def known(word: str) -> bool:
    """Would misaki pronounce this word? `word` is one piece: letters in one case pattern."""
    gold, silver = _dictionary()
    if len(word) < 2 or not word.isascii() or not (gold or silver):
        return True
    if _lookup(word) or word.isupper():  # misaki spells unknown capitals letter by letter
        return True
    return any(_lookup(s) for s in _stems(word.lower()))


# -- phonemes -----------------------------------------------------------------------------------

_VOWELS = frozenset("AIOQWYaiuæɑɒɔəɛɜɪʊʌᵻ")  # misaki's vowel symbols
_PHONEMES = frozenset("AIOWYbdfhijklmnpstuvwzæðŋɑɔəɛɜɡɪɹɾʃʊʌʒʤʧˈˌθᵊᵻʔT ")  # misaki's US set, plus T and space


def _stress(ps: str, main: bool) -> str:
    """Secondary stress throughout, then primary on the first stressed vowel when `main`."""
    ps = ps.replace("ˈ", "ˌ")
    if not main:
        return ps
    if "ˌ" in ps:
        return ps.replace("ˌ", "ˈ", 1)
    i = next((k for k, c in enumerate(ps) if c in _VOWELS), None)
    return ps if i is None else ps[:i] + "ˈ" + ps[i:]


def _plural(ps: str) -> str:
    """misaki's -s: /s/ after voiceless sounds, /ᵻz/ after sibilants, /z/ otherwise."""
    last = ps.rstrip("ˈˌ ")[-1:]
    if last in ("p", "t", "k", "f", "θ"):
        return ps + "s"
    if last in ("s", "z", "ʃ", "ʒ", "ʧ", "ʤ"):
        return ps + "ᵻz"
    return ps + "z"


def _past(ps: str) -> str:
    """misaki's -ed."""
    last = ps.rstrip("ˈˌ ")[-1:]
    if last in ("p", "k", "f", "θ", "ʃ", "s", "ʧ"):
        return ps + "t"
    if last in ("t", "d"):
        return ps + "ᵻd"
    return ps + "d"


# misaki's US phonemes in its British notation, longest first: no r after vowels, goat is Q,
# lot is ɒ, trap is a, long vowels marked, no flap T.
_TO_BRITISH = [
    ("ɑɹ", "ɑː"),
    ("ɔɹ", "ɔː"),
    ("ɜɹ", "ɜː"),
    ("əɹ", "ə"),
    ("ɛɹ", "ɛː"),
    ("ɪɹ", "ɪə"),
    ("ʊɹ", "ʊə"),
    ("O", "Q"),
    ("ɑ", "ɒ"),
    ("ɔ", "ɔː"),
    ("æ", "a"),
    ("ˈi", "ˈiː"),
    ("ˌi", "ˌiː"),
    ("u", "uː"),
    ("T", "t"),
    ("ɾ", "t"),
    ("ʔ", "t"),
    ("ᵻ", "ɪ"),
]
_INLINE_RE = re.compile(r"\[([^\]]+)\]\(/([^)]*)/\)")


def to_british(ps: str) -> str:
    """US phonemes as misaki writes British ones, for British voices."""
    for us, gb in _TO_BRITISH:
        ps = ps.replace(us, gb)
    return ps.replace("ɒː", "ɑː").replace("ːː", "ː")


def _inline(word: str, ps: str) -> str:
    """misaki's inline pronunciation: says `ps`, keeps `word` as the token text."""
    label = re.sub(r"[^\w.'-]", "", word) or "x"
    return f"[{label}](/{ps}/)"


def _letters(s: str) -> str:
    """Phonemes for spelling `s` out, stressed like misaki stresses acronyms (last letter)."""
    ps = [_stress(_lookup(c.upper()) or "", False) for c in s if c.isalnum()]
    if not ps:
        return ""
    ps[-1] = _stress(ps[-1], True)
    return "".join(ps)


def spell(s: str) -> str:
    """Spoken text that spells `s` letter by letter."""
    if len(s) == 1:
        # "a" and "A" can be read as the article; every other letter reads as its name
        return _inline(s, _letters(s)) if s in "aA" else s.upper()
    up = s.upper()
    low = up.lower()
    if up.isalpha() and up.isascii() and not _lookup(low) and not any(_lookup(x) for x in _stems(low)):
        return up  # misaki spells capitals it cannot read as a word (AWS reads as "awes")
    return _inline(s, _letters(s))


# -- the word list ------------------------------------------------------------------------------


@functools.cache
def _word_list() -> tuple[dict[str, str], dict[str, str]]:
    """data/words.txt as ({lowercased word: spoken}, {exact-case word: spoken})."""
    loose: dict[str, str] = {}
    exact: dict[str, str] = {}
    target = loose
    for line in WORDS_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line == "[exact case]":
            target = exact
            continue
        word, sep, spoken = line.partition("=")
        if sep and word.strip() and spoken.strip():
            word = word.strip()
            target[word if target is exact else word.lower()] = spoken.strip()
    return loose, exact


def _listed_value(word: str) -> str | None:
    loose, exact = _word_list()
    return exact.get(word) or loose.get(word.lower())


def _listed_phonemes(word: str) -> str | None:
    """Phonemes for a word-list entry, for building other words from it."""
    value = _listed_value(word)
    if value is None:
        return None
    if value.startswith("/"):
        return value.strip("/")
    ps = []
    for w in value.split():
        if w.isupper() and w.isalpha():
            p = _letters(w)
        elif w.isalpha():
            p = _lookup(w) or (None if w == word else _listed_phonemes(w))
        else:
            return None
        if not p:
            return None
        ps.append(p)
    return "".join(ps)


def _plural_reading(said: str) -> str:
    """Add -s to the last word of a reading (`struct`s, `Vec`s)."""
    m = _INLINE_RE.search(said)
    if m and m.end() == len(said):
        return said[: m.start()] + _inline(m.group(1) + "s", _plural(m.group(2)))
    last = said.split()[-1] if said.split() else ""
    if not last.isalpha() or last.isupper() or len(last) == 1:
        return said + "'s"
    return said + "s"


# -- reading prose --------------------------------------------------------------------------------

_UNITS = {  # as written: (singular, plural)
    "ns": ("nanosecond", "nanoseconds"),
    "µs": ("microsecond", "microseconds"),
    "μs": ("microsecond", "microseconds"),
    "us": ("microsecond", "microseconds"),
    "ms": ("millisecond", "milliseconds"),
    "s": ("second", "seconds"),
    "sec": ("second", "seconds"),
    "secs": ("seconds", "seconds"),
    "min": ("minute", "minutes"),
    "mins": ("minutes", "minutes"),
    "h": ("hour", "hours"),
    "hr": ("hour", "hours"),
    "hrs": ("hours", "hours"),
    "KB": ("kilobyte", "kilobytes"),
    "kB": ("kilobyte", "kilobytes"),
    "MB": ("megabyte", "megabytes"),
    "GB": ("gigabyte", "gigabytes"),
    "TB": ("terabyte", "terabytes"),
    "PB": ("petabyte", "petabytes"),
    "KiB": ("kibibyte", "kibibytes"),
    "MiB": ("mebibyte", "mebibytes"),
    "GiB": ("gibibyte", "gibibytes"),
    "TiB": ("tebibyte", "tebibytes"),
    "Kb": ("kilobit", "kilobits"),
    "Mb": ("megabit", "megabits"),
    "Gb": ("gigabit", "gigabits"),
    "kbps": ("kilobit per second", "kilobits per second"),
    "Kbps": ("kilobit per second", "kilobits per second"),
    "Mbps": ("megabit per second", "megabits per second"),
    "Gbps": ("gigabit per second", "gigabits per second"),
    "KB/s": ("kilobyte per second", "kilobytes per second"),
    "MB/s": ("megabyte per second", "megabytes per second"),
    "GB/s": ("gigabyte per second", "gigabytes per second"),
    "Hz": ("hertz", "hertz"),
    "kHz": ("kilohertz", "kilohertz"),
    "MHz": ("megahertz", "megahertz"),
    "GHz": ("gigahertz", "gigahertz"),
    "fps": ("FPS", "FPS"),
    "px": ("pixel", "pixels"),
    "dpi": ("DPI", "DPI"),
    "pt": ("point", "points"),
    "dB": ("decibel", "decibels"),
    "x": ("times", "times"),
    "×": ("times", "times"),
    "M": ("million", "million"),
    "B": ("billion", "billion"),
    "rps": ("request per second", "requests per second"),
    "qps": ("query per second", "queries per second"),
    "req/s": ("request per second", "requests per second"),
    "tok/s": ("token per second", "tokens per second"),
    "ops/s": ("operation per second", "operations per second"),
    "LOC": ("line of code", "lines of code"),
    "W": ("watt", "watts"),
    "mAh": ("milliamp hour", "milliamp hours"),
    "°C": ("degree Celsius", "degrees Celsius"),
    "°F": ("degree Fahrenheit", "degrees Fahrenheit"),
}
# Single letters only right after the number (5s, 3x, 7B); longer units may follow a space (5 ms).
_TIGHT_ONLY = {"s", "h", "x", "M", "B", "W", "×"}
_NUM = r"\d+(?:[.,]\d+)*(?:[-–]\d+(?:[.,]\d+)*)?"
_UNIT_ALL = "|".join(re.escape(u) for u in sorted(_UNITS, key=len, reverse=True))
_UNIT_SPACED = "|".join(re.escape(u) for u in sorted(set(_UNITS) - _TIGHT_ONLY, key=len, reverse=True))
_UNIT_TIGHT = re.compile(rf"({_NUM})({_UNIT_ALL})")


def _tight_unit(text: str) -> str | None:
    """`5ms` -> 5 milliseconds, or None when `text` is not a number with a unit glued on."""
    m = _UNIT_TIGHT.fullmatch(text)
    if not m or re.fullmatch(r"\d{3}0s", text):  # 1990s is a decade
        return None
    return _unit(m.group(1), m.group(2))


def _unit(number: str, unit: str) -> str:
    one, many = _UNITS[unit]
    number = re.sub(r"(\d)[-–](\d)", r"\1 to \2", number)
    return f"{number} {one if number == '1' else many}"

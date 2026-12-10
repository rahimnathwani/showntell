"""Word-level pronunciation via the word list, compound splitting, and letter-to-sound rules."""

from __future__ import annotations

import functools
import re

from .phonemes import (
    _VOWELS,
    _inline,
    _letters,
    _listed_phonemes,
    _listed_value,
    _lookup,
    _past,
    _plural,
    _plural_reading,
    _stress,
    known,
    spell,
)


def _render(value: str, word: str, plural: bool = False, depth: int = 0) -> str:
    """Spoken text for a word-list value (`/phonemes/` or a respelling), said for `word`."""
    if value.startswith("/") and value.endswith("/"):
        ps = value.strip("/")
        return _inline(word, _plural(ps) if plural else ps)
    out: list[str] = []
    for w in re.findall(r"(?:\b[A-Z]\b ?)+|\S+", value):  # runs of single capitals are spelled together
        w = w.strip()
        if re.fullmatch(r"[A-Z]( [A-Z])*", w):
            out.append(spell(w.replace(" ", "")))
        elif depth < 1 and w.isalpha() and not w.isupper() and not known(w):
            out.append(say_word(w, depth + 1) or w)  # a respelling may use other words from the list
        else:
            out.append(w)
    return _plural_reading(" ".join(out)) if plural else " ".join(out)


def _listed(word: str, depth: int = 0) -> str | None:
    """Spoken text from the word list for `word`, its plural or possessive, or None."""
    value = _listed_value(word)
    if value is not None:
        return _render(value, word, depth=depth)
    low = word.lower()
    for suffix in ("'s", "’s", "es", "s"):
        stem = word[: -len(suffix)]
        if low.endswith(suffix) and len(stem) > 1 and (value := _listed_value(stem)) is not None:
            return _render(value, word, plural=True, depth=depth)
    return None


def _user_word(word: str, lexicon: dict[str, str]) -> str | None:
    """The user's word list: exact match, or any case for an all-lowercase entry."""
    value = lexicon.get(word)
    if value is None:
        value = next((v for k, v in lexicon.items() if k.islower() and k == word.lower()), None)
    return None if value is None else _user_value(value, word)


def _user_value(value: str, word: str) -> str:
    """A user word-list value as spoken text: used as written, or `/phonemes/` said inline."""
    return _render(value, word) if len(value) > 2 and value.startswith("/") and value.endswith("/") else value


# -- reading one word ---------------------------------------------------------------------------

_PIECE_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+|[^\W\d_]+")


def _pieces(word: str) -> list[str]:
    """`getUserById` -> get User By Id, `HTTPServer` -> HTTP Server, `int64` -> int 64."""
    return _PIECE_RE.findall(word)


@functools.lru_cache(maxsize=8192)
def say_word(word: str, depth: int = 0) -> str | None:
    """Spoken text for one word (letters and digits, any case mix), or None if misaki reads it right."""
    if (hit := _listed(word, depth)) is not None:
        return hit
    if re.fullmatch(r"\d+(?:st|nd|rd|th|s|'s)", word):
        return None  # ordinals and decades: misaki reads these
    m = re.fullmatch(r"(.+?)(?:['’]s|s['’])", word)
    if m:  # possessive: the word, then -s
        base = say_word(m.group(1), depth)
        return None if base is None else _plural_reading(base)
    pieces = _pieces(word)
    if len(pieces) <= 1:
        return _say_piece(word, depth)
    said = [_say_piece(p, depth) for p in pieces]
    # misaki splits camelCase itself, but not an acronym run into a word (HTTPServer)
    if all(s is None for s in said) and not re.search(r"[A-Z]{2,}[a-z]", word):
        return None
    return " ".join(s or p for s, p in zip(said, pieces, strict=True))


def _say_piece(p: str, depth: int = 0) -> str | None:
    if not p or p.isdigit():
        return None
    if (hit := _listed(p, depth)) is not None:
        return hit
    if p.isupper():
        # an acronym misaki spells, or a word misaki knows; a long unknown one may be words (README)
        if len(p) <= 4 or _lookup(p):
            return None
        ps = _guess(p.lower(), allow_rules=False)
        return _inline(p, ps) if ps else None
    if p in ("a", "A"):
        return None  # the article, in prose
    if known(p):
        return None
    if not p.isascii() or not p.isalpha():
        return None
    if not re.search(r"[aeiouy]", p.lower()):
        return spell(p)  # nothing to sound out: fzf, rm
    return _inline(p, _guess(p.lower()))


# -- guessing a pronunciation -----------------------------------------------------------------

# Affixes that are not words themselves; their phonemes join a dictionary stem.
_PREFIXES = {"un": "ˌʌn", "re": "ɹˌi", "de": "dˌi", "pre": "pɹˌi", "non": "nˌɑn", "sub": "sˌʌb", "dis": "dˌɪs", "mis": "mˌɪs", "co": "kˌO"}
_SUFFIXES = {
    "s": "<s>",
    "es": "<s>",
    "ed": "<ed>",
    "ing": "ɪŋ",
    "ings": "ɪŋz",
    "er": "əɹ",
    "ers": "əɹz",
    "able": "əbᵊl",
    "ible": "əbᵊl",
    "ability": "əbˈɪlᵻTi",
    "ize": "ˌIz",
    "izes": "ˌIzᵻz",
    "ized": "ˌIzd",
    "izing": "ˌIzɪŋ",
    "izer": "ˌIzəɹ",
    "izers": "ˌIzəɹz",
    "ization": "əzˈAʃən",
    "ify": "əfˌI",
    "ified": "əfˌId",
    "less": "ləs",
    "ness": "nəs",
    "ful": "fəl",
    "ment": "mənt",
    "ments": "mənts",
    "ly": "li",
    "y": "i",
    "ish": "ɪʃ",
    "ism": "ɪzəm",
    "ist": "ɪst",
    "ists": "ɪsts",
}
# Two-letter words that may stand as pieces of a compound
_SHORT = frozenset(
    [
        "up",
        "in",
        "on",
        "go",
        "do",
        "to",
        "me",
        "my",
        "by",
        "no",
        "so",
        "we",
        "it",
        "at",
        "as",
        "or",
        "of",
        "if",
        "an",
        "be",
        "he",
        "us",
        "ok",
    ]
)


def _options(w: str, j: int, i: int):
    """Ways to read w[j:i] inside a longer word: (cost, phonemes, role)."""
    s, n = w[j:i], len(w)
    if j == 0 and i < n and s in _PREFIXES:
        yield 0.8, _PREFIXES[s], "prefix"
    if j > 0 and i == n:
        if s in _SUFFIXES:
            yield 0.6, _SUFFIXES[s], "suffix"
        # a doubled consonant before a suffix: format-t-er, plug-g-able
        if len(s) > 2 and s[0] == w[j - 1] and s[0] not in "aeiouy" and s[1:] in _SUFFIXES and s[1] in "aeiouy":
            yield 0.6, _SUFFIXES[s[1:]], "suffix"
    if len(s) >= 3 or s in _SHORT:
        ps = _lookup(s, silver=len(s) > 3)
        if ps:
            yield (1.0 if len(s) > 2 else 1.5), ps, "word"
        elif i < n and w[i] in "aeiouy" and (ps := _lookup(s + "e", silver=len(s) > 3)):
            yield 1.2, ps, "word"  # serializ-able, compos-able
    if len(s) >= 3 and (ps := _listed_phonemes(s)):
        yield 1.0, ps, "word"
    if len(s) == 1:
        yield 1.3, _letters(s), "letter"
    elif (ps := _lts(s)) is not None:
        yield 1.8 + 0.12 * len(s), ps, "rules"  # sounding out costs more the longer it runs


@functools.lru_cache(maxsize=4096)
def _guess(w: str, allow_rules: bool = True) -> str:
    """Phonemes for a lowercase word no dictionary has: the cheapest split into dictionary
    words, word-list entries, affixes, letter-to-sound chunks and spelled letters."""
    # -ied, -ier, -iest on a dictionary word ending in y (copied), which misaki does not try
    m = re.fullmatch(r"(\w+)i(ed|er|ers|est)", w)
    if m and (ps := _lookup(m.group(1) + "y")):
        return {"ed": _past(ps), "er": ps + "əɹ", "ers": ps + "əɹz", "est": ps + "ɪst"}[m.group(2)]
    n = len(w)
    best: list[tuple[float, int, str, str] | None] = [None] * (n + 1)
    best[0] = (0.0, 0, "", "")
    for i in range(1, n + 1):
        for j in range(max(0, i - 24), i):
            prev = best[j]
            if prev is None:
                continue
            for cost, ps, role in _options(w, j, i):
                if not allow_rules and role == "rules":
                    continue
                c = prev[0] + cost
                cur = best[i]
                if cur is None or c < cur[0]:
                    best[i] = (c, j, ps, role)
    if best[n] is None:
        return _letters(w) if allow_rules else ""
    pieces: list[tuple[str, str]] = []
    i = n
    while i > 0:
        step = best[i]
        assert step is not None
        _, j, ps, role = step
        pieces.append((ps, role))
        i = j
    pieces.reverse()
    if not allow_rules and len(pieces) > 3:
        return ""
    # main stress: a suffix that carries it (-ization), else the first word, else the last letter
    roles = [r for _, r in pieces]
    if all(r == "letter" for r in roles):
        main = len(pieces) - 1
    else:
        main = next((k for k, (ps, r) in enumerate(pieces) if r == "suffix" and "ˈ" in ps), None)
        if main is None:
            main = next((k for k, r in enumerate(roles) if r not in ("prefix", "suffix")), 0)
    out = ""
    for k, (ps, _) in enumerate(pieces):
        if ps == "<s>":
            out = _plural(out)
        elif ps == "<ed>":
            out = _past(out)
        else:
            out += _stress(ps, k == main)
    return out


# Letter-to-sound rules, longest spelling first. Enough to make an unknown name audible.
_LTS_GROUPS = sorted(
    {
        "tion": "ʃən",
        "sion": "ʒən",
        "ture": "ʧəɹ",
        "ough": "O",
        "augh": "ɔ",
        "eigh": "A",
        "igh": "I",
        "tch": "ʧ",
        "dge": "ʤ",
        "sch": "sk",
        "chr": "kɹ",
        "que": "k",
        "ch": "ʧ",
        "sh": "ʃ",
        "th": "θ",
        "ph": "f",
        "ck": "k",
        "ng": "ŋ",
        "qu": "kw",
        "qw": "kw",
        "wh": "w",
        "gh": "ɡ",
        "ee": "i",
        "ea": "i",
        "oo": "u",
        "ou": "W",
        "ow": "O",
        "oa": "O",
        "ai": "A",
        "ay": "A",
        "ei": "A",
        "ey": "A",
        "oi": "Y",
        "oy": "Y",
        "au": "ɔ",
        "aw": "ɔ",
        "ue": "u",
        "ew": "ju",
        "ie": "i",
        "ar": "ɑɹ",
        "er": "əɹ",
        "ir": "ɜɹ",
        "ur": "ɜɹ",
        "or": "ɔɹ",
    }.items(),
    key=lambda kv: -len(kv[0]),
)
_LTS_ONE = {
    "a": "æ",
    "b": "b",
    "c": "k",
    "d": "d",
    "e": "ɛ",
    "f": "f",
    "g": "ɡ",
    "h": "h",
    "i": "ɪ",
    "j": "ʤ",
    "k": "k",
    "l": "l",
    "m": "m",
    "n": "n",
    "o": "ɑ",
    "p": "p",
    "q": "k",
    "r": "ɹ",
    "s": "s",
    "t": "t",
    "u": "ʌ",
    "v": "v",
    "w": "w",
    "x": "ks",
    "y": "ɪ",
    "z": "z",
}
_LTS_LONG = {"a": "A", "e": "i", "i": "I", "o": "O", "u": "u", "y": "I"}
_LTS_FINAL = {"a": "ə", "e": "i", "i": "i", "o": "O", "u": "u", "y": "i"}
_ONSETS = frozenset(
    [
        "bl",
        "br",
        "ch",
        "cl",
        "cr",
        "dr",
        "dw",
        "fl",
        "fr",
        "gl",
        "gn",
        "gr",
        "kl",
        "kn",
        "kr",
        "kw",
        "ph",
        "pl",
        "pr",
        "ps",
        "qu",
        "qw",
        "sc",
        "sh",
        "sk",
        "sl",
        "sm",
        "sn",
        "sp",
        "st",
        "sv",
        "sw",
        "th",
        "tr",
        "tw",
        "wh",
        "wr",
        "zh",
        "sch",
        "scr",
        "shr",
        "sph",
        "spl",
        "spr",
        "squ",
        "str",
        "thr",
    ]
)


def _lts(s: str) -> str | None:
    """Phonemes for `s` from spelling rules, or None when it does not look sayable as a word."""
    vowels = "aeiouy"
    if not any(c in vowels for c in s) or not s.isalpha() or not s.isascii():
        return None
    m = re.match(r"[^aeiouy]*", s)
    onset = m.group(0) if m else ""
    if len(onset) > 1 and onset not in _ONSETS:
        return None
    if re.search(r"[^aeiouy]{4,}", s.replace("ch", "C").replace("sh", "S").replace("th", "T").replace("ng", "N")):
        return None
    out: list[tuple[int, str]] = []  # (index of the spelling, phonemes)
    i, n = 0, len(s)
    while i < n:
        rest = s[i:]
        if rest == "e" and i > 0 and any(c in vowels for c in s[:i]):
            # final silent e, lengthening the vowel before a single consonant (vite, kube)
            if i >= 2 and s[i - 1] not in vowels and s[i - 2] in vowels and (i < 3 or s[i - 3] not in vowels):
                out = [(k, _LTS_LONG[s[k]] if k == i - 2 else p) for k, p in out]
            break
        if rest == "le" and i > 0 and s[i - 1] not in vowels:
            out.append((i, "ᵊl"))
            break
        for g, p in _LTS_GROUPS:
            if rest.startswith(g):
                out.append((i, p))
                i += len(g)
                break
        else:
            c = s[i]
            if c in "cg" and i + 1 < n and s[i + 1] in "eiy":
                p = "s" if c == "c" else "ʤ"
            elif c == "y" and i == 0:
                p = "j"
            elif c == "x" and i == 0:
                p = "z"
            elif c in vowels and i == n - 1 and i > 0:
                p = _LTS_FINAL[c]
            elif i > 0 and c == s[i - 1] and c not in vowels:
                p = ""  # doubled consonant
            else:
                p = _LTS_ONE[c]
            out.append((i, p))
            i += 1
    ps = "".join(p for _, p in out)
    k = next((k for k, c in enumerate(ps) if c in _VOWELS), None)
    if k is None:
        return None
    if ps[k] == "ə":
        ps = ps[:k] + "ɜ" + ps[k + 1 :] if ps[k + 1 : k + 2] == "ɹ" else ps[:k] + "ʌ" + ps[k + 1 :]
    return ps[:k] + "ˈ" + ps[k:]

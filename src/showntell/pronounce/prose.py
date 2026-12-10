"""Prose rewrites for units, Big-O, links, paths, versions, and missing-dictionary words."""

from __future__ import annotations

import re

from .code import (
    _EXT_RE,
    _OPS,
    _TLDS,
    _say_file,
    _say_flag,
    _say_hex,
    _say_identifier,
    _say_path,
    _say_url,
    _say_version,
    speak_code,
)
from .guess import _listed, _pieces, _user_word, say_word
from .phonemes import (
    _NUM,
    _UNIT_SPACED,
    _lookup,
    _tight_unit,
    _unit,
    known,
    spell,
)

_PRODUCTS = (
    "Python|Node|Node.js|Java|Ruby|Go|Rust|PHP|Perl|Swift|Kotlin|Scala|Elixir|Erlang|Julia|Lua|TypeScript|"
    "JavaScript|ECMAScript|ES|React|Vue|Angular|Svelte|Django|Rails|Laravel|Spring|macOS|iOS|Android|Ubuntu|"
    "Debian|Fedora|Windows|Linux|kernel|Postgres|PostgreSQL|MySQL|Redis|MongoDB|Kubernetes|Docker|CUDA|Xcode|"
    "Chrome|Firefox|Safari|Electron|Gradle|npm|pip|uv|HTTP|TLS|SSL|OAuth|Unicode|Bootstrap|Tailwind|Llama|GPT|"
    "Claude|Gemini|Qwen|Mistral|Sonnet|Opus|Haiku|Kokoro|Whisper|NumPy|pandas|PyTorch|TensorFlow|version|"
    "release|Version|Release"
)
# Rules that may span spaces; everything else is decided one whitespace-separated chunk at a time.
_SPAN_RE = re.compile(
    rf"""
      (?P<bigo>(?<![\w])[OΘΩ]\((?:[^()\s]|\s(?=[^()]*\))|\([^()]*\))+\))
    | (?P<unit>(?<![\w.~≈])[~≈]?{_NUM}[ ](?:{_UNIT_SPACED})(?![\w/]))
    | (?:\b(?:{_PRODUCTS})[ ](?P<prodver>\d+\.\d+)(?![\w.]))
    """,
    re.X,
)
_LEAD = "([{\"'“‘«"
_TRAIL = ".,;:!?)]}\"'”’»…"


def _say_bigo(t: str) -> str:
    """`O(n log n)` -> order n log n, `O(n^2)` -> order n squared, `Θ(n)` -> theta of n.

    "Order n" is as common in speech as "big O of n" and came through speech recognition
    every time, where "big O of n log n" often lost everything after the O."""
    head, inner = t[0], t[2:-1]
    out = {"O": ["order"], "Θ": ["theta", "of"], "Ω": ["omega", "of"]}[head]
    for m in re.finditer(r"\^\s*\(?([\w]+)\)?|[²³]|sqrt|√|log|lg|ln|\d+|[A-Za-z]+|[*·×+\-/!]", inner):
        g = m.group()
        if g.startswith("^"):
            e = m.group(1)
            out.append("squared" if e == "2" else "cubed" if e == "3" else f"to the {e}")
        elif g in ("²", "³"):
            out.append("squared" if g == "²" else "cubed")
        elif g in ("sqrt", "√"):
            out.append("square root of")
        elif g in ("log", "lg", "ln"):
            out.append("log")
        elif g.isalpha():
            # variables as written: a lowercase n reads more clearly here than N
            out.append(" ".join(spell(c) if c in "aA" else c for c in g) if not _lookup(g) or len(g) <= 2 else g)
        else:
            out.append({"*": "times", "·": "times", "×": "times", "+": "plus", "-": "minus", "/": "over", "!": "factorial"}.get(g, g))
    return " ".join(out)


def _say_chunk(core: str, lexicon: dict[str, str] | None) -> str | None:
    """Spoken text for one chunk of prose, stripped of surrounding punctuation, or None to keep it."""
    if lexicon and (hit := _user_word(core, lexicon)) is not None:
        return hit
    if (hit := _listed(core)) is not None:
        return hit
    if _lookup(core) or re.fullmatch(r"(?:[A-Za-z]\.){2,}|[A-Za-z]{1,5}\.", core):
        return None  # a dictionary entry as written, or an abbreviation (e.g., etc.)
    if core[:1] in "~≈" and core[1:2].isdigit():
        rest = core[1:]
        return "about " + (_say_chunk(rest, lexicon) or rest)
    if re.fullmatch(r"(?:https?|ftp|wss?)://\S+", core):
        return _say_url(core)
    if re.fullmatch(rf"(?:[\w-]+\.)+(?:{_TLDS})(?::\d+)?(?:/\S*)?|localhost(?::\d+)(?:/\S*)?", core):
        return _say_url(core)
    m = re.fullmatch(r"([\w.+-]+)@([\w-]+(?:\.[\w-]+)+)", core)
    if m:
        return _say_identifier(m.group(1).replace(".", " dot ")) + " at " + _say_url(m.group(2))
    if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?", core):
        ip, _, port = core.partition(":")
        return _say_version(ip) + (" colon " + port if port else "")
    if re.fullmatch(r"v\d+(?:\.\d+)*(?:-[A-Za-z]+\.?\d*)?|\d+\.\d+\.\d+(?:-[A-Za-z]+\.?\d*)?", core):
        return _say_version(core) if "." in core else "version " + core[1:]
    if (said := _tight_unit(core)) is not None:
        return said
    if re.fullmatch(r"#\d+", core):
        return "number " + core[1:]
    if re.fullmatch(r"0[xX][0-9A-Fa-f]+", core):
        return _say_hex(core)
    if re.fullmatch(r"[OΘΩ]\(.+\)", core):
        return _say_bigo(core)
    if "/" in core and re.fullmatch(r"[\w.~@%+*/-]+", core):
        is_path = (
            core.startswith(("/", "~/", "./", "../")) or core.endswith("/") or core.count("/") >= 2 or re.search(rf"\.(?:{_EXT_RE})$", core)
        )
        if is_path:
            return _say_path(core)
        sides = core.split("/")  # and/or, TCP/IP, HTTP/2: misaki reads the sides, slash unsaid
        said = [_say_chunk(p, lexicon) if p else None for p in sides]
        return None if all(x is None for x in said) else " ".join(x or p for x, p in zip(said, sides, strict=True))
    if re.fullmatch(rf"\.?[\w-]+(?:\.[\w-]+)*\.(?:{_EXT_RE})|\.[A-Za-z][\w.-]*", core):
        return _say_file(core)
    if re.fullmatch(r"--?[A-Za-z][\w-]*(?:=\S+)?", core):
        return _say_flag(core)
    if re.fullmatch(r"(?=.*\w\w)[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+(?:\(\))?|[A-Za-z_]\w*\(\)|[A-Za-z_][\w.-]*=\S+", core):
        return speak_code(core, lexicon)  # os.path.join, render(), port=8080
    if core in _OPS and core not in ("--", "..", "...") and (len(core) > 1 or core in "=<>→←⇒≤≥≠≈×±"):
        return _OPS[core]  # but -- and ... in prose are punctuation
    if re.fullmatch(r"[\w'’-]+", core):
        return _say_words(core)
    return None


def _say_words(chunk: str) -> str | None:
    """A prose word, maybe hyphenated or snake_case: only the pieces misaki would get wrong change."""
    parts = [p for p in re.split(r"[-_]+", chunk) if p]
    said = [say_word(p) for p in parts]
    if all(s is None for s in said):
        return None
    return " ".join(s or p for s, p in zip(said, parts, strict=True))


def _prose(text: str, lexicon: dict[str, str] | None) -> list[tuple[int, int, str]]:
    """Rewrites for a stretch of prose, as (start, end, spoken) in `text` offsets."""
    marks: list[tuple[int, int, str]] = []
    pos = 0
    for m in _SPAN_RE.finditer(text):
        marks += _prose_chunks(text, pos, m.start(), lexicon)
        if m.group("bigo"):
            marks.append((m.start(), m.end(), _say_bigo(m.group())))
        elif m.group("unit"):
            t = m.group()
            about = "about " if t[0] in "~≈" else ""
            nm = re.match(_NUM, t.lstrip("~≈"))
            assert nm is not None
            n = nm.group()
            marks.append((m.start(), m.end(), about + _unit(n, t.lstrip("~≈")[len(n) :].strip())))
        else:
            a, b = m.span("prodver")
            marks += _prose_chunks(text, m.start(), a, lexicon)
            marks.append((a, b, _say_version(m.group("prodver"))))
        pos = m.end()
    return marks + _prose_chunks(text, pos, len(text), lexicon)


def _prose_chunks(text: str, a: int, b: int, lexicon: dict[str, str] | None) -> list[tuple[int, int, str]]:
    marks = []
    for m in re.finditer(r"\S+", text[a:b]):
        s, e = a + m.start(), a + m.end()
        while s < e and text[s] in _LEAD:
            s += 1
        while e > s and text[e - 1] in _TRAIL and not (text[e - 1] == ")" and text.count("(", s, e) >= text.count(")", s, e)):
            e -= 1
        if s >= e or re.fullmatch(r"(?:[A-Za-z]\.){2,}", text[s : e + 1]):
            continue  # e.g., i.e.: misaki reads these
        said = _say_chunk(text[s:e], lexicon)
        if said is not None and said != text[s:e]:
            marks.append((s, e, said))
    return marks


def _rescue(text: str) -> str:
    """Fill in only the words misaki would skip in silence; used for explicit `say` text."""

    def fix(m: re.Match) -> str:
        w = m.group()
        if all(known(p) or p.isdigit() for p in _pieces(w)):
            return w
        return say_word(w) or w

    parts = re.split(r"(\[[^\]]+\]\([^)]*\))", text)  # keep inline pronunciations as given
    return "".join(p if i % 2 else re.sub(r"[A-Za-z][\w'’]*", fix, p) for i, p in enumerate(parts))

"""Speakable formatting for identifiers, paths, URLs, flags, numbers, and code spans."""

from __future__ import annotations

import re

from .guess import _listed, _pieces, _render, _user_word, say_word
from .phonemes import _lookup, _tight_unit, spell

# -- reading code ---------------------------------------------------------------------------------

# How file extensions are said; other words from the word list are resolved through it.
_EXTS = {
    "py": "pie",
    "pyi": "pyi",
    "pyc": "pyc",
    "ipynb": "ipynb",
    "js": "J S",
    "mjs": "M J S",
    "cjs": "C J S",
    "ts": "T S",
    "mts": "M T S",
    "cts": "C T S",
    "tsx": "T S X",
    "jsx": "J S X",
    "json": "jason",
    "jsonl": "jsonl",
    "yaml": "yaml",
    "yml": "yml",
    "toml": "toml",
    "md": "M D",
    "mdx": "M D X",
    "rs": "R S",
    "go": "go",
    "sh": "S H",
    "zsh": "Z S H",
    "bash": "bash",
    "fish": "fish",
    "txt": "text",
    "csv": "C S V",
    "tsv": "T S V",
    "html": "H T M L",
    "htm": "H T M",
    "css": "C S S",
    "scss": "S C S S",
    "sass": "sass",
    "less": "less",
    "c": "C",
    "h": "H",
    "cc": "C C",
    "cpp": "C P P",
    "hpp": "H P P",
    "java": "java",
    "kt": "K T",
    "kts": "K T S",
    "swift": "swift",
    "rb": "R B",
    "php": "P H P",
    "sql": "S Q L",
    "lock": "lock",
    "lockb": "lock B",
    "env": "env",
    "cfg": "C F G",
    "conf": "/kˈɑnf/",
    "ini": "I N I",
    "xml": "X M L",
    "svg": "S V G",
    "png": "P N G",
    "jpg": "/ʤˈApˌɛɡ/",
    "jpeg": "/ʤˈApˌɛɡ/",
    "gif": "gif",
    "webp": "web P",
    "ico": "I C O",
    "pdf": "P D F",
    "wav": "wave",
    "mp3": "M P 3",
    "mp4": "M P 4",
    "mov": "M O V",
    "webm": "web M",
    "log": "log",
    "lua": "lua",
    "ex": "E X",
    "exs": "E X S",
    "dart": "dart",
    "vue": "view",
    "svelte": "svelte",
    "astro": "astro",
    "rst": "R S T",
    "tex": "tech",
    "wasm": "wasm",
    "so": "S O",
    "dylib": "/dˈIlɪb/",
    "dll": "D L L",
    "exe": "E X E",
    "zip": "zip",
    "gz": "G Z",
    "tgz": "T G Z",
    "tar": "tar",
    "whl": "wheel",
    "pkl": "pickle",
    "pt": "P T",
    "pth": "P T H",
    "onnx": "onnx",
    "gguf": "gguf",
    "safetensors": "safetensors",
    "bin": "bin",
    "db": "D B",
    "sqlite": "sqlite",
    "proto": "proto",
    "graphql": "graphql",
    "tf": "T F",
    "hcl": "H C L",
    "nix": "nix",
    "mod": "mod",
    "sum": "sum",
    "plist": "P list",
    "jar": "jar",
    "cs": "C S",
    "fs": "F S",
    "r": "R",
    "jl": "J L",
    "pl": "P L",
    "hs": "H S",
    "ml": "M L",
    "clj": "C L J",
    "erl": "E R L",
    "kdl": "K D L",
    "ps1": "P S 1",
    "bat": "bat",
    "cmd": "C M D",
    "map": "map",
    "out": "out",
    "o": "O",
    "a": "A",
    "gradle": "gradle",
    "pem": "P E M",
    "crt": "C R T",
    "key": "key",
    "csr": "C S R",
    "patch": "patch",
    "diff": "diff",
    "orig": "orig",
    "bak": "back",
    "tmp": "temp",
    "old": "old",
    "sample": "sample",
    "example": "example",
    "service": "service",
    "socket": "socket",
    "timer": "timer",
    "rules": "rules",
}
_EXT_RE = "|".join(sorted((re.escape(e) for e in _EXTS), key=len, reverse=True))

_OPS = {
    "===": "triple equals",
    "!==": "not equals",
    "**=": "power equals",
    "...": "dot dot dot",
    "..=": "dot dot equals",
    "<=>": "spaceship",
    ">>>": "unsigned shift right",
    "<<=": "shift left equals",
    ">>=": "shift right equals",
    "??=": "nullish equals",
    "||=": "or equals",
    "&&=": "and equals",
    "==": "double equals",
    "!=": "not equals",
    "<=": "less than or equal to",
    ">=": "greater than or equal to",
    "=>": "arrow",
    "->": "arrow",
    "<-": "left arrow",
    "&&": "and",
    "||": "or",
    "++": "plus plus",
    "--": "minus minus",
    "+=": "plus equals",
    "-=": "minus equals",
    "*=": "times equals",
    "/=": "divide equals",
    "%=": "mod equals",
    "^=": "xor equals",
    "|=": "or equals",
    "&=": "and equals",
    "**": "to the power of",
    "//": "slash slash",
    "::": "colon colon",
    ":=": "colon equals",
    "..": "dot dot",
    "?.": "question dot",
    "??": "double question mark",
    "<<": "shift left",
    ">>": "shift right",
    "|>": "pipe",
    "<>": "not equals",
    "=": "equals",
    "<": "less than",
    ">": "greater than",
    "+": "plus",
    "-": "minus",
    "*": "times",
    "/": "slash",
    "%": "mod",
    "^": "xor",
    "~": "tilde",
    "!": "not",
    "?": "question mark",
    "&": "and",
    "|": "pipe",
    "@": "at",
    "#": "hash",
    "$": "dollar",
    "\\": "backslash",
    ":": "colon",
    ".": "dot",
    "→": "to",
    "←": "from",
    "⇒": "implies",
    "≤": "less than or equal to",
    "≥": "greater than or equal to",
    "≠": "not equal to",
    "≈": "about",
    "×": "times",
    "±": "plus or minus",
    "∞": "infinity",
}
_OP_RE = "|".join(re.escape(o) for o in sorted(_OPS, key=len, reverse=True))

_CODE_TOKEN = re.compile(
    rf"""
      (?P<url>(?:https?|ftp|wss?)://[^\s'"`<>]+)
    | (?P<path>(?:~|\.{{1,2}})?/[\w.~@%+*/-]*|[\w.@%+~-]+(?:/[\w.@%+*~-]+)+/?)
    | (?P<file>(?:[\w-]+|(?<![\w.])(?=\.))(?:\.[\w-]+)*\.(?:{_EXT_RE})(?![\w-]))
    | (?P<flag>(?<![\w-])--?[A-Za-z][\w-]*)
    | (?P<hex>0[xX][0-9A-Fa-f]+(?![\w]))
    | (?P<ver>v?\d+(?:\.\d+)+(?:-[A-Za-z]+\.?\d*)?(?![\w.]))
    | (?P<num>\d[\d_]*[A-Za-z%µμ]*)
    | (?P<str>"[^"]*"|'[^']*')
    | (?P<word>[^\W\d][\w]*(?:-[^\W\d][\w]*)*)
    | (?P<op>{_OP_RE}|\S)
    | (?P<space>\s+)
    """,
    re.X,
)
_OPEN = {"(": ")", "[": "]", "{": "}"}


def split_identifier(word: str) -> str:
    """`useEffect` -> `use effect`, `HF_HUB_OFFLINE` -> `HF hub offline`, `__init__` -> `dunder init`."""
    dunder = re.fullmatch(r"__(\w+?)__", word)
    if dunder:
        return "dunder " + split_identifier(dunder.group(1))
    out: list[str] = []
    for part in re.split(r"[_\-]+", word.strip("_-")):
        for p in _pieces(part) or [part]:
            out.append(p if p.isupper() and len(p) <= 4 else p.lower())
    return " ".join(w for w in out if w)


def _say_identifier(word: str, lexicon: dict[str, str] | None = None) -> str:
    """An identifier in code: split into words, each said the way misaki can say it."""
    if lexicon and (hit := _user_word(word, lexicon)) is not None:
        return hit
    if (hit := _listed(word)) is not None:
        return hit
    if word in ("a", "A"):
        return spell(word)  # a variable, not the article
    out = []
    for w in split_identifier(word).split():
        if w.startswith("dunder"):
            out.append(w)
        elif lexicon and (hit := _user_word(w, lexicon)) is not None:
            out.append(hit)
        else:
            out.append(say_word(w) or w)
    return " ".join(out)


def _say_number(num: str) -> str:
    """`5ms`, `200MB`, `3x`, `1_000`: numbers with units glued on, as words misaki reads."""
    num = num.replace("_", "")
    if (said := _tight_unit(num)) is not None:
        return said
    m = re.fullmatch(r"(\d+)([A-Za-z]+)", num)
    if m and m.group(2) not in ("st", "nd", "rd", "th", "s"):  # 3rd and 1990s read as they are
        return m.group(1) + " " + (say_word(m.group(2)) or spell(m.group(2)))
    return num


def _say_version(v: str) -> str:
    """`v2.3.1` -> version 2 point 3 point 1; `127.0.0.1` -> 1 2 7 dot 0 dot 0 dot 1."""
    m = re.fullmatch(r"(v?)(\d+(?:\.\d+)+)(?:-([A-Za-z]+)\.?(\d*))?", v)
    if not m:
        return v
    parts = m.group(2).split(".")
    if len(parts) == 4 and not m.group(1) and all(len(p) <= 3 for p in parts):
        return " dot ".join(" ".join(p) for p in parts)  # an IP address
    words = " point ".join(" ".join(p) if len(p) > 1 and p.startswith("0") else p for p in parts)
    if m.group(1):
        words = "version " + words
    if m.group(3):
        tag = m.group(3)
        words += " " + (say_word(tag) or (spell(tag) if len(tag) <= 2 else tag)) + (" " + m.group(4) if m.group(4) else "")
    return words


def _say_flag(flag: str) -> str:
    """`--dry-run` -> dash dash dry run, `-rf` -> dash R F."""
    dashes = len(flag) - len(flag.lstrip("-"))
    body, _, value = flag.lstrip("-").partition("=")
    if dashes == 1 and len(body) <= 3 and body.isalpha() and (len(body) < 3 or not _lookup(body)):
        said = spell(body)
    else:
        said = _say_identifier(body)
    out = " ".join(["dash"] * dashes + [said])
    if value:
        out += " equals " + speak_code(value)
    return out


def _say_hex(h: str) -> str:
    """`0x1F` -> hex 1 F."""
    return "hex " + " ".join(c if c.isdigit() else spell(c.upper()) for c in h[2:])


def _say_file(name: str) -> str:
    """`docker-compose.yaml` -> docker compose dot yaml, `.env` -> dot env, `__init__.py` -> dunder init dot pie."""
    parts = name.split(".")
    out = [_say_identifier(parts[0])] if parts[0] else []
    for p in parts[1:]:
        if not p:
            continue
        ext = _EXTS.get(p.lower()) if p is parts[-1] else None
        said = _render(ext, p) if ext is not None else _say_identifier(p)
        out.append("dot " + said)
    return " ".join(out)


def _say_path(path: str) -> str:
    """`~/.config/app/settings.json` -> tilde slash dot config slash app slash settings dot json."""
    out: list[str] = []
    trailing = path.endswith("/") and len(path) > 1
    segs = path.rstrip("/").split("/") if len(path) > 1 else ["", ""]
    for k, seg in enumerate(segs):
        if k:
            out.append("slash")
        if seg == "~":
            out.append("tilde")
        elif seg in (".", ".."):
            out.append("dot" if seg == "." else "dot dot")
        elif seg in ("*", "**"):
            out.append("star" if seg == "*" else "star star")
        elif seg:
            out.append(_say_file(seg) if "." in seg.strip(".") or seg.startswith(".") else _say_identifier(seg))
    if trailing:
        out.append("slash")
    return " ".join(out)


_TLDS = "com|org|net|io|dev|ai|app|co|sh|me|gg|xyz|edu|gov|uk|de|so|tech|cloud|run|page|site|info|us|ca|ly|to|fm|tv|rs|js|cc"


def _say_url(url: str) -> str:
    """`https://docs.example.com/guide?q=1` -> docs dot example dot com slash guide."""
    m = re.match(r"(?:[a-z]+://)?(?:[^@/]+@)?([^/?#:]*)(?::(\d+))?([^?#]*)", url)
    assert m is not None
    host, port, path = m.group(1), m.group(2), m.group(3).strip("/")
    out = [" dot ".join(_say_host_part(p) for p in host.split(".") if p)]
    if port:
        out.append("colon " + port)
    if path:
        out.append("slash " + _say_path(path))
    return " ".join(x for x in out if x)


def _say_host_part(p: str) -> str:
    if p.lower() == "www":
        return "W W W"
    if p.lower() in ("io", "ai", "sh", "gg", "rs", "js", "cc", "tv", "fm", "ly", "us", "uk", "de", "ca"):
        return spell(p.upper())
    return _say_identifier(p)


def speak_code(code: str, lexicon: dict[str, str] | None = None) -> str:
    """Read a short code span aloud: words for identifiers, names for symbols."""
    s = code.strip()
    if not s:
        return ""
    if lexicon and (hit := _user_word(s, lexicon)) is not None:
        return hit
    if (hit := _listed(s)) is not None:
        return hit
    toks = [(m.lastgroup or "", m.group()) for m in _CODE_TOKEN.finditer(s)]
    sig = [k for k, (kind, _) in enumerate(toks) if kind != "space"]  # significant token indices
    out: list[str] = []
    skip: set[int] = set()
    for pos, k in enumerate(sig):
        if k in skip:
            continue
        kind, t = toks[k]
        prev = toks[sig[pos - 1]] if pos else None
        nxt = toks[sig[pos + 1]] if pos + 1 < len(sig) else None
        spaced_before = k > 0 and toks[k - 1][0] == "space"
        spaced_after = k + 1 < len(toks) and toks[k + 1][0] == "space"
        prev_is_value = prev is not None and (prev[0] in ("word", "num", "ver", "str", "hex") or prev[1] in ")]}")
        if kind == "url":
            out.append(_say_url(t))
        elif kind == "path":
            if t == "/" and spaced_before and spaced_after:
                out.append("divided by")
            else:
                out.append(_say_path(t))
        elif kind == "file":
            out.append(_say_file(t))
        elif kind == "flag":
            out.append(_say_flag(t))
        elif kind == "hex":
            out.append(_say_hex(t))
        elif kind == "ver":
            out.append(_say_version(t))
        elif kind == "num":
            out.append(_say_number(t))
        elif kind == "str":
            inner = t[1:-1]
            out.append(speak_code(inner, lexicon) if inner.strip() else "empty string")
        elif kind == "word":
            out.append(_say_identifier(t, lexicon))
        elif t in _OPEN:
            close = _OPEN[t]
            if nxt is not None and nxt[1] == close:  # foo(), [], {}
                skip.add(sig[pos + 1])
                if not prev_is_value:
                    out.append({"(": "", "[": "empty list", "{": "empty braces"}[t])
            elif prev_is_value and not spaced_before and t in "([":
                out.append("of")  # f(x), list[int]
        elif t in ")]}":
            continue
        elif t == "<" and prev is not None and prev[0] == "word" and not spaced_before and (end := _generic_close(toks, k)):
            out.append("of")  # Vec<T>
            skip.add(end)
        elif t in ("*", "**") and not prev_is_value:
            out.append("star" if t == "*" else "star star")  # *args, **kwargs
        elif t == "&" and not prev_is_value:
            out.append("ref")  # &str
        elif t == "!" and prev_is_value and not spaced_before:
            out.append("bang")  # println!
        elif t == "-" and not prev_is_value:
            out.append("minus")
        elif t == "^" and not spaced_before and nxt is not None and nxt[1] in ("2", "3"):
            out.append("squared" if nxt[1] == "2" else "cubed")
            skip.add(sig[pos + 1])
        elif t == "|" and nxt is not None and (nxt[1][:1].isupper() or nxt[1] in ("null", "undefined")):
            out.append("or")  # str | None
        elif t in (",", ";", "'", '"', "`"):
            if t == "," and out:
                out[-1] += ","
        else:
            out.append(_OPS.get(t, t))
    return re.sub(r"\s+", " ", " ".join(w for w in out if w)).strip(" ,")


def _generic_close(toks: list[tuple[str, str]], k: int) -> int:
    """Index of the `>` closing a generic `<` at k, or 0 when this `<` is a comparison."""
    depth = 0
    for i in range(k, len(toks)):
        kind, t = toks[i]
        if t == "<":
            depth += 1
        elif t == ">":
            depth -= 1
            if depth == 0:
                return i
        elif kind == "space" or kind == "word" or t in (",", "::", "&", "'", "(", ")", "[", "]"):
            continue
        else:
            return 0
    return 0

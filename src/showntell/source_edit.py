"""Pure Markdown source surgery for revising, inserting, moving, and removing slides."""

from __future__ import annotations

import itertools
import re

from .format import FOOTNOTE_DEF_RE, Parser
from .model import Slide

HEADING_LINE = re.compile(r"^ {0,3}#{1,6}\s")


def heading_for(s: Slide) -> str:
    """A heading line that builds slide `s` again: its title, id, classes and attributes."""
    attrs = [f"#{s.id}"] + [f".{c}" for c in s.classes if c != "chapter" or s.kind == "chapter"]
    attrs += [f'{k}="{v}"' for k, v in s.attrs.items() if isinstance(v, str)]
    return f"## {s.title} {{{' '.join(attrs)}}}"


def heading_with_id(line: str, sid: str) -> str:
    """A heading line carrying `{#sid}`: replacing the id it had, or added to its attributes."""
    m = re.search(r"\{([^{}]*)\}\s*$", line)
    if not m:
        return f"{line.rstrip()} {{#{sid}}}"
    attrs = [a for a in m.group(1).split() if not a.startswith("#")]
    return f"{line[: m.start()].rstrip()} {{{' '.join([f'#{sid}', *attrs])}}}"


def note_text(raw: str) -> str:
    """The note text a `file=` source line gives, as the builder writes it."""
    m = re.match(r"file=(\S+)(?:\s+lines=(\S+))?\s*(.*)$", raw, re.S)
    if not m:
        return raw
    where = m.group(1) + (f", lines {m.group(2)}" if m.group(2) else "")
    return f"{m.group(3).strip()} ({where})" if m.group(3).strip() else where


def still_cited(lost: list[str], cited: set[str], *kept: list[str]) -> list[str]:
    """Of the citation source lines in `lost`, those for citations a slide still makes and
    that the `kept` lines do not define again."""
    defined = {m.group(1) for ls in kept for ln in ls if (m := FOOTNOTE_DEF_RE.match(ln))}
    return [ln for ln in lost if (m := FOOTNOTE_DEF_RE.match(ln)) and m.group(1) in cited and m.group(1) not in defined]


def rewrite_source(
    source: str,
    old: Slide,
    text: str,
    slides: list[Slide],
    cited: set[str],
) -> tuple[str, int, int]:
    """Replace `old`'s slice in `source` with `text`, preserving citation source lines still in `cited`.
    Returns `(new_source, start_line, line_delta)`."""
    lines = source.split("\n")
    blocks = Parser().feed(source)
    start = old.line if old.line > 0 else next((x.line for x in blocks if x.kind != "front"), len(lines))
    after = [x.line for x in blocks if x.kind == "heading" and x.line > start]
    after += [sl.line for sl in slides if sl.line > start]
    end = min(after, default=len(lines))  # the next slide or section, or the end
    new = text.rstrip("\n").split("\n")
    new += ["", *still_cited(lines[start - 1 : end - 1], cited, [*lines[: start - 1], *lines[end - 1 :]])]
    if new[-1] != "":
        new.append("")
    lines[start - 1 : end - 1] = new
    delta = len(new) - (end - start)
    return "\n".join(lines), start, delta


def split_pieces(source: str, slides: list[Slide]) -> list[tuple[str | None, list[str]]]:
    """The source cut into pieces, in source order: (slide id, its lines) for each slide, and
    (None, lines) for anything between or around them (front matter, a questions section).
    A slide that spilled from the one before (its second visual) has no heading of its own;
    it gets one here, so its piece stays its own wherever it moves."""
    lines = source.split("\n")
    blocks = Parser().feed(source)
    first = next((x.line for x in blocks if x.kind != "front"), len(lines))
    starts = [(sl.line if sl.line > 0 else first, sl) for sl in slides]
    if any(b[0] <= a[0] for a, b in itertools.pairwise(starts)) or any(not 1 <= a <= len(lines) for a, _ in starts):
        raise ValueError("the saved Markdown no longer lines up with the slides, so slides cannot be moved; start a new walkthrough")
    bounds = sorted({x.line for x in blocks if x.kind == "heading"} | {a for a, _ in starts} | {len(lines)})
    out: list[tuple[str | None, list[str]]] = []
    at = 1
    for k, (a, sl) in enumerate(starts):
        if a > at:
            out.append((None, lines[at - 1 : a - 1]))
        end = next((b for b in bounds if b > a), len(lines) + 1)  # the next slide or section, or the end
        piece = lines[a - 1 : end - 1]
        if k > 0 and not (piece and HEADING_LINE.match(piece[0])):
            piece = [heading_for(sl), "", *piece]
        out.append((sl.id, piece))
        at = end
    out.append((None, lines[at - 1 :]))
    return out


def join_pieces(source: str, pieces: list[tuple[str | None, list[str]]]) -> tuple[str, dict[str, int], int]:
    """Write `pieces` back as one Markdown string, each slide ending in a blank line.
    Returns `(new_source, line_of_slide_id, line_delta)`."""
    before = source.count("\n")
    at, line_of, kept = 1, {}, []
    for sid, ls in pieces:
        if sid is not None:
            line_of[sid] = at
            if ls and ls[-1] != "":
                ls = [*ls, ""]
        kept.append(ls)
        at += len(ls)
    new_source = "\n".join(ln for ls in kept for ln in ls)
    return new_source, line_of, new_source.count("\n") - before

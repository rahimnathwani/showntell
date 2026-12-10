"""Checks on what the agent sent: visual sizes, then each slide once it is finished, then the whole walkthrough."""

from __future__ import annotations

import itertools
import re
from collections.abc import Callable
from typing import Any

from . import kinds
from .format import Cue
from .issues import Issue
from .listening import heard
from .model import Slide, Walkthrough

WORDS_PER_SECOND = 2.7
SCROLL_MAX = 400
# Core kinds that should carry cues; every bundled kind should too.
CUED = ("code", "diff", "diagram", "list", "table")

# Text the voice would read out character by character: URLs, @handles and commit hashes.
SPOKEN_RE = re.compile(
    r"(?P<url>https?://\S+|www\.\S+)|(?P<handle>(?<![\w.])@[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})\b(?![.@]\w))"
    r"|(?P<sha>(?<![\w-])(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}(?![\w-]))"
)
# Visuals made only of words. A few in a row and the walkthrough reads like a document.
PLAIN = ("list", "table", "text")
DENSE = ("code", "diff", "terminal", "table", "math")
NOUNS = {
    "svg": "a drawing",
    "drawio": "a draw.io diagram",
    "reladraw": "a reladraw diagram",
    "math": "a formula",
    "stat": "numbers",
    "chat": "an exchange",
    "image": "an image",
}
LAYOUTS = ("side", "pair", "full")
# Narration is heard once, at speaking speed. Limits from the gallery's 156 paragraphs, each the
# higher of the upper Tukey fence (third quartile + 1.5 x the interquartile range) and the gallery's
# own maximum, so no paragraph there is flagged (docs/spec.md).
LONGEST_SENTENCE = 28  # spoken words in a paragraph's longest sentence: median 15, quartiles 11 and 18, max 27
MEAN_SENTENCE = 22.5  # spoken words a sentence, over two or more: median 11, quartiles 9.5 and 13.3, max 22.5
NUMBERS_PER_100 = 22.0  # paragraphs with a number: median 4.8 per 100 words, quartiles 3.4 and 9.2, max 21.7
NUMBERS_MIN = 4  # and at least this many; 95% of the gallery's paragraphs say two or fewer, the most is five


def _layout(s: Slide) -> str:
    return next((x for x in LAYOUTS if x in s.classes), "")


def _shape(s: Slide) -> tuple[Any, ...]:
    style = s.visual.get("style") if isinstance(s.visual, dict) else None
    return (s.kind, style, (s.pair or {}).get("kind"), _layout(s))


def alike_runs(slides: list[Slide]) -> list[list[Slide]]:
    """Runs of two or more adjacent slides that show the same kind of visual the same way. Title,
    chapter and statement slides break a run; drawings and pictures differ by nature, and a
    `.morph` slide continues the one before on purpose."""
    runs: list[list[Slide]] = []
    run: list[Slide] = []
    for s in slides:
        if s.kind in ("title", "chapter", "text", "svg", "image"):
            run = []
            continue
        if run and _shape(run[-1]) == _shape(s) and "morph" not in s.classes:
            run.append(s)
            if len(run) == 2:
                runs.append(run)
        else:
            run = [s]
    return runs


def look(s: Slide) -> str:
    """A few words for how a slide looks, so an agent reading the outline sees monotony: the
    kind (a list's style, a pair's two kinds), the layout, and whether it has a takeaway or icons."""
    kind = s.visual.get("style", "list") if s.kind == "list" and isinstance(s.visual, dict) else s.kind
    if s.pair:
        kind += "+" + s.pair.get("kind", "")
    parts = [kind]
    lay = _layout(s)
    if lay and lay != "pair":
        parts.append(lay)
    if "morph" in s.classes:
        parts.append("morph")
    if s.shown.strip() and s.kind not in ("title", "chapter", "text"):
        parts.append("takeaway")
    if s.icons:
        parts.append("icons")
    return " ".join(parts)


# Narration that describes a change rather than code as it is.
CHANGE_RE = re.compile(
    r"\b(?:this (?:change|commit|pull request|PR|diff)|the (?:old|previous|new) (?:code|version|behaviou?r)|used to|previously"
    r"|no longer|instead of|before the (?:change|fix|commit)|(?:was|were|got|has been|have been) "
    r"(?:added|removed|renamed|replaced|moved|deleted|changed|dropped|introduced)|now (?:adds|removes|replaces|returns|checks|calls|uses))\b",
    re.I,
)
# A title or opening about a change: a commit, a range, a pull request.
CHANGE_TOPIC_RE = re.compile(
    r"\b(?:commits?|pull request|PR|merge request|diff|what changed|changes? (?:in|to|between|since|from))\b"
    r"|(?<![\w-])(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}(?![\w-])",
    re.I,
)
# A script-style label the voice would read out: "Narration: ...", "Title slide: ...".
LABEL_RE = re.compile(r"^\W*(narration|narrator|voice[- ]?over|speaker notes?|script|transcript|title slide|slide \d+)\W*:", re.I)
# A table cell that is a number, with a sign, currency or unit; bare years do not count.
NUMBER_CELL = re.compile(r"^[~≈<>≤≥+\-−±]?\s*[$€£¥]?\s*\d[\d,_]*(?:\.\d+)?\s*(?:%|×|[A-Za-zµ°/²³]{1,10}(?: [A-Za-z]{1,10})?)?$")
# An entry that starts with a date: 1989, 1990s, March 1989, 1989-03, Q3 2021.
DATED = re.compile(r"^\W*(?:(?:[A-Z][a-z]{2,8}\.?|Q[1-4]) )?(?:1[5-9]|20)\d\d(?:s|-\d\d)?\b")
YEAR = re.compile(r"^(1[5-9]|20)\d\d$")
GENERATED = re.compile(
    r"(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|uv\.lock|poetry\.lock|Cargo\.lock|Gemfile\.lock|go\.sum"
    r"|composer\.lock|Pipfile\.lock|bun\.lockb?)$|\.min\.(js|css)$|(^|/)(dist|build|vendor|node_modules)/|_pb2\.py$|\.generated\."
)


# -- checks on visuals --------------------------------------------------------------


def check_code_size(vis: dict[str, Any], limits: dict[str, Any], *, slide: str | None = None) -> list[Issue]:
    issues: list[Issue] = []
    lines = vis["code"].split("\n")
    width = max((len(ln.expandtabs(4)) for ln in lines), default=0)
    where = vis.get("title") or "a code block"
    if vis.get("scroll"):
        if len(lines) > SCROLL_MAX:
            issues.append(
                Issue(
                    "code_too_tall",
                    f"{where} has {len(lines)} lines; a scrolling block holds up to {SCROLL_MAX}.",
                    "Narrow it with lines=.",
                    slide=slide,
                )
            )
    elif len(lines) > limits["lines"]:
        issues.append(
            Issue(
                "code_too_tall",
                f"{where} shows {len(lines)} lines; this frame reads well up to {limits['lines']}.",
                "Show a narrower range, or add `scroll` to the info string to scroll to each cue.",
                slide=slide,
            )
        )
    if width > limits["width"]:
        issues.append(
            Issue(
                "code_too_wide",
                f"{where} has lines of {width} characters; this frame reads well up to {limits['width']}.",
                "Lines this long wrap, which reads worse than code that fits: show an excerpt without the longest lines, or shorten them in inline code.",
                slide=slide,
            )
        )
    return issues


def check_diff_size(vis: dict[str, Any], limits: dict[str, Any], *, slide: str | None = None) -> list[Issue]:
    issues: list[Issue] = []
    for side in ("old", "new"):
        lines = vis[side]["code"].split("\n")
        if len(lines) > limits["diff_lines"]:
            issues.append(
                Issue(
                    "diff_too_tall",
                    f"The {side} side of a diff shows {len(lines)} lines; diffs read well up to {limits['diff_lines']} per side.",
                    "Show one hunk, or narrow it with lines=.",
                    slide=slide,
                )
            )
            break
    width = max((len(ln.expandtabs(4)) for side in ("old", "new") for ln in vis[side]["code"].split("\n")), default=0)
    if width > limits["diff_width"]:
        issues.append(
            Issue(
                "diff_too_wide",
                f"A diff has lines of {width} characters; diffs read well up to {limits['diff_width']} per side.",
                "Lines this long stack the two sides or wrap, both harder to compare: show a hunk without the longest lines, or shorten them in a pasted diff.",
                slide=slide,
            )
        )
    return issues


# -- slide-level checks -------------------------------------------------------------


def check_finished_slide(
    s: Slide,
    w: Walkthrough,
    limits: dict[str, Any],
    raw_cues: dict[str, list[Cue]] | None = None,
    *,
    seen: set[tuple[str, str | None, str]] | None = None,
    hints_given: set[str] | None = None,
) -> list[Issue]:
    """Checks on a whole slide. It is checked at the end of the call that sent it and again
    when the next heading arrives or at finish; each finding is reported once."""
    issues = _check_slide(
        s,
        w,
        limits,
        raw_cues or {},
        hints_given if hints_given is not None else set(),
    )
    if seen is None:
        return issues
    fresh = [i for i in issues if (i.code, i.slide, i.message) not in seen]
    seen.update((i.code, i.slide, i.message) for i in fresh)
    return fresh


def _check_slide(
    s: Slide,
    w: Walkthrough,
    limits: dict[str, Any],
    raw_cues: dict[str, list[Cue]],
    once: set[str],
) -> list[Issue]:
    issues: list[Issue] = []
    if not s.visual and s.kind not in ("title",):
        for x in s.says:
            for c in raw_cues.get(x.id, []):
                if c.target.strip() not in ("", s.id, "visual", "slide"):
                    issues.append(
                        Issue(
                            "cue_no_visual",
                            f"Slide `{s.id}` has no visual, so the cue [{c.label}](#{c.target}) has nothing to point at.",
                            slide=s.id,
                            line=s.line,
                        )
                    )
    if s.kind == "chapter":
        return issues
    if not any(x.text for x in s.says):
        issues.append(
            Issue(
                "no_narration",
                f"Slide `{s.id}` has no narration.",
                "Every slide needs at least one spoken paragraph.",
                slide=s.id,
                line=s.line,
            )
        )
        return issues
    if (s.kind in CUED or kinds.get(s.kind)) and not any(not c.get("inferred") for x in s.says for c in x.cues):
        issues.append(
            Issue(
                "no_cues",
                f"Slide `{s.id}` has no cues, so the pointer only follows names showntell can match.",
                "Link the words that name each part, as in [the loader](#L18) or [the cache](#cache).",
                slide=s.id,
                line=s.line,
            )
        )
    words = sum(len(x.text.split()) for x in s.says)
    secs = words / WORDS_PER_SECOND
    if s.kind in ("code", "diff") or kinds.line_kind(s.kind):
        n = len(s.visual.get("code", s.visual.get("new", {}).get("code", "")).split("\n"))
        if s.visual.get("scroll"):
            n = min(n, limits["lines"])
        need = 1.5 + 0.35 * n
        if secs < need * 0.6:
            issues.append(
                Issue(
                    "thin_narration",
                    f"Slide `{s.id}` shows {n} lines with about {secs:.0f} s of narration.",
                    "Say more, or show fewer lines.",
                    slide=s.id,
                    line=s.line,
                )
            )
    issues.extend(_check_spoken(s))
    issues.extend(_check_listening(s))
    issues.extend(_check_build_order(s))
    issues.extend(check_fit(s, w, once))
    issues.extend(_check_layout(s, w))
    issues.extend(_check_quiz(s))
    issues.extend(_check_camera(s, w, once))
    if s.kind == "code" and s.visual.get("trace") and not any(c.get("kind") == "trace" for x in s.says for c in x.cues):
        n = len(s.visual["trace"])
        issues.append(
            Issue(
                "trace_unused",
                f"Slide `{s.id}` has a trace of {n} moments, but no cue moves its panel, so the variables never show.",
                'Step through it in the narration: [t starts at zero](#trace-1), [then becomes 8](#trace-5 "t = 8").',
                slide=s.id,
                line=s.line,
            )
        )
    shown = " ".join([s.shown] + [it.get("body", "") for it in s.visual.get("items", [])])
    spoken = " " + " ".join(re.findall(r"[\w'-]+", " ".join(x.text for x in s.says).lower())) + " "
    for chunk in _phrases(shown, 7):
        if f" {chunk} " in spoken:
            issues.append(
                Issue(
                    "reads_screen",
                    f'Slide `{s.id}`: the narration reads the on-screen text aloud ("{chunk[:40]}...").',
                    "Say what the screen does not.",
                    slide=s.id,
                    line=s.line,
                )
            )
            break
    return issues


def _check_camera(s: Slide, w: Walkthrough, once: set[str]) -> list[Issue]:
    """A drawing or screenshot whose narration names several of its parts with the whole picture
    on screen, which close-ups would show larger; and a chain whose last part, the one the slide
    builds to, could stay hidden until it is named. Each is suggested once per walkthrough."""
    issues: list[Issue] = []
    cues = [c for x in s.says for c in x.cues if not c.get("inferred")]
    styles = [set((c.get("style") or "").split()) for c in cues]
    words = sum(len(x.text.split()) for x in s.says)
    # {.decode} scrambles a label the player can find: a drawing part, a diagram node, an item or a row.
    can = {"svg": ("item", "text"), "diagram": ("node", "text"), "list": ("item",), "table": ("row", "cell")}.get(s.kind, ())
    for c, st in zip(cues, styles, strict=True):
        if "decode" in st and c.get("kind") not in can:
            issues.append(
                Issue(
                    "cue_wrong_kind",
                    f"[{c.get('label')}](#{c.get('target')}){{.decode}} on slide `{s.id}` has no label the player can scramble, so it does nothing.",
                    "Put `{.decode}` on a cue at a drawing part, a diagram node, a list item, a table row or a cell.",
                    slide=s.id,
                    line=s.line,
                )
            )
    if "zoom_unused" not in once and s.kind in ("svg", "drawio", "reladraw", "image") and not any("zoom" in st for st in styles):
        parts = list(dict.fromkeys(c.get("target") for c in cues if c.get("target") and c.get("kind") in ("item", "region")))
        if len(parts) >= 3 and words >= 35:
            once.add("zoom_unused")
            issues.append(
                Issue(
                    "zoom_unused",
                    f"Slide `{s.id}` names {len(parts)} parts of one picture ({', '.join(f'`#{p}`' for p in parts[:4])}) "
                    "while the whole of it stays on screen.",
                    "Shoot it as close-ups: add `{.zoom}` to each part's cue as it is named, then cue `#` to pull back. "
                    "Parts drawn as panels, each with its own heading, fill the frame when zoomed. Apply it to this slide "
                    "with revise_slide, or to the next drawing.",
                    slide=s.id,
                    line=s.line,
                )
            )
    # Lists are left out: their items are parallel parts, and the last card is no answer.
    decoded = any("decode" in (c.get("style") or "") for t in w.slides for x in t.says for c in x.cues)
    if "decode_unused" not in once and not decoded and s.kind in ("diagram", "svg", "drawio", "reladraw", "table"):
        rank = _source_rank(s)
        seq = [(r, c) for c in cues if (r := rank(c)) is not None]
        ids = {c.get("id") for _, c in seq}
        last = seq[-1][1] if seq else None
        if (
            last is not None
            and len(ids) >= 3
            and all(b >= a for (a, _), (b, _) in itertools.pairwise(seq))
            and sum(1 for _, c in seq if c.get("id") == last.get("id")) == 1
            and (
                s.kind in ("diagram", "table")
                or any(it.get("id") == last.get("id") and it.get("label") for it in s.visual.get("items", []))
            )
        ):
            once.add("decode_unused")
            issues.append(
                Issue(
                    "decode_unused",
                    f"Slide `{s.id}` walks through its parts in order and ends on `#{last.get('target')}`.",
                    "If that last part is the answer the slide builds to, add `{.decode}` to its cue: its label stays "
                    "scrambled until the narration reaches it, then resolves as the word is heard. Apply it to this slide "
                    "with revise_slide, or to the next slide that builds to an answer.",
                    slide=s.id,
                    line=s.line,
                )
            )
    return issues


def _check_quiz(s: Slide) -> list[Issue]:
    """A quiz: two to four choices, one right, and the answer pointed at after the question,
    so the viewer gets a moment to think before it shows."""
    if s.kind != "list" or s.visual.get("style") != "quiz":
        return []
    issues: list[Issue] = []
    items = s.visual.get("items", [])
    right = {it["id"] for it in items if it.get("check")}
    if not 2 <= len(items) <= 4 or len(right) != 1:
        issues.append(
            Issue(
                "quiz_shape",
                f"Slide `{s.id}`: the quiz has {len(items)} choices with {len(right)} marked right.",
                "Give two to four choices as `- [ ]` items and mark exactly one, the right answer, `- [x]`.",
                slide=s.id,
                line=s.line,
            )
        )
    if not right:
        return issues
    spoken = [k for k, x in enumerate(s.says) if x.text]
    first = next(
        (
            k
            for k, x in enumerate(s.says)
            if any(c.get("kind") == "item" and not c.get("inferred") and c.get("id") in right for c in x.cues)
        ),
        None,
    )
    if first is None or (spoken and first == spoken[0]):
        letter, rid = next((chr(65 + i), it["id"]) for i, it in enumerate(items) if it["id"] in right)
        issues.append(
            Issue(
                "quiz_reveal",
                f"Slide `{s.id}`: "
                + (
                    "the narration never points at the right answer, so it shows only as the slide ends."
                    if first is None
                    else "the right answer is pointed at in the first paragraph, while the question is still being asked."
                ),
                f"Ask in the first paragraph, give thinking time with a `{{pause=3}}` paragraph, then point at the answer with a link, [{letter}](#{rid}), and say why it is right; naming it aloud without a link does not show it.",
                slide=s.id,
                line=s.line,
            )
        )
    return issues


def _check_spoken(s: Slide) -> list[Issue]:
    for x in s.says:
        text = x.text
        for a, b in x.code:  # backticked code is spoken as code on purpose
            text = text[:a] + " " * (b - a) + text[b:]
        m = SPOKEN_RE.search(text)
        if m:
            what = "a URL" if m.group("url") else "a handle" if m.group("handle") else "a commit hash"
            return [
                Issue(
                    "spoken_handle",
                    f'Slide `{s.id}`: the narration reads {what} aloud ("{m.group(0)[:40]}").',
                    "Say the person's name or what the link is, and show the raw text on screen if it matters.",
                    slide=s.id,
                    line=s.line,
                )
            ]
    return []


def _check_listening(s: Slide) -> list[Issue]:
    """Narration that is hard to follow by ear: a very long sentence, long sentences throughout,
    or many numbers close together. One finding a slide, for the first paragraph past a limit;
    the fix steers the slides still to come, since this one may already be playing."""
    for k, x in enumerate((x for x in s.says if x.text), 1):
        h = heard(x.text, x.code)
        where = f'Slide `{s.id}`, paragraph {k} ("{" ".join(x.text.split()[:5])}...")'
        if h.longest > LONGEST_SENTENCE or (h.sentences >= 2 and h.mean > MEAN_SENTENCE):
            what = (
                f"has a sentence of {h.longest} spoken words" if h.longest > LONGEST_SENTENCE else f"averages {h.mean:.0f} words a sentence"
            )
            return [
                Issue(
                    "long_sentences",
                    f"{where} {what}; heard once, its start is gone before its end arrives.",
                    "In the slides you write next, keep sentences under about 20 words, one idea each.",
                    slide=s.id,
                    line=s.line,
                )
            ]
        if h.numbers >= NUMBERS_MIN and h.per_100 > NUMBERS_PER_100:
            return [
                Issue(
                    "dense_numbers",
                    f"{where} says {h.numbers} numbers in {h.words} words, more than a listener can hold.",
                    "In the slides you write next, say the one or two numbers that matter and show the rest: a stat, a chart or a table.",
                    slide=s.id,
                    line=s.line,
                )
            ]
    return []


def check_fit(s: Slide, w: Walkthrough, once: set[str]) -> list[Issue]:
    """Whether the visual suits what the slide says: labels the voice would read, a change
    shown as plain code, a table of numbers, stats that do not change."""
    issues: list[Issue] = []
    for x in s.says:
        m = LABEL_RE.match(x.text)
        if m:
            issues.append(
                Issue(
                    "narration_label",
                    f'Slide `{s.id}`: a paragraph starts with "{m.group(0).strip()}", which the voice reads aloud.',
                    "Remove the label: every paragraph of prose under a heading is spoken, and nothing else is.",
                    slide=s.id,
                    line=s.line,
                )
            )
            break
    if s.kind == "code" and len(s.visual.get("steps", [])) < 2 and "change_as_code" not in once:
        said = " ".join(x.text for x in s.says)
        topic = _change_topic(w) and s.visual.get("file") and not any(x.kind == "diff" for x in w.slides)
        if topic or len(CHANGE_RE.findall(said)) >= 2:
            once.add("change_as_code")
            what = "is about a change" if topic else "talks about a change"
            issues.append(
                Issue(
                    "change_as_code",
                    f"Slide `{s.id}` {what} but shows only one version of the code.",
                    "Show the change itself, removed and added lines side by side: `diff file=... rev=...`, "
                    "old/new blocks, or back-to-back `step` versions.",
                    slide=s.id,
                    line=s.line,
                )
            )
    dated: list[Any] = []
    total = 0
    if s.kind == "list" and s.visual.get("style") != "timeline":
        items = s.visual.get("items", [])
        dated = [it for it in items if DATED.match(_plain_cell(it.get("title") or it.get("body", "")))]
        total = len(items)
    elif s.kind == "table":
        rows = s.visual.get("rows", [])
        dated = [r for r in rows if r and DATED.match(_plain_cell(r[0]))]
        total = len(rows)
    if len(dated) >= 3 and len(dated) * 3 >= total * 2:
        issues.append(
            Issue(
                "list_dates",
                f"Slide `{s.id}` lists {len(dated)} dated events as a {s.kind}.",
                "Show them on a timeline: a list with `.timeline` on the heading, each item `- **1989**: what happened`; cue `#1989`.",
                slide=s.id,
                line=s.line,
            )
        )
    if s.kind == "table":
        cells = [_plain_cell(c) for row in s.visual.get("rows", []) for c in row[1:]]
        nums = [c for c in cells if NUMBER_CELL.match(c) and not YEAR.match(c)]
        if len(s.visual.get("rows", [])) >= 3 and len(nums) >= 3 and len(nums) * 3 >= len(cells) * 2:
            issues.append(
                Issue(
                    "table_numbers",
                    f"Slide `{s.id}`: the table is mostly numbers ({len(nums)} of {len(cells)} cells).",
                    "A chart shows how they compare at a glance (`chart bar` or `hbar`); keep the table only when the exact values matter.",
                    slide=s.id,
                    line=s.line,
                )
            )
    if s.kind == "stat":
        items = s.visual.get("items", [])
        same = [it["label"] for it in items if "before" in it and it["before"] == it["after"]]
        if same:
            issues.append(
                Issue(
                    "stat_no_change",
                    f"Slide `{s.id}`: {', '.join(same[:3])} goes from a value to the same value, so there is no change to show.",
                    "Write `label: value` for a number that does not change, or show a different number.",
                    slide=s.id,
                    line=s.line,
                )
            )
        elif len(items) >= 2 and all(it.get("before") == 0 for it in items):
            issues.append(
                Issue(
                    "stat_no_change",
                    f"Slide `{s.id}`: every number starts from 0, so `before -> after` adds nothing.",
                    "Write `label: value`; a number counts up from zero on its own when cued. Keep `before -> after` for a real change.",
                    slide=s.id,
                    line=s.line,
                )
            )
    return issues


def _check_layout(s: Slide, w: Walkthrough) -> list[Issue]:
    """Layout classes on the heading that have nothing to lay out."""
    problems: list[tuple[str, str]] = []
    if "side" in s.classes and not s.shown.strip():
        problems.append(
            (
                "`.side` puts takeaways beside the visual, but the slide has no `>` lines",
                "Add one to three short `>` lines, or drop `.side`.",
            )
        )
    if "pair" in s.classes and s.visual and not s.pair:
        problems.append(
            ("`.pair` shows two visuals side by side, but the slide has one", "Add the second visual under the first, or drop `.pair`.")
        )
    if "pair" in s.classes and "build" in s.classes:
        problems.append(
            ("`.build` does not reveal a pair in steps; both visuals show whole", "Drop `.build`, or split the pair into two slides.")
        )
    if "morph" in s.classes:
        i = w.slides.index(s) if s in w.slides else 0
        prev = w.slides[i - 1] if i > 0 else None
        if s.kind != "svg" or not prev or prev.kind != "svg":
            problems.append(
                (
                    "`.morph` glides from the previous slide's drawing, so both slides need an ```svg drawing",
                    "Drop `.morph`, or draw both slides.",
                )
            )
    return [Issue("layout_unused", f"Slide `{s.id}`: {message}.", fix, slide=s.id, line=s.line) for message, fix in problems]


def _change_topic(w: Walkthrough) -> bool:
    """Whether the title or the opening narration names a commit, a range or a pull request."""
    opening = " ".join(x.text for x in w.slides[0].says) if w.slides else ""
    return bool(CHANGE_TOPIC_RE.search(f"{w.title} {opening}"))


def _check_build_order(s: Slide) -> list[Issue]:
    if "build" not in s.classes or not s.visual:
        return []
    cues = [c for x in s.says if x.text for c in x.cues if not c.get("inferred")]
    if cues_bunched(s):
        return [
            Issue(
                "build_cues_bunched",
                f"Slide `{s.id}` reveals in steps, but every cue is in its first paragraph, "
                "so the parts appear at once while the rest of the narration has nothing to show.",
                "Spread the cues so each part appears as the narration reaches it.",
                slide=s.id,
                line=s.line,
            )
        ]
    rank = _source_rank(s)
    seq = [r for c in cues if (r := rank(c)) is not None]
    if any(b < a for a, b in itertools.pairwise(seq)):
        return [
            Issue(
                "build_cue_order",
                f"Slide `{s.id}` reveals in steps, but its cues jump back and forth, so later parts appear together with earlier ones.",
                "Write the visual in the order you talk about it, and cue it in that order.",
                slide=s.id,
                line=s.line,
            )
        ]
    return []


def check_runs(
    w: Walkthrough,
    *,
    seen: set[tuple[str, str]] | None = None,
    hints_given: set[str] | None = None,
) -> list[Issue]:
    """Runs of alike slides: code with nothing showing it run, or words with no picture. Checked
    as slides arrive and at finish; each run is reported once, when it first reaches its length."""
    issues: list[Issue] = []
    seen_runs = seen if seen is not None else set()
    for code, members, need in (("code_run", ("code", "diff"), 4), ("plain_run", PLAIN, 3)):
        run: list[str] = []
        for s in [*w.slides, None]:
            if s is not None and s.kind in members:
                run.append(s.id)
                continue
            if len(run) >= need and (code, run[0]) not in seen_runs:
                seen_runs.add((code, run[0]))
                if code == "code_run":
                    issues.append(
                        Issue(
                            code,
                            f"{len(run)} code slides in a row ({', '.join(run[:5])}) with nothing showing what the code does when it runs.",
                            "Add a diagram of the flow or the states it moves through between them.",
                            slide=run[-1],
                        )
                    )
                else:
                    issues.append(
                        Issue(
                            code,
                            f"{len(run)} slides in a row ({', '.join(run[:5])}) are only words: lists, tables or text.",
                            "Show one as a picture of the idea: a diagram for steps, causes or parts that connect, "
                            "a chart or stat for numbers, a drawing for something physical or spatial.",
                            slide=run[-1],
                        )
                    )
            run = []

    issues.extend(_check_looks(w, hints_given if hints_given is not None else set()))
    return issues


def _check_looks(w: Walkthrough, once: set[str]) -> list[Issue]:
    """Slides that look alike back to back, and dense visuals with nothing saying what to take
    from them. Each is reported once per walkthrough, as it first happens."""
    issues: list[Issue] = []
    body = [s for s in w.slides if s.kind not in ("title", "chapter", "text")]
    runs = alike_runs(w.slides)
    if "same_look" not in once and runs:
        a, b = runs[0][:2]
        once.add("same_look")
        issues.append(
            Issue(
                "same_look",
                f"Slides `{a.id}` and `{b.id}` look the same: both show {NOUNS.get(a.kind, f'a {a.kind}')} the same way.",
                "Vary the next ones: `.side` with `>` takeaways, `.pair` with a diagram beside the code, "
                "`.full` for a big picture, or a different visual. Alike slides in a row slide across like pages, "
                "so keep the same look only for a sequence the viewer should read as one.",
                slide=b.id,
            )
        )
    if "no_takeaway" not in once:
        bare = [s.id for s in body if s.kind in DENSE and not s.shown.strip()]
        if len(bare) >= 2:
            once.add("no_takeaway")
            issues.append(
                Issue(
                    "no_takeaway",
                    f"Slides {', '.join(f'`{x}`' for x in bare[:4])} show code, tables or formulas with no line saying what to take from them.",
                    "Add a `>` line under the heading: the point in a few words, shown while the narration explains it. "
                    "With `.side`, one to three `>` lines sit beside the visual as takeaways.",
                    slide=bare[1],
                )
            )
    return issues


def check_all(
    w: Walkthrough,
    limits: dict[str, Any],
    raw_cues: dict[str, list[Cue]] | None = None,
    *,
    slide_findings: set[tuple[str, str | None, str]] | None = None,
    runs_seen: set[tuple[str, str]] | None = None,
    hints_given: set[str] | None = None,
) -> list[Issue]:
    once = hints_given if hints_given is not None else set()
    issues: list[Issue] = []
    if w.slides:
        issues.extend(check_finished_slide(w.slides[-1], w, limits, raw_cues, seen=slide_findings, hints_given=once))
    issues.extend(check_runs(w, seen=runs_seen, hints_given=once))
    if w.slides:
        first = w.slides[0]
        names = [x.text[a:b] for x in first.says for a, b in x.code]
        if names:
            issues.append(
                Issue(
                    "opening_code_names",
                    f"The opening names code ({', '.join(f'`{n}`' for n in names[:3])}) before the viewer knows what it is for.",
                    "Open with what the change or system does for the viewer; bring the names in on later slides.",
                    slide=first.id,
                    line=first.line,
                )
            )
    openings: dict[str, list[str]] = {}
    for s in w.slides:
        first_txt = next((x.text for x in s.says if x.text), "")
        words = re.findall(r"[a-z']+", first_txt.lower())[:2]
        if len(words) == 2:
            openings.setdefault(" ".join(words), []).append(s.id)
    for phrase, ids in openings.items():
        if len(ids) >= 3:
            issues.append(
                Issue(
                    "same_openings", f'{len(ids)} slides open with "{phrase}" ({", ".join(ids[:4])}).', "Vary the openings.", slide=ids[-1]
                )
            )
    issues.extend(_check_notes(w))
    return issues


def _check_notes(w: Walkthrough) -> list[Issue]:
    """Every `[^id]` has a `[^id]: source` line, and every source is cited somewhere."""
    issues: list[Issue] = []
    cited: dict[str, str] = {}
    for s in w.slides:
        for x in s.says:
            for n in x.notes:
                cited.setdefault(n, s.id)
    for n, sid in cited.items():
        if n not in w.notes:
            issues.append(
                Issue(
                    "note_missing",
                    f"[^{n}] on slide `{sid}` has no source line, so the transcript lists nothing for it.",
                    f"Add `[^{n}]: the source` on a line of its own, with revise_slide.",
                    slide=sid,
                )
            )
    unused = [n for n in w.notes if n not in cited]
    if unused:
        issues.append(
            Issue(
                "note_unused",
                f"Source {', '.join(f'[^{n}]' for n in unused[:6])} is never cited in the narration, so it is listed apart from what it backs.",
                "Cite it with `[^id]` after the words it backs, or revise the slide whose Markdown holds its source line without that line.",
            )
        )
    return issues


# -- helpers ------------------------------------------------------------------------------


def generated(name: str) -> bool:
    """Whether a path is a lockfile or generated file, rarely the point of a diff."""
    return bool(GENERATED.search(name))


def cues_bunched(s: Slide) -> bool:
    """A step-reveal slide with every cue in its first paragraph (`build_cues_bunched`)."""
    if "build" not in s.classes or not s.visual:
        return False
    paras = [[c for c in x.cues if not c.get("inferred")] for x in s.says if x.text]
    return len(paras) >= 2 and sum(map(len, paras)) >= 3 and all(not p for p in paras[1:])


def _source_rank(s: Slide) -> Callable[[dict[str, Any]], int | None]:
    """Position in the visual of what a cue points at, for checking step-reveal order."""
    v = s.visual
    if s.kind == "list":
        ids = [it["id"] for it in v.get("items", [])]
        return lambda c: ids.index(c["id"]) if c.get("kind") == "item" and c.get("id") in ids else None
    if s.kind == "table":
        ids = v.get("ids", [])
        return lambda c: ids.index(c["id"]) if c.get("kind") in ("row", "cell") and c.get("id") in ids else None
    if kinds.part_kind(s.kind):
        ids, outer = v.get("ids", []), v.get("part_of", {})
        return lambda c: (
            ids.index(outer.get(c["id"], c["id"])) if c.get("kind") == "item" and outer.get(c.get("id"), c.get("id")) in ids else None
        )
    if s.kind == "diagram":
        order = v.get("order", [])
        return lambda c: order.index(c["id"]) if c.get("kind") == "node" and c.get("id") in order else None
    if s.kind == "code" or kinds.line_kind(s.kind):
        return lambda c: c.get("l0") if c.get("kind") == "lines" else None
    return lambda c: None


def _plain_cell(cell: str) -> str:
    return re.sub(r"[*_`]", "", cell).strip()


def _phrases(text: str, n: int) -> list[str]:
    words = re.findall(r"[\w'-]+", text.lower())
    return [" ".join(words[i : i + n]) for i in range(0, max(0, len(words) - n + 1), 3)]

"""Turn parsed blocks into slides: visuals, code from disk, diffs, cues and checks.

The builder appends to a walkthrough as blocks arrive. Every problem it finds becomes a
plain-language issue returned to the agent on its next call. Cue resolution lives in cues.py,
the checks in checks.py, and the bundled kinds (charts, trees, …) in the kinds package.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

from . import checks, cues, expr, icons, kinds, sources
from .format import Block, Cue, Parser, inline_plain, parse_item, parse_narration, parse_table
from .issues import Issue
from .kinds.base import catalogue_entry, catalogue_format
from .mermaid import asks_elk, diagram_type, parse_mermaid
from .model import FRAMES, MAX_DESCRIPTION, Say, Slide, Walkthrough
from .policy import LOCAL, Policy
from .speech.base import contrast_voice, resolve_voice
from .themes import THEMES
from .trace import parse_trace

# Comfortable sizes, measured on the player at each frame (scripts/measure_limits.py).
# "drawing" is a viewBox the shape of the slide body, so a drawing made to it fills the slide.
LIMITS = {
    "landscape": {"lines": 18, "width": 90, "diff_lines": 18, "diff_width": 46, "nodes": 12, "drawing": "0 0 1150 560"},
    "square": {"lines": 26, "width": 68, "diff_lines": 22, "diff_width": 32, "nodes": 10, "drawing": "0 0 860 800"},
    "portrait": {"lines": 34, "width": 48, "diff_lines": 18, "diff_width": 52, "nodes": 8, "drawing": "0 0 640 1080"},
}
IMAGE_FRAMES = ("browser", "window", "phone")
SPEED_RANGE = (0.8, 1.3)
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".avif"}


NOTE_LINES = 30  # lines of a cited file the transcript shows
NOTE_WIDTH = 200  # characters of each


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:40].strip("-") or "slide"


def _kind_recovery(kind: str) -> str:
    """A concise valid-syntax snippet and progressive-disclosure pointer for DSL errors."""
    entry = catalogue_entry(kind)
    ex = ""
    if entry and entry.get("example"):
        lines = [ln for ln in entry["example"].splitlines() if ln.strip() and not ln.strip().startswith("It ")]
        ex = "\n".join(lines[:4])
    hint = f"Example:\n{ex}" if ex else ""
    return f"{hint} Call slide_kind_help(['{kind}']) for full syntax.".strip()


class Builder:
    def __init__(self, w: Walkthrough, assets_dir: Path, policy: Policy = LOCAL) -> None:
        self.w = w
        self.assets_dir = assets_dir
        self.policy = policy  # whether blocks may read this machine's files, and what to say when not
        self.parser = Parser()
        self.questions_mode = False
        self.pending_old: tuple[Block, sources.Excerpt] | None = None
        self.issues: list[Issue] = []
        self.new_says: list[tuple[Slide, Say]] = []
        self.changed: set[str] = set()
        self.visual_line = 0  # where the visual being added starts, for a slide it spills onto
        self.into_pair = False  # the visual being added is the second one on a `.pair` slide
        self._raw_cues: dict[str, list[Cue]] = {}
        self._slide_findings: set[tuple[str, str | None, str]] = set()
        self._runs_seen: set[tuple[str, str]] = set()
        self._hints_given: set[str] = set()

    @property
    def root(self) -> Path | None:
        return Path(self.w.root) if self.w.root else None

    @property
    def limits(self) -> dict:
        return LIMITS.get(self.w.frame, LIMITS["landscape"])

    def _no_disk(self, b: Block, what: str) -> bool:
        """Refuse a block that would read disk or git where the policy keeps files out of reach; True if refused."""
        if self.policy.files:
            return False
        say = self.policy.say
        self._issue(
            "source_error",
            say("no_disk_block", "Line {line}: {what} cannot be read on this server.", line=b.line, what=what),
            say("no_disk_fix", ""),
            line=b.line,
        )
        return True

    def _issue(self, code: str, message: str, fix: str = "", *, slide: str | None = None, line: int | None = None) -> None:
        if slide is None and self.w.slides:
            slide = self.w.slides[-1].id
        self.issues.append(Issue(code, message, fix, slide=slide, line=line or None))

    def _check_code(self, vis: dict[str, Any]) -> None:
        slide = self.w.slides[-1].id if self.w.slides else None
        self.issues.extend(checks.check_code_size(vis, self.limits, slide=slide))

    def _check_diff(self, vis: dict[str, Any]) -> None:
        slide = self.w.slides[-1].id if self.w.slides else None
        self.issues.extend(checks.check_diff_size(vis, self.limits, slide=slide))

    def _check_finished_slide(self, s: Slide) -> None:
        self.issues.extend(
            checks.check_finished_slide(
                s,
                self.w,
                self.limits,
                self._raw_cues,
                seen=self._slide_findings,
                hints_given=self._hints_given,
            )
        )

    def check_runs(self) -> None:
        self.issues.extend(checks.check_runs(self.w, seen=self._runs_seen, hints_given=self._hints_given))

    def check_all(self) -> None:
        self.issues.extend(
            checks.check_all(
                self.w,
                self.limits,
                self._raw_cues,
                slide_findings=self._slide_findings,
                runs_seen=self._runs_seen,
                hints_given=self._hints_given,
            )
        )

    def _resolve_cues(self, s: Slide, say: Say, reresolve: bool = False) -> None:
        raw, found = cues.resolve_cues(s, say, self._raw_cues.get(say.id), reresolve=reresolve)
        self._raw_cues[say.id] = raw
        self.issues.extend(found)

    # -- appending ----------------------------------------------------------------------

    def add(self, markdown: str, check_last: bool = True) -> None:
        # One budget for every expression in this call, so many small blocks cannot add up.
        token = expr.start_call()
        try:
            self._add(markdown, check_last)
        finally:
            expr.end_call(token)

    def _add(self, markdown: str, check_last: bool) -> None:
        for block in self.parser.feed(markdown):
            self._apply(block)
        if self.parser.pending.strip():
            first = self.parser.pending.strip().split("\n", 1)[0][:40]
            self._issue(
                "block_open",
                f"`{first}` is still open at the end of this call; your next add_slides call completes it.",
                "Close every code block within one call.",
            )
        elif check_last and self.w.slides and not self.pending_old:
            # Slides arrive whole, so the last one is done: check it now, not a call later when
            # the next heading arrives. Checking it again then reports only what is new.
            self._check_finished_slide(self.w.slides[-1])
            self.check_runs()

    def _current(self) -> Slide:
        if not self.w.slides:
            self._new_slide(Block("heading", 0, self.w.title, attrs={"classes": []}), implicit=True)
        return self.w.slides[-1]

    def _new_slide(self, b: Block, implicit: bool = False) -> Slide:
        if self.w.slides and not implicit:
            self._check_finished_slide(self.w.slides[-1])
        attrs = dict(b.attrs)
        classes = attrs.pop("classes", [])
        sid = attrs.pop("id", "") or slugify(b.text)
        sid = self._unique_id(sid)
        icon = attrs.pop("icon", "")
        if "voice" in attrs:
            raw_voice = str(attrs.pop("voice") or "").strip()
            if raw_voice.lower() == "contrast":
                attrs["voice"] = contrast_voice(self.w.voice)
            elif raw_voice:
                try:
                    attrs["voice"] = resolve_voice(raw_voice)
                except ValueError as e:
                    self._issue("slide_option", f"Line {b.line}: slide `{sid}` voice: {e}", slide=sid, line=b.line)
        if "speed" in attrs:
            raw_speed = str(attrs.pop("speed") or "").strip()
            if raw_speed:
                try:
                    sp = max(SPEED_RANGE[0], min(SPEED_RANGE[1], float(raw_speed)))
                    attrs["speed"] = f"{sp:g}"
                except ValueError:
                    self._issue(
                        "slide_option", f"Line {b.line}: slide `{sid}` speed `{raw_speed}` is not a number.", slide=sid, line=b.line
                    )
        s = Slide(id=sid, title=inline_plain(b.text), classes=classes, attrs=attrs, line=b.line, rev=self.w.retired.get(sid, 0) + 1)
        s.kind = "title" if not self.w.slides else "text"
        if "chapter" in classes and self.w.slides:
            s.kind = "chapter"
            s.visual = {"n": 1 + sum(1 for x in self.w.slides if x.kind == "chapter")}
        self.w.slides.append(s)
        if icon and self._use_icon(s, icon, b.line):
            s.icon = icon
        self.changed.add(s.id)
        return s

    def _use_icon(self, s: Slide, name: str, line: int) -> bool:
        """Copy a named icon into the slide; an unknown name is reported with names close to it."""
        svg = icons.get(name)
        if svg is None:
            close = icons.suggest(name)
            self._issue(
                "icon_unknown",
                f"Line {line}: there is no icon `{name}`" + (f"; close: {', '.join(close)}." if close else "."),
                "Use a Lucide icon name, such as database, server, cloud, lock, zap, clock or users.",
                line=line,
            )
            return False
        s.icons[name] = svg
        return True

    def _known_icon(self, name: str, line: int) -> bool:
        if icons.get(name) is not None:
            return True
        close = icons.suggest(name)
        self._issue(
            "icon_unknown",
            f"Line {line}: there is no icon `{name}`" + (f"; close: {', '.join(close)}." if close else "."),
            "Use a Lucide icon name, such as database, server, cloud, lock, zap, clock or users.",
            line=line,
        )
        return False

    def _unique_id(self, sid: str) -> str:
        taken = {s.id for s in self.w.slides}
        if sid not in taken:
            return sid
        n = 2
        while f"{sid}-{n}" in taken:
            n += 1
        return f"{sid}-{n}"

    def _apply(self, b: Block) -> None:
        if b.kind == "front":
            a = b.attrs
            if a.get("title"):
                self.w.title = a["title"][:120]
            if a.get("description"):
                self.w.description = " ".join(a["description"].split())[:MAX_DESCRIPTION]
            if a.get("frame"):
                if a["frame"] in FRAMES:
                    self.w.frame = a["frame"]
                else:
                    self._issue(
                        "front_matter",
                        f"Front matter frame `{a['frame']}` is not one of {', '.join(FRAMES)}; kept {self.w.frame}.",
                        line=b.line,
                    )
            if a.get("voice"):
                try:
                    self.w.voice = resolve_voice(a["voice"])
                except ValueError as e:
                    self._issue("front_matter", f"Front matter voice: {e} Kept {self.w.voice}.", line=b.line)
            if a.get("theme"):
                if a["theme"] in THEMES:
                    self.w.theme = a["theme"]
                else:
                    self._issue(
                        "front_matter",
                        f"Front matter theme `{a['theme']}` is not one of {', '.join(THEMES)}; kept {self.w.theme}.",
                        line=b.line,
                    )
            if a.get("speed"):
                try:
                    self.w.speed = max(SPEED_RANGE[0], min(SPEED_RANGE[1], float(a["speed"])))
                except ValueError:
                    self._issue("front_matter", f"Front matter speed `{a['speed']}` is not a number; kept {self.w.speed}.", line=b.line)
            return
        if b.kind == "heading":
            self._flush_old()
            if "questions" in b.attrs.get("classes", []):
                self.questions_mode = True
                return
            self.questions_mode = False
            self._new_slide(b)
            return
        if self.questions_mode:
            if b.kind == "list":
                self.w.questions += [inline_plain(t) for t in b.items if t.strip()]
            elif b.kind == "para":
                self.w.questions.append(inline_plain(b.text))
            return
        if b.kind == "footnote":
            self._note(b)
            return
        if b.kind == "para":
            self._flush_old()
            self._add_say(self._current(), b.text)
            return
        if b.kind == "pause":
            s = self._current()
            say = Say(id=self._say_id(s), pause=min(5.0, b.attrs["seconds"]), status="ready")
            s.says.append(say)
            self.changed.add(s.id)
            return
        if b.kind == "quote":
            s = self._current()
            s.shown = (s.shown + "\n" + b.text).strip() if s.shown else b.text
            for ln in b.text.split("\n"):  # `> :zap: takeaway` leads with an icon
                name, _ = icons.split_leading(ln.strip())
                if name and not self._use_icon(s, name, b.line):
                    s.shown = s.shown.replace(f":{name}:", "", 1)
            self.changed.add(s.id)
            return
        if b.kind == "list" and self._spoken_item(b):
            self._flush_old()
            self._add_say(self._current(), b.items[0])
            return
        self.visual_line = b.line
        self._add_visual(b)

    def _spoken_item(self, b: Block) -> bool:
        """A paragraph that happens to start with `1. ` or `- ` after the slide's visual: as a
        list it would be a second visual, so it is narration."""
        s = self.w.slides[-1] if self.w.slides else None
        return bool(s and s.visual and s.kind != "list" and len(b.items) == 1 and len(b.items[0].split()) >= 4)

    # -- visuals ------------------------------------------------------------------------

    def _slide_for_visual(self, kind: str) -> Slide:
        s = self._current()
        if (
            s.visual
            and "pair" in s.classes
            and not s.pair
            and s.kind not in ("title", "chapter")
            and not (kind == "list" and s.kind == "list")
        ):
            self.into_pair = True  # the second visual of a pair: `_set` puts it beside the first
            return s
        if s.visual and not (kind == "list" and s.kind == "list"):
            self._issue(
                "extra_visual",
                f"Slide `{s.id}` already shows a {s.kind}; the next visual got its own slide.",
                "Give each visual its own heading.",
                slide=s.id,
            )
            # A visual is never a chapter card: the spilled slide keeps every class but `.chapter`.
            spill = [c for c in s.classes if c != "chapter"]
            s = self._new_slide(Block("heading", self.visual_line, s.title, attrs={"classes": spill}))
        return s

    def _add_visual(self, b: Block) -> None:
        self.into_pair = False
        k = kinds.for_lang(b.lang) if b.kind == "code" else None
        if k:
            return self._add_kind(k, b)
        if b.kind == "code":
            flags = b.attrs.get("flags", [])
            if b.lang == "trace":
                return self._add_trace(b)
            if b.lang == "mermaid":
                return self._set(self._slide_for_visual("diagram"), "diagram", self._diagram(b))
            if b.lang in ("math", "latex", "tex"):
                return self._set(self._slide_for_visual("math"), "math", {"latex": b.text.strip()})
            if "old" in flags or "before" in flags:
                ex = self._code_excerpt(b)
                if ex is not None:
                    self.pending_old = (b, ex)
                return
            if ("new" in flags or "after" in flags) and self.pending_old:
                ob, oex = self.pending_old
                self.pending_old = None
                nex = self._code_excerpt(b)
                if nex is None:
                    return
                lang = b.lang or ob.lang
                vis = {
                    "lang": lang,
                    "old": {"code": oex.code, "start": oex.start, "title": ob.attrs.get("title") or self._name(ob)},
                    "new": {"code": nex.code, "start": nex.start, "title": b.attrs.get("title") or self._name(b)},
                }
                self._check_diff(vis)
                return self._set(self._slide_for_visual("diff"), "diff", vis)
            if b.lang == "diff" or (b.attrs.get("rev") and b.attrs.get("file")):
                return self._diff_block(b)
            ex = self._code_excerpt(b)
            if ex is None:
                return
            vis = {"lang": b.lang, "code": ex.code, "start": ex.start, "title": b.attrs.get("title") or self._name(b)}
            if b.attrs.get("file"):
                vis["file"] = b.attrs["file"]
            if "scroll" in flags:
                vis["scroll"] = True
            cur = self.w.slides[-1] if self.w.slides else None
            if "step" in flags:
                step = {k: vis[k] for k in ("code", "start", "title")}
                if cur is not None and cur.kind == "code" and cur.visual.get("steps"):
                    cur.visual["steps"].append(step)
                    self._check_code(vis)
                    return self._set(cur, "code", cur.visual)
                vis["steps"] = [step]
            self._check_code(vis)
            return self._set(self._slide_for_visual("code"), "code", vis)
        if b.kind == "math":
            return self._set(self._slide_for_visual("math"), "math", {"latex": b.text.strip()})
        if b.kind == "table":
            t = parse_table(b.text)
            ids = []
            for i, row in enumerate(t["rows"]):
                # A row's {#id} belongs at the end of its last cell, but is taken from any cell.
                rid = None
                for k, cell in enumerate(row):
                    m = re.search(r"\s*\{#([\w-]+)\}\s*$", cell)
                    if m:
                        row[k] = cell[: m.start()]
                        rid = rid or m.group(1)
                ids.append(rid or f"row-{i + 1}")
            t["ids"] = ids
            t["cols"] = [slugify(inline_plain(h)) if inline_plain(h).strip() else "" for h in t["head"]]  # `#col-latency`
            return self._set(self._slide_for_visual("table"), "table", t)
        if b.kind == "list":
            s = self._slide_for_visual("list")
            items = []
            for t in b.items:
                if not t.strip():
                    continue
                name, rest = icons.split_leading(t.strip())  # `- :database: **Postgres**: ...`
                it = parse_item(rest)
                if name and self._known_icon(name, b.line):
                    it["icon"] = name
                items.append(it)
            if s.kind == "list" and not self.into_pair:
                items = s.visual["items"] + items
            used = set()
            quiz = "quiz" in s.classes
            for i, it in enumerate(items):
                it["title"], it["body"] = inline_plain(it["title"]), inline_plain(it["body"])
                if not it["id"]:
                    # A quiz's choices are lettered on screen, and pointed at by letter: #a, #b.
                    it["id"] = chr(ord("a") + i) if quiz and i < 26 else slugify(it["title"] or it["body"])[:24] or f"item-{i + 1}"
                while it["id"] in used:
                    it["id"] += "-2"
                used.add(it["id"])
            style = (
                "quiz"
                if quiz
                else "timeline"
                if "timeline" in s.classes
                else "cards"
                if "cards" in s.classes
                else "stack"
                if "stack" in s.classes
                else "checklist"
                if ("checklist" in s.classes or any("check" in it for it in items))
                else "steps"
                if ("steps" in s.classes or b.attrs.get("ordered"))
                else "bullets"
            )
            return self._set(s, "list", {"style": style, "items": items})
        if b.kind == "image":
            return self._image(b)

    def _add_trace(self, b: Block) -> None:
        """A ```trace joins the code on its slide: the panel of variables beside it."""
        s = self._current()
        fix = "Put the ```trace block right after the ```lang block it traces, under the same heading."
        if s.kind != "code" or not s.visual:
            what = f"shows a {s.kind}" if s.visual else "has no code"
            self._issue("trace_error", f"Line {b.line}: a trace goes with the code it traces, and slide `{s.id}` {what}.", fix, line=b.line)
            return
        if s.visual.get("steps"):
            self._issue(
                "trace_error",
                f"Line {b.line}: a trace goes with one piece of code, not `step` versions.",
                "Trace the last version only.",
                line=b.line,
            )
            return
        if "trace" in s.visual:
            self._issue(
                "trace_error",
                f"Line {b.line}: slide `{s.id}` already has a trace.",
                "Give the second trace its own slide, with its code.",
                line=b.line,
            )
            return
        if "pair" in s.classes:
            self._issue(
                "trace_error",
                f"Line {b.line}: the trace's panel takes the place of a `.pair` visual; slide `{s.id}` has `.pair`.",
                "Drop `.pair` from the heading, or give the other visual its own slide.",
                line=b.line,
            )
            return
        if "side" in s.classes:
            # The panel takes the side; the takeaways show under the title instead.
            s.classes = [c for c in s.classes if c != "side"]
            self._issue(
                "trace_layout",
                f"Line {b.line}: slide `{s.id}` has `.side`, whose place the trace's panel takes; its takeaways show under the title.",
                "Drop `.side` from a traced slide.",
                line=b.line,
            )
        moments, problems = parse_trace(b.text, s.visual["code"], s.visual.get("start", 1))
        for i, p in enumerate(problems):
            fix_txt = ""
            if i == 0:
                fmt = catalogue_format("trace")
                rec = _kind_recovery("trace")
                fix_txt = " ".join(x for x in (f"Format: {fmt}" if fmt else "", rec) if x)
            self._issue("trace_error", f"Line {b.line}: {p}.", fix_txt, line=b.line)
        if not moments:
            return
        width = max((len(ln.expandtabs(4)) for ln in s.visual["code"].split("\n")), default=0)
        room = int(self.limits["width"] * 0.62)
        if width > room:
            self._issue(
                "code_too_wide",
                f"The traced code on slide `{s.id}` has lines of {width} characters; beside its panel it reads well up to {room}.",
                "Show a shorter excerpt, or shorten the longest lines in inline code.",
                slide=s.id,
            )
        s.visual["trace"] = moments
        self._set(s, "code", s.visual)

    def _add_kind(self, k: kinds.Kind, b: Block) -> None:
        body = b.text
        lead: dict[str, str] = {}
        if k.name == "stat":  # `:clock: p95 latency: 420 ms`: the icon leads the label
            lines = []
            for ln in body.split("\n"):
                name, rest = icons.split_leading(ln.strip())
                if name:
                    lead[rest.split(":", 1)[0].strip()] = name
                lines.append(rest if name else ln)
            body = "\n".join(lines)
        if k.reads_file and b.attrs.get("file"):
            if self._no_disk(b, f"`{k.name} file={b.attrs['file']}`"):
                return
            try:
                body = sources.read_text(sources.resolve(self.root, b.attrs["file"]))
            except sources.SourceError as e:
                self._issue("source_error", f"Line {b.line}: {e}", line=b.line)
                return
            if b.text.strip():
                self._issue(
                    "code_body_ignored",
                    f"The {k.name} block for {b.attrs['file']} had a body; showed the file instead.",
                    "Leave the body empty with file=.",
                    line=b.line,
                )
        vis, problems = k.parse(body, b.attrs)
        for it in vis.get("items", []) if lead else []:
            if it.get("label") in lead and self._known_icon(lead[it["label"]], b.line):
                it["icon"] = lead[it["label"]]
        for i, p in enumerate(problems):  # the format once per block
            if i == 0:
                fix_txt = k.fix()
                if k.name != "stat":
                    rec = _kind_recovery(k.name)
                    fix_txt = " ".join(x for x in (fix_txt, rec) if x)
            else:
                fix_txt = k.hint
            self._issue(k.error_code, f"Line {b.line}: {p}.", fix_txt, line=b.line)
        if k.lines:
            self._check_code(vis)
        for code, message, fix in k.check(vis, b.line, self.limits):
            self._issue(code, message, fix, line=b.line)
        if k.steps and "step" in b.attrs.get("flags", []):
            # Versions of one visual: each step block after the first joins the slide's list.
            version = {key: vis[key] for key in k.steps if key in vis}
            cur = self.w.slides[-1] if self.w.slides else None
            if cur is not None and cur.kind == k.name and cur.visual.get("steps") and not cur.pair:
                cur.visual["steps"].append(version)
                for p in k.join_steps(cur.visual) if k.join_steps else []:
                    self._issue(k.error_code, f"Line {b.line}: {p}.", line=b.line)
                return self._set(cur, k.name, cur.visual)
            if cur is not None and cur.pair.get("kind") == k.name and cur.pair["visual"].get("steps"):
                if cur.visual.get("steps") and len(cur.pair["visual"]["steps"]) == 1:
                    self._issue(
                        k.error_code,
                        f"Line {b.line}: both visuals of `.pair` slide `{cur.id}` have `step` versions, and `#step-N` moves only the first.",
                        "Give one of them its own slide.",
                        line=b.line,
                    )
                # The second visual of a `.pair` changing in steps: code beside a memory picture.
                pv = cur.pair["visual"]
                pv["steps"].append(version)
                for p in k.join_steps(pv) if k.join_steps else []:
                    self._issue(k.error_code, f"Line {b.line}: {p}.", line=b.line)
                self.changed.add(cur.id)
                for say in cur.says:
                    self._resolve_cues(cur, say, reresolve=True)
                return
            vis["steps"] = [version]
        self._set(self._slide_for_visual(k.name), k.name, vis)

    def _set(self, s: Slide, kind: str, visual: dict) -> None:
        if self.into_pair and s.visual and not s.pair:
            self.into_pair = False
            s.pair = {"kind": kind, "visual": visual}
        else:
            s.kind, s.visual = kind, visual
        for it in visual.get("items", []):  # icons leading list items and numbers
            if isinstance(it, dict) and (iname := it.get("icon")) and (isvg := icons.get(iname)):
                s.icons[iname] = isvg
        self.changed.add(s.id)
        for say in s.says:  # cues written before the visual arrived
            self._resolve_cues(s, say, reresolve=True)

    def _name(self, b: Block) -> str:
        f = b.attrs.get("file", "")
        return Path(f).name if f else ""

    def _note(self, b: Block) -> None:
        """A source for `[^id]`. `file=path lines=10-24`, then any words, quotes those project lines
        in the transcript's sources, read from disk like a code block."""
        nid, text = b.attrs["id"], b.text
        self.w.cited.pop(nid, None)
        m = re.match(r"file=(\S+)(?:\s+lines=(\S+))?\s*(.*)$", text, re.S)
        if not m:
            self.w.notes[nid] = text
            return
        rel, spec, words = m.group(1), m.group(2), m.group(3).strip()
        where = f"{rel}" + (f", lines {spec}" if spec else "")
        self.w.notes[nid] = f"{words} ({where})" if words else where
        if self._no_disk(b, f"`[^{nid}]: file={rel}`"):
            return
        try:
            ex, _ = sources.read_excerpt(self.root, rel, spec)
        except sources.SourceError as e:
            self._issue(
                "source_error",
                f"Line {b.line}: source [^{nid}]: {e}",
                "Fix the path or range, or describe the source in words.",
                line=b.line,
            )
            return
        lines = ex.code.split("\n")
        if len(lines) > NOTE_LINES:
            self._issue(
                "note_long",
                f"Line {b.line}: source [^{nid}] quotes {len(lines)} lines; the transcript shows the first {NOTE_LINES}.",
                "Cite the lines that back the claim.",
                line=b.line,
            )
            lines = lines[:NOTE_LINES]
        if any(len(ln) > NOTE_WIDTH for ln in lines):
            self._issue(
                "note_long",
                f"Line {b.line}: source [^{nid}] quotes lines over {NOTE_WIDTH} characters; they are cut there.",
                "Cite readable source, not minified or generated files.",
                line=b.line,
            )
            lines = [ln if len(ln) <= NOTE_WIDTH else ln[:NOTE_WIDTH] + "…" for ln in lines]
        self.w.cited[nid] = {"file": rel, "start": ex.start, "code": "\n".join(lines)}

    def _code_excerpt(self, b: Block) -> sources.Excerpt | None:
        if b.attrs.get("file"):
            if self._no_disk(b, f"`file={b.attrs['file']}`"):
                return None
            try:
                ex, _ = sources.read_excerpt(self.root, b.attrs["file"], b.attrs.get("lines"))
                if b.text.strip():
                    self._issue(
                        "code_body_ignored",
                        f"Code block for {b.attrs['file']} had a body; showed the file instead.",
                        "Leave the body empty with file=.",
                        line=b.line,
                    )
                if not self.w.sha:
                    self.w.sha = sources.head_sha(self.root)
                return ex
            except sources.SourceError as e:
                self._issue("source_error", f"Line {b.line}: {e}", line=b.line)
                return sources.Excerpt(f"# {e}", 1, 1)
        start = 1
        if b.attrs.get("start", "").isdigit():
            start = int(b.attrs["start"])
        text = b.text
        return sources.Excerpt(text, start, len(text.split("\n")))

    def _diff_block(self, b: Block) -> None:
        if b.attrs.get("file") and b.attrs.get("rev"):
            if self._no_disk(b, f"`diff file={b.attrs['file']} rev={b.attrs['rev']}`"):
                return
            try:
                d = sources.git_diff(self.root, b.attrs["file"], b.attrs["rev"], b.attrs.get("lines"))
                if not self.w.sha:
                    self.w.sha = sources.head_sha(self.root)
            except sources.SourceError as e:
                self._issue("source_error", f"Line {b.line}: {e}", line=b.line)
                return
            if checks.generated(b.attrs["file"]):
                self._issue(
                    "generated_file",
                    f"Line {b.line}: {b.attrs['file']} is a lockfile or generated file.",
                    "Skip it unless it is the point of the change.",
                    line=b.line,
                )
            lang = b.attrs.get("lang") or _lang_from_name(b.attrs["file"])
            vis = {
                "lang": lang,
                "old": {"code": d.old.code, "start": d.old.start, "title": d.old_title},
                "new": {"code": d.new.code, "start": d.new.start, "title": d.new_title},
                "file": b.attrs["file"],
                "rev": b.attrs["rev"],
            }
        else:
            old, new = sources.split_unified(b.text)
            hunks = sources.hunk_count(b.text)
            if hunks > 1:
                self._issue(
                    "diff_hunks",
                    f"Line {b.line}: this diff has {hunks} hunks; line numbers follow the first one.",
                    "Show one hunk per slide, or use file= with rev=.",
                    line=b.line,
                )
            lang = b.attrs.get("lang", "")
            vis = {
                "lang": lang,
                "old": {"code": old.code, "start": old.start, "title": b.attrs.get("title", "")},
                "new": {"code": new.code, "start": new.start, "title": b.attrs.get("title", "")},
            }
        self._check_diff(vis)
        self._set(self._slide_for_visual("diff"), "diff", vis)

    def _flush_old(self) -> None:
        if self.pending_old:
            ob, ex = self.pending_old
            self.pending_old = None
            self._issue(
                "old_without_new",
                f"Line {ob.line}: an `old` code block had no `new` block after it; showed it as plain code.",
                line=ob.line,
            )
            vis = {"lang": ob.lang, "code": ex.code, "start": ex.start, "title": ob.attrs.get("title") or self._name(ob)}
            self._set(self._slide_for_visual("code"), "code", vis)

    def _diagram(self, b: Block) -> dict:
        src = b.text.strip("\n")
        kind = diagram_type(src)
        nodes, labels, order = parse_mermaid(src)
        vis = {"source": src, "type": kind, "nodes": nodes, "labels": labels, "order": order}
        # ```mermaid elk, or Mermaid's own `layout: elk`: the player loads ELK and lays it out with it.
        if "elk" in b.attrs.get("flags", []) or asks_elk(src):
            if kind in ("flowchart", "graph") or kind.startswith("statediagram"):
                vis["layout"] = "elk"
            else:
                self._issue(
                    "diagram_option",
                    f"Line {b.line}: `elk` lays out flowcharts and state diagrams; this {kind or 'diagram'} is drawn as usual.",
                    "Drop `elk` from the block.",
                    line=b.line,
                )
        alt = self.w.slides[-1].attrs.get("alt") if self.w.slides else None
        if alt:
            vis["alt"] = alt
        if len(nodes) > self.limits["nodes"]:
            self._issue(
                "diagram_too_big",
                f"The diagram on line {b.line} has {len(nodes)} nodes; this frame reads well up to {self.limits['nodes']}.",
                "Split it across slides.",
                line=b.line,
            )
        return vis

    def _image(self, b: Block) -> None:
        src, alt = b.attrs["src"], b.attrs.get("alt", "")
        if not self.policy.files:  # no files from disk, and nothing fetched from elsewhere
            say = self.policy.say
            self._issue(
                "image_error",
                say("no_images", "Line {line}: images are off on this server.", line=b.line),
                say("no_images_fix", ""),
                line=b.line,
            )
            return
        s = self._slide_for_visual("image")
        if re.match(r"^https?://", src):
            vis = {"src": src, "alt": alt}
            if b.attrs.get("frame") in IMAGE_FRAMES:
                vis["frame"] = b.attrs["frame"]
                if b.attrs.get("url"):
                    vis["url"] = b.attrs["url"][:120]
            return self._set(s, "image", vis)
        try:
            path = sources.resolve(self.root, src)
        except sources.SourceError as e:
            self._issue("image_error", f"Line {b.line}: image {e}", line=b.line)
            return
        if path.suffix.lower() not in IMAGE_TYPES:
            self._issue("image_error", f"Line {b.line}: {path.name} is not an image type the player shows.", line=b.line)
            return
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        name = f"{len(list(self.assets_dir.iterdir())) + 1}-{re.sub(r'[^\w.-]', '_', path.name)}"
        shutil.copyfile(path, self.assets_dir / name)
        if not alt:
            self._issue("image_no_alt", f"Image {path.name} has no alt text.", "Add a short description in the brackets.", line=b.line)
        vis = {"src": f"assets/{name}", "alt": alt}
        frame = b.attrs.get("frame", "")
        if frame:
            if frame in IMAGE_FRAMES:
                vis["frame"] = frame
                if b.attrs.get("url"):
                    vis["url"] = b.attrs["url"][:120]
            else:
                self._issue(
                    "image_error",
                    f"Line {b.line}: frame `{frame}` is not one of {', '.join(IMAGE_FRAMES)}; showed the image unframed.",
                    line=b.line,
                )
        self._set(s, "image", vis)

    # -- narration ----------------------------------------------------------------------

    def _say_id(self, s: Slide) -> str:
        return f"{s.id}.{len(s.says) + 1}.{s.rev}"

    def _add_say(self, s: Slide, src: str) -> None:
        n = parse_narration(src)
        if not n.display:
            return
        say = Say(id=self._say_id(s), text=n.display, code=n.code, overrides=[list(x) for x in n.say], notes=n.notes)
        self._raw_cues[say.id] = n.cues
        self._resolve_cues(s, say)
        s.says.append(say)
        self.changed.add(s.id)
        self.new_says.append((s, say))


# -- helpers ------------------------------------------------------------------------------


def _lang_from_name(name: str) -> str:
    ext = Path(name).suffix.lower().lstrip(".")
    return {
        "py": "python",
        "js": "javascript",
        "ts": "typescript",
        "tsx": "typescript",
        "jsx": "javascript",
        "rs": "rust",
        "rb": "ruby",
        "md": "markdown",
        "yml": "yaml",
        "sh": "bash",
        "zsh": "bash",
        "kt": "kotlin",
        "cs": "csharp",
        "h": "c",
        "hpp": "cpp",
        "cc": "cpp",
    }.get(ext, ext)

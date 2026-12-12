"""Agent-facing copy: tool descriptions, guide templates, reply phrasing, and kind help."""

from __future__ import annotations

import difflib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from .build import LIMITS
from .config import Config

PKG = Path(__file__).parent
TEXT = PKG / "text"
DELIVER = ("link", "file")

KIND_ALIASES = {
    "console": "terminal",
    "exchange": "chat",
    "mermaid": "diagram",
    "latex": "math",
    "tex": "math",
    "drawing": "svg",
    "cards": "list",
    "timeline": "list",
    "quiz": "list",
    "checklist": "list",
    "steps": "list",
    "stack": "list",
    "cues": "cue_styles",
}


@lru_cache(maxsize=4)
def texts(deliver: str = "link", overlay: str = "") -> dict[str, Any]:
    """The agent-facing text. With `deliver="file"` the user cannot open links on this machine
    (the agent runs in a sandbox, or talks to the user through a chat app), so the files in
    text/file/ replace what tells the agent to share the link with what tells it to send a file.
    `overlay` names one more folder applied the same way, after it: a policy's own text
    (`Policy.overlay`), such as text/hosted/ for a server that reads nothing from disk."""

    def load(name: str, default: Any, base: Path = TEXT) -> Any:
        p = base / name
        if not p.is_file():
            return default
        return json.loads(p.read_text(encoding="utf-8")) if name.endswith(".json") else p.read_text(encoding="utf-8")

    out: dict[str, Any] = {
        "instructions": load("instructions.md", "Narrated slide walkthroughs voiced locally."),
        "tools": load("tools.json", {}),
        "guide": load("guide.md", ""),
        "replies": load("replies.json", {}),
        "prompts": load("prompts.json", {}),
    }
    for folder in (["file"] if deliver == "file" else []) + ([overlay] if overlay else []):
        over = TEXT / folder
        out["instructions"] = load("instructions.md", out["instructions"], over)
        out["replies"] = {**out["replies"], **load("replies.json", {}, over)}
        tools = {k: dict(v) for k, v in out["tools"].items()}
        for name, t in load("tools.json", {}, over).items():
            merged = tools.setdefault(name, {})
            merged.update({k: v for k, v in t.items() if k != "args"})
            merged["args"] = {**merged.get("args", {}), **t.get("args", {})}
        out["tools"] = tools
    return out


def tool_text(name: str, key: str = "description", default: str = "", deliver: str = "link", overlay: str = "") -> str:
    return texts(deliver, overlay)["tools"].get(name, {}).get(key, default)


def arg_text(name: str, arg: str, deliver: str = "link", overlay: str = "") -> str:
    return texts(deliver, overlay)["tools"].get(name, {}).get("args", {}).get(arg, "")


def reply(name: str, default: str, deliver: str = "link", overlay: str = "", **kw: Any) -> str:
    template = texts(deliver, overlay)["replies"].get(name, default)
    try:
        return template.format(**kw)
    except (KeyError, IndexError):
        return default.format(**kw)


def guide(frame: str, deliver: str = "link", overlay: str = "") -> str:
    lim = LIMITS.get(frame, LIMITS["landscape"])
    g = str(texts(deliver, overlay)["guide"])
    preface = reply("guide_preface", "", deliver, overlay)
    if preface:  # what an overlay's server cannot do comes before the parts of the guide it overrides
        g = preface + "\n\n" + g
    for k, v in {
        "SEND_LINK": reply("guide_send_link", "", deliver, overlay),
        "TELL_USER": reply("guide_tell_user", "", deliver, overlay),
        "FRAME": frame,
        "LINES": lim["lines"],
        "WIDTH": lim["width"],
        "DIFF_LINES": lim["diff_lines"],
        "DIFF_WIDTH": lim["diff_width"],
        "NODES": lim["nodes"],
        "DRAWING": lim["drawing"],
    }.items():
        g = g.replace("{{" + k + "}}", str(v))
    return g


@lru_cache(maxsize=1)
def _load_kinds() -> dict[str, Any]:
    return json.loads((TEXT / "kinds.json").read_text(encoding="utf-8"))


def _format_kind_help(requested: list[str] | None) -> tuple[str, dict[str, Any]]:
    data = _load_kinds()
    by_name = {k["kind"]: k for k in data["kinds"]}
    all_names = list(by_name)
    if not requested:
        lines = [
            "Slide kinds (call `slide_kind_help` with specific `kinds` for full syntax, cues and examples):",
            *[f"- **{k['kind']}**: {k['use']} — `{k['fence']}`" for k in data["kinds"]],
            "- **cue_styles**: `{.circle}`, `{.underline}`, `{.arrow}`, `{.highlight}`, `{.zoom}`, `{.decode}`",
            "- **layouts**: `.side`, `.pair`, `.full`, `.morph`, statement (no visual), `{icon=name}`",
        ]
        return "\n".join(lines), {"kinds": all_names}
    seen: list[str] = []
    unknown: list[str] = []
    for raw in requested:
        name = (raw or "").strip().lower()
        if not name:
            continue
        name = KIND_ALIASES.get(name, name)
        if name in by_name or name in ("cue_styles", "layouts"):
            if name not in seen:
                seen.append(name)
        else:
            unknown.append(raw)
    sections: list[str] = []
    for name in seen:
        if name == "cue_styles":
            cs = data["cue_styles"]
            rows = [f"- `.{k}`: {v}" for k, v in cs["styles"].items()]
            sections.append(f"## cue_styles\nSyntax: `{cs['syntax']}`\n" + "\n".join(rows))
        elif name == "layouts":
            ly = data["layouts"]
            rows = [f"- `{k}`: {v}" for k, v in ly["layouts"].items()]
            sections.append(f"## layouts\nSyntax: `{ly['syntax']}`\n" + "\n".join(rows) + f"\n- **icons**: {ly['icons']}")
        else:
            k = by_name[name]
            parts = [
                f"## {k['kind']}",
                f"- **Use:** {k['use']}",
                f"- **Fence:** `{k['fence']}`",
                f"- **Cues:** {k['point']}",
                f"- **Reveal:** {k['reveal']}",
            ]
            if k.get("format"):
                parts.append(f"- **Format:** {k['format']}")
            if k.get("details"):
                parts.append(f"- **Details:** {k['details']}")
            if k.get("example"):
                parts.append(f"```markdown\n{k['example']}\n```")
            sections.append("\n".join(parts))
    if unknown:
        choices = [*all_names, *KIND_ALIASES, "cue_styles", "layouts"]
        hints = []
        for u in unknown:
            close = difflib.get_close_matches(u.lower(), choices, n=3, cutoff=0.4)
            hints.append(f"`{u}`" + (f" (did you mean {', '.join(f'`{c}`' for c in close)}?)" if close else ""))
        sections.append(f"Unknown slide kind(s): {', '.join(hints)}. Available kinds: {', '.join(all_names)}, cue_styles, layouts.")
    return "\n\n".join(sections), {"kinds": seen, "unknown": unknown}


def _viewer_preferences(data_dir: Path | None = None) -> str:
    """Standing viewer preferences from `<data_dir>/preferences.md` (local mode only)."""
    root = data_dir or Config().data_dir
    pref = root / "preferences.md"
    if not pref.is_file():
        return ""
    try:
        text = pref.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if not text:
        return ""
    if len(text) > 2000:
        text = text[:2000].rstrip() + "\n..."
    return f"## Viewer preferences\n\nFrom `{pref}` (the current request wins where they conflict):\n\n{text}\n\n"

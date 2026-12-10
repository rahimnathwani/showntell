"""Pure walkthrough timeline math shared by the store, service, exporters, and CLI."""

from __future__ import annotations

from .model import Say, Slide, Walkthrough

GAP, SLIDE_GAP, EMPTY = 0.3, 0.6, 2.5  # keep in step with static/js/timeline.js
PARAGRAPH_GAP = GAP
SCENE_LEAD = 0.45  # the next slide starts coming in this long before its first word (timeline.js)


def estimate_say(x: Say) -> float:
    """A paragraph's length on the timeline, as `estimate` in timeline.js computes it."""
    if x.pause:
        return x.pause
    if x.status == "ready" and x.duration:
        return x.duration
    return max(1.0, len(x.text.split()) / 2.7)


_estimate = estimate_say


def _walk(w: Walkthrough) -> tuple[list[tuple[float, Slide, Say]], dict[str, float], float]:
    out: list[tuple[float, Slide, Say]] = []
    starts: dict[str, float] = {}
    t = 0.0
    for slide in w.slides:
        starts[slide.id] = t
        says = [x for x in slide.says if x.pause or x.text]
        if not says:
            t += EMPTY + SLIDE_GAP
            continue
        for k, x in enumerate(says):
            out.append((t, slide, x))
            t += estimate_say(x) + (0 if x.pause else SLIDE_GAP if k == len(says) - 1 else GAP)
    return out, starts, t


def timeline(w: Walkthrough) -> list[tuple[float, Slide, Say]]:
    """(start, slide, say) for every paragraph, on the same clock as the player."""
    return _walk(w)[0]


def slide_starts(w: Walkthrough) -> dict[str, float]:
    """Where each slide starts on the player's clock, by slide id."""
    return _walk(w)[1]


def timeline_total(w: Walkthrough) -> float:
    """The walkthrough's length in seconds on the player's clock, trailing gap included."""
    return _walk(w)[2]


def narration_seconds(w: Walkthrough) -> float:
    """Spoken length so far: measured where voiced, else about 2.7 words a second."""
    return sum(x.duration or len(x.text.split()) / 2.7 for sl in w.slides for x in sl.says if x.text)

"""Store and service: sessions, voicing, revising, finishing, persistence and change events."""

from __future__ import annotations

import asyncio
import json
import os
import time

import pytest

from showntell.service import LocalService
from showntell.speech.fake import FakeBackend
from showntell.speech.narrator import Narrator
from showntell.store import Store

OPENING = "# How caching works\n> A read-through cache\n\nEvery request checks a small cache first.\n"
BODY = (
    "## The lookup {#lookup}\n\n```python\ndef get(self, key):\n    return self._data[key]\n```\n\n"
    "The method [returns the value](#L2).\n\nIt never touches the database.\n"
)


async def started(service: LocalService, **kw) -> dict:
    args = {"title": "Caching", "frame": "landscape", "voice": "", "speed": 1.0, "project_dir": None, **kw}
    return await service.start(**args)


# -- creating ---------------------------------------------------------------------------------------


async def test_start_returns_handle_and_url(service, store):
    r = await started(service)
    wid, _, key = r["handle"].partition(".")
    assert r["url"] == f"http://localhost:4799/w/{wid}" and len(wid) >= 16 and len(key) >= 16
    assert (store.walk_dir(wid) / "state.json").is_file()


async def test_start_resolves_project_dir(service, tmp_path):
    r = await started(service, project_dir=str(tmp_path))
    assert r["root"] == str(tmp_path.resolve())


async def test_start_rejects_missing_project_dir(service, tmp_path):
    with pytest.raises(ValueError, match="not a folder"):
        await started(service, project_dir=str(tmp_path / "nope"))


async def test_create_validates_frame_and_voice(store):
    with pytest.raises(ValueError, match="frame"):
        store.create("T", frame="wide")
    with pytest.raises(ValueError, match="unknown voice"):
        store.create("T", voice="robot")


@pytest.mark.parametrize(
    ("asked", "voice"),
    [
        ("bm_lewis", "bm_lewis"),
        ("British male", "bm_george"),
        ("american female, soft", "af_nicole"),
        ("a deep male voice", "am_adam"),
        ("UK woman", "bf_emma"),
        ("male", "am_michael"),
        ("American English, female", "af_heart"),
        ("English male", "bm_george"),
        ("U.S. male", "am_michael"),
        ("BM_GEORGE", "bm_george"),
        ("the default voice", "af_heart"),
    ],
)
async def test_create_finds_a_voice_from_a_description(store, asked, voice):
    assert store.create("T", voice=asked).w.voice == voice


@pytest.mark.parametrize("asked", ["Australian male", "american british", "male female", "robot"])
async def test_a_voice_nobody_has_names_the_voices_there_are(store, asked):
    with pytest.raises(ValueError, match="unknown voice") as e:
        store.create("T", voice=asked)
    assert "American or British" in str(e.value) and "bm_george" in str(e.value)


async def test_create_clamps_speed_and_defaults_title(store):
    assert store.create("", speed=3).w.speed == 1.3
    assert store.create("T", speed=0.1).w.speed == 0.8
    assert store.create("").w.title == "Untitled walkthrough"


async def test_ids_and_keys_are_unique(store):
    a, b = store.create("A"), store.create("B")
    assert a.w.id != b.w.id and a.w.key != b.w.key and a.w.report_key != b.w.report_key


# -- the opening -------------------------------------------------------------------------------------


async def test_opening_is_playable_quickly(service):
    r = await started(service)
    a = await service.add(r["handle"], OPENING)
    assert (a["slides"], a["says"], a["total_slides"]) == (1, 1, 1)
    t0 = time.monotonic()
    p = await service.playable(r["handle"], 5)
    assert p["status"] == "ready" and p["url"] == r["url"]
    assert time.monotonic() - t0 < 1.0


async def test_playable_marks_link_shared_and_sends_the_guide_once(service, store):
    r = await started(service)
    await service.add(r["handle"], OPENING)
    first = await service.playable(r["handle"], 5)
    second = await service.playable(r["handle"], 5)
    assert first["guide"] is True and second["guide"] is False
    s = store.by_handle(r["handle"])
    assert s.w.link_shared and s.w.guide_sent
    assert (await service.add(r["handle"], BODY))["link_shared"] is True


async def test_playable_without_narration_is_empty(service):
    r = await started(service)
    await service.add(r["handle"], "# Title only\n> subtitle\n")
    p = await service.playable(r["handle"], 0.1)
    assert p["status"] == "empty" and "guide" not in p


async def test_playable_times_out_while_audio_is_pending(tmp_path, idle_narrator):
    store = Store(tmp_path / "data", "http://localhost:4799", idle_narrator)
    store.loop = asyncio.get_running_loop()
    service = LocalService(store)
    r = await started(service)
    await service.add(r["handle"], OPENING)
    p = await service.playable(r["handle"], 0.05)
    assert p["status"] == "pending" and not store.by_handle(r["handle"]).w.link_shared


async def test_audio_fills_in_duration_words_and_cue_times(service, store, voiced):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + BODY)
    s = store.by_handle(r["handle"])
    await voiced(s)
    say = s.w.slides[1].says[0]
    assert say.duration > 0 and say.words and say.key
    assert say.cues[0]["t"] > 0
    assert store.narrator.audio_path(say.key).is_file()


async def test_add_reports_progress_and_issues(service, store, voiced):
    r = await started(service)
    await service.add(r["handle"], OPENING)
    a = await service.add(r["handle"], BODY + "\nAlso [nowhere](#L99).\n")
    assert a["slides"] == 1 and a["total_slides"] == 2 and a["slide_ids"] == ["how-caching-works", "lookup"]
    assert any("points past the code" in i["message"] for i in a["issues"])
    assert a["narration_s"] > 0 and a["total_says"] == 4


async def test_add_warns_once_when_narration_passes_the_target(service, store):
    r = await started(service)
    await service.add(r["handle"], OPENING)
    para = " ".join(["word"] * 60) + ".\n\n"  # about 22 s unvoiced
    a = await service.add(r["handle"], "".join(f"## Part {i}\n\n{para}{para}" for i in range(6)))  # about 4.5 minutes
    codes = [i["code"] for i in a["issues"]]
    assert codes.count("too_long") == 1 and a["narration_s"] > 240
    b = await service.add(r["handle"], "## More\n\n" + para)
    assert "too_long" not in [i["code"] for i in b["issues"]]


# -- revising ----------------------------------------------------------------------------------------


async def test_revise_keeps_id_bumps_rev_and_revoices_only_changes(service, store, voiced):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + BODY)
    s = store.by_handle(r["handle"])
    await voiced(s)
    jobs = store.narrator.stats["jobs"]
    new = BODY.replace("It never touches the database.", "It only reads from memory.")
    v = await service.revise(r["handle"], "lookup", new)
    assert (v["slide"], v["rev"], v["says"], v["revoiced"]) == ("lookup", 2, 2, 1)
    slide = s.w.slides[1]
    assert slide.id == "lookup" and slide.rev == 2 and [x.id for x in slide.says] == ["lookup.1.2", "lookup.2.2"]
    assert slide.says[0].status == "ready"  # unchanged paragraph came from the cache at once
    await voiced(s)
    assert store.narrator.stats["jobs"] == jobs + 1


async def test_revise_while_watched_keeps_the_old_slide_until_voiced(service, store, voiced, wait_until):
    """A viewer never waits on a revision: the voiced old version stays until the new one has audio."""
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + BODY)
    s = store.by_handle(r["handle"])
    await voiced(s)
    q = s.subscribe()
    store.narrator.backend.delay = 0.3  # slow speech, so the revision is still being voiced below
    new = BODY.replace("It never touches the database.", "It only reads from memory, never the disk.")
    v = await service.revise(r["handle"], "lookup", new)
    assert v["rev"] == 2 and v["revoiced"] == 1
    assert s.w.slides[1].rev == 1 and all(x.status == "ready" for x in s.w.slides[1].says)
    assert "lookup" in s.staged
    await wait_until(lambda: s.w.slides[1].rev == 2)
    store.narrator.backend.delay = 0
    assert all(x.status == "ready" for x in s.w.slides[1].says) and not s.staged
    s.unsubscribe(q)


async def test_revising_a_watched_slide_twice_keeps_each_revisions_audio_apart(service, store, voiced, wait_until):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + BODY)
    s = store.by_handle(r["handle"])
    await voiced(s)
    q = s.subscribe()
    store.narrator.backend.delay = 0.3
    first = BODY.replace("It never touches the database.", "It reads memory.")
    second = BODY.replace("It never touches the database.", "It reads from memory and never waits on the disk at all.")
    a = await service.revise(r["handle"], "lookup", first)
    b = await service.revise(r["handle"], "lookup", second)
    assert (a["rev"], b["rev"]) == (2, 3) and s.staged["lookup"].says[1].id == "lookup.2.3"
    jobs = store.narrator.stats["jobs"]
    await wait_until(lambda: store.narrator.stats["jobs"] > jobs)  # the first revision's audio
    await asyncio.sleep(0.05)
    assert s.w.slides[1].rev == 1 and s.staged["lookup"].says[1].status == "pending"
    await wait_until(lambda: s.w.slides[1].rev == 3)
    store.narrator.backend.delay = 0
    say = s.w.slides[1].says[1]
    assert say.text.startswith("It reads from memory and never") and len(say.words) == len(say.text.split())
    assert store.narrator.audio_path(say.key).is_file()
    s.unsubscribe(q)


async def test_a_staged_revision_survives_a_restart(service, store, wait_until):
    """source.md has the revision as soon as it is staged, so the slide it names must come back too."""
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + BODY)
    s = store.by_handle(r["handle"])
    await wait_until(lambda: all(x.status == "ready" for sl in s.w.slides for x in sl.says if x.text))
    q = s.subscribe()
    store.narrator.backend.delay = 0.3
    v = await service.revise(r["handle"], "lookup", BODY.replace("It never touches the database.", "It reads memory only."))
    assert v["staged"]
    s.save_now()
    fresh = Store(store.data_dir, "http://localhost:4799", store.narrator)
    fresh.loop = asyncio.get_running_loop()
    t = fresh.get(s.w.id)
    assert "It reads memory only." in t.source and "lookup" in t.staged
    await wait_until(lambda: t.w.slides[1].rev == 2)
    store.narrator.backend.delay = 0
    assert t.w.slides[1].says[1].text == "It reads memory only." and t.w.slides[1].says[1].status == "ready" and not t.staged
    s.unsubscribe(q)


async def test_revise_without_heading_keeps_the_title(service, store):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + BODY)
    await service.revise(r["handle"], "lookup", "Only new words here.")
    slide = store.by_handle(r["handle"]).w.slides[1]
    assert (slide.title, slide.kind, slide.says[0].text) == ("The lookup", "text", "Only new words here.")


async def test_revise_without_heading_keeps_classes(service, store):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n## Tiers {#tiers .cards}\n\n- **Memory**: fast\n- **Disk**: slow\n\nTwo tiers.\n")
    await service.revise(r["handle"], "tiers", "- **Memory**: fast\n- **Disk**: slow\n\nTwo tiers, revised.\n")
    slide = store.by_handle(r["handle"]).w.slides[1]
    assert slide.classes == ["cards"] and slide.visual["style"] == "cards"


async def test_revise_unknown_slide_names_the_slides(service):
    r = await started(service)
    await service.add(r["handle"], OPENING)
    with pytest.raises(ValueError, match="how-caching-works"):
        await service.revise(r["handle"], "nope", "Words.")


async def test_revise_with_two_slides_keeps_the_first(service, store):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + BODY)
    v = await service.revise(r["handle"], "lookup", "## A\n\nOne.\n\n## B\n\nTwo.\n")
    assert any("kept the first of 2" in i["message"] for i in v["issues"])
    assert [s.id for s in store.by_handle(r["handle"]).w.slides] == ["how-caching-works", "lookup"]


async def test_revise_replaces_the_slide_in_the_source(service, store):
    """The resource agents read before revising is the walkthrough as it now is, with each
    slide once, and it still builds the same slides."""
    r = await started(service)
    tail = "## Last {#last}\n\nThe end.\n\n## Questions {.questions}\n\n- What next?\n"
    await service.add(r["handle"], OPENING + "\n" + BODY + "\n" + tail)
    await service.revise(r["handle"], "lookup", "Only new words here.")
    await service.revise(r["handle"], "last", "## Last {#last}\n\nA new ending.\n")
    s = store.by_handle(r["handle"])
    src = await service.source(r["handle"].split(".")[0])
    assert src.count("## The lookup") == 1 and "Only new words here." in src and "never touches" not in src
    assert "The end." not in src and "A new ending." in src and src.index("A new ending.") < src.index("## Questions")
    assert "revised" not in src
    from showntell.build import Builder
    from showntell.model import Walkthrough

    w = Walkthrough(id="w" * 22, key="k", report_key="r", title="T")
    Builder(w, store.walk_dir("x")).add(src)
    assert [x.id for x in w.slides] == [x.id for x in s.w.slides] and w.questions == ["What next?"]
    # Later slides start where the source now has them, and appending continues from there.
    lines = src.split("\n")
    assert all(lines[x.line - 1].startswith("#") for x in s.w.slides[1:])
    a = await service.add(r["handle"], "## More {#more}\n\n```python\nx = 1\n```\n")
    more = next(i for i in a["issues"] if i["slide"] == "more")
    assert (await service.source(r["handle"].split(".")[0])).split("\n")[more["line"] - 1] == "## More {#more}"


async def test_revise_with_two_slides_keeps_only_the_first_in_the_source(service, store):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + BODY)
    await service.revise(r["handle"], "lookup", "## A {#lookup}\n\nOne.\n\n## B\n\nTwo.\n")
    src = await service.source(r["handle"].split(".")[0])
    assert "One." in src and "Two." not in src


# -- inserting, removing and moving slides ----------------------------------------------------------

THREE = "## One {#one}\n\nFirst point.\n\n## Two {#two}\n\nSecond point.\n\n## Three {#three}\n\nThird point.\n"
TAIL = "\n## Questions {.questions}\n\n- What next?\n"


def _shape(w) -> dict:
    """What a walkthrough plays: each slide's id, kind, title, chapter number and narration, plus
    its sources and end questions."""
    slides = [
        (s.id, s.kind, s.title, sorted(s.classes), s.visual.get("n") if s.kind == "chapter" else None, [x.text for x in s.says])
        for s in w.slides
    ]
    return {"slides": slides, "notes": dict(w.notes), "cited": dict(w.cited), "questions": list(w.questions)}


def _rebuilt(store, src: str, root=None):
    """The walkthrough the source builds afresh, as a restart from Markdown or an export reads it."""
    from showntell.build import Builder
    from showntell.model import Walkthrough

    w = Walkthrough(id="w" * 22, key="k", report_key="r", title="T", root=root)
    Builder(w, store.walk_dir("x")).add(src)
    return w


async def _source_matches(service, store, handle: str) -> str:
    """The source Markdown builds exactly what plays, and every slide after the first starts at a heading."""
    s = store.by_handle(handle)
    src = await service.source(handle.split(".")[0])
    assert _shape(_rebuilt(store, src, s.w.root)) == _shape(s.w)
    lines = src.split("\n")
    # A slide spilled from the one before starts at its visual until an edit gives it a heading.
    assert all(lines[x.line - 1].startswith(("#", "```")) for x in s.w.slides[1:]), [(x.id, x.line) for x in s.w.slides]
    assert s.builder.parser.lines_seen == src.count("\n")
    return src


HARD = (
    "## Part one {#p1 .chapter}\n\nThe first part.\n\n```python\nz = 0\n```\n\nCode under a chapter spills onto its own slide.\n\n"
    "## Code {#code}\n\n```python\na = 1\n```\n\nThe first block.\n\n```python\nb = 2\n```\n\nThe second block, spilled.\n\n"
    "## Cited\n\nA claim[^a] and another[^b].\n\n[^a]: Source A.\n[^b]: Source B.\n\n"
    "## Part two {#p2 .chapter}\n\nThe second part.\n\n"
    "## Also cites {#also}\n\nAgain the claim[^a].\n"
    "\n## Questions {.questions}\n\n- What next?\n"
)


async def test_every_edit_keeps_the_source_building_what_plays(service, store):
    """Spilled slides, chapters, citations and headings without ids, through a run of inserts,
    moves, removals and revisions: after each, the source builds exactly what plays."""
    r = await started(service)
    h = r["handle"]
    await service.add(h, OPENING + "\n" + HARD)
    s = store.by_handle(h)
    assert [x.id for x in s.w.slides] == ["how-caching-works", "p1", "part-one", "code", "code-2", "cited", "p2", "also"]
    assert s.w.slides[2].kind == "code" and "chapter" not in s.w.slides[2].classes
    await _source_matches(service, store, h)
    steps = [
        (
            "arrange",
            ["how-caching-works", "code-2", "p1", "code", "cited", "p2", "part-one", "also"],
            None,
        ),  # spills move off their parents
        ("arrange", None, ["code"]),  # and its parent goes
        ("arrange", None, ["cited"]),  # its sources go too, but [^a] is still cited by `also`
        (
            "insert",
            "p2",
            "## Part three {.chapter}\n\nA new part.\n\n## Code {#code}\n\n```python\nc = 3\n```\n\n```python\nd = 4\n```\n\nSpilled again.\n",
        ),
        (
            "arrange",
            ["how-caching-works", "p2", "code-2", "p1", "part-three", "code", "code-2-2", "part-one", "also"],
            None,
        ),  # chapters swap
        ("revise", "also", "No citation now."),  # [^a] is cited nowhere: its line and note go
        ("insert", "how-caching-works", "## Fresh {#cited}\n\nNew claim[^c].\n\n[^c]: Source C.\n"),
        ("revise", "cited", "Still the claim[^c], said again."),  # its source line stays though the revision lacks it
        (
            "insert",
            "cited",
            "## Part four {#p4 .chapter}\n\nA chapter with code.\n\n```python\ne = 5\n```\n\nIts code spills, as appended.\n",
        ),
        ("revise", "p2", "## Part two {#p2 .chapter}\n\nRevised, and still a chapter.\n"),
    ]
    for op, x, y in steps:
        if op == "arrange":
            await service.arrange(h, x, y)
        elif op == "insert":
            await service.insert(h, x, y)
        else:
            await service.revise(h, x, y)
        await _source_matches(service, store, h)
    w = store.by_handle(h).w
    assert [(x.id, x.visual["n"]) for x in w.slides if x.kind == "chapter"] == [("p4", 1), ("p2", 2), ("p1", 3), ("part-three", 4)]
    p4 = [x.id for x in w.slides].index("p4")
    assert w.slides[p4 + 1].kind == "code"  # the visual under an inserted chapter got its own slide
    assert w.notes == {"c": "Source C."} and "Source A." not in s.source


async def test_a_staged_revision_is_promoted_as_a_chapter_with_its_quoted_lines(service, store, wait_until, project):
    r = await started(service, project_dir=str(project))
    await service.add(r["handle"], OPENING + "\n" + THREE)
    s = store.by_handle(r["handle"])
    await wait_until(lambda: all(x.status == "ready" for sl in s.w.slides for x in sl.says if x.text))
    q = s.subscribe()
    store.narrator.backend.delay = 0.2
    v = await service.revise(r["handle"], "two", "## Part {#two .chapter}\n\nA new part[^f].\n\n[^f]: file=src/cache.py lines=1-2 Quoted\n")
    assert v["staged"]
    store.narrator.backend.delay = 0
    await wait_until(lambda: not s.staged)
    assert s.w.slides[2].kind == "chapter" and s.w.slides[2].visual["n"] == 1
    events = []
    while not q.empty():
        events.append(q.get_nowait())
    last = events[-1]
    assert "two" in last["slides"] and last["meta"] and s.delta(last["slides"], last["meta"])["cited"]["f"]["start"] == 1
    await _source_matches(service, store, r["handle"])
    s.unsubscribe(q)


async def test_with_two_lines_for_one_source_the_one_left_wins(service, store):
    r = await started(service)
    await service.add(
        r["handle"], OPENING + "\n## One {#one}\n\nA[^a].\n\n[^a]: First def.\n\n## Two {#two}\n\nB[^a].\n\n[^a]: Second def.\n"
    )
    s = store.by_handle(r["handle"])
    assert s.w.notes["a"] == "Second def."
    await service.arrange(r["handle"], None, ["two"])
    assert s.w.notes["a"] == "First def."
    await _source_matches(service, store, r["handle"])


async def test_with_two_quoted_sources_for_one_id_the_one_left_wins(service, store, project):
    r = await started(service, project_dir=str(project))
    md = "## One {#one}\n\nA[^a].\n\n[^a]: file=src/cache.py lines=1-2 First\n\n## Two {#two}\n\nB[^a].\n\n[^a]: file=src/cache.py lines=5-6 Second\n"
    await service.add(r["handle"], OPENING + "\n" + md)
    s = store.by_handle(r["handle"])
    assert s.w.cited["a"]["start"] == 5
    await service.arrange(r["handle"], None, ["two"])
    assert s.w.cited["a"]["start"] == 1 and s.w.notes["a"].startswith("First")
    await _source_matches(service, store, r["handle"])


async def test_a_removed_slide_and_its_staged_revision_are_not_reused(service, store, wait_until):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + THREE)
    s = store.by_handle(r["handle"])
    await wait_until(lambda: all(x.status == "ready" for sl in s.w.slides for x in sl.says if x.text))
    q = s.subscribe()
    store.narrator.backend.delay = 0.3
    v = await service.revise(r["handle"], "two", "Revised words.")
    assert v["staged"] and s.staged["two"].rev == 2
    await service.arrange(r["handle"], None, ["two"])
    store.narrator.backend.delay = 0
    await service.add(r["handle"], "## Two {#two}\n\nA new second point.\n")  # plain add_slides, not an insert
    assert s.w.slides[-1].says[0].id == "two.1.3" and s.w.retired == {"two": 2}
    s.unsubscribe(q)


async def test_insert_reports_renamed_ids_and_refuses_questions(service):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + THREE)
    v = await service.insert(r["handle"], "one", "## Two {#two}\n\nAgain.\n")
    assert v["renamed"] == {"two": "two-2"}
    with pytest.raises(ValueError, match="slides only"):
        await service.insert(r["handle"], "one", "## X\n\nWords.\n\n## Questions {.questions}\n\n- Why?\n")


async def test_a_refused_insert_or_revise_leaves_the_sources_alone(service, store):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n## One {#one}\n\nA fact[^a].\n\n[^a]: The real source.\n")
    with pytest.raises(ValueError, match="never closed"):
        await service.insert(r["handle"], "one", "## X\n\nw[^a].\n\n[^a]: OVERWRITTEN.\n\n```python\nx = 1\n")
    with pytest.raises(ValueError, match="no slide"):
        await service.revise(r["handle"], "nope", "w[^a].\n\n[^a]: OVERWRITTEN.\n")
    assert store.by_handle(r["handle"]).w.notes == {"a": "The real source."}


async def test_slides_that_do_not_line_up_with_the_source_are_not_moved(service, store):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + THREE)
    s = store.by_handle(r["handle"])
    for x in s.w.slides:
        x.line = 0
    with pytest.raises(ValueError, match="no longer lines up"):
        await service.arrange(r["handle"], None, ["two"])
    with pytest.raises(ValueError, match="no longer lines up"):
        await service.insert(r["handle"], "one", "## A\n\nB[^a].\n\n[^a]: OVERWRITTEN.\n")
    assert "a" not in s.w.notes


async def test_insert_puts_slides_after_one_and_voices_them(service, store, voiced):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + THREE + TAIL)
    v = await service.insert(r["handle"], "one", "## Between {#mid}\n\nA new point.\n\n## And {#and}\n\nAnother.\n")
    s = store.by_handle(r["handle"])
    assert v["slide_ids"] == ["mid", "and"] and v["total_slides"] == 6
    assert [x.id for x in s.w.slides] == ["how-caching-works", "one", "mid", "and", "two", "three"]
    src = await _source_matches(service, store, r["handle"])
    assert src.index("Second point.") > src.index("Another.") > src.index("A new point.") > src.index("First point.")
    assert src.index("## Questions") > src.index("Third point.")
    assert s.w.slides[2].says[0].id == "mid.1.1" and s.w.slides[2].kind != "title"
    assert s.builder.parser.lines_seen == s.source.count("\n")
    # Appending afterwards still goes to the end, with line numbers that match the source.
    a = await service.add(r["handle"], "## Four {#four}\n\n```python\nx = 1\n```\n")
    assert [x.id for x in s.w.slides][-1] == "four"
    four = next(i for i in a["issues"] if i["slide"] == "four")
    assert s.source.split("\n")[four["line"] - 1] == "## Four {#four}"


async def test_inserted_ids_stay_apart_from_those_in_use(service, store):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + THREE + TAIL)
    v = await service.insert(r["handle"], "two", "## Two {#two .build}\n\nAgain.\n\n## One\n\nOnce more.\n")
    assert v["slide_ids"] == ["two-2", "one-2"]
    src = await _source_matches(service, store, r["handle"])
    assert "## Two {#two-2 .build}" in src and "## One {#one-2}" in src


async def test_insert_refuses_what_it_cannot_place(service):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + THREE)
    with pytest.raises(ValueError, match="no slide `nope`"):
        await service.insert(r["handle"], "nope", "## A\n\nB.\n")
    with pytest.raises(ValueError, match="start with a heading"):
        await service.insert(r["handle"], "one", "Just words.\n")
    with pytest.raises(ValueError, match="never closed"):
        await service.insert(r["handle"], "one", "## A\n\n```python\nx = 1\n")
    await service.add(r["handle"], "## Open\n\n```python\nx = 1\n")  # left open for the next call
    with pytest.raises(ValueError, match="still open"):
        await service.insert(r["handle"], "one", "## A\n\nB.\n")
    with pytest.raises(ValueError, match="still open"):
        await service.arrange(r["handle"], None, ["two"])


async def test_arrange_moves_and_removes_slides_and_their_source(service, store):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + THREE + TAIL)
    s = store.by_handle(r["handle"])
    q = s.subscribe()
    v = await service.arrange(r["handle"], ["how-caching-works", "three", "one"], ["two"])
    assert v["removed"] == ["two"] and v["moved"] and v["order"] == ["how-caching-works", "three", "one"]
    assert [x.id for x in s.w.slides] == ["how-caching-works", "three", "one"]
    src = await _source_matches(service, store, r["handle"])
    assert "Second point." not in src and src.index("First point.") > src.index("Third point.")
    assert src.index("## Questions") > src.index("First point.")  # sections between slides stay put
    d = s.delta(q.get_nowait()["slides"], True)
    assert d["order"] == ["how-caching-works", "three", "one"]
    s.unsubscribe(q)
    # A slide added later by a removed slide's id is a new slide, voiced afresh.
    v = await service.insert(r["handle"], "one", "## Two {#two}\n\nBack again.\n")
    assert store.by_handle(r["handle"]).w.slides[-1].says[0].id == "two.1.2"


async def test_arrange_keeps_the_title_first_and_every_slide_named(service):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + THREE)
    h = r["handle"]
    with pytest.raises(ValueError, match="cannot be removed"):
        await service.arrange(h, None, ["how-caching-works"])
    with pytest.raises(ValueError, match="stays first"):
        await service.arrange(h, ["one", "how-caching-works", "two", "three"], None)
    with pytest.raises(ValueError, match="leaves out `three`"):
        await service.arrange(h, ["how-caching-works", "two", "one"], None)
    with pytest.raises(ValueError, match="both in `order` and in `remove`"):
        await service.arrange(h, ["how-caching-works", "one", "two", "three"], ["two"])
    with pytest.raises(ValueError, match="no slide `nope`"):
        await service.arrange(h, None, ["nope"])
    with pytest.raises(ValueError, match="names a slide twice"):
        await service.arrange(h, ["how-caching-works", "one", "one", "two", "three"], None)
    with pytest.raises(ValueError, match="pass `order`, `remove`"):
        await service.arrange(h, None, None)
    v = await service.arrange(h, ["how-caching-works", "one", "two", "three"], [])
    assert v["order"] == ["how-caching-works", "one", "two", "three"] and not v["moved"] and not v["removed"]


async def test_an_arranged_walkthrough_survives_a_restart(service, store, wait_until):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + THREE + TAIL)
    await service.arrange(r["handle"], ["how-caching-works", "three", "two", "one"], None)
    await service.insert(r["handle"], "three", "## New {#new}\n\nA fresh point.\n")
    s = store.by_handle(r["handle"])
    s.save_now()
    fresh = Store(store.data_dir, "http://localhost:4799", store.narrator)
    fresh.loop = asyncio.get_running_loop()
    t = fresh.get(s.w.id)
    assert [x.id for x in t.w.slides] == ["how-caching-works", "three", "new", "two", "one"]
    assert _shape(_rebuilt(store, t.source)) == _shape(t.w)
    assert t.builder.parser.lines_seen == t.source.count("\n")


async def test_sources_in_revised_and_inserted_slides_are_kept(service, store):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + THREE)
    s = store.by_handle(r["handle"])
    q = s.subscribe()
    await service.revise(r["handle"], "one", "Backed by a paper[^p].\n\n[^p]: The paper.\n")
    await service.insert(r["handle"], "two", "## New {#new}\n\nAnd a book[^b].\n\n[^b]: The book.\n")
    assert s.w.notes == {"p": "The paper.", "b": "The book."}
    assert s.delta(q.get_nowait()["slides"], False)["notes"]["p"] == "The paper."
    s.unsubscribe(q)


# -- finishing ---------------------------------------------------------------------------------------


async def test_finish_sets_questions_and_status(service, store):
    r = await started(service)
    await service.add(r["handle"], OPENING)
    f = await service.finish(r["handle"], ["  Why a cache? ", "", "What about eviction?"])
    assert f["questions"] == ["Why a cache?", "What about eviction?"] and f["slides"] == 1
    assert store.by_handle(r["handle"]).w.status == "finished"


async def test_finish_keeps_questions_from_a_questions_slide(service):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n## Q {.questions}\n\n- One?\n- Two?\n")
    assert (await service.finish(r["handle"], None))["questions"] == ["One?", "Two?"]


async def test_finish_caps_questions_at_four(service):
    r = await started(service)
    await service.add(r["handle"], OPENING)
    assert len((await service.finish(r["handle"], [f"Q{i}?" for i in range(6)]))["questions"]) == 4


async def test_finish_refuses_a_question_that_is_too_long(service, store):
    r = await started(service)
    await service.add(r["handle"], OPENING)
    with pytest.raises(ValueError, match="question 2 is 301 characters"):
        await service.finish(r["handle"], ["Why?", "x" * 301])
    assert store.by_handle(r["handle"]).w.status == "writing"


async def test_listings_read_each_state_file_once_until_it_changes(service, store, monkeypatch):
    for title in ("A", "B", "C"):
        await started(service, title=title)
    assert sorted(x["title"] for x in store.list()) == ["A", "B", "C"]
    reads = []
    original = Store._remember
    monkeypatch.setattr(Store, "_remember", lambda self, wid, data, mtime: reads.append(wid) or original(self, wid, data, mtime))
    store.list()
    assert reads == []  # nothing parsed again
    a = next(x for x in store.list() if x["title"] == "A")
    st = store.walk_dir(a["id"]) / "state.json"
    data = json.loads(st.read_text())
    st.write_text(json.dumps({**data, "title": "Changed outside"}))  # e.g. another process
    later = st.stat().st_mtime_ns + 1_000_000
    os.utime(st, ns=(later, later))
    assert "Changed outside" in [x["title"] for x in store.list()] and reads == [a["id"]]
    store.delete(a["id"])
    assert sorted(x["title"] for x in store.list()) == ["B", "C"]


async def test_the_last_slides_problems_arrive_with_its_call_and_only_once(service):
    r = await started(service)
    a = await service.add(r["handle"], OPENING + "\n## Silent {#silent}\n\n```python\nx = 1\n```\n")
    assert any("`silent`" in i["message"] and "no narration" in i["message"] for i in a["issues"])
    f = await service.finish(r["handle"], None)
    assert not any("`silent`" in i["message"] for i in f["issues"])


async def test_finish_times_match_the_players_clock(service, store, voiced):
    from showntell.export import slide_starts, timeline_total

    r = await started(service)
    await service.add(r["handle"], OPENING + "\n## Part two {.chapter}\n\n" + BODY)
    s = store.by_handle(r["handle"])
    await voiced(s)
    f = await service.finish(r["handle"], None)
    starts = slide_starts(s.w)
    assert [o["start_s"] for o in f["outline"]] == [round(starts[x.id], 1) for x in s.w.slides]
    assert f["outline"][2]["start_s"] > f["outline"][1]["start_s"] + 2  # a chapter card holds the screen
    assert f["duration_s"] == round(timeline_total(s.w), 1)
    assert store.list()[0]["duration"] == pytest.approx(timeline_total(s.w), abs=0.01)


async def test_finish_without_check_skips_drawing_the_slides(store, monkeypatch):
    service = LocalService(store, layout_check=True)

    async def must_not_draw(s):
        raise AssertionError("drew the slides")

    monkeypatch.setattr(service, "_check_layout", must_not_draw)
    r = await started(service)
    await service.add(r["handle"], OPENING)
    f = await service.finish(r["handle"], None, check=False)
    assert f["slides"] == 1


async def test_line_numbers_continue_after_a_reload(service, store, tmp_path):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + BODY)
    s = store.by_handle(r["handle"])
    s.save_now()
    fresh = Store(tmp_path / "data", "http://localhost:4799", store.narrator)
    fresh.loop = asyncio.get_running_loop()
    a = await LocalService(fresh).add(r["handle"], "## Silent {#silent}\n\n```python\nx = 1\n```\n")
    silent = next(i for i in a["issues"] if i["slide"] == "silent")
    assert silent["line"] == s.source.count("\n") + 1


async def test_findings_already_given_are_not_repeated_after_a_reload(service, store, tmp_path):
    drawing = (
        '## Parts {#parts}\n\n```svg\n<svg viewBox="0 0 1150 560">\n'
        + "".join(f'<g id="p{i}"><rect x="{i * 200}" y="100" width="150" height="150"/></g>\n' for i in range(4))
        + "</svg>\n```\n\n"
        + " ".join(f"Then comes [part {i}](#p{i}), which does one more small thing in the picture." for i in range(4))
        + "\n"
    )
    r = await started(service)
    first = await service.add(r["handle"], OPENING + "\n" + drawing)
    assert "zoom_unused" in [i["code"] for i in first["issues"]]
    store.by_handle(r["handle"]).save_now()
    fresh = Store(tmp_path / "data", "http://localhost:4799", store.narrator)
    fresh.loop = asyncio.get_running_loop()
    a = await LocalService(fresh).add(r["handle"], "## Next\n\nOne more slide.\n")
    assert [i for i in a["issues"] if i["slide"] == "parts"] == []


async def test_finish_reports_and_drops_an_unclosed_fence(service, store):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n## C\n\n```python\nx = 1\n")
    f = await service.finish(r["handle"], None)
    assert any("never closed" in i["message"] for i in f["issues"])
    assert store.by_handle(r["handle"]).builder.parser.pending == ""


async def test_finish_layout_check_reports_why_it_could_not_run(store, monkeypatch):
    from showntell import capture

    class Missing:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            raise capture.CaptureUnavailable("Playwright is not installed")

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(capture, "Capturer", Missing)
    service = LocalService(store, layout_check=True)
    r = await started(service)
    await service.add(r["handle"], OPENING)
    f = await service.finish(r["handle"], None)
    missing = [i for i in f["issues"] if i["code"] == "no_browser"]
    assert len(missing) == 1 and missing[0]["severity"] == "warning"
    assert "Playwright is not installed" in missing[0]["message"] and "not drawn" in missing[0]["message"]
    assert "showntell doctor" in missing[0]["fix"]
    assert not any(i["code"] == "not_checked" and "No player has opened" in i["message"] for i in f["issues"])


@pytest.mark.parametrize(
    ("state", "message", "fix"),
    [
        ("downloading", "downloading (40% of 99 MiB)", "Once it is ready, preview_slides draws any slide"),
        ("off", "SHOWNTELL_BROWSER=off", "Open the link"),
    ],
)
async def test_finish_without_a_ready_browser_says_so_and_does_not_wait(store, monkeypatch, state, message, fix):
    """The first finish may come while the browser is still downloading: it finishes at once,
    without the layout check, and says plainly why and what comes next."""
    import time

    from showntell import browser

    monkeypatch.setattr(browser, "STATE", browser.Browser())
    browser.STATE.set(state, "99 MiB", 0.4)
    service = LocalService(store, layout_check=True)
    r = await started(service)
    await service.add(r["handle"], OPENING)
    t0 = time.monotonic()
    f = await service.finish(r["handle"], None)
    assert time.monotonic() - t0 < 2
    missing = [i for i in f["issues"] if i["code"] == "no_browser"]
    assert len(missing) == 1 and message in missing[0]["message"] and fix in missing[0]["fix"]
    assert "showntell doctor" not in missing[0]["fix"]  # nothing for the user to fix
    assert store.by_handle(r["handle"]).w.status == "finished"


async def test_preview_while_the_browser_downloads_says_so(service, monkeypatch):
    from showntell import browser

    monkeypatch.setattr(browser, "STATE", browser.Browser())
    browser.STATE.set("downloading", "99 MiB", 0.4)
    r = await started(service)
    await service.add(r["handle"], OPENING)
    with pytest.raises(ValueError, match=r"downloading \(40% of 99 MiB\); try again in a minute"):
        await service.preview(r["handle"])


async def test_finish_layout_check_passes_player_findings_on(store, monkeypatch):
    from showntell import capture

    seen = []

    class Page:
        async def evaluate(self, js, *a):
            return [{"code": "overflow", "slide": "how-caching-works", "message": "Slide how-caching-works does not fit."}]

    class Fake:
        def __init__(self, url, **kw):
            self.page = Page()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def seek_slide(self, sid, measure=False):
            seen.append((sid, measure))
            return "", 1.0

        async def shot(self):
            return b"\x89PNG poster"

    monkeypatch.setattr(capture, "Capturer", Fake)
    service = LocalService(store, layout_check=True)
    r = await started(service)
    await service.add(r["handle"], OPENING)
    f = await service.finish(r["handle"], None)
    assert seen and all(m for _, m in seen)
    assert [i["code"] for i in f["player_issues"]] == ["overflow"]
    assert not any(i["code"] == "not_checked" and "player" in i["message"] for i in f["issues"])
    assert (store.walk_dir(r["handle"].split(".")[0]) / "poster.png").read_bytes() == b"\x89PNG poster"


async def test_adding_after_finish_reopens(service, store):
    r = await started(service)
    await service.add(r["handle"], OPENING)
    await service.finish(r["handle"], None)
    await service.add(r["handle"], BODY)
    assert store.by_handle(r["handle"]).w.status == "writing"


# -- handles -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mangle",
    [
        lambda h: h.split(".")[0] + ".wrongkey",
        lambda h: h.split(".")[0],
        lambda h: "",
        lambda h: "short.key",
        lambda h: "../../etc." + h.split(".")[1],
    ],
)
async def test_by_handle_rejects_wrong_keys(store, mangle):
    s = store.create("T")
    with pytest.raises(ValueError, match="unknown handle"):
        store.by_handle(mangle(s.handle))


async def test_by_handle_accepts_the_right_key(store):
    s = store.create("T")
    assert store.by_handle(s.handle) is s and store.by_handle(f"  {s.handle}\n") is s


async def test_service_calls_with_bad_handle_raise(service):
    for call in (service.add("x.y", "a"), service.playable("x.y", 0), service.revise("x.y", "s", "a"), service.finish("x.y", None)):
        with pytest.raises(ValueError):
            await call


# -- persistence --------------------------------------------------------------------------------------


async def test_state_is_saved_and_reloaded_by_a_fresh_store(service, store, tmp_path, voiced):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + BODY)
    s = store.by_handle(r["handle"])
    await voiced(s)
    s.save_now()
    fresh_narrator = Narrator(FakeBackend(), tmp_path / "audio")  # never started: nothing may need voicing
    fresh = Store(tmp_path / "data", "http://localhost:4799", fresh_narrator)
    fresh.loop = asyncio.get_running_loop()
    t = fresh.by_handle(r["handle"])
    assert t is not s
    assert [sl.id for sl in t.w.slides] == [sl.id for sl in s.w.slides]
    assert all(x.status == "ready" for sl in t.w.slides for x in sl.says if x.text)
    assert t.w.slides[1].says[0].cues == s.w.slides[1].says[0].cues
    assert fresh_narrator.backlog() == 0
    assert t.source == s.source and "## The lookup" in t.source
    assert (await LocalService(fresh).playable(r["handle"], 0.1))["status"] == "ready"


def test_saving_again_replaces_the_state_where_rename_cannot_overwrite(store, monkeypatch):
    """Path.rename fails on Windows when the target exists, which broke every save after the first."""
    import pathlib

    def windows_rename(self, target):
        if pathlib.Path(target).exists():
            raise FileExistsError(183, "Cannot create a file when that file already exists", str(target))
        return os.rename(self, target)

    monkeypatch.setattr(pathlib.Path, "rename", windows_rename)
    s = store.create("First")
    s.save_now()
    s.w.title = "Second"
    s.save_now()
    state = json.loads((store.walk_dir(s.w.id) / "state.json").read_text(encoding="utf-8"))
    assert state["title"] == "Second"


async def test_pending_narration_is_queued_again_after_reload(tmp_path, idle_narrator, narrator, voiced):
    first = Store(tmp_path / "data", "http://localhost:4799", idle_narrator)
    first.loop = asyncio.get_running_loop()
    s = first.create("T")
    s.add(OPENING)
    s.save_now()
    assert s.w.slides[0].says[0].status == "pending"
    second = Store(tmp_path / "data", "http://localhost:4799", narrator)
    second.loop = asyncio.get_running_loop()
    t = second.get(s.w.id)
    await voiced(t)
    assert t.w.slides[0].says[0].status == "ready"
    assert (await LocalService(second).playable(t.handle, 1))["status"] == "ready"


async def test_ready_narration_with_missing_audio_is_voiced_again(service, store, tmp_path, voiced):
    r = await started(service)
    await service.add(r["handle"], OPENING)
    s = store.by_handle(r["handle"])
    await voiced(s)
    s.save_now()
    store.narrator.audio_path(s.w.slides[0].says[0].key).unlink()
    fresh = Store(tmp_path / "data", "http://localhost:4799", store.narrator)
    fresh.loop = asyncio.get_running_loop()
    t = fresh.get(s.w.id)
    await voiced(t)
    assert store.narrator.audio_path(t.w.slides[0].says[0].key).is_file()


async def test_audio_cache_key_survives_a_reload(service, store, tmp_path, voiced):
    r = await started(service)
    await service.add(r["handle"], '# T\n\nCall `get_value` and [SQL]{say="sequel"} with `HF_HUB_OFFLINE`.\n')
    s = store.by_handle(r["handle"])
    await voiced(s)
    key = s.w.slides[0].says[0].key
    s.save_now()
    store.narrator.audio_path(key).unlink()  # force a re-voice after the reload
    fresh = Store(tmp_path / "data", "http://localhost:4799", store.narrator)
    fresh.loop = asyncio.get_running_loop()
    t = fresh.get(s.w.id)
    await voiced(t)
    assert t.w.slides[0].says[0].key == key  # JSON lists instead of tuples must not change the cache key


async def test_appending_after_reload_continues_the_walkthrough(service, store, tmp_path):
    r = await started(service)
    await service.add(r["handle"], OPENING)
    store.by_handle(r["handle"]).save_now()
    fresh = Store(tmp_path / "data", "http://localhost:4799", store.narrator)
    fresh.loop = asyncio.get_running_loop()
    a = await LocalService(fresh).add(r["handle"], BODY)
    assert a["slide_ids"] == ["how-caching-works", "lookup"]


async def test_changes_are_saved_after_a_debounce(service, store, wait_until):
    r = await started(service)
    await service.add(r["handle"], OPENING)
    state = store.walk_dir(r["handle"].split(".")[0]) / "state.json"
    await wait_until(lambda: len(json.loads(state.read_text())["slides"]) == 1, timeout=3)


async def test_unreadable_state_is_not_loaded(store):
    d = store.walk_dir("A" * 22)
    d.mkdir(parents=True)
    (d / "state.json").write_text("{not json")
    assert store.get("A" * 22) is None


@pytest.mark.parametrize("wid", ["", "short", "../../etc", "a/b" * 8, "x" * 65])
async def test_get_rejects_malformed_ids(store, wid):
    assert store.get(wid) is None and store.delete(wid) is False


async def test_description_from_argument_or_front_matter(service, store):
    a = await started(service, description="  How the  cache\nserves reads. ")
    assert store.by_handle(a["handle"]).w.description == "How the cache serves reads."
    b = await started(service)
    await service.add(b["handle"], "---\ndescription: From the file\n---\n" + OPENING)
    assert store.by_handle(b["handle"]).w.description == "From the file"
    store.by_handle(b["handle"]).save_now()
    rows = {r["handle"]: r for r in await service.list()}
    assert rows[a["handle"]]["description"] == "How the cache serves reads."
    assert rows[b["handle"]]["description"] == "From the file"


async def test_poster_is_listed_reused_by_export_and_dropped_when_the_title_slide_changes(service, store, tmp_path, monkeypatch):
    import showntell.export as export

    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + BODY)
    s = store.by_handle(r["handle"])
    s.save_now()
    assert store.list()[0]["poster"] is False
    png = b"\x89PNG\r\n\x1a\n" + b"\0" * 16
    (store.walk_dir(s.w.id) / "poster.png").write_bytes(png)
    assert store.list()[0]["poster"] is True
    monkeypatch.setattr(export, "write_poster", lambda folder: False)  # no browser here
    out = export.export(store.data_dir, s.w.id, tmp_path / "site", poster=True)
    assert (out / "poster.png").read_bytes() == png and 'content="poster.png"' in (out / "index.html").read_text()
    await service.revise(r["handle"], "lookup", "The lookup, reworded.\n")
    assert (store.walk_dir(s.w.id) / "poster.png").is_file()
    await service.revise(r["handle"], "how-caching-works", "# How caching works\n\nA new opening line.\n")
    assert not (store.walk_dir(s.w.id) / "poster.png").is_file()


# -- list and delete ---------------------------------------------------------------------------------


async def test_list_shows_recent_walkthroughs_first(service, store):
    a = await started(service, title="First")
    await asyncio.sleep(0.01)
    b = await started(service, title="Second")
    rows = await service.list()
    assert [x["title"] for x in rows] == ["Second", "First"]
    assert rows[1]["handle"] == a["handle"] and rows[0]["url"] == b["url"]
    assert set(rows[0]) >= {"id", "title", "handle", "created", "updated", "status", "frame", "slides", "duration", "url"}


async def test_list_counts_slides_and_duration(service, store, voiced):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n{pause=1}\n")
    s = store.by_handle(r["handle"])
    await voiced(s)
    s.save_now()
    (row,) = store.list()
    assert row["slides"] == 1 and row["duration"] > 1


async def test_delete_removes_walkthrough(store):
    s = store.create("T")
    assert store.delete(s.w.id) is True
    assert store.get(s.w.id) is None and store.list() == []
    assert store.delete(s.w.id) is False


async def test_a_pending_save_does_not_bring_a_deleted_walkthrough_back(tmp_path, idle_narrator):
    store = Store(tmp_path / "data", "http://localhost:4799", idle_narrator)
    store.loop = asyncio.get_running_loop()
    s = store.create("T")
    s.add(OPENING)  # schedules a save
    assert s._save_handle is not None
    store.delete(s.w.id)
    s._changed(set(), meta=True)  # an open stream or tool call still holding the session
    await asyncio.sleep(0.5)
    assert not store.walk_dir(s.w.id).exists() and store.get(s.w.id) is None


async def test_late_audio_does_not_bring_a_deleted_walkthrough_back(service, store, wait_until):
    store.narrator.backend.delay = 0.2
    r = await started(service)
    await service.add(r["handle"], OPENING)
    s = store.by_handle(r["handle"])
    jobs = store.narrator.stats["jobs"]
    store.delete(s.w.id)
    await wait_until(lambda: store.narrator.stats["jobs"] > jobs)  # the audio arrives after the delete
    await asyncio.sleep(0.5)
    assert not store.walk_dir(s.w.id).exists() and store.list() == []
    store.narrator.backend.delay = 0


async def test_an_export_waiting_for_the_voice_stops_when_its_walkthrough_is_deleted(service, store, tmp_path):
    store.narrator.backend.delay = 0.3
    r = await started(service, project_dir=str(tmp_path))
    await service.add(r["handle"], OPENING)
    s = store.by_handle(r["handle"])
    job = asyncio.create_task(service.export(r["handle"], format="html", path=str(tmp_path / "x.html")))
    await asyncio.sleep(0.05)
    store.delete(s.w.id)
    with pytest.raises(ValueError, match="unknown handle"):
        await job
    await asyncio.sleep(0.4)  # the speech job ends before the loop does
    store.narrator.backend.delay = 0
    assert not store.walk_dir(s.w.id).exists() and not (tmp_path / "x.html").exists()


async def test_an_mp4_export_waits_for_a_browser_on_its_way(service, store, tmp_path, monkeypatch, wait_until):
    """The user asks for a video right after the first walkthrough: the export waits for the
    download, within the same wait it gives the narration, instead of failing at once."""
    from showntell import browser, video

    monkeypatch.setattr(browser, "STATE", browser.Browser())
    browser.STATE.set("downloading", "99 MiB", 0.9)
    rendered = []

    def render(data_dir, wid, out, **kw):
        rendered.append(browser.STATE.state)
        out.write_bytes(b"mp4")
        return {"shrunk": "", "errors": []}

    monkeypatch.setattr(video, "render_mp4", render)
    r = await started(service, project_dir=str(tmp_path))
    await service.add(r["handle"], OPENING)
    await wait_until(lambda: all(x.status == "ready" for sl in store.by_handle(r["handle"]).w.slides for x in sl.says if x.text))
    job = asyncio.create_task(service.export(r["handle"], format="mp4", path=str(tmp_path / "x.mp4"), wait_s=10))
    await asyncio.sleep(0.6)
    assert rendered == [] and not job.done()
    browser.STATE.set("ready")
    out = await asyncio.wait_for(job, 5)
    assert rendered == ["ready"] and out["path"].endswith("x.mp4")


# -- live updates --------------------------------------------------------------------------------------


async def test_subscribers_hear_about_changed_slides(store):
    s = store.create("T")
    q = s.subscribe()
    s.add(OPENING)
    item = q.get_nowait()
    assert item == {"slides": {"how-caching-works"}, "meta": False}
    s.unsubscribe(q)
    s.add(BODY)
    assert q.empty()


async def test_delta_holds_changed_slides_and_order(service, store):
    r = await started(service)
    await service.add(r["handle"], OPENING + "\n" + BODY)
    s = store.by_handle(r["handle"])
    d = s.delta({"lookup"}, False)
    assert d["type"] == "delta" and d["status"] == "writing" and d["title"] == "Caching"
    assert d["order"] == ["how-caching-works", "lookup"]
    assert [x["id"] for x in d["slides"]] == ["lookup"]
    slide = d["slides"][0]
    assert set(slide) >= {"id", "rev", "kind", "title", "classes", "shown", "visual", "says"}
    assert d["questions"] == [] and d["notes"] == {}


async def test_player_reports_are_deduplicated_and_taken_once(store):
    s = store.create("T")
    s.report("Mermaid  parse\nerror")
    s.report("Mermaid parse error")
    s.report("x" * 500)
    taken = s.take_player_issues()
    assert taken[0] == "Mermaid parse error" and len(taken) == 2 and len(taken[1]) == 300
    assert s.take_player_issues() == []


async def test_speech_jobs_follow_position_in_the_walkthrough(tmp_path, idle_narrator):
    store = Store(tmp_path / "data", "http://localhost:4799", idle_narrator)
    a = store.create("Backlog")
    a.add("# A\n\n" + "\n\n".join(f"Paragraph number {i} of the backlog." for i in range(5)) + "\n")
    b = store.create("New")
    b.add("# B\n\nThe opening of the new one.\n")
    queued = []
    while idle_narrator.backlog():
        priority, _, job = idle_narrator._q.get_nowait()
        queued.append((priority, job.spoken.text))
    assert [p for p, _ in queued][:2] == [0, 0]
    assert any("new one" in t for _, t in queued[:2])


async def test_a_call_that_fails_part_way_leaves_the_walkthrough_as_it_was(service, store, monkeypatch):
    r = await started(service)
    await service.add(r["handle"], OPENING)
    s = store.by_handle(r["handle"])
    before = (len(s.w.slides), s.source)
    from showntell import build

    real = build.Builder._apply

    def boom(self, b):
        if b.kind == "code":
            raise RuntimeError("broke part way")
        return real(self, b)

    monkeypatch.setattr(build.Builder, "_apply", boom)
    with pytest.raises(RuntimeError):
        await service.add(r["handle"], BODY)
    s = store.by_handle(r["handle"])
    assert (len(s.w.slides), s.source) == before
    monkeypatch.setattr(build.Builder, "_apply", real)
    out = await service.add(r["handle"], BODY)
    assert out["slides"] == 1 and not [i for i in out["issues"] if i["severity"] == "error"]


async def test_store_evicts_oldest_finished_sessions_and_reloads_from_disk(tmp_path, idle_narrator):
    store = Store(tmp_path / "data", "http://localhost:4799", idle_narrator, max_sessions=2)
    s1 = store.create("First")
    s1.add("# First\n\nOpening one.\n")
    s1.finish(None)
    s1.w.updated = 100.0
    s1.save_now()

    s2 = store.create("Second")
    s2.add("# Second\n\nOpening two.\n")
    s2.finish(None)
    s2.w.updated = 200.0
    s2.save_now()

    s3 = store.create("Third")
    assert set(store.sessions) == {s2.w.id, s3.w.id}

    # Reloading an evicted walkthrough brings it back from disk (and evicts s2).
    reloaded = store.get(s1.w.id)
    assert reloaded is not None and reloaded is not s1
    assert reloaded.w.title == "First" and reloaded.source.startswith("# First")
    assert s2.w.id not in store.sessions


async def test_store_never_evicts_writing_or_subscribed_sessions(tmp_path, idle_narrator):
    store = Store(tmp_path / "data", "http://localhost:4799", idle_narrator, max_sessions=2)
    writing = store.create("Writing")
    sub = store.create("Subscribed")
    sub.finish(None)
    sub.save_now()
    q = sub.subscribe()
    try:
        extra = store.create("Extra")
        assert set(store.sessions) == {writing.w.id, sub.w.id, extra.w.id}
    finally:
        sub.unsubscribe(q)

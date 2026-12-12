"""Agents start the walkthrough before researching, so the opening plays while they read. The
advice has to be where an agent reads before its first call: the server instructions, the
start_walkthrough description and the plugin skill. Advice placed later in the guide was ignored."""

from __future__ import annotations

from pathlib import Path

from showntell.copy import arg_text, texts, tool_text

ROOT = Path(__file__).resolve().parents[1]


def test_instructions_say_start_first_before_the_flow():
    for overlay in ("", "hosted"):
        ins = texts("link", overlay)["instructions"]
        assert "Start first" in ins and ins.index("Start first") < ins.index("Flow:"), overlay
        assert "before reading code or researching" in ins


def test_start_description_and_opening_say_start_before_research():
    assert "Call it first, before reading files or researching" in tool_text("start_walkthrough")
    assert "hold without research" in arg_text("start_walkthrough", "opening")


def test_file_delivery_keeps_its_no_rush_flow():
    # Nothing plays before export there, so starting early buys nothing.
    assert "Start first" not in texts("file")["instructions"]


def test_skill_starts_first_and_no_longer_reads_first():
    skill = (ROOT / "claude-plugin" / "skills" / "showntell" / "SKILL.md").read_text()
    assert "## Start first" in skill and "## Read first" not in skill
    assert "before `start_walkthrough`" not in skill
    guide = texts()["guide"]
    assert "**Read first:**" not in guide and "**Read in steps:**" in guide


def test_the_opening_keeps_the_facts_the_request_gives():
    # "Names, numbers and findings wait" made an opening drop the numbers the prompt itself supplied.
    for text in (arg_text("start_walkthrough", "opening"), texts()["instructions"], texts("link", "hosted")["instructions"]):
        assert "any fact the request gives" in text
        assert "names, numbers and findings" not in text


def test_the_first_slide_comes_from_the_request_when_the_rest_needs_reading():
    # Reading for slide two kept the viewer on the title slide for 12 to 22 s after the opening.
    assert "write this one from what the request gives" in texts()["replies"]["playable"]
    for overlay in ("", "hosted"):
        assert "first one short slide, from what the request gives" in texts("link", overlay)["instructions"]
    skill = (ROOT / "claude-plugin" / "skills" / "showntell" / "SKILL.md").read_text()
    assert "build that one from what the request gives" in skill

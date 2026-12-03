"""The evaluation script's own arithmetic, without agents or a browser."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _eval():
    spec = importlib.util.spec_from_file_location("showntell_eval", ROOT / "scripts" / "eval.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_watch_speed_reports_first_sound_and_the_longest_wait():
    m = {"stalls": 3, "stallSeconds": 7.04, "longestStall": 5.27, "starts": [{"key": "a", "at": 1_000_012_340.0, "local": 0}]}
    w = _eval().watch_speed(m, run_start=1_000_000.0)
    assert w == {"first_sound_s": 12.3, "stalls": 3, "stall_s": 7.0, "longest_stall_s": 5.3}


def test_watch_speed_without_sound():
    assert _eval().watch_speed({}, run_start=0.0)["first_sound_s"] is None


def test_start_metrics_time_the_start_and_split_the_gap_to_slide_two():
    ev = _eval()
    msgs: list[dict] = []
    # first request: ToolSearch; second: a Read; third: start_walkthrough; fourth: add_slides
    for e, now, sent in [
        ({"type": "message_start", "message": {"usage": {"input_tokens": 3, "cache_read_input_tokens": 9000}}}, 2.0, 0.5),
        ({"type": "message_delta", "usage": {"output_tokens": 40}}, 3.0, 0.5),
        ({"type": "message_stop"}, 3.0, 0.5),
        ({"type": "message_start", "message": {"usage": {"input_tokens": 9100}}}, 5.0, 4.0),
        ({"type": "message_delta", "usage": {"output_tokens": 60}}, 6.0, 4.0),
        ({"type": "message_stop"}, 6.0, 4.0),
        ({"type": "message_start", "message": {"usage": {"input_tokens": 15160}}}, 12.0, 10.0),
        ({"type": "content_block_delta"}, 12.5, 10.0),
        ({"type": "message_delta", "usage": {"output_tokens": 300}}, 17.0, 10.0),
        ({"type": "message_stop"}, 17.0, 10.0),
    ]:
        ev.note_stream(msgs, e, now, sent)
    assert msgs[0] == {"sent": 0.5, "first": 2.0, "in": 9003, "out": 40, "end": 3.0}
    marks = {
        "tool_calls": [(3.0, "ToolSearch"), (3.5, "Read"), (6.0, "start_walkthrough"), (16.5, "add_slides")],
        "start_call": 6.0,
        "playable_at": 10.0,
        "opening_in_start": True,
        "messages": msgs,
    }
    m = ev.start_metrics(marks)
    assert m["start_s"] == 6.0 and m["tools_before_start"] == ["Read"]
    assert m["gap2_s"] == 6.5
    assert (m["gap2_wait_s"], m["gap2_write_s"], m["gap2_other_s"]) == (2.0, 4.5, 0.0)
    assert m["gap2_out_tokens"] == 300 and m["gap2_tools"] == []
    assert m["start_reply_tokens"] == 15160 - 9100 - 60


def test_start_metrics_skip_the_add_slides_that_carried_the_opening():
    marks = {
        "tool_calls": [(5.0, "start_walkthrough"), (8.0, "add_slides"), (15.0, "add_slides")],
        "start_call": 5.0,
        "playable_at": 9.0,
        "opening_in_start": False,
    }
    assert _eval().start_metrics(marks)["gap2_s"] == 6.0


def test_start_metrics_without_a_start_call():
    assert _eval().start_metrics({"tool_calls": [(1.0, "Read")]}) == {}


def test_seed_models_copies_finished_models_only(tmp_path):
    src, dst = tmp_path / "home" / "models", tmp_path / "eval" / "models"
    (src / "en_core_web_sm-3.8.0").mkdir(parents=True)
    (src / "en_core_web_sm-3.8.0" / "config.cfg").write_text("x")
    (src / "en_core_web_sm-3.8.0.part-abc").mkdir()  # a download still in progress
    assert _eval().seed_models(src, dst) == ["en_core_web_sm-3.8.0"]
    assert (dst / "en_core_web_sm-3.8.0" / "config.cfg").read_text() == "x"
    assert _eval().seed_models(tmp_path / "none", dst) == []


def test_tools_before_start_go_by_order_not_rounded_time():
    # tool_calls keep times rounded to 0.01 s; the start call's own time is not rounded
    marks = {"tool_calls": [(3.8, "ToolSearch"), (7.06, "start_walkthrough"), (9.0, "Read")], "start_call": 7.0629}
    assert _eval().start_metrics(marks)["tools_before_start"] == []


def test_gap_reports_the_size_of_the_slide_that_ended_it():
    marks = {
        "tool_calls": [(5.0, "start_walkthrough"), (12.0, "add_slides")],
        "adds": [(12.0, 640, 2)],
        "start_call": 5.0,
        "playable_at": 6.0,
    }
    m = _eval().start_metrics(marks)
    assert (m["gap2_chars"], m["gap2_slides"]) == (640, 2)


def test_count_slides_skips_headings_in_code():
    md = "## One\n\n```python\n# a comment\n```\n\nSpoken.\n\n### Two {.side}\n\n#nothash\n"
    assert _eval().count_slides(md) == 2


def test_residual_checks_and_summarize_report_final_issues(build):
    w, _ = build(
        "# T\n\nOpening with `foo`.\n\n"
        "## One {#one}\n\n- **A**: first\n\nFirst.\n\n"
        "## Two {#two}\n\n- **B**: second\n\nSecond.\n\n"
        "## Three {#three}\n\n- **C**: third\n\nThird.\n"
    )
    ev = _eval()
    total, codes = ev.residual_checks(w)
    assert total > 0 and "opening_code_names" in codes and "plain_run" in codes and "same_look" in codes
    summary = ev.summarize(w)
    assert summary["residual_issues"] == total
    assert summary["residual_codes"] == codes
    assert summary["statements"] == 0

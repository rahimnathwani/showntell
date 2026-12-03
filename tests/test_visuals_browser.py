"""How visuals read once drawn: a chart beside takeaways keeps its text size, parts the
narration has moved past stay readable, and a diagram shrunk too far is told how to fix it."""

from __future__ import annotations

import pytest

pytestmark = [pytest.mark.browser, pytest.mark.slow]
pytest.importorskip("playwright.sync_api")

from test_player_browser import ROOT, _at, _rpc, browser, daemon  # noqa: E402,F401  (fixtures)

MD = """# Visuals

Opening words.

## Lines added {#bars .side}
> :file-plus: Two new modules carry most of it

```chart hbar
title: Lines added per file
export.py: 172
doctor.py: 89
mlx_backend.py: 4
```

Most lines are in [export.py](#export-py), and [the backend](#mlx-backend-py) barely moved.

## Three things {#cards .cards}

- **First**: the first point
- **Second**: the second point
- **Third**: the third point

Start with [the first](#first), then [the second](#second).
"""


def _open(daemon, browser, md):  # noqa: F811
    call = _rpc(daemon)
    r = call("start", title="Visuals", frame="landscape", voice="", speed=1.0, project_dir=str(ROOT))
    call("add", handle=r["handle"], markdown=md)
    call("playable", handle=r["handle"], timeout=10)
    url = r["url"].replace("localhost", "127.0.0.1") + "/"
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    page.goto(url)
    page.wait_for_function("window.__showntell !== undefined")
    return call, r, url, page


def test_a_chart_beside_takeaways_keeps_its_text_size_and_dims_only_bars(daemon, browser):  # noqa: F811
    _, _, url, page = _open(daemon, browser, MD)
    t = _at(page, "bars", 0, 1)  # the second cue: the backend's bar
    page.goto(f"{url}?at={t:.2f}")
    page.wait_for_selector(".chart svg g.entry.active")
    page.wait_for_timeout(500)
    s = page.evaluate("""() => {
      const k = parseFloat(document.querySelector('#stage').dataset.scale || '1');
      const g = [...document.querySelectorAll('.chart g.entry.bar')].find((e) => !e.classList.contains('active'));
      const op = (e) => { let o = 1; for (let x = e; x && x.tagName !== 'svg'; x = x.parentNode) o *= parseFloat(getComputedStyle(x).opacity); return o; };
      const tk = g.querySelector('.tick');
      return { tick: parseFloat(getComputedStyle(tk).fontSize) * tk.getScreenCTM().a / k, bar: op(g.querySelector('rect')),
               label: op(g.querySelector('.tick')), value: op(g.querySelector('.vlabel')) }; }""")
    assert s["tick"] >= 20, s  # was about 15 px when the drawing was made for the whole slide
    assert 0.3 <= s["bar"] <= 0.4 and s["label"] == 1 and s["value"] >= 0.65, s
    page.close()


def test_cards_passed_stay_readable(daemon, browser):  # noqa: F811
    _, _, url, page = _open(daemon, browser, MD)
    t = _at(page, "cards", 0, 1)
    page.goto(f"{url}?at={t:.2f}")
    page.wait_for_selector(".list.cards .entry.active")
    page.wait_for_timeout(500)
    o = page.evaluate("getComputedStyle(document.querySelector('.list.cards .entry:not(.active)')).opacity")
    assert float(o) >= 0.6, o
    page.close()


def test_diagram_advice_names_a_direction_only_for_a_flowchart_running_the_wrong_way(daemon):  # noqa: F811
    call = _rpc(daemon)
    r = call("start", title="Small", frame="landscape", voice="", speed=1.0, project_dir=str(ROOT))
    tall = " --> ".join(f"n{i}[Step number {i} here]" for i in range(14))
    msgs = "\n".join(f"  A->>B: message number {i} goes across" for i in range(40))
    md = (
        f"# Small\n\nOpening words.\n\n## Tall {{#tall}}\n\n```mermaid\nflowchart TB\n  {tall}\n```\n\nThe [first](#n0).\n\n"
        f"## Sequence {{#seq}}\n\n```mermaid\nsequenceDiagram\n{msgs}\n```\n\nA long exchange.\n"
    )
    call("add", handle=r["handle"], markdown=md)
    call("playable", handle=r["handle"], timeout=10)
    f = call("finish", handle=r["handle"], questions=None)
    small = {i["slide"]: i["message"] for i in f["player_issues"] if i["code"] == "text_too_small"}
    assert "left to right (flowchart LR)" in small.get("tall", ""), small
    assert "seq" in small and "flowchart" not in small["seq"], small


def test_a_stacked_diff_is_not_wrapped_smaller(daemon, browser):  # noqa: F811
    """Long lines too wide side by side: the panes stack, and wrapping, which makes the code
    taller, is kept only if it reads larger than the stacked layout, never smaller."""
    rows = []
    for i in range(5):
        rows += [f"-x{i} = compute(" + "a" * 110 + ")", f"+x{i} = compute(" + "b" * 110 + ")"]
    block = "```diff\n@@ -1,5 +1,5 @@\n" + "\n".join(rows) + "\n```\n"
    _, _, url, page = _open(daemon, browser, f"# D\n\nOpening.\n\n## Diff {{#d}}\n\n{block}\nThe change.\n")
    page.goto(f"{url}?at=999")  # the last slide; it has no cues to seek to
    page.wait_for_selector(".diff", state="attached")
    page.wait_for_timeout(500)
    cls, scale = page.evaluate("() => { const d = document.querySelector('.diff'); return [d.className, +d.dataset.scale] }")
    assert "stacked" in cls and "wrapped" not in cls, cls
    assert scale > 0.73, scale  # wrapped, it would read at 0.72
    page.close()


def test_finish_attaches_finding_and_drawing_thumbs_and_revise_rechecks(daemon):  # noqa: F811
    call = _rpc(daemon)
    r = call("start", title="Verify", frame="landscape", voice="", speed=1.0, project_dir=str(ROOT))
    long_code = "\n".join(f"x_{i} = {i}" for i in range(42))
    svg = '<svg viewBox="0 0 1150 560"><g id="box"><rect x="100" y="100" width="200" height="100" fill="var(--panel)"/></g></svg>'
    md = (
        f"# Verify\n\nOpening words.\n\n"
        f"## Tall code {{#tall}}\n\n```python\n{long_code}\n```\n\nIt [starts](#L1).\n\n"
        f"## Picture {{#pic}}\n\n```svg\n{svg}\n```\n\nHere is [the box](#box).\n"
    )
    call("add", handle=r["handle"], markdown=md)
    call("playable", handle=r["handle"], timeout=10)
    f = call("finish", handle=r["handle"], questions=None)
    thumbs = {t["id"]: t for t in f["thumbs"]}
    assert "tall" in thumbs and "text_too_small" in thumbs["tall"]["reason"], thumbs
    assert "pic" in thumbs and thumbs["pic"]["reason"] == "drawing", thumbs

    rev = call(
        "revise",
        handle=r["handle"],
        slide="tall",
        markdown="## Short code {#tall}\n\n```python\nx_0 = 0\nx_1 = 1\n```\n\nNow it [fits](#L1).\n",
    )
    assert rev["layout_checked"] is True and rev["thumb"] and rev["thumb"]["id"] == "tall"
    assert not rev["player_issues"], rev["player_issues"]


def test_skinny_linear_chain_does_not_ping_pong_lr_tb(daemon):  # noqa: F811
    call = _rpc(daemon)
    r = call("start", title="Chain", frame="landscape", voice="", speed=1.0, project_dir=str(ROOT))
    chain = " --> ".join(f"n{i}[Step {i} with longer label]" for i in range(6))
    md = f"# Chain\n\nOpening.\n\n## Flow {{#flow}}\n\n```mermaid\nflowchart LR\n  {chain}\n```\n\nStarts at [one](#n0).\n"
    call("add", handle=r["handle"], markdown=md)
    call("playable", handle=r["handle"], timeout=10)
    f = call("finish", handle=r["handle"], questions=None)
    shape = [i for i in f["player_issues"] if i["code"] == "diagram_shape"]
    if shape:
        assert "flowchart TB" not in shape[0]["message"], shape[0]


def test_code_focus_dimming_and_diagram_active_spotlight(daemon, browser):  # noqa: F811
    md = (
        "# Spot\n\nOpening.\n\n"
        "## Code {#c}\n\n```python\na = 1\nb = 2\n```\n\nFocus on [the first](#L1).\n\n"
        "## Flow {#f}\n\n```mermaid\nflowchart LR\n  a[One] --> b[Two]\n```\n\nLook at [one](#a).\n"
    )
    _, _, url, page = _open(daemon, browser, md)
    t_code = _at(page, "c", 0, 0)
    page.goto(f"{url}?at={t_code:.2f}")
    page.wait_for_selector(".codebox.focusing .ln.hl")
    page.wait_for_timeout(450)
    op_other = page.evaluate("getComputedStyle(document.querySelector('.codebox.focusing .ln:not(.hl)')).opacity")
    assert float(op_other) < 0.6, op_other

    t_flow = _at(page, "f", 0, 0)
    page.goto(f"{url}?at={t_flow:.2f}")
    page.wait_for_selector(".diagram svg.has-active g.node.active")
    page.wait_for_timeout(500)
    op_node = page.evaluate("getComputedStyle(document.querySelector('.diagram svg.has-active g.node:not(.active)')).opacity")
    assert float(op_node) < 0.7, op_node
    page.close()

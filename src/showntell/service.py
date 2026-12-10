"""What the MCP tools do, independent of transport.

`LocalService` works on the store inside the daemon. `RemoteService` forwards the same calls
to a running daemon over its token-protected RPC route; the stdio shim uses it, so every
MCP client shares one daemon and one loaded voice model.
"""

from __future__ import annotations

import logging
import re
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from .issues import as_dict
from .model import NotFoundError
from .store import UNKNOWN_HANDLE, Store, check_questions
from .timeline import EMPTY, SCENE_LEAD, estimate_say, narration_seconds, slide_starts, timeline, timeline_total

_List = list

log = logging.getLogger("showntell")
_browser_warned = False


def _dicts(items) -> list[dict]:
    return [as_dict(i) for i in items]


class Service(Protocol):
    """Shared RPC contract implemented by LocalService (in-daemon) and RemoteService (stdio shim)."""

    async def start(
        self, title: str, frame: str, voice: str, speed: float, project_dir: str | None, theme: str = "", description: str = ""
    ) -> dict[str, Any]: ...
    async def add(self, handle: str, markdown: str) -> dict[str, Any]: ...
    async def playable(self, handle: str, timeout: float, give_up: bool = False) -> dict[str, Any]: ...
    async def revise(self, handle: str, slide: str, markdown: str) -> dict[str, Any]: ...
    async def insert(self, handle: str, after: str, markdown: str) -> dict[str, Any]: ...
    async def arrange(self, handle: str, order: _List[str] | None, remove: _List[str] | None) -> dict[str, Any]: ...
    async def finish(self, handle: str, questions: _List[str] | None, check: bool = True) -> dict[str, Any]: ...
    async def list(self) -> _List[dict[str, Any]]: ...
    async def source(self, wid: str) -> str: ...
    async def preview(self, handle: str, slides: _List[str] | None = None, short: int = 360) -> dict[str, Any]: ...
    async def export(self, handle: str, path: str = "", format: str = "mp4", max_mb: float = 0) -> dict[str, Any]: ...


class LocalService:
    def __init__(self, store: Store, layout_check: bool = False) -> None:
        self.store = store
        self.layout_check = layout_check  # draw every slide headless at finish (the daemon turns this on)

    def speech_status(self) -> dict:
        n = self.store.narrator
        return {"ready": n.ready, "state": n.status.state, "describe": n.status.describe()}

    async def start(
        self,
        title: str,
        frame: str,
        voice: str,
        speed: float,
        project_dir: str | None,
        theme: str = "",
        description: str = "",
        user=None,
    ) -> dict:
        root = None
        if self.store.hosted:
            from .hosted import say

            if project_dir:
                raise ValueError(say("no_project_dir", "This server cannot read project_dir {given}.", given=project_dir))
            self._check_room(user)
        elif project_dir:
            p = Path(project_dir).expanduser()
            if not p.is_dir():
                raise ValueError(f"project_dir {project_dir} is not a folder")
            root = str(p.resolve())
        s = self.store.create(title, frame, voice, speed, root, theme, description, owner=user)
        self.store.narrator.wake()
        return {"handle": s.handle, "url": s.url, "frame": s.w.frame, "root": root, "voice": s.w.voice, "speech": self.speech_status()}

    def _check_room(self, user) -> None:
        """Hosted: room for one more walkthrough under the user's limits."""
        from .hosted import WRITING_STALE_S, say

        assert self.store.hosted is not None
        lim = self.store.hosted.limits
        mine = [r for r in self.store.list(10**9, user) if r["role"] == "yours"]
        recent = time.time() - WRITING_STALE_S
        writing = [r for r in mine if r["status"] != "finished" and r["updated"] > recent]
        if len(writing) >= lim.writing:
            handles = ", ".join(f"{r['title']} ({r['handle']})" for r in writing)
            raise ValueError(
                say("writing_limit", "You have {n} walkthroughs in progress, the limit: {handles}.", n=len(writing), handles=handles)
            )
        if len(mine) >= lim.walkthroughs:
            raise ValueError(say("stored_limit", "You have {n} walkthroughs, the limit.", n=len(mine)))
        used = sum(self.store.size(r["id"]) for r in mine)
        if used >= lim.storage_gb * 1e9:
            raise ValueError(
                say("storage_limit", "Your walkthroughs use {gb:.1f} GB, the limit is {limit:g} GB.", gb=used / 1e9, limit=lim.storage_gb)
            )

    async def add(self, handle: str, markdown: str, user=None) -> dict:
        s = self.store.by_handle(handle, user)
        r = s.add(markdown)
        r["issues"] = _dicts(r["issues"] + s.take_late_issues())
        return {
            **r,
            "url": s.url,
            "frame": s.w.frame,
            "link_shared": s.w.link_shared,
            "total_slides": len(s.w.slides),
            **_counts(s),
            "player_issues": _dicts(s.take_player_issues()),
            "slide_ids": [sl.id for sl in s.w.slides],
            "speech": self.speech_status(),
        }

    async def playable(self, handle: str, timeout: float, give_up: bool = False, user=None) -> dict:
        """Wait up to `timeout` for the opening narration. Marks the link shared once it is,
        or at once with `give_up`, so later calls stop waiting."""
        s = self.store.by_handle(handle, user)
        if timeout > 0:
            status = await s.wait_playable(timeout)
        else:
            first = s.first_say()
            status = first.status if first is not None else "empty"
        if give_up and status == "pending":
            s.w.link_shared = True
        # The counts after the wait: an add's reply that waited for the opening reports these.
        out: dict[str, Any] = {"status": status, "url": s.url, "speech": self.speech_status(), "frame": s.w.frame, **_counts(s)}
        if status == "error":
            first = s.first_say()
            out["error"] = first.error if first else ""
        if status in ("ready", "error"):
            out["guide"] = not s.w.guide_sent
            first_time = not s.w.link_shared or not s.w.guide_sent
            s.w.link_shared = True
            s.w.guide_sent = True
            if first_time:
                s._changed(set(), meta=True)
                if status == "ready":
                    self.store.on_playable(s)
        return out

    async def revise(self, handle: str, slide: str, markdown: str, user=None) -> dict:
        s = self.store.by_handle(handle, user)
        had_layout_issue = slide in s.had_player_issues
        was_finished = s.w.status == "finished"
        r = s.revise(slide, markdown)
        if s.w.slides and s.w.slides[0].id == slide:  # the poster shows the title slide; finish draws a new one
            (self.store.walk_dir(s.w.id) / "poster.png").unlink(missing_ok=True)
        r["issues"] = _dicts(r["issues"] + s.take_late_issues())
        thumb = None
        layout_checked = False
        if self.layout_check and not r.get("staged") and (was_finished or had_layout_issue):
            checked, thumb = await self._check_slide_layout(s, r["slide"])
            layout_checked = thumb is not None
            if layout_checked and not any(i.get("slide") == r["slide"] for i in checked):
                s.had_player_issues.discard(r["slide"])
        player_issues = _dicts(s.take_player_issues())
        return {
            **r,
            "url": s.url,
            "player_issues": player_issues,
            "thumb": thumb,
            "layout_checked": layout_checked,
        }

    async def insert(self, handle: str, after: str, markdown: str, user=None) -> dict:
        s = self.store.by_handle(handle, user)
        r = s.insert(after, markdown)
        r["issues"] = _dicts(r["issues"] + s.take_late_issues())
        return {**r, "url": s.url, "total_slides": len(s.w.slides), **_counts(s), "player_issues": _dicts(s.take_player_issues())}

    async def arrange(self, handle: str, order: _List[str] | None, remove: _List[str] | None, user=None) -> dict:
        s = self.store.by_handle(handle, user)
        first = s.w.slides[0].id if s.w.slides else ""
        r = s.arrange(order, remove)
        if s.w.slides and s.w.slides[0].id != first:  # the poster shows the title slide
            (self.store.walk_dir(s.w.id) / "poster.png").unlink(missing_ok=True)
        return {
            **r,
            "url": s.url,
            "total_slides": len(s.w.slides),
            **_counts(s),
            "issues": _dicts(s.take_late_issues()),
            "player_issues": _dicts(s.take_player_issues()),
        }

    async def finish(self, handle: str, questions: _List[str] | None, check: bool = True, user=None) -> dict:
        """Close the walkthrough. `check=False` skips drawing the slides headless, for callers
        that only wait for the audio (exporting a Markdown file)."""
        import base64

        from .checks import alike_runs, look

        s = self.store.by_handle(handle, user)
        check_questions(questions or [])  # before drawing, so a refusal is quick
        layout = self.layout_check and check
        runs = [[x.id for x in run] for run in alike_runs(s.w.slides)]
        shots: dict[str, bytes] = {}
        reasons: dict[str, str] = {}
        want = [sid for run in runs for sid in run][:ALIKE_SHOTS_MAX]
        unchecked = await self._check_layout(s, want, shots, reasons) if layout else None
        if s.deleted:  # while the slides were drawn
            raise NotFoundError(UNKNOWN_HANDLE)
        issues = s.finish(questions, unchecked=unchecked) + s.take_late_issues()
        says = [x for sl in s.w.slides for x in sl.says if x.text]
        starts = slide_starts(s.w)
        # Prioritize slides with layout findings, then alike runs, then custom drawings, preserving slide order.
        picked: set[str] = set()
        for tier in (
            [sid for sid in shots if reasons.get(sid, "") not in ("", "looks alike", "drawing")],
            [sid for sid in shots if reasons.get(sid) == "looks alike"],
            [sid for sid in shots if reasons.get(sid) == "drawing"],
        ):
            for sid in tier:
                if len(picked) >= FINISH_SHOTS_MAX:
                    break
                picked.add(sid)
        thumb_ids = [sl.id for sl in s.w.slides if sl.id in picked]
        return {
            "outline": [{"id": sl.id, "title": sl.title, "start_s": round(starts[sl.id], 1), "look": look(sl)} for sl in s.w.slides],
            "url": s.url,
            "slides": len(s.w.slides),
            "duration_s": round(timeline_total(s.w), 1),
            "pending": sum(1 for x in says if x.status == "pending"),
            "issues": _dicts(issues),
            "player_issues": _dicts(s.take_player_issues()),
            "questions": s.w.questions,
            # Runs of slides that look alike, with a small picture of each when the check drew them.
            "alike": [{"slides": run, "look": look(next(x for x in s.w.slides if x.id == run[0]))} for run in runs],
            "thumbs": [{"id": sid, "reason": reasons.get(sid, ""), "png": base64.b64encode(shots[sid]).decode()} for sid in thumb_ids],
        }

    async def list(self, user=None) -> _List[dict]:
        return self.store.list(20, user)

    async def share(
        self, handle: str, add: _List[str] | None = None, remove: _List[str] | None = None, company: bool | None = None, user=None
    ) -> dict:
        """Hosted: change who else may view a walkthrough. Takes effect on their next request,
        and ends their open live updates when access goes."""
        from .hosted import say

        if not self.store.hosted:
            raise ValueError(
                say("share_local", "Sharing is for hosted servers; on this machine the link works for anyone who can reach it.")
            )
        return self.share_session(self.store.by_handle(handle, user), add, remove, company)

    def share_session(self, s, add: _List[str] | None = None, remove: _List[str] | None = None, company: bool | None = None) -> dict:
        """The checks and the change behind both `share_walkthrough` and the page's Share control;
        the caller has already made sure the user owns `s`. All or nothing."""
        from .hosted import say
        from .identity import signs_in_as

        h = self.store.hosted
        assert h is not None
        allowed = h.allowed_domains
        shares, seen = list(s.w.shares), set(s.w.shares)
        before = set(shares)
        for raw in add or []:
            email = (raw or "").strip().lower()
            shown = raw if len(raw or "") <= 80 else raw[:77] + "..."
            if len(email) > MAX_EMAIL or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
                raise ValueError(say("share_bad_email", "{email} is not an email address.", email=shown))
            if allowed and email.rsplit("@", 1)[1] not in allowed:
                raise ValueError(say("share_domain", "{email} is outside {domains}.", email=shown, domains=", ".join(allowed)))
            if email not in seen and email != (s.w.owner.get("email") or "").lower():
                shares.append(email)
                seen.add(email)
        gone = {(x or "").strip().lower() for x in remove or []}
        shares = [x for x in shares if x not in gone]
        if len(shares) > MAX_SHARES and len(shares) > len(s.w.shares):
            raise ValueError(
                say("share_too_many", "That would share it with {n} people; the limit is {limit}.", n=len(shares), limit=MAX_SHARES)
            )
        s.w.shares = shares
        if company is not None:
            s.w.company = bool(company)
        s._changed(set(), meta=True)  # wakes open event streams, which check access again
        s.save_now()
        # Added all the same, since people may sign in later; but a share matches the address
        # someone signs in with, which for Entra is the UPN and can differ from their mail.
        unknown = [x for x in s.w.shares if x not in before and signs_in_as(h.identity, x) is False]
        return {"url": s.url, "shares": list(s.w.shares), "company": s.w.company, "unknown": unknown}

    async def _check_layout(
        self, s, shoot: _List[str] | tuple[str, ...] = (), shots: dict | None = None, reasons: dict | None = None
    ) -> tuple[str, str]:
        """Draw every slide fully revealed in headless Chromium, so the player's render and layout
        checks report before the agent stops; pictures of slides with layout findings, alike runs,
        and custom drawings go into `shots` with their reason in `reasons`.
        Returns ('', '') when it ran, or the finding to raise and why: ('no_browser', reason) when
        the browser is not ready (still downloading, off or missing), ('not_checked', reason) when
        drawing failed."""
        import asyncio

        from .capture import Capturer, CaptureUnavailable

        global _browser_warned
        ends = _end_times(s.w)
        if not ends:
            return "", ""
        limit = self.store.hosted.limits.check_s if self.store.hosted else LAYOUT_CHECK_S
        by_id = {sl.id: sl for sl in s.w.slides}
        shoot_set = set(shoot)

        async def run() -> None:
            async with self._browser(), Capturer(**self._capture_target(s, limit), short=360) as c:
                assert c.page is not None
                for i, sid in enumerate(list(ends)[:LAYOUT_CHECK_MAX]):
                    before = len(await c.page.evaluate("window.__showntell.findings || []"))
                    await c.seek_slide(sid, measure=True)
                    if i == 0:  # the settled title slide: the poster for the gallery and link previews
                        (self.store.walk_dir(s.w.id) / "poster.png").write_bytes(await c.shot())
                    findings_now = await c.page.evaluate("window.__showntell.findings || []")
                    new_f = [f for f in findings_now[before:] if f.get("slide") == sid]
                    sl = by_id.get(sid)
                    reason = ""
                    if new_f:
                        reason = ", ".join(dict.fromkeys(f.get("code", "layout") for f in new_f))
                    elif sid in shoot_set:
                        reason = "looks alike"
                    elif sl and sl.kind in ("svg", "reladraw"):
                        reason = "drawing"
                    if reason and shots is not None:
                        shots[sid] = await c.shot()
                        if reasons is not None:
                            reasons[sid] = reason
                for f in await c.page.evaluate("window.__showntell.findings || []"):
                    s.report(f)

        try:
            await asyncio.wait_for(run(), limit)
        except CaptureUnavailable as e:
            if not _browser_warned:  # once per daemon, so the log says why finish never draws
                _browser_warned = True
                log.warning("finish_walkthrough does not draw the slides: %s", e)
            return "no_browser", e.reason
        except TimeoutError:
            return "not_checked", f"drawing the slides took over {limit:g} s"
        except Exception as e:  # a broken page or browser must not fail finish
            return "not_checked", f"the headless player failed: {str(e).splitlines()[0][:200]}"
        return "", ""

    async def _check_slide_layout(self, s, sid: str) -> tuple[_List[dict], dict | None]:
        """Re-check one revised slide in headless Chromium and capture its thumbnail."""
        import asyncio
        import base64

        from .capture import Capturer, CaptureUnavailable

        ends = _end_times(s.w)
        if sid not in ends:
            return [], None
        limit = min(15.0, self.store.hosted.limits.check_s if self.store.hosted else LAYOUT_CHECK_S)
        found: list[dict] = []
        png: bytes | None = None

        async def run() -> None:
            nonlocal png
            async with self._browser(limit), Capturer(**self._capture_target(s, limit), short=360) as c:
                assert c.page is not None
                await c.seek_slide(sid, measure=True)
                png = await c.shot()
                for f in await c.page.evaluate("window.__showntell.findings || []"):
                    if f.get("slide") in ("", sid):
                        found.append(f)
                        s.report(f)

        try:
            await asyncio.wait_for(run(), limit)
        except (CaptureUnavailable, TimeoutError, Exception):
            return [], None
        thumb = {"id": sid, "png": base64.b64encode(png).decode()} if png else None
        return found, thumb

    def _browser(self, timeout: float | None = None):
        """Hosted: one of the server's few Chromium slots, held for the whole job; waits at most `timeout` s for it."""
        import contextlib

        return self.store.hosted.chromium.short(timeout) if self.store.hosted else contextlib.nullcontext()

    def _capture_target(self, s, ttl: float) -> dict:
        """Where headless Chromium opens a walkthrough. Hosted: this process's own address with a
        short session for the owner, and nothing loaded from any other origin."""
        h = self.store.hosted
        if not h:
            return {"url": s.url}
        from .identity import SESSION_COOKIE, User

        session = h.capture_session(User.from_owner(s.w.owner), ttl + 30)
        return {
            "url": f"{h.internal_url}/w/{s.w.id}/",
            "cookie": (SESSION_COOKIE, session.id),
            "only_origin": True,
            "sandbox": h.chromium_sandbox,
        }

    async def preview(self, handle: str, slides: _List[str] | None = None, short: int = 360, user=None) -> dict:
        """Pictures of slides as the viewer sees them once fully revealed, for the agent to check."""
        import asyncio
        import base64

        from .capture import CaptureUnavailable, capture_slides_async

        s = self.store.by_handle(handle, user)
        ends = _end_times(s.w)
        order = list(ends)
        want = [x for x in (slides or order) if x in ends]
        unknown = [x for x in (slides or []) if x not in ends]
        if len(want) > PREVIEW_MAX:
            want = want[-PREVIEW_MAX:] if not slides else want[:PREVIEW_MAX]
        limit = h.limits.check_s if (h := self.store.hosted) else None
        try:
            if not want:
                shots = []
            else:
                async with self._browser(limit):
                    t = self._capture_target(s, limit or 0)
                    shoot = capture_slides_async(t.pop("url"), want, short=short, measure=True, **t)
                    shots = await (asyncio.wait_for(shoot, limit) if limit else shoot)
        except CaptureUnavailable as e:
            raise ValueError(str(e)) from e
        except TimeoutError:
            raise ValueError(f"drawing the slides took over {limit or 0:g} s") from None
        return {
            "url": s.url,
            "slides": [
                {
                    "id": sid,
                    "title": next(x.title for x in s.w.slides if x.id == sid),
                    "at_s": round(shot[0], 1),
                    "png": base64.b64encode(shot[1]).decode(),
                }
                for sid, shot in zip(want, shots, strict=True)
                if shot  # a slide revised away while the picture was being drawn
            ],
            "unknown": unknown,
            "player_issues": _dicts(s.take_player_issues()),
        }

    async def export(
        self, handle: str, path: str = "", format: str = "mp4", max_mb: float = 0, wait_s: float | None = None, user=None
    ) -> dict:
        """Write the walkthrough to a file the agent can attach: an MP4, or one HTML page that plays
        offline. A relative or empty `path` is in the project folder. Waits for the narration first.
        Hosted: the file stays on the server, in the walkthrough's folder, for its owner to download,
        and each user and walkthrough has one export under way at a time."""
        h = self.store.hosted
        if not h:
            return await self._export(handle, path, format, max_mb, wait_s, user)
        s = self.store.by_handle(handle, user)
        async with h.chromium.exporting(((s.w.owner.get("iss"), s.w.owner.get("sub")), s.w.id)) as job:
            return await self._export(handle, path, format, max_mb, wait_s, user, job=job)

    async def _export(self, handle: str, path: str, format: str, max_mb: float, wait_s: float | None, user, job=None) -> dict:
        import asyncio
        import functools

        from .export import export_html
        from .video import render_mp4

        wait_s = EXPORT_WAIT_S if wait_s is None else wait_s
        s = self.store.by_handle(handle, user)
        if format not in ("mp4", "html"):
            raise ValueError("format must be mp4 or html")
        h = self.store.hosted
        if h:
            from .hosted import say

            if path:
                raise ValueError(say("no_export_path", "This server cannot save to {given}.", given=path))
            out = self.store.walk_dir(s.w.id) / "exports" / f"{_slug(s.w.title)}.{format}"
            out.parent.mkdir(parents=True, exist_ok=True)
        else:
            out = export_path(s.w.title, s.w.root, path, format)
        says = [x for sl in s.w.slides for x in sl.says if x.text]
        if not says:
            raise ValueError("nothing to export yet: the walkthrough has no narration")
        t0 = time.monotonic()
        while not s.deleted and any(x.status == "pending" for x in says) and time.monotonic() - t0 < wait_s:
            await asyncio.sleep(0.5)
        if s.deleted:  # while waiting for the voice
            raise NotFoundError(UNKNOWN_HANDLE)
        pending = sum(1 for x in says if x.status == "pending")
        if pending:
            raise ValueError(f"{pending} paragraph(s) are still being voiced after {wait_s:.0f} s; try again shortly")
        silent = sum(1 for x in says if x.status != "ready")
        if format == "mp4":  # a browser on its way, within the same wait: the first export can come soon after install
            from .browser import PENDING, STATE

            while STATE.state in PENDING and time.monotonic() - t0 < wait_s:
                await asyncio.sleep(0.5)
        s.save_now()  # the exporters read the saved state
        data_dir = self.store.data_dir
        # Hosted: one browser, no requests beyond the export's own server, and a time limit.
        hosted_kw = {"workers": 1, "only_origin": True, "sandbox": h.chromium_sandbox} if h else {}
        try:
            if format == "mp4":
                render = functools.partial(render_mp4, data_dir, s.w.id, out, quiet=True, max_bytes=int(max_mb * 1e6), **hosted_kw)
                if h:
                    assert job is not None
                    r = await job.run(render, h.limits.export_min * 60)
                else:
                    r = await asyncio.to_thread(render)
                shrunk, errors = r["shrunk"], r["errors"]
            else:
                await asyncio.to_thread(export_html, data_dir, s.w.id, out)
                shrunk, errors = "", []
                size = out.stat().st_size
                if max_mb and size > max_mb * 1e6:
                    out.unlink()
                    raise SystemExit(f"the page is {size / 1e6:.1f} MB, over the {max_mb:g} MB limit; export an MP4 instead")
        except SystemExit as e:  # the exporters stop the command line this way
            raise ValueError(str(e)) from None
        except TimeoutError:
            limit_min = h.limits.export_min if h else 0
            raise ValueError(f"the export took over {limit_min:g} minutes") from None
        finally:
            if s.deleted and h:  # deleted while rendering: leave nothing of it behind
                shutil.rmtree(self.store.walk_dir(s.w.id), ignore_errors=True)
        if s.deleted:
            raise NotFoundError(UNKNOWN_HANDLE)
        extra = {"download": f"{s.store.base_url}/w/{s.w.id}/exports/{out.name}"} if h else {}
        return {
            **extra,
            "path": str(out),
            "format": format,
            "bytes": out.stat().st_size,
            "duration_s": round(timeline_total(s.w), 1),
            "shrunk": shrunk,
            "silent": silent,
            "errors": errors,
            "seconds": round(time.monotonic() - t0, 1),
        }

    async def source(self, wid: str, user=None) -> str:
        s = self.store.owned(wid, user)
        if s is None:
            raise NotFoundError(f"no walkthrough {wid}")
        return s.source


class RemoteService:
    """Forwards calls to the daemon's `/api/rpc/{method}` route."""

    def __init__(self, base: str, token: str, reconnect: Callable[[], tuple[str, str]] | None = None) -> None:
        import httpx

        self.base = base.rstrip("/")
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(70.0, connect=5.0), headers={"Authorization": f"Bearer {token}"})
        # The daemon now, (base, token), started if need be. A stdio client lives as long as its
        # agent session, and the daemon it found at the start may since have been stopped or
        # replaced: then nothing answers, or a new daemon refuses the old token.
        self.reconnect = reconnect

    async def _call(self, method: str, http_timeout: float | None = None, **kw: Any) -> Any:
        import asyncio

        import httpx

        timeout = http_timeout if http_timeout is not None else httpx.USE_CLIENT_DEFAULT
        try:
            r = await self.client.post(f"{self.base}/api/rpc/{method}", json=kw, timeout=timeout)
        except httpx.ConnectError:
            if not self.reconnect:
                raise
            r = None
        # Neither a refused connection nor a refused token ran the call, so sending it again is safe.
        if self.reconnect and (r is None or r.status_code == 403):
            base, token = await asyncio.to_thread(self.reconnect)
            self.base = base.rstrip("/")
            self.client.headers["Authorization"] = f"Bearer {token}"
            r = await self.client.post(f"{self.base}/api/rpc/{method}", json=kw, timeout=timeout)
        assert r is not None
        try:
            data = r.json()
        except ValueError:  # a plain-text refusal, or not the daemon at all
            data = {"error": f"daemon error {r.status_code}: {r.text.strip()[:200]}"}
        if r.status_code != 200:
            raise ValueError(data.get("error", f"daemon error {r.status_code}"))
        return data["result"]

    async def start(
        self, title: str, frame: str, voice: str, speed: float, project_dir: str | None, theme: str = "", description: str = ""
    ) -> dict[str, Any]:
        return await self._call(
            "start", title=title, frame=frame, voice=voice, speed=speed, project_dir=project_dir, theme=theme, description=description
        )

    async def add(self, handle: str, markdown: str) -> dict[str, Any]:
        return await self._call("add", handle=handle, markdown=markdown)

    async def playable(self, handle: str, timeout: float, give_up: bool = False) -> dict[str, Any]:
        return await self._call("playable", handle=handle, timeout=timeout, give_up=give_up)

    async def revise(self, handle: str, slide: str, markdown: str) -> dict[str, Any]:
        return await self._call("revise", handle=handle, slide=slide, markdown=markdown)

    async def insert(self, handle: str, after: str, markdown: str) -> dict[str, Any]:
        return await self._call("insert", handle=handle, after=after, markdown=markdown)

    async def arrange(self, handle: str, order: _List[str] | None, remove: _List[str] | None) -> dict[str, Any]:
        return await self._call("arrange", handle=handle, order=order, remove=remove)

    async def finish(self, handle: str, questions: _List[str] | None, check: bool = True) -> dict[str, Any]:
        if check:  # a daemon from before `check` still takes the call
            return await self._call("finish", handle=handle, questions=questions)
        return await self._call("finish", handle=handle, questions=questions, check=False)

    async def list(self) -> _List[dict[str, Any]]:
        return await self._call("list")

    async def source(self, wid: str) -> str:
        return await self._call("source", wid=wid)

    async def preview(self, handle: str, slides: _List[str] | None = None, short: int = 360) -> dict[str, Any]:
        return await self._call("preview", handle=handle, slides=slides, short=short)

    async def export(self, handle: str, path: str = "", format: str = "mp4", max_mb: float = 0) -> dict[str, Any]:
        # Rendering takes a while: about a tenth of the video's length, plus waiting for the voice.
        return await self._call("export", http_timeout=EXPORT_WAIT_S + 900, handle=handle, path=path, format=format, max_mb=max_mb)


RPC_METHODS = {"start", "add", "playable", "revise", "insert", "arrange", "finish", "list", "source", "preview", "export"}
EXPORT_WAIT_S = 300.0  # for the narration to finish voicing before an export
MAX_SHARES = 100  # people one walkthrough is shared with, by address; beyond that, the whole company
MAX_EMAIL = 254  # characters in an address (RFC 5321)
PREVIEW_MAX = 12
LAYOUT_CHECK_MAX = 60  # slides drawn by the finish-time layout check
LAYOUT_CHECK_S = 25.0
ALIKE_SHOTS_MAX = 6  # pictures of alike slides in the finish reply
FINISH_SHOTS_MAX = 8  # total pictures (findings, alike runs, drawings) in the finish reply


def _counts(s) -> dict:
    """Narration paragraphs, how many are voiced, and the narration's length so far."""
    says = [x for sl in s.w.slides for x in sl.says if x.text]
    return {
        "total_says": len(says),
        "voiced": sum(1 for x in says if x.status == "ready"),
        "narration_s": round(narration_seconds(s.w), 1),
    }


def _end_times(w) -> dict[str, float]:
    """Slide id -> a moment when the slide shows alone with everything on it revealed: after its
    last paragraph (the player reveals all once the narration is over) and before the next slide
    starts coming in, SCENE_LEAD before its first word. Pictures are taken by `revealedAt` in
    timeline.js, the same rule on the page's own timeline; this is the estimate from here."""
    starts = slide_starts(w)
    spoken: dict[str, float] = {}  # slide id -> when its last paragraph ends
    for t, slide, say in timeline(w):
        spoken[slide.id] = t + estimate_say(say)
    order = [sl.id for sl in w.slides]
    total = timeline_total(w)
    out = {}
    for i, sid in enumerate(order):
        start = starts[sid]
        end = starts[order[i + 1]] if i + 1 < len(order) else total
        lo = spoken.get(sid, start + EMPTY)
        hi = end - SCENE_LEAD if i + 1 < len(order) else end
        # A slide ending on a pause has no silence after it; just before the next one comes in,
        # every cue has fired.
        out[sid] = lo + min(0.1, (hi - lo) / 2) if hi > lo else max(start, end - 0.05)
    return out


def _slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60].strip("-") or "walkthrough"


def export_path(title: str, root: str | None, path: str, format: str) -> Path:
    """Where an export goes: `path` (relative ones inside the project folder), else a file named
    after the title in the project folder. The suffix must match the format."""
    if path:
        p = Path(path).expanduser()
        if not p.is_absolute():
            if not root:
                raise ValueError("a relative path needs a project folder; pass an absolute path")
            p = Path(root) / p
    else:
        if not root:
            raise ValueError("no project folder to save in; pass an absolute path")
        p = Path(root) / f"{_slug(title)}.{format}"
    p = p.resolve()
    want = (".mp4",) if format == "mp4" else (".html", ".htm")
    if p.suffix.lower() not in want:
        raise ValueError(f"path must end in {want[0]} for format {format}")
    if p.is_dir():
        raise ValueError(f"{p} is a folder")
    if not p.parent.is_dir():
        raise ValueError(f"folder {p.parent} does not exist")
    return p


def mmss(seconds: float | None) -> str:
    s = round(seconds or 0)
    return f"{s // 60}:{s % 60:02d}"


def now() -> float:
    return time.time()

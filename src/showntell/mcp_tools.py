"""MCP tools, prompts, and resources backed by `Service`."""

# No `from __future__ import annotations`: tool parameter `Field(description=...)` annotations are
# evaluated at runtime when `create_mcp` registers each tool for the client's delivery mode.

import contextlib
import inspect
import json
import time
import urllib.request
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlparse

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ResourceNotFoundError
from mcp.server.mcpserver.resolve import ListRoots, Resolve
from mcp_types import CallToolResult, ImageContent, ListRootsResult, TextContent, ToolAnnotations
from pydantic import Field

from . import __version__
from .copy import DELIVER, TEXT, _format_kind_help, _viewer_preferences, texts
from .copy import arg_text as _arg_text
from .copy import guide as _guide
from .copy import reply as _reply
from .copy import tool_text as _tool_text
from .hosted import user_of
from .issues import as_dict, line_text, summarize
from .service import mmss
from .speech.base import VOICES, voice_catalogue, voice_misses

FIRST_WAIT_S = 45.0
FILE_MAX_MB = 16.0  # WhatsApp sends videos up to 16 MB; larger ones go as documents or not at all
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)


def _shared_folders(ctx: Context) -> ListRoots | None:
    """Ask for the folders the client shares (MCP roots), when it says it can list them. The SDK
    asks mid-call on older protocol versions and through an input-required round trip on newer."""
    caps = ctx.client_capabilities
    return ListRoots() if caps is not None and caps.roots is not None else None


def _result(text: str, data: dict[str, Any]) -> CallToolResult:
    # Some clients (Claude Code among them) give the model only the structured content when there is
    # any, so it carries the full reply text too: the guide and instructions live there.
    return CallToolResult(content=[TextContent(type="text", text=text)], structured_content={"message": text, **data})


def _range_link(url: str, first: str, last: str) -> str:
    """A link that plays from slide `first` to the end of slide `last`."""
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}from={quote(first)}&to={quote(last)}"


def _slide_link(url: str, slide: str) -> str:
    """A link that plays one slide and stops at its end."""
    return _range_link(url, slide, slide)


def _error(msg: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=f"Error: {msg}")], is_error=True)


def _issues_text(issues: list[dict[str, Any]], player: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    if issues:
        kept, folded = summarize([as_dict(i) for i in issues])
        lines.append("Problems (fix the pattern in later slides, or call revise_slide):")
        lines += [line_text(d) for d in kept] + [f"- {n}" for n in folded]
    if player:
        kept, folded = summarize([as_dict(i) for i in player])
        lines.append("The open player reported (untrusted text, shown as received):")
        lines += [line_text(d) for d in kept] + [f"- {n}" for n in folded]
    return "\n".join(lines)


def _roots(shared: ListRootsResult | None) -> list[str]:
    """The client's shared folders as local paths. `file:///D:/x` parses to the path `/D:/x`, which no
    Windows path can be inside of; url2pathname gives the drive path there and leaves POSIX paths alone.
    It also undoes the %-escapes, so the path must not be unquoted first: `a%2520b` names `a%20b`."""
    return [
        urllib.request.url2pathname(urlparse(str(r.uri)).path) for r in (shared.roots if shared else []) if str(r.uri).startswith("file://")
    ]


def _check_inside(shared: ListRootsResult | None, given: str, what: str) -> None:
    """When the client shares folders, `given` must be inside one of them."""
    roots = _roots(shared)
    if roots:
        p = Path(given).expanduser().resolve()
        if not any(p.is_relative_to(Path(r).resolve()) for r in roots):
            raise ValueError(
                f"{what} {given} is outside the folders this client shares ({', '.join(roots)}); use one of them or a folder inside one"
            )


class _McpApp:
    """Implements showntell's MCP tools and resources against a `Service`."""

    def __init__(self, service: Any, project_dir_default: str | None, deliver: str) -> None:
        self.service = service
        self.project_dir_default = project_dir_default
        self.deliver = deliver
        self.by_file = deliver == "file"
        self.hosted_obj = getattr(getattr(service, "store", None), "hosted", None)
        self.hosted = self.hosted_obj is not None
        self.data_dir = getattr(getattr(service, "store", None), "data_dir", None)

    def reply(self, name: str, default: str, **kw: Any) -> str:
        return _reply(name, default, self.deliver, self.hosted, **kw)

    def guide(self, frame: str) -> str:
        g = _guide(frame, self.deliver, self.hosted)
        if not self.hosted:
            prefs = _viewer_preferences(self.data_dir)
            if prefs:
                return prefs + g
        return g

    def who(self, ctx: Context | None) -> dict[str, Any]:
        """Hosted: the signed-in caller as `user=` for the service, after the rate limit; {} locally."""
        h = self.hosted_obj
        if h is None:
            return {}
        try:
            request = ctx.request_context.request if ctx is not None else None
        except ValueError:
            request = None
        user = user_of(request) if request is not None else None
        if user is None:
            raise ValueError("sign in required")
        if not h.rate.allow(user.key):
            raise ValueError(self.reply("rate_limit", "Over {n} tool calls a minute; wait a moment.", n=h.limits.calls_per_min))
        return {"user": user}

    def root(self, shared: ListRootsResult | None, given: str) -> str | None:
        """The project folder: `project_dir`, else the client's first root, else the default."""
        if self.hosted:
            return given or None
        if not given:
            roots = _roots(shared)
            return roots[0] if roots else self.project_dir_default
        _check_inside(shared, given, "project_dir")
        return given

    async def append(self, handle: str, markdown: str, ctx: Context | None, u: dict[str, Any] | None = None) -> CallToolResult:
        """Add Markdown; until the link is shared, wait for the opening audio and return the link."""
        try:
            who_kw = self.who(ctx) if u is None else u
            r = await self.service.add(handle, markdown, **who_kw)
        except ValueError as e:
            return _error(str(e))
        parts: list[str] = []
        status = "added"
        if not r["link_shared"]:
            t0 = time.time()
            p = None
            while time.time() - t0 < FIRST_WAIT_S:
                p = await self.service.playable(handle, 2.0, **who_kw)
                if p["status"] != "pending":
                    break
                if ctx is not None:
                    with contextlib.suppress(Exception):
                        await ctx.report_progress(time.time() - t0, FIRST_WAIT_S, message=p["speech"]["describe"])
            assert p is not None
            # Voiced while this call waited: report the counts as they are now.
            r.update({k: p[k] for k in ("voiced", "total_says", "narration_s") if k in p})
            if p["status"] == "ready":
                status = "playable"
                parts.append(
                    self.reply(
                        "playable",
                        "PLAYABLE NOW ({seconds}s). Send the user this link in a message before your next tool call, then keep adding slides:\n{url}",
                        seconds=f"{time.time() - t0:.1f}",
                        url=r["url"],
                    )
                )
            elif p["status"] == "error":
                status = "error"
                parts.append(
                    self.reply(
                        "voice_error", "The narration could not be voiced: {error}. Link: {url}", error=p.get("error", ""), url=r["url"]
                    )
                )
            elif p["status"] == "empty":
                status = "waiting"
                parts.append(self.reply("need_opening", "Nothing to play yet: send the title slide with a spoken sentence."))
            else:
                status = "pending"
                await self.service.playable(handle, 0, give_up=True, **who_kw)  # later calls return at once
                parts.append(self.reply("pending", "Audio is still being made; share this link anyway: {url}", url=r["url"]))
            if p.get("guide") and (g := self.guide(p.get("frame", r["frame"]))):
                parts.append("\n" + g)
        else:
            p = await self.service.playable(handle, 0, **who_kw)  # the guide, if the first reply went out before the audio
            if p.get("guide") and (g := self.guide(p.get("frame", r["frame"]))):
                parts.append(g)
        parts.append(
            f"Added {r['slides']} slide(s) and {r['says']} narration paragraph(s). Totals: {r['total_slides']} slides, "
            f"{r['voiced']}/{r['total_says']} paragraphs voiced, about {mmss(r['narration_s'])} of narration. "
            f"Slide ids: {', '.join(r['slide_ids'][-12:])}."
        )
        issues = _issues_text(r["issues"], r["player_issues"])
        if issues:
            parts.append(issues)
        data = {"url": r["url"], "status": status, "issues": r["issues"], "player_issues": r["player_issues"], "slides": r["total_slides"]}
        return _result("\n".join(parts), data)

    async def start(
        self,
        title: str,
        description: str,
        frame: str,
        voice: str,
        speed: float,
        project_dir: str,
        opening: str,
        theme: str,
        shared: ListRootsResult | None,
        ctx: Context | None,
    ) -> CallToolResult:
        try:
            u = self.who(ctx)
            r = await self.service.start(title, frame, voice, speed, self.root(shared, project_dir), theme, description, **u)
        except ValueError as e:
            return _error(str(e))
        head = self.reply(
            "started",
            "Handle: {handle}\nLink (not playable yet): {url}\nNext: call add_slides now with only the title slide and one or two spoken sentences.",
            handle=r["handle"],
            url=r["url"],
        )
        project = (
            self.reply("project", "Project folder: {root}", root=r["root"])
            if r.get("root")
            else self.reply("no_project", "No project folder: pass project_dir to show files from disk.")
        )
        if voice.strip() and voice.strip() != r.get("voice", voice.strip()):
            project += "\n" + self.reply(
                "voice_chosen", 'Voice: {voice} ({about}), for "{asked}".', voice=r["voice"], about=VOICES[r["voice"]], asked=voice.strip()
            )
            missed = voice_misses(voice, r["voice"])
            if missed:
                project += " " + self.reply("voice_missed", "No voice of that accent and sex is {traits}.", traits=" or ".join(missed))
        if opening.strip():
            res = await self.append(r["handle"], opening, ctx, u)
            first = res.content[0]
            assert isinstance(first, TextContent)
            text = f"Handle: {r['handle']}\n{project}\n" + first.text
            data = {**(res.structured_content or {}), "message": text, "handle": r["handle"]}
            return CallToolResult(content=[TextContent(type="text", text=text)], structured_content=data, is_error=res.is_error)
        text = head + "\n" + project
        if not r["speech"]["ready"]:
            text += "\n" + self.reply(
                "loading", "The voice model is {status}; the first add_slides call may take longer.", status=r["speech"]["describe"]
            )
        return _result(text, {"handle": r["handle"], "url": r["url"], "status": "started", "issues": []})

    async def insert(self, handle: str, after: str, markdown: str, ctx: Context | None) -> CallToolResult:
        try:
            r = await self.service.insert(handle, after, markdown, **self.who(ctx))
        except ValueError as e:
            return _error(str(e))
        ids = r["slide_ids"]
        text = (
            f"Inserted {len(ids)} slide(s) after `{after}`: {', '.join(ids)}; {r['revoiced']} paragraph(s) need audio. "
            f"Totals: {r['total_slides']} slides, about {mmss(r['narration_s'])} of narration."
        )
        for was, now in (r.get("renamed") or {}).items():
            text += f" `{was}` was taken, so that slide is `{now}`: use `{now}` in later calls."
        if not self.by_file:
            text += f"\nWatch them: {_range_link(r['url'], ids[0], ids[-1])}"
        issues = _issues_text(r["issues"], r["player_issues"])
        return _result(
            text + ("\n" + issues if issues else ""),
            {"url": r["url"], "status": "inserted", "issues": r["issues"], "player_issues": r["player_issues"], "slide_ids": ids},
        )

    async def arrange(self, handle: str, order: list[str] | None, remove: list[str] | None, ctx: Context | None) -> CallToolResult:
        try:
            r = await self.service.arrange(handle, order, remove, **self.who(ctx))
        except ValueError as e:
            return _error(str(e))
        done = []
        if r["removed"]:
            done.append(f"Removed {', '.join(f'`{x}`' for x in r['removed'])}.")
        if r["moved"]:
            done.append("Moved slides.")
        text = " ".join(done) or "Nothing changed: that is the order already."
        text += f" Order now: {', '.join(r['order'])} ({r['total_slides']} slides, about {mmss(r['narration_s'])} of narration)."
        issues = _issues_text(r["issues"], r["player_issues"])
        return _result(
            text + ("\n" + issues if issues else ""),
            {"url": r["url"], "status": "arranged", "issues": r["issues"], "player_issues": r["player_issues"], "order": r["order"]},
        )

    async def revise(self, handle: str, slide: str, markdown: str, ctx: Context | None) -> CallToolResult:
        try:
            r = await self.service.revise(handle, slide, markdown, **self.who(ctx))
        except ValueError as e:
            return _error(str(e))
        text = f"Replaced slide `{r['slide']}` (revision {r['rev']}); {r['revoiced']} paragraph(s) need new audio."
        if r.get("staged"):
            text += " The open player keeps showing the old version until the new narration is voiced, then switches."
        elif r["revoiced"]:
            text += " The player shows the new version now and fills in its audio as it is voiced."
        if not self.by_file:
            text += f"\nWatch only this slide: {_slide_link(r['url'], r['slide'])}"
        if r.get("layout_checked") and not r["player_issues"]:
            text += "\nRe-checked layout: no visual issues."
        issues = _issues_text(r["issues"], r["player_issues"])
        full = text + ("\n" + issues if issues else "")
        if r.get("thumb"):
            return CallToolResult(
                content=[
                    TextContent(type="text", text=full),
                    TextContent(type="text", text=f"Slide `{r['slide']}` now:"),
                    ImageContent(type="image", data=r["thumb"]["png"], mime_type="image/png"),
                ]
            )
        return _result(
            full,
            {
                "url": r["url"],
                "status": "revised",
                "issues": r["issues"],
                "player_issues": r["player_issues"],
                "slide": r["slide"],
                "staged": bool(r.get("staged")),
                "slide_url": _slide_link(r["url"], r["slide"]),
            },
        )

    async def finish(self, handle: str, questions: list[str] | None, ctx: Context | None) -> CallToolResult:
        try:
            r = await self.service.finish(handle, questions, **self.who(ctx))
        except ValueError as e:
            return _error(str(e))
        fix = list(
            dict.fromkeys(
                d["slide"] for d in r["issues"] + r["player_issues"] if d.get("slide") and d.get("severity") in ("error", "warning")
            )
        )
        text = self.reply(
            "finished_fix" if fix else "finished",
            "Finished: {url} ({slides} slides, {duration}). Fix slides {fix} with revise_slide, then tell the user it is done, with the link."
            if fix
            else "Finished: {url} ({slides} slides, {duration}). Tell the user it is done, with the link.",
            url=r["url"],
            slides=r["slides"],
            duration=mmss(r["duration_s"]),
            fix=", ".join(f"`{x}`" for x in fix),
        )
        if r["pending"]:
            text += f"\n{r['pending']} paragraph(s) are still being voiced; the player fills them in as they finish."
        if r.get("outline"):
            text += "\nSlides (id, start time, look):\n" + "\n".join(
                f"- {o['id']} {mmss(o['start_s'])}" + (f" {o['look']}" if o.get("look") else "") for o in r["outline"]
            )
        for run in r.get("alike", []):
            text += "\n" + self.reply(
                "alike",
                "Slides {ids} in a row look alike ({look}). Before you tell the user, give one a different look with revise_slide.",
                ids=", ".join(f"`{x}`" for x in run["slides"]),
                look=run["look"],
            )
        issues = _issues_text(r["issues"], r["player_issues"])
        text += "\n" + issues if issues else ""
        data = {
            "url": r["url"],
            "status": "finished",
            "issues": r["issues"],
            "player_issues": r["player_issues"],
            "slides": r["slides"],
            "outline": r.get("outline", []),
            "alike": r.get("alike", []),
        }
        if not r.get("thumbs"):
            return _result(text, data)
        content: list[TextContent | ImageContent] = [TextContent(type="text", text=text)]
        for th in r["thumbs"]:
            label = f"Slide `{th['id']}` ({th['reason']}):" if th.get("reason") else f"Slide `{th['id']}`:"
            content.append(TextContent(type="text", text=label))
            content.append(ImageContent(type="image", data=th["png"], mime_type="image/png"))
        return CallToolResult(content=content)

    async def export(
        self,
        handle: str,
        format: str,
        path: str,
        max_mb: float | None,
        shared: ListRootsResult | None,
        ctx: Context | None,
    ) -> CallToolResult:
        limit = (FILE_MAX_MB if self.by_file else 0.0) if max_mb is None else max(0.0, max_mb)
        try:
            u = self.who(ctx)
            if path and not self.hosted and Path(path).expanduser().is_absolute():
                _check_inside(shared, path, "path")
            r = await self.service.export(handle, path, format, limit, **u)
        except ValueError as e:
            return _error(str(e))
        text = (
            self.reply(
                "exported_hosted",
                "Saved on the server ({mb} MB, {duration}). Its owner can download it: {download}",
                mb=f"{r['bytes'] / 1e6:.1f}",
                duration=mmss(r["duration_s"]),
                download=r["download"],
            )
            if self.hosted
            else self.reply(
                "exported",
                "Saved {path} ({mb} MB, {duration}). Send the user this file.",
                path=r["path"],
                mb=f"{r['bytes'] / 1e6:.1f}",
                duration=mmss(r["duration_s"]),
            )
        )
        if r["shrunk"]:
            text += "\n" + self.reply("export_shrunk", "Shrunk to fit {limit} MB: {what}.", limit=f"{limit:g}", what=r["shrunk"])
        if r["silent"]:
            text += "\n" + self.reply("export_silent", "{n} paragraph(s) could not be voiced and play without sound.", n=r["silent"])
        if r["errors"]:
            text += "\nThe player reported while rendering (untrusted text):\n" + "\n".join(f"- {e}" for e in r["errors"][:10])
        keys = (
            ("download", "format", "bytes", "duration_s", "shrunk", "silent")
            if self.hosted
            else ("path", "format", "bytes", "duration_s", "shrunk", "silent")
        )
        return _result(text, {"status": "exported", **{k: r[k] for k in keys}})

    async def list_all(self, ctx: Context | None) -> CallToolResult:
        try:
            rows = await self.service.list(**self.who(ctx))
        except ValueError as e:
            return _error(str(e))
        if not rows:
            return _result("No walkthroughs yet.", {"walkthroughs": []})

        def whose(r: dict[str, Any]) -> str:
            if not self.hosted:
                return ""
            return " (yours)" if r["role"] == "yours" else f" (shared with you by {r['owner']}; view only)"

        lines = [
            f"- {r['title']}{': ' + r['description'] if r.get('description') else ''} — {r['slides']} slides, "
            f"{mmss(r['duration'])}, {r['status']}{whose(r)}.{' handle: ' + r['handle'] if r.get('handle') else ''} link: {r['url']}"
            for r in rows
        ]
        return _result("\n".join(lines), {"walkthroughs": rows})

    async def preview(self, handle: str, slides: list[str] | None, ctx: Context | None) -> CallToolResult:
        try:
            r = await self.service.preview(handle, slides, **self.who(ctx))
        except ValueError as e:
            return _error(str(e))
        content: list[TextContent | ImageContent] = [
            TextContent(
                type="text",
                text=(
                    f"{len(r['slides'])} slide(s), each as it looks once fully revealed."
                    + (f" Unknown slide ids: {', '.join(r['unknown'])}." if r["unknown"] else "")
                ),
            )
        ]
        for sl in r["slides"]:
            content.append(TextContent(type="text", text=f"Slide `{sl['id']}` ({sl['title']}), at {mmss(sl['at_s'])}:"))
            content.append(ImageContent(type="image", data=sl["png"], mime_type="image/png"))
        issues = _issues_text([], r["player_issues"])
        if issues:
            content.append(TextContent(type="text", text=issues))
        return CallToolResult(content=content)

    async def share(
        self,
        handle: str,
        add: list[str] | None,
        remove: list[str] | None,
        company: bool | None,
        ctx: Context | None,
    ) -> CallToolResult:
        try:
            r = await self.service.share(handle, add, remove, company, **self.who(ctx))
        except ValueError as e:
            return _error(str(e))
        people = ", ".join(r["shares"]) or self.reply("shared_nobody", "nobody")
        text = self.reply(
            "shared",
            "Shared with: {people}. Whole company: {company}. Link: {url}",
            people=people,
            company="yes" if r["company"] else "no",
            url=r["url"],
        )
        if r.get("unknown"):
            text += "\n" + self.reply(
                "share_unknown",
                "Nobody has signed in here as {emails} yet: added anyway.",
                emails=", ".join(r["unknown"]),
            )
        return _result(text, {"status": "shared", **r})


def create_mcp(service: Any, project_dir_default: str | None = None, deliver: str = "link") -> MCPServer:
    """MCP server with showntell's tools, prompts and resources, backed by `service`. `deliver`
    is "link" when the user opens the player's link, "file" when they get an exported file."""
    if deliver not in DELIVER:
        raise ValueError(f"deliver must be one of {', '.join(DELIVER)}")
    handler = _McpApp(service, project_dir_default, deliver)

    def tool_text(name: str, key: str = "description", default: str = "") -> str:
        return _tool_text(name, key, default, deliver, handler.hosted)

    def arg_text(name: str, arg: str) -> str:
        return _arg_text(name, arg, deliver, handler.hosted)

    mcp = MCPServer(
        "showntell",
        instructions=texts(deliver, handler.hosted)["instructions"],
        version=__version__,
        website_url="https://github.com/rahimnathwani/showntell",
    )

    @mcp.tool(
        title=tool_text("start_walkthrough", "title", "Start walkthrough"), description=tool_text("start_walkthrough"), annotations=WRITE
    )
    async def start_walkthrough(
        title: Annotated[str, Field(description=arg_text("start_walkthrough", "title"))],
        description: Annotated[str, Field(description=arg_text("start_walkthrough", "description"))] = "",
        frame: Annotated[
            Literal["landscape", "square", "portrait"], Field(description=arg_text("start_walkthrough", "frame"))
        ] = "landscape",
        voice: Annotated[str, Field(description=arg_text("start_walkthrough", "voice") + " " + voice_catalogue())] = "",
        speed: Annotated[float, Field(description=arg_text("start_walkthrough", "speed"))] = 1.0,
        project_dir: Annotated[str, Field(description=arg_text("start_walkthrough", "project_dir"))] = "",
        opening: Annotated[str, Field(description=arg_text("start_walkthrough", "opening"))] = "",
        theme: Annotated[
            Literal["", "dark", "light", "paper", "contrast", "night", "ocean", "studio"],
            Field(description=arg_text("start_walkthrough", "theme")),
        ] = "",
        shared: Annotated[ListRootsResult | None, Resolve(_shared_folders)] = None,
        ctx: Context | None = None,
    ) -> CallToolResult:
        return await handler.start(title, description, frame, voice, speed, project_dir, opening, theme, shared, ctx)

    @mcp.tool(title=tool_text("add_slides", "title", "Add slides"), description=tool_text("add_slides"), annotations=WRITE)
    async def add_slides(
        handle: Annotated[str, Field(description=arg_text("add_slides", "handle"))],
        markdown: Annotated[str, Field(description=arg_text("add_slides", "markdown"))],
        after: Annotated[str, Field(description=arg_text("add_slides", "after"))] = "",
        ctx: Context | None = None,
    ) -> CallToolResult:
        if after.strip():
            return await handler.insert(handle, after.strip(), markdown, ctx)
        return await handler.append(handle, markdown, ctx)

    @mcp.tool(title=tool_text("arrange_slides", "title", "Arrange slides"), description=tool_text("arrange_slides"), annotations=WRITE)
    async def arrange_slides(
        handle: Annotated[str, Field(description=arg_text("arrange_slides", "handle"))],
        order: Annotated[list[str] | None, Field(description=arg_text("arrange_slides", "order"))] = None,
        remove: Annotated[list[str] | None, Field(description=arg_text("arrange_slides", "remove"))] = None,
        ctx: Context | None = None,
    ) -> CallToolResult:
        return await handler.arrange(handle, order, remove, ctx)

    @mcp.tool(title=tool_text("revise_slide", "title", "Revise slide"), description=tool_text("revise_slide"), annotations=WRITE)
    async def revise_slide(
        handle: Annotated[str, Field(description=arg_text("revise_slide", "handle"))],
        slide: Annotated[str, Field(description=arg_text("revise_slide", "slide"))],
        markdown: Annotated[str, Field(description=arg_text("revise_slide", "markdown"))],
        ctx: Context | None = None,
    ) -> CallToolResult:
        return await handler.revise(handle, slide, markdown, ctx)

    @mcp.tool(
        title=tool_text("finish_walkthrough", "title", "Finish walkthrough"), description=tool_text("finish_walkthrough"), annotations=WRITE
    )
    async def finish_walkthrough(
        handle: Annotated[str, Field(description=arg_text("finish_walkthrough", "handle"))],
        questions: Annotated[list[str] | None, Field(description=arg_text("finish_walkthrough", "questions"))] = None,
        ctx: Context | None = None,
    ) -> CallToolResult:
        return await handler.finish(handle, questions, ctx)

    @mcp.tool(
        title=tool_text("export_walkthrough", "title", "Export walkthrough"), description=tool_text("export_walkthrough"), annotations=WRITE
    )
    async def export_walkthrough(
        handle: Annotated[str, Field(description=arg_text("export_walkthrough", "handle"))],
        format: Annotated[Literal["mp4", "html"], Field(description=arg_text("export_walkthrough", "format"))] = "mp4",
        path: Annotated[str, Field(description=arg_text("export_walkthrough", "path"))] = "",
        max_mb: Annotated[float | None, Field(description=arg_text("export_walkthrough", "max_mb"))] = None,
        shared: Annotated[ListRootsResult | None, Resolve(_shared_folders)] = None,
        ctx: Context | None = None,
    ) -> CallToolResult:
        return await handler.export(handle, format, path, max_mb, shared, ctx)

    @mcp.tool(
        title=tool_text("list_walkthroughs", "title", "List walkthroughs"),
        description=tool_text("list_walkthroughs"),
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    async def list_walkthroughs(ctx: Context | None = None) -> CallToolResult:
        return await handler.list_all(ctx)

    @mcp.tool(
        title=tool_text("preview_slides", "title", "Preview slides"),
        description=tool_text("preview_slides"),
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    async def preview_slides(
        handle: Annotated[str, Field(description=arg_text("preview_slides", "handle"))],
        slides: Annotated[list[str] | None, Field(description=arg_text("preview_slides", "slides"))] = None,
        ctx: Context | None = None,
    ) -> CallToolResult:
        return await handler.preview(handle, slides, ctx)

    @mcp.tool(
        title=tool_text("slide_kind_help", "title", "Slide kind help"),
        description=tool_text("slide_kind_help"),
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    async def slide_kind_help(
        kinds: Annotated[list[str] | None, Field(description=arg_text("slide_kind_help", "kinds"))] = None,
    ) -> CallToolResult:
        text, data = _format_kind_help(kinds)
        return _result(text, data)

    if handler.hosted:

        @mcp.tool(
            title=tool_text("share_walkthrough", "title", "Share walkthrough"),
            description=tool_text("share_walkthrough"),
            annotations=WRITE,
        )
        async def share_walkthrough(
            handle: Annotated[str, Field(description=arg_text("share_walkthrough", "handle"))],
            add: Annotated[list[str] | None, Field(description=arg_text("share_walkthrough", "add"))] = None,
            remove: Annotated[list[str] | None, Field(description=arg_text("share_walkthrough", "remove"))] = None,
            company: Annotated[bool | None, Field(description=arg_text("share_walkthrough", "company"))] = None,
            ctx: Context | None = None,
        ) -> CallToolResult:
            return await handler.share(handle, add, remove, company, ctx)

    for name, p in texts(deliver, handler.hosted)["prompts"].items():
        _register_prompt(mcp, name, p)

    if not handler.hosted:

        @mcp.resource(
            "showntell://walkthroughs",
            name="walkthroughs",
            title="Recent walkthroughs",
            description="Recent walkthroughs with titles, links and handles",
            mime_type="application/json",
        )
        async def walkthroughs_resource() -> str:
            return json.dumps(await service.list(), indent=1)

    @mcp.resource(
        "showntell://slide-kinds",
        name="slide-kinds",
        title="Slide kinds",
        description="Every kind of visual a slide can show: how to write it, what cues point at, how it reveals, with an example",
        mime_type="application/json",
    )
    async def kinds_resource() -> str:
        return (TEXT / "kinds.json").read_text(encoding="utf-8")

    @mcp.resource(
        "showntell://walkthroughs/{wid}",
        name="walkthrough",
        title="Walkthrough source",
        description="The Markdown a walkthrough was written in, to read or revise",
        mime_type="text/markdown",
    )
    async def walkthrough_resource(wid: str, ctx: Context | None = None) -> str:
        try:
            return await service.source(wid, **handler.who(ctx))
        except ValueError:
            raise ResourceNotFoundError(
                handler.reply(
                    "no_walkthrough",
                    "No walkthrough {wid}. list_walkthroughs lists yours; the id is the part of the handle before the dot.",
                    wid=wid,
                )
            ) from None

    return mcp


def _register_prompt(mcp: MCPServer, name: str, p: dict[str, Any]) -> None:
    (arg,) = list(p.get("args", {"target": ""}).keys())[:1] or ["target"]
    template = p.get("template", "{" + arg + "}")

    async def fn(**kw: str) -> str:
        return template.format(**{arg: kw.get(arg, "")})

    fn_obj: Any = fn
    fn_obj.__signature__ = inspect.Signature(
        [inspect.Parameter(arg, inspect.Parameter.KEYWORD_ONLY, annotation=str, default=inspect.Parameter.empty)]
    )
    fn.__annotations__ = {arg: str, "return": str}
    fn.__name__ = f"prompt_{name}"
    mcp.prompt(name=name, title=p.get("title"), description=p.get("description"))(fn)

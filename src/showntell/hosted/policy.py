"""`Hosted`: the policy of a server for a whole company (docs/hosted-design.md).

Walkthroughs have owners and shares, every user works within limits, nothing is read from the
server's disk, and headless Chromium is rationed. Each method here overrides the local-mode
answer in `showntell.policy.Policy`.
"""

# No `from __future__ import annotations`: the MCP SDK evaluates the share tool's annotations, which
# name locals of `add_tools`.

import asyncio
import collections
import contextlib
import functools
import json
import re
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

from mcp.server.mcpserver import Context
from mcp_types import CallToolResult
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ..config import Limits
from ..model import LimitError
from ..policy import Policy, Run, slug
from . import access
from .identity import SCOPE_KEY, SESSION_COOKIE, BrowserSession, Identity, User, signs_in_as

WRITING_STALE_S = 3600.0  # a walkthrough untouched this long no longer counts as in progress
MAX_SHARES = 100  # people one walkthrough is shared with, by address; beyond that, the whole company
MAX_EMAIL = 254  # characters in an address (RFC 5321)
# The owner's Share control: a row in the player's settings menu and its dialog.
SHARE_HEAD = '<link rel="stylesheet" href="{{STATIC}}/share.css">\n<script type="module" src="{{STATIC}}/share.js"></script>\n'


@functools.cache
def _texts() -> dict:
    p = Path(__file__).parent.parent / "text" / "hosted" / "replies.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}


def say(name: str, default: str, **kw) -> str:
    """Agent-facing hosted-mode text from text/hosted/replies.json."""
    template = _texts().get(name, default)
    try:
        return template.format(**kw)
    except (KeyError, IndexError):
        return default.format(**kw)


def user_of(scope_or_request: Any) -> User | None:
    """The signed-in user the guard put on a request, or None."""
    scope = getattr(scope_or_request, "scope", scope_or_request)
    return scope.get(SCOPE_KEY) if isinstance(scope, dict) else None


class RateLimiter:
    """At most `per_min` events per key in any sliding minute."""

    def __init__(self, per_min: int) -> None:
        self.per_min = per_min
        self._hits: dict[tuple, collections.deque] = {}

    def allow(self, key: tuple) -> bool:
        if self.per_min <= 0:
            return True
        now = time.monotonic()
        q = self._hits.setdefault(key, collections.deque())
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= self.per_min:
            return False
        q.append(now)
        return True


class Chromium:
    """The server's headless Chromium pages, `slots` at once. Finish checks and previews are served
    before waiting exports, and with two slots or more one is theirs alone, so exports can't starve
    them. Exports run one at a time per user and per walkthrough, and a render that outlives its
    time limit keeps its slot until its thread ends."""

    def __init__(self, slots: int) -> None:
        self.slots = max(1, slots)
        self.export_slots = max(1, self.slots - 1)
        self.busy = 0  # slots held
        self.exports = 0  # of them, by exports
        self.running: set = set()  # user keys and walkthrough ids with an export under way
        self._waiting: list[tuple[bool, asyncio.Future]] = []  # (is an export, granted), oldest first

    def _grant(self) -> None:
        while self.busy < self.slots:
            pick = next((w for w in self._waiting if not w[0]), None)
            if pick is None and self.exports < self.export_slots:
                pick = next(iter(self._waiting), None)
            if pick is None:
                return
            self._waiting.remove(pick)
            self.busy += 1
            self.exports += pick[0]
            pick[1].set_result(None)

    def _release(self, export: bool) -> None:
        self.busy -= 1
        self.exports -= export
        self._grant()

    async def _acquire(self, export: bool) -> None:
        w = (export, asyncio.get_running_loop().create_future())
        self._waiting.append(w)
        self._grant()
        try:
            await w[1]
        except BaseException:
            if w[1].done() and not w[1].cancelled():
                self._release(export)  # granted just as the wait was given up
            elif w in self._waiting:
                self._waiting.remove(w)
            raise

    @contextlib.asynccontextmanager
    async def short(self, timeout: float | None = None):
        """A slot for a finish check or a preview, waiting at most `timeout` seconds for it."""
        try:
            await asyncio.wait_for(self._acquire(False), timeout)
        except TimeoutError:
            raise ValueError(say("chromium_busy", "The server's browsers stayed busy for {s:g} s; try again shortly.", s=timeout)) from None
        try:
            yield
        finally:
            self._release(False)

    @contextlib.asynccontextmanager
    async def exporting(self, keys: tuple):
        """One export at a time for each of `keys` (the user, the walkthrough), refused at once
        while one is under way. Yields an `Export` that renders in a slot."""
        if any(k in self.running for k in keys):
            raise ValueError(
                say(
                    "export_busy",
                    "Not exported: another export of yours is still running. Wait for it, then call export_walkthrough again.",
                )
            )
        self.running.update(keys)
        job = Export(self)
        try:
            yield job
        finally:
            job.then(lambda: self.running.difference_update(keys))


class Export:
    """One export's render: a thread in an export slot. The slot, and the export's keys, stay held
    until the thread ends, even when the call gave up on it."""

    def __init__(self, chromium: Chromium) -> None:
        self.chromium = chromium
        self.thread: asyncio.Future | None = None

    async def run(self, render, timeout: float):
        """`render()` in a thread, within `timeout` seconds including the wait for a slot."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        await asyncio.wait_for(self.chromium._acquire(True), timeout)
        self.thread = asyncio.ensure_future(asyncio.to_thread(render))
        # Past a time limit the render runs on, Chromium and ffmpeg with it: the slot is free only when it ends.
        self.thread.add_done_callback(lambda t: (t.cancelled() or t.exception(), self.chromium._release(True)))
        return await asyncio.wait_for(asyncio.shield(self.thread), max(0.0, deadline - loop.time()))

    def then(self, after) -> None:
        """Call `after` once the render has ended, now if it has or never started."""
        if self.thread is None or self.thread.done():
            after()
        else:
            self.thread.add_done_callback(lambda _: after())


@dataclass
class Hosted(Policy):
    """Limits, who is calling, and how headless Chromium reaches the pages."""

    limits: Limits
    identity: Identity
    internal_url: str  # where this process listens, for its own Chromium
    public_url: str
    allowed_domains: list[str] = field(default_factory=list)
    rate: RateLimiter | None = None
    chromium_sandbox: bool = True  # Chromium's own sandbox for the checks and exports; off only in tests
    _chromium: Chromium | None = None

    overlay = "hosted"  # text/hosted/: nothing tells the agent to point at files, git or images
    files = False
    single_user = False

    def __post_init__(self) -> None:
        self.rate = self.rate or RateLimiter(self.limits.calls_per_min)

    @property
    def check_s(self) -> float:
        return self.limits.check_s

    @property
    def chromium(self) -> Chromium:
        """Chromium pages open at once, server-wide."""
        if self._chromium is None:
            self._chromium = Chromium(self.limits.browsers)
        return self._chromium

    def capture_session(self, owner: User, ttl: float) -> BrowserSession:
        """A short browser session for the owner, so headless Chromium can open their page."""
        return self.identity.sessions.create(owner, ttl=ttl)

    def say(self, name: str, default: str, **kw: Any) -> str:
        return say(name, default, **kw)

    # -- who ----------------------------------------------------------------------------

    def user_of(self, request: Any) -> User | None:
        return user_of(request)

    def caller(self, request: Any) -> dict[str, Any]:
        """The signed-in caller as `user=` for the service, after the rate limit."""
        user = user_of(request) if request is not None else None
        if user is None:
            raise ValueError("sign in required")
        assert self.rate is not None
        if not self.rate.allow(user.key):
            raise ValueError(say("rate_limit", "Over {n} tool calls a minute; wait a moment.", n=self.limits.calls_per_min))
        return {"user": user}

    def owns(self, w: Any, user: Any) -> bool:
        return access.owns(w, user)

    def can_view(self, w: Any, user: Any) -> bool:
        return access.can_view(w, user)

    def may_delete(self, store: Any, wid: str, user: Any) -> bool:
        return store.owned(wid, user) is not None

    def list_row(self, row: dict[str, Any], summary: dict[str, Any], user: Any) -> dict[str, Any] | None:
        """Only what `user` may see, with its `role` ("yours" or "shared"); shared ones carry no handle."""
        role = access.role(summary, user)
        if not role:
            return None
        row = {**row, "role": role, "owner": summary["owner"].get("email", "")}
        if role != "yours":
            del row["handle"]
        return row

    def may_stream(self, store: Any, session: Any, user: Any, request: Any) -> bool:
        """Ends a stream on a removed share, signing out, an expired session or a sign-in rule the user no longer meets."""
        if store.viewable(session.w.id, user) is not session:
            return False
        now = self.identity.from_cookie(request.headers)
        if now is None or user is None or now.user.key != user.key:
            return False
        rule = getattr(self.identity.login, "allowed", None)
        return rule is None or rule(user)

    def seen(self, session: Any) -> None:
        session.w.viewed = time.time()  # retention counts from the last view
        session._schedule_save()

    # -- limits -------------------------------------------------------------------------

    def check_markdown(self, markdown: str) -> None:
        size = len(markdown.encode())
        if size > self.limits.markdown_kb * 1024:
            raise LimitError(
                say(
                    "markdown_too_big",
                    "This call carries {kb:.0f} KB of Markdown; the limit is {limit:g} KB.",
                    kb=size / 1024,
                    limit=self.limits.markdown_kb,
                )
            )

    def over_limits(self, slides: int, spoken: float) -> str:
        lim = self.limits
        if slides > lim.slides:
            return say("too_many_slides", "That would make {n} slides; the limit is {limit}.", n=slides, limit=lim.slides)
        if spoken > lim.narration_min * 60:
            return say(
                "narration_limit",
                "That would make about {minutes} of narration; the limit is {limit:g} minutes.",
                minutes=f"{int(spoken // 60)}:{int(spoken % 60):02d}",
                limit=lim.narration_min,
            )
        return ""

    def check_room(self, store: Any, user: Any) -> None:
        """Room for one more walkthrough under the user's limits."""
        lim = self.limits
        mine = [r for r in store.list(10**9, user) if r["role"] == "yours"]
        recent = time.time() - WRITING_STALE_S
        writing = [r for r in mine if r["status"] != "finished" and r["updated"] > recent]
        if len(writing) >= lim.writing:
            handles = ", ".join(f"{r['title']} ({r['handle']})" for r in writing)
            raise ValueError(
                say("writing_limit", "You have {n} walkthroughs in progress, the limit: {handles}.", n=len(writing), handles=handles)
            )
        if len(mine) >= lim.walkthroughs:
            raise ValueError(say("stored_limit", "You have {n} walkthroughs, the limit.", n=len(mine)))
        used = sum(store.size(r["id"]) for r in mine)
        if used >= lim.storage_gb * 1e9:
            raise ValueError(
                say("storage_limit", "Your walkthroughs use {gb:.1f} GB, the limit is {limit:g} GB.", gb=used / 1e9, limit=lim.storage_gb)
            )

    # -- files --------------------------------------------------------------------------

    def project_root(self, project_dir: str | None) -> str | None:
        if project_dir:
            raise ValueError(say("no_project_dir", "This server cannot read project_dir {given}.", given=project_dir))
        return None

    def export_path(self, store: Any, w: Any, path: str, format: str) -> Path:
        """The file stays on the server, in the walkthrough's folder, for its owner to download."""
        if path:
            raise ValueError(say("no_export_path", "This server cannot save to {given}.", given=path))
        out = store.walk_dir(w.id) / "exports" / f"{slug(w.title)}.{format}"
        out.parent.mkdir(parents=True, exist_ok=True)
        return out

    def export_result(self, store: Any, w: Any, out: Path) -> dict[str, Any]:
        return {"download": f"{store.base_url}/w/{w.id}/exports/{out.name}"}

    # -- headless Chromium --------------------------------------------------------------

    def browser(self, timeout: float | None = None) -> contextlib.AbstractAsyncContextManager[Any]:
        """One of the server's few Chromium slots, held for the whole job; waits at most `timeout` s for it."""
        return self.chromium.short(timeout)

    def capture_target(self, session: Any, ttl: float) -> dict[str, Any]:
        """This process's own address with a short session for the owner, and nothing loaded from any other origin."""
        s = self.capture_session(User.from_owner(session.w.owner), ttl + 30)
        return {
            "url": f"{self.internal_url}/w/{session.w.id}/",
            "cookie": (SESSION_COOKIE, s.id),
            "only_origin": True,
            "sandbox": self.chromium_sandbox,
        }

    def render_options(self) -> dict[str, Any]:
        """One browser, and no requests beyond the export's own server."""
        return {"workers": 1, "only_origin": True, "sandbox": self.chromium_sandbox}

    @contextlib.asynccontextmanager
    async def exporting(self, w: Any) -> AsyncGenerator[Run]:
        """Each user and each walkthrough has one export under way at a time, within a time limit."""
        async with self.chromium.exporting(((w.owner.get("iss"), w.owner.get("sub")), w.id)) as job:

            async def run(render: Any) -> Any:
                try:
                    return await job.run(render, self.limits.export_min * 60)
                except TimeoutError:
                    raise ValueError(f"the export took over {self.limits.export_min:g} minutes") from None

            yield run

    # -- sharing ------------------------------------------------------------------------

    def share(self, session: Any, add: list[str] | None, remove: list[str] | None, company: bool | None) -> dict[str, Any]:
        """The checks and the change behind both `share_walkthrough` and the page's Share control;
        the caller has already made sure the user owns the walkthrough. All or nothing. Takes effect
        on their next request, and ends their open live updates when access goes."""
        s = session
        allowed = self.allowed_domains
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
        unknown = [x for x in s.w.shares if x not in before and signs_in_as(self.identity, x) is False]
        return {"url": s.url, "shares": list(s.w.shares), "company": s.w.company, "unknown": unknown}

    # -- pages and tools ----------------------------------------------------------------

    def index_page(self, page: str) -> str:
        # The server voices walkthroughs itself, and its users have no showntell to run.
        page = page.replace("{{WHERE}}", "this server").replace("{{HINT}}", "Ask your agent for a walkthrough.")
        if self.identity.login_url("/") is not None:  # provider sign-in, not the dev login
            page = page.replace("</footer>", ' · <button class="signout">Sign out</button></footer>')
        return page

    def player_head(self, w: Any, user: Any) -> str:
        return SHARE_HEAD if access.owns(w, user) else ""

    def add_routes(self, mcp: Any, service: Any) -> None:

        from ..web import file_response

        store = service.store

        @mcp.custom_route("/w/{wid}/shares", methods=["GET", "POST"])
        async def shares(request: Request) -> Response:
            """The page's Share control, for the owner only: who it is shared with, and changes to that
            through the same checks as share_walkthrough."""
            s = store.owned(request.path_params["wid"], user_of(request))
            if s is None:
                return JSONResponse({"error": "not found"}, status_code=404)
            if request.method == "POST":
                try:
                    body = await request.json()
                    add, remove, company = body.get("add") or [], body.get("remove") or [], body.get("company")
                    if not all(isinstance(x, str) for x in [*add, *remove]) or company not in (None, True, False):
                        raise ValueError("bad request")
                    unknown = self.share(s, add, remove, company)["unknown"]
                except ValueError as e:
                    return JSONResponse({"error": str(e)}, status_code=400)
                except Exception:
                    return JSONResponse({"error": "bad request"}, status_code=400)
            else:
                unknown = []
            return JSONResponse(
                {
                    "shares": s.w.shares,
                    "company": s.w.company,
                    "owner": s.w.owner.get("email", ""),
                    "domains": self.allowed_domains,
                    "unknown": unknown,
                }
            )

        @mcp.custom_route("/w/{wid}/exports/{name}", methods=["GET"])
        async def exported(request: Request) -> Response:
            """An MP4 or page made by export_walkthrough, for the owner only."""
            s = store.owned(request.path_params["wid"], user_of(request))
            if s is None:
                return Response("Not found", status_code=404)
            r = file_response(store.walk_dir(s.w.id) / "exports", request.path_params["name"])
            r.headers["Cache-Control"] = "private, no-store"
            r.headers["Content-Disposition"] = "attachment"
            return r

    def add_tools(self, mcp: Any, app: Any) -> None:
        from ..mcp_tools import WRITE

        tool_text, arg_text = app.tool_text, app.arg_text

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
            try:
                r = await app.service.share(handle, add, remove, company, **app.who(ctx))
            except ValueError as e:
                return app.error(str(e))
            people = ", ".join(r["shares"]) or app.reply("shared_nobody", "nobody")
            text = app.reply(
                "shared",
                "Shared with: {people}. Whole company: {company}. Link: {url}",
                people=people,
                company="yes" if r["company"] else "no",
                url=r["url"],
            )
            if r.get("unknown"):
                text += "\n" + app.reply(
                    "share_unknown",
                    "Nobody has signed in here as {emails} yet: added anyway.",
                    emails=", ".join(r["unknown"]),
                )
            return app.result(text, {"status": "shared", **r})

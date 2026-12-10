"""Web routes, SSE live updates, audio/asset serving, and player/gallery HTML rendering."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import secrets
import signal
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse

from . import __version__, access, browser
from .hosted import user_of
from .service import RPC_METHODS, LocalService, mmss

log = logging.getLogger("showntell")
STATIC = Path(__file__).parent / "static"

# The owner's Share control in hosted mode: a row in the settings menu and its dialog.
SHARE_HEAD = '<link rel="stylesheet" href="{{STATIC}}/share.css">\n<script type="module" src="{{STATIC}}/share.js"></script>\n'


def add_routes(
    mcp: MCPServer,
    service: LocalService,
    rpc_token: str,
    started: float,
    stop: Callable[[], None] | None = None,
) -> None:
    store = service.store
    hosted = store.hosted is not None

    def session_or_404(request: Request):
        """The walkthrough for a viewer's request: in hosted mode only for its owner and those it
        is shared with, so anyone else gets the same 404 as for an id that does not exist."""
        return store.viewable(request.path_params["wid"], user_of(request))

    def seen(s) -> None:
        if hosted:  # retention counts from the last view
            s.w.viewed = time.time()
            s._schedule_save()

    @mcp.custom_route("/", methods=["GET"])
    async def index(request: Request) -> Response:
        user = user_of(request)
        h = store.hosted
        signout = h is not None and h.identity.login_url("/") is not None  # provider sign-in, not the dev login
        page = render_index(
            store.list(200, user), store.link_suffix, csrf=request.scope.get("showntell.csrf", ""), hosted=hosted, signout=signout
        )
        return HTMLResponse(page, headers={"Cache-Control": "no-store"})

    @mcp.custom_route("/w/{wid}", methods=["GET"])
    async def player_redirect(request: Request) -> Response:
        q = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(f"/w/{request.path_params['wid']}/{q}", status_code=308)

    @mcp.custom_route("/w/{wid}/", methods=["GET"])
    async def player(request: Request) -> Response:
        s = session_or_404(request)
        if not s:
            return HTMLResponse("Walkthrough not found", status_code=404)
        seen(s)
        return HTMLResponse(
            render_player(
                s.w.title,
                s.w.frame,
                s.w.report_key,
                "../../static",
                live=True,
                theme=s.w.theme,
                tokens=s.w.tokens,
                description=s.w.description,
                poster=f"{s.url}/poster.png" if (store.walk_dir(s.w.id) / "poster.png").is_file() else "",
                csrf=request.scope.get("showntell.csrf", ""),
                share=hosted and access.owns(s.w, user_of(request)),
            ),
            headers={"Cache-Control": "no-store"},
        )

    @mcp.custom_route("/w/{wid}/data.json", methods=["GET"])
    async def data(request: Request) -> Response:
        s = session_or_404(request)
        if not s:
            return JSONResponse({"error": "not found"}, status_code=404)
        seen(s)
        return JSONResponse(s.w.public(), headers={"Cache-Control": "no-store"})

    @mcp.custom_route("/w/{wid}/events", methods=["GET"])
    async def events(request: Request) -> Response:
        s = session_or_404(request)
        if not s:
            return JSONResponse({"error": "not found"}, status_code=404)
        wid, user = s.w.id, user_of(request)

        def allowed() -> bool:
            # Access is checked again on every event and keepalive, so a deleted walkthrough ends
            # the stream, and (hosted) so do a removed share, signing out, an expired session or a
            # sign-in rule the user no longer meets, within 15 s.
            if s.deleted:
                return False
            h = store.hosted
            if h is None:
                return True
            if store.viewable(wid, user) is not s:
                return False
            identity = h.identity
            now = identity.from_cookie(request.headers)
            if now is None or user is None or now.user.key != user.key:
                return False
            rule = getattr(identity.login, "allowed", None)
            return rule is None or rule(user)

        async def stream():
            q = s.subscribe()
            try:
                yield f"data: {json.dumps({'type': 'full', 'walkthrough': s.w.public()})}\n\n"
                while True:
                    try:
                        item = await asyncio.wait_for(q.get(), timeout=15)
                    except TimeoutError:
                        if not allowed():
                            return
                        yield ": keepalive\n\n"
                        continue
                    if item is None or not allowed():  # None: the server is stopping
                        return
                    await asyncio.sleep(0.05)  # coalesce bursts
                    ids, meta = set(item["slides"]), item["meta"]
                    while not q.empty():
                        more = q.get_nowait()
                        if more is None:
                            return
                        ids |= more["slides"]
                        meta = meta or more["meta"]
                    yield f"data: {json.dumps(s.delta(ids, meta))}\n\n"
            finally:
                s.unsubscribe(q)

        return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @mcp.custom_route("/w/{wid}/report", methods=["POST"])
    async def report(request: Request) -> Response:
        s = session_or_404(request)
        if not s:
            return JSONResponse({"error": "not found"}, status_code=404)
        if not secrets.compare_digest(request.headers.get("x-report-key", ""), s.w.report_key):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError
        except Exception:
            return JSONResponse({"error": "bad request"}, status_code=400)
        s.report(body)
        log.warning("player report for %s: %s", s.w.id, str(body.get("message", ""))[:200])
        return JSONResponse({"ok": True})

    @mcp.custom_route("/w/{wid}/audio/{name}", methods=["GET"])
    async def audio(request: Request) -> Response:
        s = session_or_404(request)
        name = request.path_params["name"]
        key = name.removesuffix(".wav")
        hit = next(((sl, x) for sl in s.w.slides for x in sl.says if x.key == key), None) if s else None
        if not hit:
            return Response("Not found", status_code=404)
        assert s is not None
        if not store.narrator.audio_path(key).is_file():
            # The audio cache was cleared: voice it again; the player gets an update when it is back.
            hit[1].status = "pending"
            s._voice(*hit)
            s._changed({hit[0].id})
            return Response("Being voiced again", status_code=404)
        return _file(store.narrator.cache_dir, f"{key}.wav", immutable=True, private=hosted)

    @mcp.custom_route("/w/{wid}/poster.png", methods=["GET"])
    async def poster(request: Request) -> Response:
        if not session_or_404(request):
            return Response("Not found", status_code=404)
        return _file(store.walk_dir(request.path_params["wid"]), "poster.png")

    @mcp.custom_route("/w/{wid}/assets/{name}", methods=["GET"])
    async def assets(request: Request) -> Response:
        if not session_or_404(request):
            return Response("Not found", status_code=404)
        return _file(store.walk_dir(request.path_params["wid"]) / "assets", request.path_params["name"])

    @mcp.custom_route("/w/{wid}/delete", methods=["POST"])
    async def delete(request: Request) -> Response:
        wid = request.path_params["wid"]
        if hosted and store.owned(wid, user_of(request)) is None:
            return JSONResponse({"ok": False}, status_code=404)
        ok = store.delete(wid)
        return JSONResponse({"ok": ok}, status_code=200 if ok else 404)

    if hosted:

        @mcp.custom_route("/w/{wid}/shares", methods=["GET", "POST"])
        async def shares(request: Request) -> Response:
            """The page's Share control, for the owner only: who it is shared with, and changes to that
            through the same checks as share_walkthrough."""
            h = store.hosted
            assert h is not None
            s = store.owned(request.path_params["wid"], user_of(request))
            if s is None:
                return JSONResponse({"error": "not found"}, status_code=404)
            if request.method == "POST":
                try:
                    body = await request.json()
                    add, remove, company = body.get("add") or [], body.get("remove") or [], body.get("company")
                    if not all(isinstance(x, str) for x in [*add, *remove]) or company not in (None, True, False):
                        raise ValueError("bad request")
                    unknown = service.share_session(s, add, remove, company)["unknown"]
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
                    "domains": h.allowed_domains,
                    "unknown": unknown,
                }
            )

        @mcp.custom_route("/w/{wid}/exports/{name}", methods=["GET"])
        async def exported(request: Request) -> Response:
            """An MP4 or page made by export_walkthrough, for the owner only."""
            s = store.owned(request.path_params["wid"], user_of(request))
            if s is None:
                return Response("Not found", status_code=404)
            r = _file(store.walk_dir(s.w.id) / "exports", request.path_params["name"])
            r.headers["Cache-Control"] = "private, no-store"
            r.headers["Content-Disposition"] = "attachment"
            return r

    @mcp.custom_route("/static/{path:path}", methods=["GET"])
    async def static(request: Request) -> Response:
        r = _file(STATIC, request.path_params["path"])
        if request.path_params["path"] == "embed.js" and not hosted:
            r.headers["Access-Control-Allow-Origin"] = "*"  # for pages on other sites that embed a player
        return r

    @mcp.custom_route("/health", methods=["GET"])
    async def health(request: Request) -> Response:
        n = store.narrator
        return JSONResponse(
            {
                "app": "showntell",
                "version": __version__,
                "speech": {
                    "backend": n.backend.name,
                    "fallback": getattr(n.backend, "fell_back", ""),  # why MLX was given up, if it was
                    "state": n.status.state,
                    "detail": n.status.describe(),
                    "queue": n.backlog(),
                    "speed": n.speed_factor(),
                    "stats": n.stats,
                },
                "browser": browser.STATE.as_dict(),
                "walkthroughs_open": len(store.sessions),
                "uptime_s": round(time.time() - started, 1),
                "busy": n.backlog() > 0
                or any(s.w.status == "writing" and time.time() - s.w.updated < 120 for s in store.sessions.values()),
            }
        )

    stop_fn: Callable[[], None] = stop if stop is not None else _shutdown

    @mcp.custom_route("/api/rpc/{method}", methods=["POST"])
    async def rpc(request: Request) -> Response:
        if hosted:  # the stdio shim's route; HostedGuard refuses it before it gets here
            return JSONResponse({"error": "not found"}, status_code=404)
        auth = request.headers.get("authorization", "")
        if not secrets.compare_digest(auth, f"Bearer {rpc_token}"):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        method = request.path_params["method"]
        if method == "shutdown":
            asyncio.get_running_loop().call_later(0.2, stop_fn)
            return JSONResponse({"result": "bye"})
        if method not in RPC_METHODS:
            return JSONResponse({"error": "unknown method"}, status_code=404)
        try:
            kw = await request.json()
            kw.pop("user", None)  # a caller is never named over RPC
            result = await getattr(service, method)(**kw)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        except TypeError as e:
            return JSONResponse({"error": f"bad arguments: {e}"}, status_code=400)
        return JSONResponse({"result": result})


def _shutdown() -> None:
    os.kill(os.getpid(), signal.SIGTERM)


def _file(base: Path, rel: str, immutable: bool = False, private: bool = False) -> Response:
    path = (base / rel).resolve()
    if not path.is_relative_to(base.resolve()) or not path.is_file():
        return Response("Not found", status_code=404)
    scope = "private" if private else "public"
    headers = {"Cache-Control": f"{scope}, max-age=31536000, immutable"} if immutable else {"Cache-Control": "no-cache"}
    return FileResponse(path, headers=headers)


def render_player(
    title: str,
    frame: str,
    report_key: str,
    static: str,
    live: bool,
    theme: str = "dark",
    tokens: dict[str, Any] | None = None,
    description: str = "",
    poster: str = "",
    csrf: str = "",
    share: bool = False,
) -> str:
    from .themes import THEMES, clean_tokens, style_attr

    page = (STATIC / "player.html").read_text(encoding="utf-8")
    theme = theme if theme in THEMES else "dark"
    style = html.escape(style_attr(clean_tokens(tokens or {})[0]))
    desc = html.escape(" ".join(description.split()))
    meta = f'<meta name="description" content="{desc}">\n<meta property="og:description" content="{desc}">\n' if desc else ""
    if poster:
        meta += f'<meta property="og:image" content="{html.escape(poster)}">\n'
    return (
        page.replace("{{TITLE}}", html.escape(title))
        .replace("{{DESCRIPTION}}\n", meta)
        .replace("{{FRAME}}", frame)
        .replace("{{THEME}}", theme)
        .replace("{{TOKENS}}", style)
        .replace("{{REPORT_KEY}}", report_key if live else "")
        .replace("{{CSRF}}", html.escape(csrf))
        .replace("</head>", SHARE_HEAD + "</head>" if share else "</head>")
        .replace("{{STATIC}}", static)
        .replace("{{LIVE}}", "1" if live else "0")
        .replace("{{VERSION}}", __version__)
    )


def render_index(rows: list[dict[str, Any]], suffix: str, csrf: str = "", hosted: bool = False, signout: bool = False) -> str:
    """The gallery. Hosted: the viewer's own walkthroughs, then those shared with them, which
    have no Delete button."""
    items = []
    if hosted:
        rows = [r for r in rows if r.get("role") == "yours"] + [r for r in rows if r.get("role") == "shared"]
    for r in rows:
        when = time.strftime("%d %b %Y, %H:%M", time.localtime(r["created"]))
        badge = '<span class="badge">writing</span>' if r["status"] != "finished" else ""
        desc = f'<span class="desc">{html.escape(r["description"])}</span>' if r.get("description") else ""
        thumb = f'<img class="thumb" src="/w/{r["id"]}/poster.png" alt="">' if r.get("poster") else '<span class="thumb"></span>'
        shared = hosted and r.get("role") == "shared"
        by = f" · shared by {html.escape(r.get('owner', ''))}" if shared else ""
        button = "" if shared else f'<button class="del" title="Delete" aria-label="Delete {html.escape(r["title"])}">Delete</button>'
        items.append(
            f'<li data-id="{r["id"]}">{thumb}<a href="/w/{r["id"]}/{suffix}">{html.escape(r["title"] or "Untitled")}</a>{badge}{desc}'
            f'<span class="meta">{when} · {r["slides"]} slides · {mmss(r["duration"])} · {r["frame"]}{by}</span>'
            f"{button}</li>"
        )
    body = "\n".join(items) or '<li class="empty">No walkthroughs yet. Ask your coding agent for one.</li>'
    page = (STATIC / "index.html").read_text(encoding="utf-8").replace("{{ROWS}}", body).replace("{{VERSION}}", __version__)
    # A hosted server voices them itself, and its users have no showntell to run.
    where, hint = (
        ("this server", "Ask your agent for a walkthrough.")
        if hosted
        else ("this machine", "Ask your agent for a walkthrough, or run <code>showntell play file.md</code>.")
    )
    page = page.replace("{{WHERE}}", where).replace("{{HINT}}", hint)
    if signout:
        page = page.replace("</footer>", ' · <button class="signout">Sign out</button></footer>')
    return page.replace("{{CSRF}}", html.escape(csrf))

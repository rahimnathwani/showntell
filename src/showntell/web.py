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

from . import __version__, browser
from .policy import LOCAL, Policy
from .service import RPC_METHODS, LocalService, mmss

log = logging.getLogger("showntell")
STATIC = Path(__file__).parent / "static"


def add_routes(
    mcp: MCPServer,
    service: LocalService,
    rpc_token: str,
    started: float,
    stop: Callable[[], None] | None = None,
) -> None:
    store = service.store
    policy = store.policy
    user_of = policy.user_of

    def session_or_404(request: Request):
        """The walkthrough for a viewer's request, if the policy lets them view it: anyone else
        gets the same 404 as for an id that does not exist."""
        return store.viewable(request.path_params["wid"], user_of(request))

    @mcp.custom_route("/", methods=["GET"])
    async def index(request: Request) -> Response:
        rows = store.list(200, user_of(request))
        page = render_index(rows, store.link_suffix, csrf=request.scope.get("showntell.csrf", ""), policy=policy)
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
        policy.seen(s)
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
                head=policy.player_head(s.w, user_of(request)),
            ),
            headers={"Cache-Control": "no-store"},
        )

    @mcp.custom_route("/w/{wid}/data.json", methods=["GET"])
    async def data(request: Request) -> Response:
        s = session_or_404(request)
        if not s:
            return JSONResponse({"error": "not found"}, status_code=404)
        policy.seen(s)
        return JSONResponse(s.w.public(), headers={"Cache-Control": "no-store"})

    @mcp.custom_route("/w/{wid}/events", methods=["GET"])
    async def events(request: Request) -> Response:
        s = session_or_404(request)
        if not s:
            return JSONResponse({"error": "not found"}, status_code=404)
        user = user_of(request)

        def allowed() -> bool:
            # Asked again on every event and keepalive, so a deleted walkthrough ends the stream,
            # and so does whatever the policy ends it for, within 15 s.
            return not s.deleted and policy.may_stream(store, s, user, request)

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
        return file_response(store.narrator.cache_dir, f"{key}.wav", immutable=True, private=not policy.single_user)

    @mcp.custom_route("/w/{wid}/poster.png", methods=["GET"])
    async def poster(request: Request) -> Response:
        if not session_or_404(request):
            return Response("Not found", status_code=404)
        return file_response(store.walk_dir(request.path_params["wid"]), "poster.png")

    @mcp.custom_route("/w/{wid}/assets/{name}", methods=["GET"])
    async def assets(request: Request) -> Response:
        if not session_or_404(request):
            return Response("Not found", status_code=404)
        return file_response(store.walk_dir(request.path_params["wid"]) / "assets", request.path_params["name"])

    @mcp.custom_route("/w/{wid}/delete", methods=["POST"])
    async def delete(request: Request) -> Response:
        wid = request.path_params["wid"]
        if not policy.may_delete(store, wid, user_of(request)):
            return JSONResponse({"ok": False}, status_code=404)
        ok = store.delete(wid)
        return JSONResponse({"ok": ok}, status_code=200 if ok else 404)

    policy.add_routes(mcp, service)

    @mcp.custom_route("/static/{path:path}", methods=["GET"])
    async def static(request: Request) -> Response:
        r = file_response(STATIC, request.path_params["path"])
        if request.path_params["path"] == "embed.js" and policy.single_user:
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
        if not policy.single_user:  # the stdio shim's route: one user's machine only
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


def file_response(base: Path, rel: str, immutable: bool = False, private: bool = False) -> Response:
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
    head: str = "",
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
        .replace("</head>", head + "</head>")
        .replace("{{STATIC}}", static)
        .replace("{{LIVE}}", "1" if live else "0")
        .replace("{{VERSION}}", __version__)
    )


def render_index(rows: list[dict[str, Any]], suffix: str, csrf: str = "", policy: Policy = LOCAL) -> str:
    """The gallery: the viewer's own walkthroughs, then those shared with them (rows whose
    `role` is "shared"), which have no Delete button."""
    items = []
    rows = sorted(rows, key=lambda r: r.get("role") == "shared")
    for r in rows:
        when = time.strftime("%d %b %Y, %H:%M", time.localtime(r["created"]))
        badge = '<span class="badge">writing</span>' if r["status"] != "finished" else ""
        desc = f'<span class="desc">{html.escape(r["description"])}</span>' if r.get("description") else ""
        thumb = f'<img class="thumb" src="/w/{r["id"]}/poster.png" alt="">' if r.get("poster") else '<span class="thumb"></span>'
        shared = r.get("role") == "shared"
        by = f" · shared by {html.escape(r.get('owner', ''))}" if shared else ""
        button = "" if shared else f'<button class="del" title="Delete" aria-label="Delete {html.escape(r["title"])}">Delete</button>'
        items.append(
            f'<li data-id="{r["id"]}">{thumb}<a href="/w/{r["id"]}/{suffix}">{html.escape(r["title"] or "Untitled")}</a>{badge}{desc}'
            f'<span class="meta">{when} · {r["slides"]} slides · {mmss(r["duration"])} · {r["frame"]}{by}</span>'
            f"{button}</li>"
        )
    body = "\n".join(items) or '<li class="empty">No walkthroughs yet. Ask your coding agent for one.</li>'
    page = (STATIC / "index.html").read_text(encoding="utf-8").replace("{{ROWS}}", body).replace("{{VERSION}}", __version__)
    return policy.index_page(page).replace("{{CSRF}}", html.escape(csrf))

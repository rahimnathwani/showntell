"""The rules of the place showntell runs in.

`Policy` is local mode: one person on their own machine. Every walkthrough is theirs, nothing
is limited, and code is read from their disk. Hosted mode (the `hosted` package) subclasses it
with owners, shares, limits and sign-in. `app.serve` picks one and the store carries it; the
rest of the package never asks which mode it is in, it asks the policy.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import AsyncGenerator, Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .model import Walkthrough
    from .store import Session, Store

Run = Callable[[Callable[[], Any]], Awaitable[Any]]


class Policy:
    overlay = ""  # a folder under text/ whose files replace agent-facing text, or none
    files = True  # code, git and images are read from this machine, and exports are saved to it
    single_user = True  # everyone who can reach the server is its one user

    def __deepcopy__(self, memo: dict) -> Policy:
        return self  # shared by every session and builder, never copied with them

    @property
    def check_s(self) -> float | None:
        """A time limit in seconds on drawing slides headless, or None for the caller's own."""
        return None

    def say(self, name: str, default: str, **kw: Any) -> str:
        """Agent-facing text for something this policy refuses or limits."""
        return default.format(**kw)

    # -- who ----------------------------------------------------------------------------

    def user_of(self, request: Any) -> Any:
        """The signed-in user behind a web request, or None."""
        return None

    def caller(self, request: Any) -> dict[str, Any]:
        """Who is calling an MCP tool, as keyword arguments for the service. Raises ValueError to refuse the call."""
        return {}

    def owns(self, w: Any, user: Any) -> bool:
        """Whether `user` may change the walkthrough `w` (a `Walkthrough` or its saved summary)."""
        return True

    def can_view(self, w: Any, user: Any) -> bool:
        return True

    def may_delete(self, store: Store, wid: str, user: Any) -> bool:
        return True

    def list_row(self, row: dict[str, Any], summary: dict[str, Any], user: Any) -> dict[str, Any] | None:
        """A walkthrough's row in a listing as `user` should see it, or None to leave it out."""
        return row

    def may_stream(self, store: Store, session: Session, user: Any, request: Any) -> bool:
        """Whether an open event stream may go on; asked before every event and keepalive."""
        return True

    def seen(self, session: Session) -> None:
        """A viewer opened the walkthrough's page or data."""

    # -- limits -------------------------------------------------------------------------

    def check_markdown(self, markdown: str) -> None:
        """Refuse one call's Markdown before it is parsed, by raising LimitError."""

    def over_limits(self, slides: int, spoken: float) -> str:
        """Why a walkthrough of this many slides and seconds of narration is too big, or ''."""
        return ""

    def check_room(self, store: Store, user: Any) -> None:
        """Refuse a new walkthrough for `user`, by raising ValueError."""

    # -- files --------------------------------------------------------------------------

    def project_root(self, project_dir: str | None) -> str | None:
        """The folder a new walkthrough reads code from."""
        if not project_dir:
            return None
        p = Path(project_dir).expanduser()
        if not p.is_dir():
            raise ValueError(f"project_dir {project_dir} is not a folder")
        return str(p.resolve())

    def export_path(self, store: Store, w: Walkthrough, path: str, format: str) -> Path:
        return export_path(w.title, w.root, path, format)

    def export_result(self, store: Store, w: Walkthrough, out: Path) -> dict[str, Any]:
        """What an export's reply carries beyond the path."""
        return {}

    # -- headless Chromium --------------------------------------------------------------

    def browser(self, timeout: float | None = None) -> contextlib.AbstractAsyncContextManager[Any]:
        """Held while slides are drawn for a finish check or a preview."""
        return contextlib.nullcontext()

    def capture_target(self, session: Session, ttl: float) -> dict[str, Any]:
        """Where headless Chromium opens a walkthrough, as arguments for `capture.Capturer`."""
        return {"url": session.url}

    def render_options(self) -> dict[str, Any]:
        """Extra arguments for `video.render_mp4`."""
        return {}

    @contextlib.asynccontextmanager
    async def exporting(self, w: Walkthrough) -> AsyncGenerator[Run]:
        """Held for one export. Yields what runs its render off the event loop."""

        async def run(render: Callable[[], Any]) -> Any:
            return await asyncio.to_thread(render)

        yield run

    # -- sharing ------------------------------------------------------------------------

    def share(self, session: Session, add: list[str] | None, remove: list[str] | None, company: bool | None) -> dict[str, Any]:
        raise ValueError("Sharing is for hosted servers; this one runs on the user's machine.")

    # -- pages and tools ----------------------------------------------------------------

    def index_page(self, page: str) -> str:
        """The gallery page, with its placeholders for where it runs filled in."""
        hint = "Ask your agent for a walkthrough, or run <code>showntell play file.md</code>."
        return page.replace("{{WHERE}}", "this machine").replace("{{HINT}}", hint)

    def player_head(self, w: Walkthrough, user: Any) -> str:
        """HTML added to the player page's head for this viewer."""
        return ""

    def add_routes(self, mcp: Any, service: Any) -> None:
        """Web routes of its own."""

    def add_tools(self, mcp: Any, app: Any) -> None:
        """MCP tools of its own. `app` is `mcp_tools.McpApp`."""


LOCAL = Policy()


def slug(title: str) -> str:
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
        p = Path(root) / f"{slug(title)}.{format}"
    p = p.resolve()
    want = (".mp4",) if format == "mp4" else (".html", ".htm")
    if p.suffix.lower() not in want:
        raise ValueError(f"path must end in {want[0]} for format {format}")
    if p.is_dir():
        raise ValueError(f"{p} is a folder")
    if not p.parent.is_dir():
        raise ValueError(f"folder {p.parent} does not exist")
    return p

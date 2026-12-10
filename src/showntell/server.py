"""Compatibility facade for MCP tools, web routes, and agent copy."""

from __future__ import annotations

from .copy import DELIVER, PKG, TEXT, _format_kind_help, _load_kinds, _viewer_preferences, arg_text, guide, reply, texts, tool_text
from .mcp_tools import FILE_MAX_MB, FIRST_WAIT_S, _check_inside, _roots, create_mcp
from .web import SHARE_HEAD, STATIC, add_routes, render_index, render_player

__all__ = [
    "DELIVER",
    "FILE_MAX_MB",
    "FIRST_WAIT_S",
    "PKG",
    "SHARE_HEAD",
    "STATIC",
    "TEXT",
    "_check_inside",
    "_format_kind_help",
    "_load_kinds",
    "_roots",
    "_viewer_preferences",
    "add_routes",
    "arg_text",
    "create_mcp",
    "guide",
    "render_index",
    "render_player",
    "reply",
    "texts",
    "tool_text",
]

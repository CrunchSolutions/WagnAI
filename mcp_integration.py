"""WagnAI-side adapter for MCP tools (used by agent_core.py and gui.py)."""

from __future__ import annotations

from typing import Any

from mcp_client import MCPManager

_MANAGER = MCPManager()


def ensure_mcp() -> dict[str, Any]:
    """Start configured MCP servers once; safe to call from the agent worker thread."""
    return _MANAGER.ensure_started()


def mcp_tool_definitions() -> list[dict[str, Any]]:
    """Ollama-compatible tool schemas from connected MCP servers."""
    return _MANAGER.tool_definitions()


def execute_mcp_tool(name: str, arguments: dict[str, Any]) -> str:
    """Dispatch an mcp__<server>__<tool> call and return text for the tool message."""
    return _MANAGER.execute_tool(name, arguments)


def mcp_status_text() -> str:
    return _MANAGER.status_text()


def mcp_describe() -> str:
    return _MANAGER.describe()


def mcp_status_event(status: dict[str, Any] | None = None) -> str:
    """Human-readable MCP startup summary for the GUI status/tool log."""
    info = status or mcp_status_text()
    if isinstance(info, dict):
        summary = _MANAGER.status_text()
        errors = info.get("errors") or []
        return f"{summary}: {'; '.join(str(e) for e in errors)}" if errors else summary
    return str(info)


def shutdown_mcp() -> None:
    _MANAGER.shutdown()

"""MCP client manager for WagnAI.

Discovers and calls tools from Model Context Protocol servers configured in
mcp_servers.json. Supports stdio servers (the default, including WagnAI's bundled
internet server) and Streamable HTTP servers. Uses only the Python standard library.

Tool names are exposed to Ollama as ``mcp__<server>__<tool>`` so they never collide
with WagnAI's built-in sandboxed tools.
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CLIENT_INFO = {"name": "wagnai", "version": "1.0.0"}
PROTOCOL_VERSION = "2024-11-05"


class MCPError(Exception):
    """Transport or protocol failure while talking to an MCP server."""


@dataclass
class MCPToolInfo:
    qualified_name: str
    server: str
    original_name: str
    description: str
    input_schema: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})

    def ollama_spec(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.qualified_name,
                "description": self.description,
                "parameters": self.input_schema,
            },
        }


def _json_line(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False) + "\n"


class StdioTransport:
    """Newline-delimited JSON-RPC over a subprocess's stdin/stdout."""

    def __init__(self, name: str, spec: dict[str, Any], config_dir: Path):
        self.name = name
        self.spec = spec
        self.config_dir = config_dir
        self.proc: subprocess.Popen | None = None
        self._write_lock = threading.Lock()
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._pending_lock = threading.Lock()
        self._next_id = 1
        self._reader: threading.Thread | None = None
        self._stderr_drain: threading.Thread | None = None
        self._stderr_tail: deque[str] = deque(maxlen=12)
        self._closed = False

    def _build_command(self) -> tuple[list[str], dict[str, str], Path]:
        raw_cmd = str(self.spec.get("command") or "{python}")
        python = sys.executable or "python"
        command = python if raw_cmd in ("{python}", "python", "python3") else raw_cmd

        cwd_raw = self.spec.get("cwd")
        cwd = (self.config_dir / cwd_raw).resolve() if cwd_raw else self.config_dir.resolve()
        args: list[str] = []
        for item in self.spec.get("args") or []:
            value = str(item).replace("{python}", python)
            candidate = Path(value)
            if not candidate.is_absolute() and (cwd / candidate).is_file():
                value = str((cwd / candidate).resolve())
            args.append(value)

        env = os.environ.copy()
        if self.spec.get("allow_private"):
            env["WAGNAI_MCP_ALLOW_PRIVATE"] = "1"
        for key, value in (self.spec.get("env") or {}).items():
            env[str(key)] = str(value).replace("{python}", python)
        return [command, *args], env, cwd

    def start(self) -> None:
        cmd, env, cwd = self._build_command()
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0  # type: ignore[attr-defined]
        try:
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(cwd),
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creationflags,
            )
        except OSError as exc:
            raise MCPError(f"Could not start '{self.name}': {exc}") from exc

        self._reader = threading.Thread(target=self._read_stdout, name=f"mcp-{self.name}-out", daemon=True)
        self._stderr_drain = threading.Thread(target=self._read_stderr, name=f"mcp-{self.name}-err", daemon=True)
        self._reader.start()
        self._stderr_drain.start()

    def _read_stdout(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    self._stderr_tail.append(f"non-JSON from server: {line[:160]}")
                    continue
                if isinstance(message, dict) and "id" in message and "method" not in message:
                    with self._pending_lock:
                        waiter = self._pending.get(message["id"])
                    if waiter is not None:
                        waiter.put(message)
        except (OSError, ValueError):
            pass
        finally:
            # Unblock any pending requests if the server died.
            with self._pending_lock:
                for waiter in self._pending.values():
                    waiter.put({"error": {"message": "MCP server process exited"}})

    def _read_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        try:
            for line in self.proc.stderr:
                text = line.strip()
                if text:
                    self._stderr_tail.append(text)
        except (OSError, ValueError):
            pass

    def _diagnostics(self) -> str:
        tail = " | ".join(self._stderr_tail[-3:])
        return tail[:400] if tail else "no stderr output"

    def _send(self, payload: dict[str, Any]) -> None:
        if self._closed or self.proc is None or self.proc.stdin is None:
            raise MCPError(f"MCP server '{self.name}' is not running")
        try:
            with self._write_lock:
                self.proc.stdin.write(_json_line(payload))
                self.proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise MCPError(f"Failed writing to '{self.name}': {exc} ({self._diagnostics()})") from exc

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._send(payload)

    def request(self, method: str, params: dict[str, Any] | None = None, timeout: float = 30.0) -> Any:
        with self._pending_lock:
            req_id = self._next_id
            self._next_id += 1
            waiter: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
            self._pending[req_id] = waiter
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        try:
            self._send(payload)
            try:
                response = waiter.get(timeout=timeout)
            except queue.Empty as exc:
                raise MCPError(f"'{self.name}' timed out on {method} ({self._diagnostics()})") from exc
        finally:
            with self._pending_lock:
                self._pending.pop(req_id, None)

        if "error" in response:
            err = response["error"]
            msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            raise MCPError(f"'{self.name}' returned error on {method}: {msg}")
        if "result" not in response:
            raise MCPError(f"'{self.name}' sent an invalid response to {method}")
        return response["result"]

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.proc is not None:
            if self.proc.stdin:
                try:
                    self.proc.stdin.close()
                except OSError:
                    pass
            try:
                self.proc.terminate()
                self.proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    self.proc.kill()
                except OSError:
                    pass
            for stream in (self.proc.stdout, self.proc.stderr):
                if stream:
                    try:
                        stream.close()
                    except OSError:
                        pass
            self.proc = None


class StreamableHTTPTransport:
    """MCP Streamable HTTP transport (POST JSON-RPC, optional SSE response)."""

    def __init__(self, name: str, spec: dict[str, Any]):
        self.name = name
        self.spec = spec
        self.url = str(spec.get("url") or "")
        self.session_id: str | None = None
        self._next_id = 1
        self._lock = threading.Lock()
        self._closed = False

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "User-Agent": "WagnAI-MCP-Client/1.0",
        }
        for key, value in (self.spec.get("headers") or {}).items():
            headers[str(key)] = str(value)
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        return headers

    def _post(self, payload: dict[str, Any], timeout: float = 30.0) -> tuple[int, str, str]:
        if not self.url:
            raise MCPError(f"MCP server '{self.name}' has no url")
        body = _json_line(payload).encode("utf-8")
        request = urllib.request.Request(self.url, data=body, headers=self._headers(), method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as resp:
                sid = resp.headers.get("Mcp-Session-Id")
                if sid:
                    self.session_id = sid
                content_type = resp.headers.get("Content-Type", "")
                text = resp.read(4_000_000).decode("utf-8", errors="replace")
                return int(resp.status), content_type, text
        except urllib.error.HTTPError as exc:
            detail = exc.read(2000).decode("utf-8", errors="replace")
            raise MCPError(f"'{self.name}' HTTP {exc.code}: {detail[:300]}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise MCPError(f"'{self.name}' HTTP request failed: {exc}") from exc

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._post(payload)

    def request(self, method: str, params: dict[str, Any] | None = None, timeout: float = 30.0) -> Any:
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
            payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
            if params is not None:
                payload["params"] = params
            _status, content_type, text = self._post(payload, timeout=timeout)

        messages: list[dict[str, Any]] = []
        if "text/event-stream" in content_type.lower():
            for line in text.splitlines():
                if line.startswith("data:"):
                    chunk = line[5:].strip()
                    if chunk:
                        try:
                            messages.append(json.loads(chunk))
                        except json.JSONDecodeError:
                            continue
        elif text.strip():
            try:
                messages.append(json.loads(text))
            except json.JSONDecodeError as exc:
                raise MCPError(f"'{self.name}' returned non-JSON on {method}: {exc}") from exc

        for message in messages:
            if message.get("id") != req_id:
                continue
            if "error" in message:
                err = message["error"]
                msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                raise MCPError(f"'{self.name}' returned error on {method}: {msg}")
            return message.get("result", {})
        raise MCPError(f"'{self.name}' sent no response for {method}")

    def close(self) -> None:
        if self._closed or not self.session_id:
            return
        self._closed = True
        try:
            request = urllib.request.Request(
                self.url, headers=self._headers(), method="DELETE"
            )
            urllib.request.urlopen(request, timeout=3).close()
        except Exception:
            pass


class InProcessTransport:
    """JSON-RPC transport calling an in-process handler (no subprocess/unpack)."""

    def __init__(self, name: str, spec: dict[str, Any]):
        self.name = name
        self.handler = spec["handler"]
        self.allow_private = bool(spec.get("allow_private"))
        self._lock = threading.Lock()
        self._next_id = 1
        self._closed = False

    def _call(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        if not self.allow_private:
            return self.handler(payload)
        previous = os.environ.get("WAGNAI_MCP_ALLOW_PRIVATE")
        os.environ["WAGNAI_MCP_ALLOW_PRIVATE"] = "1"
        try:
            return self.handler(payload)
        finally:
            if previous is None:
                os.environ.pop("WAGNAI_MCP_ALLOW_PRIVATE", None)
            else:
                os.environ["WAGNAI_MCP_ALLOW_PRIVATE"] = previous

    def start(self) -> None:
        pass

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._call(payload)

    def request(self, method: str, params: dict[str, Any] | None = None, timeout: float = 30.0) -> Any:
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
            payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
            if params is not None:
                payload["params"] = params
        response = self._call(payload)
        if response is None:
            return {}
        if "error" in response:
            err = response["error"]
            msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            raise MCPError(f"'{self.name}' returned error on {method}: {msg}")
        return response.get("result", {})

    def close(self) -> None:
        self._closed = True


class MCPConnection:
    def __init__(self, name: str, spec: dict[str, Any], config_dir: Path):
        self.name = name
        self.transport: StdioTransport | StreamableHTTPTransport | InProcessTransport
        if callable(spec.get("handler")):
            self.transport = InProcessTransport(name, spec)
        elif spec.get("url"):
            self.transport = StreamableHTTPTransport(name, spec)
        else:
            self.transport = StdioTransport(name, spec, config_dir)
        self.tools: dict[str, MCPToolInfo] = {}
        self.error: str | None = None

    def start(self) -> None:
        self.transport.start()
        try:
            result = self.transport.request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": CLIENT_INFO,
                },
                timeout=20.0,
            )
            try:
                self.transport.notify("notifications/initialized")
            except MCPError:
                pass  # Some simple servers don't need the notification.
            self._load_tools()
        except Exception as exc:
            self.error = str(exc)
            self.transport.close()
            raise

    def _load_tools(self) -> None:
        result = self.transport.request("tools/list", {}, timeout=20.0)
        for raw in result.get("tools") or []:
            name = str(raw.get("name") or "")
            if not name:
                continue
            schema = raw.get("inputSchema") or {"type": "object", "properties": {}}
            if not isinstance(schema, dict):
                schema = {"type": "object", "properties": {}}
            info = MCPToolInfo(
                qualified_name="",
                server=self.name,
                original_name=name,
                description=str(raw.get("description") or f"MCP tool {name}"),
                input_schema=schema,
            )
            self.tools[name] = info

    @staticmethod
    def _content_to_text(result: dict[str, Any]) -> tuple[str, bool]:
        blocks = result.get("content") or []
        parts: list[str] = []
        for block in blocks:
            if not isinstance(block, dict):
                parts.append(str(block))
                continue
            kind = block.get("type")
            if kind == "text":
                parts.append(str(block.get("text") or ""))
            elif kind == "image":
                parts.append(f"[image: {block.get('mimeType', 'unknown')}, base64 omitted]")
            elif kind == "resource":
                resource = block.get("resource") or {}
                parts.append(f"[resource: {resource.get('uri', 'unknown')}]")
            else:
                parts.append(json.dumps(block, ensure_ascii=False))
        is_error = bool(result.get("isError"))
        text = "\n".join(parts).strip() or ("(MCP tool returned empty content)" if not is_error else "(MCP tool error)")
        if is_error:
            text = f"MCP tool error: {text}"
        return text, is_error

    def call_tool(self, original_name: str, arguments: dict[str, Any]) -> str:
        try:
            result = self.transport.request(
                "tools/call",
                {"name": original_name, "arguments": arguments},
                timeout=60.0,
            )
        except Exception as exc:
            return f"MCP tool call failed ({self.name}.{original_name}): {exc}"
        text, _is_error = self._content_to_text(result)
        return text

    def close(self) -> None:
        self.transport.close()


def _config_path() -> Path:
    override = os.environ.get("WAGNAI_MCP_CONFIG")
    if override:
        return Path(override).expanduser().resolve()
    base = Path(__file__).resolve().parent
    candidate = base / "mcp_servers.json"
    if candidate.exists():
        return candidate
    bundle_dir = getattr(sys, "_MEIPASS", None)
    if bundle_dir:
        bundled = Path(bundle_dir) / "mcp_servers.json"
        if bundled.exists():
            return bundled
    return candidate


def _sanitize(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", name).strip("_")
    return cleaned[:40] or "tool"


class MCPManager:
    """Owns MCP server connections and exposes their tools to agent_core."""

    def __init__(self, config_path: Path | None = None):
        self.config_path = config_path or _config_path()
        self._lock = threading.RLock()
        self._started = False
        self._connections: dict[str, MCPConnection] = {}
        self._tools: dict[str, tuple[MCPConnection, MCPToolInfo]] = {}
        self._errors: list[str] = []

    def load_specs(self) -> dict[str, dict[str, Any]]:
        if not self.config_path.exists():
            return {}
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return {"__config_error__": {"error": str(exc)}}
        if isinstance(data, dict) and isinstance(data.get("servers"), dict):
            raw = data["servers"]
        elif isinstance(data, dict):
            raw = data
        else:
            return {"__config_error__": {"error": "mcp_servers.json must contain an object"}}
        return {
            str(name): spec
            for name, spec in raw.items()
            if isinstance(spec, dict) and spec.get("enabled", True) is not False
        }

    def ensure_started(self) -> dict[str, Any]:
        """Start all configured servers once. Never raises on individual failures."""
        with self._lock:
            if self._started:
                return self.status()
            self._started = True
            self._errors = []
            config_dir = self.config_path.parent.resolve()
            specs = self.load_specs()
            used_names: set[str] = set()

            for name, spec in specs.items():
                if name == "__config_error__":
                    self._errors.append(f"MCP config: {spec.get('error')}")
                    continue
                try:
                    conn = MCPConnection(name, spec, config_dir)
                    conn.start()
                    self._connections[name] = conn
                except Exception as exc:
                    self._errors.append(f"{name}: {exc}")
                    continue

                for original_name, info in conn.tools.items():
                    base = f"mcp__{_sanitize(name)}__{_sanitize(original_name)}"
                    qualified = base
                    suffix = 2
                    while qualified in used_names:
                        qualified = f"{base}_{suffix}"
                        suffix += 1
                    used_names.add(qualified)
                    info.qualified_name = qualified
                    self._tools[qualified] = (conn, info)
            return self.status()

    def status(self) -> dict[str, Any]:
        return {
            "servers": list(self._connections),
            "tools": len(self._tools),
            "errors": list(self._errors),
        }

    def status_text(self) -> str:
        with self._lock:
            count = len(self._tools)
            servers = len(self._connections)
            parts = [f"MCP: {servers} server{'s' if servers != 1 else ''}, {count} tool{'s' if count != 1 else ''}"]
            if self._errors:
                parts.append(f"({len(self._errors)} error{'s' if len(self._errors) != 1 else ''})")
            return " ".join(parts)

    def describe(self) -> str:
        with self._lock:
            lines = [self.status_text()]
            for name, conn in self._connections.items():
                lines.append(f"  • {name} ({len(conn.tools)} tools)")
                for info in conn.tools.values():
                    lines.append(f"      - {info.qualified_name} ({info.original_name})")
            for err in self._errors:
                lines.append(f"  ! {err}")
            return "\n".join(lines)

    def tool_definitions(self) -> list[dict[str, Any]]:
        with self._lock:
            return [info.ollama_spec() for _conn, info in self._tools.values()]

    def execute_tool(self, qualified_name: str, arguments: dict[str, Any]) -> str:
        with self._lock:
            entry = self._tools.get(qualified_name)
        if entry is None:
            return f"Unknown MCP tool: {qualified_name}"
        conn, info = entry
        if not isinstance(arguments, dict):
            return f"MCP tool {qualified_name} requires JSON object arguments."
        return conn.call_tool(info.original_name, arguments)

    def shutdown(self) -> None:
        with self._lock:
            for conn in self._connections.values():
                try:
                    conn.close()
                except Exception:
                    pass
            self._connections.clear()
            self._tools.clear()
            self._started = False

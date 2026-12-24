import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Callable, Iterator

import ollama

from mcp_integration import (
    ensure_mcp,
    execute_mcp_tool,
    mcp_status_event,
    mcp_tool_definitions,
)


def _default_workspace() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return (base / "WagnAI" / "workspace").resolve()
    if sys.platform == "darwin":
        return (
            Path.home() / "Library" / "Application Support" / "WagnAI" / "workspace"
        ).resolve()
    base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return (base / "WagnAI" / "workspace").resolve()


WORKSPACE = _default_workspace()
WORKSPACE.mkdir(parents=True, exist_ok=True)

DEFAULT_MODEL = os.environ.get("WAGNAI_MODEL", "gpt-oss:20b")
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")

SYSTEM_MSG = {
    "role": "system",
    "content": (
        "You are WagnAI, a local coding agent working inside a sandboxed workspace with "
        "internet access through MCP tools. When you need to inspect, create, edit, patch, "
        "delete, or run files, or look up current information online, call tools using valid "
        "JSON arguments. Tools prefixed with 'mcp__' come from connected MCP servers: use "
        "mcp__web__web_search to find pages and mcp__web__web_fetch or mcp__web__http_request "
        "to read them. Cite URLs for online facts. Keep edits accurate and concise, and "
        "summarize results clearly after tools finish."
    ),
}

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List files and directories inside the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "subdir": {
                        "type": "string",
                        "description": "Optional relative subdirectory inside the workspace.",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a UTF-8 text file inside the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path."}
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a UTF-8 text file inside the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path."},
                    "content": {"type": "string", "description": "Full file content."},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "patch_file",
            "description": "Replace an exact substring inside an existing workspace file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path."},
                    "old": {"type": "string", "description": "Exact text to replace."},
                    "new": {"type": "string", "description": "Replacement text."},
                },
                "required": ["path", "old", "new"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_file",
            "description": "Delete a file inside the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path."}
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a shell command with the workspace as working directory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Command to execute."},
                    "timeout": {
                        "type": "integer",
                        "description": "Timeout in seconds (default 60).",
                    },
                },
                "required": ["command"],
            },
        },
    },
]


def _resolve_workspace_path(rel_path: str) -> Path:
    cleaned = (rel_path or ".").strip().lstrip("/\\")
    target = (WORKSPACE / cleaned).resolve()
    try:
        target.relative_to(WORKSPACE)
    except ValueError as exc:
        raise ValueError(f"Path escapes workspace: {rel_path}") from exc
    return target


def _tool_list_files(subdir: str = "") -> str:
    root = _resolve_workspace_path(subdir)
    if not root.exists():
        return f"Directory does not exist: {subdir or '.'}"
    if root.is_file():
        return root.relative_to(WORKSPACE).as_posix()
    entries: list[str] = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(WORKSPACE).as_posix()
        entries.append(f"{rel}/" if p.is_dir() else rel)
    return "\n".join(entries) if entries else "(empty workspace)"


def _tool_read_file(path: str) -> str:
    target = _resolve_workspace_path(path)
    if not target.exists() or not target.is_file():
        return f"File not found: {path}"
    data = target.read_bytes()
    if len(data) > 200_000:
        text = data[:200_000].decode("utf-8", errors="replace")
        return text + "\n... [truncated at 200KB]"
    return data.decode("utf-8", errors="replace")


def _tool_write_file(path: str, content: str) -> str:
    target = _resolve_workspace_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"Wrote {target.relative_to(WORKSPACE).as_posix()} ({len(content)} chars)"


def _tool_patch_file(path: str, old: str, new: str) -> str:
    target = _resolve_workspace_path(path)
    if not target.exists() or not target.is_file():
        return f"File not found: {path}"
    original = target.read_text(encoding="utf-8")
    count = original.count(old)
    if count == 0:
        return f"Patch failed: target snippet not found in {path}"
    if count > 1:
        return f"Patch failed: target snippet matched {count} times in {path}"
    updated = original.replace(old, new, 1)
    target.write_text(updated, encoding="utf-8")
    return f"Patched {target.relative_to(WORKSPACE).as_posix()}"


def _tool_delete_file(path: str) -> str:
    target = _resolve_workspace_path(path)
    if not target.exists():
        return f"File not found: {path}"
    if target.is_dir():
        return f"Refusing to delete directory: {path}"
    target.unlink()
    return f"Deleted {target.relative_to(WORKSPACE).as_posix()}"


def _tool_run_command(command: str, timeout: int = 60) -> str:
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        proc = subprocess.run(
            command,
            cwd=str(WORKSPACE),
            shell=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(1, min(int(timeout or 60), 300)),
            creationflags=creationflags,
        )
    except subprocess.TimeoutExpired:
        return f"Command timed out after {timeout}s."
    except Exception as exc:
        return f"Command error: {exc}"

    out = (proc.stdout or "") + (proc.stderr or "")
    out = out.strip()
    if len(out) > 12_000:
        out = out[:12_000] + "\n... [output truncated]"
    return f"exit={proc.returncode}\n{out}" if out else f"exit={proc.returncode}"


def all_tools() -> list[dict]:
    """Built-in sandboxed tools plus tools discovered from MCP servers."""
    return list(TOOLS) + mcp_tool_definitions()


def execute_tool(name: str, args: dict) -> str:
    if name.startswith("mcp__"):
        return execute_mcp_tool(name, args)
    if name == "list_files":
        return _tool_list_files(str(args.get("subdir", "")))
    if name == "read_file":
        return _tool_read_file(str(args.get("path", "")))
    if name == "write_file":
        return _tool_write_file(str(args.get("path", "")), str(args.get("content", "")))
    if name == "patch_file":
        return _tool_patch_file(
            str(args.get("path", "")),
            str(args.get("old", "")),
            str(args.get("new", "")),
        )
    if name == "delete_file":
        return _tool_delete_file(str(args.get("path", "")))
    if name == "run_command":
        return _tool_run_command(
            str(args.get("command", "")),
            int(args.get("timeout", 60) or 60),
        )
    return f"Unknown tool: {name}"


def _ollama_reachable() -> bool:
    try:
        with urllib.request.urlopen(f"{OLLAMA_HOST}/api/tags", timeout=2.0) as resp:
            return resp.status == 200
    except Exception:
        return False


def _find_ollama_executable() -> str | None:
    found = shutil.which("ollama")
    if found:
        return found
    if sys.platform == "win32":
        candidates = [
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe",
            Path(os.environ.get("PROGRAMFILES", "")) / "Ollama" / "ollama.exe",
        ]
        for c in candidates:
            if c.exists():
                return str(c)
    return None


def _install_ollama_windows(emit: Callable[[str, object], None]) -> bool:
    installer_path = Path(os.environ.get("TEMP", ".")) / "OllamaSetup.exe"
    emit("status", "Downloading Ollama installer...")
    try:
        urllib.request.urlretrieve(
            "https://ollama.com/download/OllamaSetup.exe", str(installer_path)
        )
    except Exception as exc:
        emit("error", f"Failed to download Ollama installer: {exc}")
        return False

    emit("status", "Installing Ollama (this may take a minute)...")
    try:
        proc = subprocess.run(
            [str(installer_path), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"],
            capture_output=True,
            text=True,
            timeout=300,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return proc.returncode == 0
    except Exception as exc:
        emit("error", f"Ollama installation failed: {exc}")
        return False


def _ensure_ollama_ready(
    emit: Callable[[str, object], None],
    cancel_check: Callable[[], bool],
) -> str:
    if _ollama_reachable():
        return "ready"

    exe = _find_ollama_executable()
    if exe:
        emit("status", "Starting local Ollama service...")
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            subprocess.Popen(
                [exe, "serve"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
        except Exception:
            pass

        for _ in range(20):
            if cancel_check():
                return "cancelled"
            if _ollama_reachable():
                return "ready"
            time.sleep(0.5)

    if sys.platform == "win32":
        if _install_ollama_windows(emit):
            emit(
                "restart_required",
                "Ollama has been installed. Please restart WagnAI to finish setup.",
            )
            return "restart_required"
        return "error"

    emit("error", "Ollama is not reachable. Install and start Ollama, then retry.")
    return "error"


def _installed_models(client: ollama.Client) -> list[dict]:
    try:
        resp = client.list()
        raw_models = getattr(resp, "models", None)
        if raw_models is None and isinstance(resp, dict):
            raw_models = resp.get("models", [])
        models: list[dict] = []
        for m in raw_models or []:
            if isinstance(m, dict):
                models.append(m)
            else:
                models.append(
                    {
                        "model": getattr(m, "model", None) or getattr(m, "name", None),
                        "size": getattr(m, "size", 0),
                    }
                )
        return models
    except Exception:
        return []


def _choose_model(
    client: ollama.Client,
    model: str,
    emit: Callable[[str, object], None],
) -> str:
    """Avoid a surprise multi-GB pull of the default model when smaller local models exist."""
    models = _installed_models(client)
    if not models:
        return model
    names = {str(m.get("model") or m.get("name") or "") for m in models}
    if model in names or any(n.startswith(f"{model}:") for n in names):
        return model
    if os.environ.get("WAGNAI_MODEL") or model != "gpt-oss:20b":
        return model
    # Only auto-fallback for the built-in default, to avoid downloading 13 GB unasked.
    ranked = sorted(models, key=lambda m: int(m.get("size") or 0) or float("inf"))
    smallest = str(ranked[0].get("model") or ranked[0].get("name") or "")
    if smallest:
        emit("status", f"Default model {model} not installed; using local {smallest}")
        emit("model", smallest)
        return smallest
    return model


def _ensure_model_available(
    client: ollama.Client,
    model: str,
    emit: Callable[[str, object], None],
    cancel_check: Callable[[], bool],
) -> bool:
    try:
        models_resp = client.list()
        raw_models = getattr(models_resp, "models", None)
        if raw_models is None and isinstance(models_resp, dict):
            raw_models = models_resp.get("models", [])
        names: set[str] = set()
        for m in raw_models or []:
            name = getattr(m, "model", None) or getattr(m, "name", None)
            if not name and isinstance(m, dict):
                name = m.get("model") or m.get("name")
            if name:
                names.add(str(name))
        if model in names or any(n.startswith(f"{model}:") for n in names):
            return True
    except Exception:
        pass

    emit("status", f"Pulling {model}...")
    last_pct = -1
    for progress in client.pull(model, stream=True):
        if cancel_check():
            return False
        status = getattr(progress, "status", None) or (
            progress.get("status") if isinstance(progress, dict) else ""
        )
        completed = getattr(progress, "completed", None) or (
            progress.get("completed") if isinstance(progress, dict) else None
        )
        total = getattr(progress, "total", None) or (
            progress.get("total") if isinstance(progress, dict) else None
        )
        if total and completed is not None and total > 0:
            pct = int((completed / total) * 100)
            if pct != last_pct and pct % 5 == 0:
                last_pct = pct
                emit("status", f"Pulling {model} ({pct}%)")
        elif status:
            emit("status", f"Pulling {model} ({status})")
    return True


def _parse_tool_args(raw_args: object) -> tuple[dict, str | None]:
    if isinstance(raw_args, dict):
        return raw_args, None
    if raw_args is None or raw_args == "":
        return {}, None
    if not isinstance(raw_args, str):
        return {}, f"Non-string tool arguments: {type(raw_args).__name__}"
    try:
        parsed = json.loads(raw_args)
        if isinstance(parsed, dict):
            return parsed, None
        return {}, "Tool arguments JSON must be an object."
    except json.JSONDecodeError:
        cleaned = re.sub(r",\s*([}\]])", r"\1", raw_args.strip())
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict):
                return parsed, None
        except Exception:
            pass
        return {}, f"Invalid JSON arguments: {raw_args[:160]}"


class _ContentSanitizer:
    """Strip stray tool-call markers / special tokens emitted by some local models."""

    _MARKER = "【assistant"
    _TOKEN_RE = re.compile(r"<\|[A-Za-z_][^|]*\|>")

    def __init__(self):
        self._buffer = ""
        self._suppressed = False

    @classmethod
    def _clean(cls, text: str) -> str:
        return cls._TOKEN_RE.sub("", text)

    def feed(self, chunk: object) -> str:
        if self._suppressed:
            return ""
        text = self._buffer + str(chunk)
        idx = text.find(self._MARKER)
        if idx != -1:
            self._suppressed = True
            self._buffer = ""
            return self._clean(text[:idx])
        hold = 0
        for length in range(1, min(len(self._MARKER), len(text)) + 1):
            if text.endswith(self._MARKER[:length]):
                hold = length
                break
        safe, self._buffer = (text[:-hold], text[-hold:]) if hold else (text, "")
        return self._clean(safe)

    def finish(self) -> str:
        if self._suppressed:
            return ""
        text = self._clean(self._buffer)
        self._buffer = ""
        return text


_NO_THINK_MODELS: set[str] = set()


def _chat_stream(
    client: ollama.Client,
    model: str,
    messages: list[dict],
    deep_think: bool,
    options: dict,
    emit: Callable[[str, object], None],
):
    """Stream a chat response, gracefully dropping think mode on models that lack it.

    Ollama may reject think mode only when the streaming response is first iterated,
    so the first chunk is pulled eagerly before yielding anything.
    """
    kwargs = {
        "model": model,
        "messages": messages,
        "tools": all_tools(),
        "stream": True,
        "options": options,
    }
    use_think = model not in _NO_THINK_MODELS
    last_exc: Exception | None = None
    for attempt in range(2):
        call_kwargs = dict(kwargs)
        if use_think:
            call_kwargs["think"] = "high" if deep_think else True
        try:
            iterator = iter(client.chat(**call_kwargs))
            first_chunk = next(iterator)
            break
        except TypeError as exc:
            last_exc = exc
            use_think = False
            continue
        except Exception as exc:
            last_exc = exc
            text = str(exc).lower()
            if (
                call_kwargs.get("think")
                and ("thinking" in text or "does not support" in text)
                and attempt == 0
            ):
                _NO_THINK_MODELS.add(model)
                emit("status", f"Model {model} does not support thinking; continuing without think mode")
                use_think = False
                continue
            raise
    else:
        assert last_exc is not None
        raise last_exc
    yield first_chunk
    yield from iterator


def run_turn(
    messages: list[dict],
    model: str = DEFAULT_MODEL,
    cancel_check: Callable[[], bool] = lambda: False,
    deep_think: bool = False,
    max_steps: int = 12,
) -> Iterator[tuple[str, object]]:
    events: list[tuple[str, object]] = []

    def emit(kind: str, payload: object):
        events.append((kind, payload))

    status = _ensure_ollama_ready(emit, cancel_check)
    for ev in events:
        yield ev
    events.clear()

    if status == "cancelled":
        yield ("cancelled", None)
        return
    if status == "restart_required":
        return
    if status != "ready":
        return

    mcp_state = ensure_mcp()
    yield ("mcp_status", mcp_status_event(mcp_state))

    client = ollama.Client(host=OLLAMA_HOST)
    model = _choose_model(client, model, emit)
    for ev in events:
        yield ev
    events.clear()
    try:
        ok = _ensure_model_available(client, model, emit, cancel_check)
        for ev in events:
            yield ev
        events.clear()
        if not ok:
            yield ("cancelled", None)
            return
    except Exception as exc:
        yield ("error", f"Model check/pull failed: {exc}")
        return

    options = {"num_ctx": 32768 if deep_think else 16384}

    for step in range(1, max_steps + 1):
        if cancel_check():
            yield ("cancelled", None)
            return

        thinking_chunks: list[str] = []
        content_chunks: list[str] = []
        tool_calls: list[dict] = []
        sanitizer = _ContentSanitizer()

        stream = _chat_stream(client, model, messages, deep_think, options, emit)

        try:
            for chunk in stream:
                for ev in events:
                    yield ev
                events.clear()
                if cancel_check():
                    yield ("cancelled", None)
                    return

                msg = getattr(chunk, "message", None)
                if msg is None and isinstance(chunk, dict):
                    msg = chunk.get("message", {})

                thinking = getattr(msg, "thinking", None) if msg is not None else None
                if thinking is None and isinstance(msg, dict):
                    thinking = msg.get("thinking")
                if thinking:
                    t_str = str(thinking)
                    thinking_chunks.append(t_str)
                    yield ("thinking", t_str)

                content = getattr(msg, "content", None) if msg is not None else None
                if content is None and isinstance(msg, dict):
                    content = msg.get("content")
                if content:
                    c_str = sanitizer.feed(content)
                    if c_str:
                        content_chunks.append(c_str)
                        yield ("content", c_str)

                calls = getattr(msg, "tool_calls", None) if msg is not None else None
                if calls is None and isinstance(msg, dict):
                    calls = msg.get("tool_calls")
                if calls:
                    for call in calls:
                        fn = getattr(call, "function", None)
                        if fn is None and isinstance(call, dict):
                            fn = call.get("function", {})
                        name = getattr(fn, "name", None) if fn is not None else None
                        if name is None and isinstance(fn, dict):
                            name = fn.get("name")
                        args = getattr(fn, "arguments", None) if fn is not None else None
                        if args is None and isinstance(fn, dict):
                            args = fn.get("arguments")
                        if name:
                            tool_calls.append({"name": str(name), "arguments": args})
        except Exception as exc:
            yield ("error", str(exc))
            return

        for ev in events:
            yield ev
        events.clear()

        tail = sanitizer.finish()
        if tail:
            content_chunks.append(tail)
            yield ("content", tail)

        full_thinking = "".join(thinking_chunks)
        full_content = "".join(content_chunks)

        assistant_entry: dict = {"role": "assistant", "content": full_content}
        if full_thinking:
            assistant_entry["thinking"] = full_thinking
        if tool_calls:
            assistant_entry["tool_calls"] = [
                {
                    "function": {
                        "name": tc["name"],
                        "arguments": tc["arguments"],
                    }
                }
                for tc in tool_calls
            ]
        messages.append(assistant_entry)

        if not tool_calls:
            yield ("done", str(WORKSPACE))
            return

        bad_json_retry = False
        for tc in tool_calls:
            if cancel_check():
                yield ("cancelled", None)
                return

            name = tc["name"]
            parsed_args, parse_err = _parse_tool_args(tc["arguments"])
            if parse_err:
                bad_json_retry = True
                yield ("json_retry", f"{name}: {parse_err}")
                messages.append(
                    {
                        "role": "tool",
                        "name": name,
                        "content": f"Error: {parse_err}. Please retry with valid JSON.",
                    }
                )
                continue

            yield ("tool_call", {"step": step, "name": name, "args": parsed_args})
            result = execute_tool(name, parsed_args)
            yield ("tool_result", {"name": name, "result": result})
            messages.append({"role": "tool", "name": name, "content": result})

        if bad_json_retry and step == max_steps:
            break

    yield ("max_steps", max_steps)

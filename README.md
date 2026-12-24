# WagnAI

Local coding agent desktop GUI built with `PySide6` and `ollama`, with MCP-powered internet search and web access. This repository contains the complete source code, tests, build tooling, and the prebuilt single-file Windows executable (`dist/WagnAI.exe`).

## Quick start (prebuilt executable)

1. Install and start [Ollama](https://ollama.com), then pull a model (e.g. `ollama pull gpt-oss:20b`).
2. Run `dist\WagnAI.exe` — no Python installation or extra files are needed beside it.

Headless single-turn mode uses the exact same agent core and MCP pipeline as the GUI:

```bash
dist\WagnAI.exe --prompt "Use mcp__web__web_fetch to retrieve information from https://github.com/CrunchSolutions" [--model gpt-oss:20b]
```

To customize MCP servers when running the exe, place an `mcp_servers.json` next to the exe or set `WAGNAI_MCP_CONFIG`.

## Run from source

```bash
pip install -r requirements.txt
python gui.py
```

No extra packages are required for the MCP integration — the client and bundled web server use only the Python standard library. `python WagnAI_standalone.py` runs the generated single-file version directly.

## Repository layout

| Path | Description |
| --- | --- |
| `agent_core.py` | Agent turn loop, built-in sandboxed file tools, tool sanitizer, model selection |
| `gui.py` | PySide6 desktop GUI, MCP status badge, Ollama startup |
| `mcp_web_server.py` | Bundled stdio MCP web server (`web_search`, `web_fetch`, `http_request`) |
| `mcp_client.py` | stdio / Streamable HTTP / in-process MCP client manager |
| `mcp_integration.py` | MCP lifecycle adapter used by the core and GUI |
| `mcp_servers.json` | Default MCP server configuration |
| `style.qss`, `WagnAI.ico` | GUI stylesheet and application icon |
| `build_standalone.py` | Merges the source into `WagnAI_standalone.py` and embeds assets |
| `WagnAI_standalone.py` | Generated single-file source used for the executable |
| `WagnAI.spec` | PyInstaller spec from the standalone build |
| `dist/WagnAI.exe` | Prebuilt single-file Windows executable (~56 MB) |
| `tests/test_mcp_integration.py` | Offline unit and integration tests |

## Internet access via MCP

WagnAI connects to Model Context Protocol (MCP) servers on the first agent turn and exposes their tools to the local Ollama model alongside the built-in sandboxed file tools. The bundled `mcp_web_server.py` starts automatically via `mcp_servers.json`, giving the AI:

| Tool | Purpose |
| --- | --- |
| `mcp__web__web_search` | Search the public internet with automatic no-key fallback (DuckDuckGo → Bing → Wikipedia) and optional Tavily / Brave / Serper API keys |
| `mcp__web__web_fetch` | Fetch a public URL, strip HTML/scripts, and return title, status, readable text and optional links |
| `mcp__web__http_request` | GET/POST/PUT/PATCH/DELETE/HEAD against public HTTP APIs (JSON request bodies supported) |

Ask in the prompt bar, e.g. *"Search the web for the latest Python 3.15 release notes and summarize them"* or *"Fetch https://example.com/docs and save a summary to notes.md"*. The MCP badge in the top-right shows connected servers/tools; click it for details.

### Optional higher-quality search providers

No API keys are required: WagnAI tries configured API providers first, then falls back across free providers (DuckDuckGo HTML, Bing, Wikipedia) and merges/deduplicates the results, so a markup change, outage or rate limit on one provider doesn't break search. To enable higher-quality API-backed results, set one of these environment variables before launching WagnAI:

- `TAVILY_API_KEY`
- `BRAVE_SEARCH_API_KEY`
- `SERPER_API_KEY`

Providers are tried in order (Tavily → Brave → Serper → DuckDuckGo → Bing → Wikipedia); force one with the `provider` argument of `web_search` (`auto`, `duckduckgo`, `bing`, `wikipedia`, `tavily`, `brave`, `serper`).

### Adding other MCP servers

Edit `mcp_servers.json`:

```json
{
  "servers": {
    "web": {
      "command": "{python}",
      "args": ["mcp_web_server.py"]
    },
    "other-stdio-server": {
      "command": "npx",
      "args": ["-y", "@some/mcp-server"],
      "env": { "API_TOKEN": "..." }
    },
    "remote-http-server": {
      "url": "https://mcp.example.com/mcp",
      "headers": { "Authorization": "Bearer ..." }
    }
  }
}
```

- `{python}` expands to the running Python interpreter; relative `args` paths are resolved from the config directory.
- Set `"enabled": false` to disable a server.
- Set `"allow_private": true` **on a specific server** to permit that server's web tools to reach localhost/private addresses (useful for local development or a local MCP server). This is scoped to that server only — for stdio servers it sets `WAGNAI_MCP_ALLOW_PRIVATE=1` in the child's environment; for the bundled in-process web server it is enabled only while that server's requests are handled.
- Override the config location with `WAGNAI_MCP_CONFIG=/path/to/mcp_servers.json`.
- Failed servers are reported in the tool log and MCP badge; built-in tools remain usable.

### Security

`mcp_web_server.py` blocks private, loopback, link-local and reserved hostnames/IPs (including DNS-resolved addresses and redirect targets) so the agent cannot use internet tools to reach local services. Private access is off by default in `mcp_servers.json`; opt in per server with `"allow_private": true` (or `WAGNAI_MCP_ALLOW_PRIVATE=1` when running the web server standalone).

### Model selection

The default model is `gpt-oss:20b` (13 GB). If it isn't installed locally, WagnAI avoids an unasked-for multi-gigabyte download and automatically uses the smallest locally installed model instead, showing the active model in the top-right badge. Set `WAGNAI_MODEL=<model>` (or pass `--model <model>` in headless mode) to pin a specific model. Models that don't support Ollama's `think` parameter (e.g. `llama3.2`, `qwen2.5-coder`) are detected automatically and the turn continues without think mode. Stray special/tool-call tokens emitted by some local models are stripped from streamed replies.

## Tests

```bash
python -m unittest discover -s tests -v
```

## Rebuilding the standalone executable

`dist/WagnAI.exe` is a single self-contained Windows executable — no `.py`, `.qss`, `.ico`, or `.json` files are needed beside it. All modules, the stylesheet, the icon, the default MCP config and the bundled MCP web server are compiled into it. The bundled web server runs **in-process** (no second self-extract/unpack), and unused Qt/scientific dependencies are excluded to keep the single file smaller (~56 MB) and startup faster. `--mcp-web-server` remains available for stdio JSON-RPC testing/integration.

```bash
python build_standalone.py
pyinstaller --onefile --windowed --clean --name WagnAI --icon WagnAI.ico --exclude-module numpy --exclude-module PIL --exclude-module pygame --exclude-module matplotlib --exclude-module scipy --exclude-module PySide6.QtQuick --exclude-module PySide6.QtQml --exclude-module PySide6.QtPdf --exclude-module PySide6.QtOpenGL --exclude-module PySide6.QtMultimedia --exclude-module PySide6.QtSvg --exclude-module PySide6.QtNetwork --exclude-module PySide6.QtSql --exclude-module PySide6.QtTest --exclude-module PySide6.QtDBus --exclude-module PySide6.QtCharts --exclude-module PySide6.QtDataVisualization WagnAI_standalone.py
```

## Pushing to GitHub

This folder is already an independent git repository (no remote configured). To publish it:

```bash
git remote add origin https://github.com/<your-user>/<your-repo>.git
git push -u origin main
```

"""Generate WagnAI_standalone.py: a single-file, self-contained WagnAI build.

All modules, the Qt stylesheet, the application icon, the default MCP config and
the bundled MCP web server are merged into one Python file. When frozen with
PyInstaller, the executable spawns itself with ``--mcp-web-server`` to run the
MCP web server, so no external files are needed at runtime.

Run: python build_standalone.py
Then: pyinstaller --onefile --windowed --name WagnAI WagnAI_standalone.py
"""

from __future__ import annotations

import base64
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def strip_lines(source: str, prefixes: tuple[str, ...]) -> str:
    lines = source.splitlines()
    kept: list[str] = []
    in_continuation = False
    for line in lines:
        stripped = line.strip()
        if in_continuation:
            if stripped.startswith(")"):
                in_continuation = False
            continue
        if any(stripped.startswith(p) for p in prefixes):
            if stripped.endswith("("):
                in_continuation = True
            continue
        kept.append(line)
    return "\n".join(kept)


def strip_main_block(source: str) -> str:
    lines = source.splitlines()
    for idx, line in enumerate(lines):
        if line.startswith('if __name__ == "__main__":'):
            return "\n".join(lines[:idx])
    return source


def build() -> str:
    qss = read("style.qss")
    icon_b64 = base64.b64encode((ROOT / "WagnAI.ico").read_bytes()).decode("ascii")

    core = strip_lines(read("agent_core.py"), ("from mcp_integration import",))
    client = strip_lines(read("mcp_client.py"), ("from __future__ import",))
    web = strip_main_block(strip_lines(read("mcp_web_server.py"), ("from __future__ import",)))
    integration = strip_lines(read("mcp_integration.py"), ("from __future__ import", "from mcp_client import"))
    gui = strip_main_block(strip_lines(
        read("gui.py"),
        ("from __future__ import", "from agent_core import", "from mcp_integration import"),
    ))

    # Disambiguate constants shared between the agent core and the web MCP server.
    web = (
        web.replace("PROTOCOL_VERSION = ", "WEB_PROTOCOL_VERSION = ", 1)
        .replace('"protocolVersion": client_version or WEB_PROTOCOL_VERSION', '"protocolVersion": client_version or WEB_PROTOCOL_VERSION')
        .replace("PROTOCOL_VERSION\n", "WEB_PROTOCOL_VERSION\n")
        .replace("TOOLS: list[dict[str, Any]] = [", "WEB_MCP_TOOLS: list[dict[str, Any]] = [")
        .replace("TOOL_HANDLERS = {", "WEB_TOOL_HANDLERS = {")
        .replace('"tools": TOOLS', '"tools": WEB_MCP_TOOLS')
        .replace("TOOL_HANDLERS.get(str(name))", "WEB_TOOL_HANDLERS.get(str(name))")
        .replace("def main() -> None:", "def run_mcp_web_server() -> None:")
    )

    # Allow the executable to re-invoke itself as the MCP web server.
    client = client.replace(
        """        for item in self.spec.get("args") or []:
            value = str(item).replace("{python}", python)
            candidate = Path(value)""",
        """        for item in self.spec.get("args") or []:
            value = str(item).replace("{python}", python)
            if value == "{self}":
                if getattr(sys, "frozen", False):
                    continue
                value = str(Path(__file__).resolve())
            candidate = Path(value)""",
    )

    # Embedded default MCP config when no external mcp_servers.json is present.
    integration = integration.replace(
        "_MANAGER = MCPManager()",
        """DEFAULT_MCP_CONFIG = {
    "servers": {
        "web": {
            "handler": handle_message,
            "enabled": True,
        }
    }
}

_MANAGER = MCPManager()""",
    )
    client = client.replace(
        """    def load_specs(self) -> dict[str, dict[str, Any]]:
        if not self.config_path.exists():
            return {}""",
        """    def load_specs(self) -> dict[str, dict[str, Any]]:
        if not self.config_path.exists():
            if not os.environ.get("WAGNAI_MCP_CONFIG") and "DEFAULT_MCP_CONFIG" in globals():
                return dict(DEFAULT_MCP_CONFIG.get("servers", {}))
            return {}""",
    )

    # Embedded stylesheet and icon instead of external files.
    gui = gui.replace(
        """def resource_path(filename: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / filename""",
        """def _embedded_icon() -> QIcon:
    pixmap = QPixmap()
    pixmap.loadFromData(base64.b64decode(EMBEDDED_ICON_B64))
    return QIcon(pixmap) if not pixmap.isNull() else QIcon()""",
    )
    gui = gui.replace(
        """        icon_file = resource_path("WagnAI.ico")
        if icon_file.exists():
            self.setWindowIcon(QIcon(str(icon_file)))""",
        """        self.setWindowIcon(_embedded_icon())""",
    )
    gui = gui.replace(
        """    def load_stylesheet(self):
        qss_path = resource_path("style.qss")
        if qss_path.exists():
            self.setStyleSheet(qss_path.read_text(encoding="utf-8"))""",
        """    def load_stylesheet(self):
        self.setStyleSheet(EMBEDDED_STYLE)""",
    )
    gui = gui.replace(
        """    icon_file = resource_path("WagnAI.ico")
    if icon_file.exists():
        app.setWindowIcon(QIcon(str(icon_file)))""",
        """    app.setWindowIcon(_embedded_icon())""",
    )

    # Restore/UTF-8-enable stdio streams in windowed PyInstaller builds for CLI modes.
    web = web.replace(
        """    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")""",
        """    _attach_stdio()""",
    )

    entry = '''def _attach_stdio():
    """Restore stdio handles and force UTF-8 in --windowed PyInstaller CLI modes."""
    if sys.stdin is None:
        sys.stdin = io.TextIOWrapper(os.fdopen(0, "r", encoding="utf-8", errors="replace"), encoding="utf-8", errors="replace")
    if sys.stdout is None:
        sys.stdout = io.TextIOWrapper(os.fdopen(1, "w", encoding="utf-8", errors="replace"), encoding="utf-8", buffering=1)
    if sys.stderr is None:
        sys.stderr = io.TextIOWrapper(os.fdopen(2, "w", encoding="utf-8", errors="replace"), encoding="utf-8", buffering=1)
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def run_cli_prompt(prompt: str, model: str = DEFAULT_MODEL) -> int:
    """Run a single agent turn headlessly using the same core as the GUI."""
    messages = [dict(SYSTEM_MSG), {"role": "user", "content": prompt}]
    try:
        for kind, payload in run_turn(messages, model=model):
            if kind == "content":
                sys.stdout.write(str(payload))
                sys.stdout.flush()
            elif kind in ("mcp_status", "status", "tool_call", "tool_result",
                          "done", "error", "max_steps", "cancelled", "restart_required"):
                detail = str(payload)
                if kind == "tool_result":
                    detail = detail[:600]
                sys.stdout.write(f"\\n[{kind}] {detail}\\n")
                sys.stdout.flush()
    finally:
        shutdown_mcp()
    return 0


if __name__ == "__main__":
    cli_args = sys.argv[1:]
    if "--mcp-web-server" in cli_args:
        _attach_stdio()
        run_mcp_web_server()
    elif "--prompt" in cli_args:
        _attach_stdio()
        idx = cli_args.index("--prompt")
        prompt_text = cli_args[idx + 1] if idx + 1 < len(cli_args) else ""
        model_name = DEFAULT_MODEL
        if "--model" in cli_args and cli_args.index("--model") + 1 < len(cli_args):
            model_name = cli_args[cli_args.index("--model") + 1]
        if not prompt_text:
            sys.stdout.write('Usage: WagnAI.exe --prompt "your request" [--model MODEL]\\n')
            sys.exit(2)
        sys.exit(run_cli_prompt(prompt_text, model=model_name))
    else:
        app = QApplication(sys.argv)
        app.setWindowIcon(_embedded_icon())
        win = MainWindow()
        win.show()
        sys.exit(app.exec())
'''

    header = '''"""WagnAI — single-file standalone local coding agent with MCP internet access.

Generated by build_standalone.py from the WagnAI sources. No external asset files
are required: the Qt stylesheet, icon, MCP client, MCP web server and default MCP
configuration are embedded in this file.

Run the GUI:              python WagnAI_standalone.py
Run embedded MCP server:  python WagnAI_standalone.py --mcp-web-server
Build one-file exe:       pyinstaller --onefile --windowed --name WagnAI WagnAI_standalone.py
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from queue import Queue
from typing import Any, Callable, Iterator

import ollama
from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QObject,
    QPropertyAnimation,
    QRectF,
    QSize,
    QThread,
    QTimer,
    Signal,
    Qt,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QIcon,
    QPainter,
    QPen,
    QPixmap,
    QTextBlockFormat,
    QTextBlockUserData,
    QTextCharFormat,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFileSystemModel,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTextEdit,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

EMBEDDED_STYLE = """''' + qss.replace("\\", "\\\\").replace('"""', '\\"\\"\\"') + '''"""

EMBEDDED_ICON_B64 = "''' + icon_b64 + '''"
'''

    # Remove duplicate imports from merged module bodies (header has all of them).
    import_block = """import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Callable, Iterator
"""
    core = core.replace(import_block, "", 1)
    web = web.replace(
        """import html
import ipaddress
import json
import os
import re
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from typing import Any
""",
        "import html\nimport ipaddress\n",
        1,
    )
    client = client.replace(
        """import json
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
""",
        "import threading\n",
        1,
    )
    client = client.replace("queue.Queue", "Queue")
    integration = integration.replace("from typing import Any\n", "", 1)
    gui_imports = """import sys
import threading
from pathlib import Path
from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QObject,
    QPropertyAnimation,
    QRectF,
    QSize,
    QThread,
    QTimer,
    Signal,
    Qt,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QIcon,
    QPainter,
    QPen,
    QPixmap,
    QTextBlockFormat,
    QTextBlockUserData,
    QTextCharFormat,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFileSystemModel,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTextEdit,
    QTreeView,
    QVBoxLayout,
    QWidget,
)
"""
    gui = gui.replace(gui_imports, "", 1)

    sections = [
        header,
        "\n# --- agent_core ---\n\n" + core.strip() + "\n",
        "\n# --- mcp_client ---\n\n" + client.strip() + "\n",
        "\n# --- mcp_web_server ---\n\n" + web.strip() + "\n",
        "\n# --- mcp_integration ---\n\n" + integration.strip() + "\n",
        "\n# --- gui ---\n\n" + gui.strip() + "\n",
        "\n# --- entry point ---\n\n" + entry,
    ]
    return "\n".join(sections)


if __name__ == "__main__":
    target = ROOT / "WagnAI_standalone.py"
    target.write_text(build(), encoding="utf-8")
    print(f"Wrote {target} ({target.stat().st_size:,} bytes)")

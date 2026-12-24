import sys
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

from agent_core import DEFAULT_MODEL, SYSTEM_MSG, WORKSPACE, run_turn
from mcp_integration import ensure_mcp, mcp_describe, shutdown_mcp


def resource_path(filename: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / filename


def make_copy_icon(size: int = 16, color: str = "#93c5fd") -> QIcon:
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)

    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(QColor(color), 1.5)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)

    p.drawRoundedRect(QRectF(5.2, 2.2, 8.2, 9.2), 1.5, 1.5)
    p.setBrush(QColor("#162030"))
    p.drawRoundedRect(QRectF(2.4, 5.0, 8.2, 9.2), 1.5, 1.5)
    p.end()
    return QIcon(pm)


class ThinkingHeaderData(QTextBlockUserData):
    def __init__(self, section_id: int):
        super().__init__()
        self.section_id = section_id


class DroppablePromptInput(QLineEdit):
    fileDropped = Signal(Path)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)

    @staticmethod
    def _extract_file_path(event) -> Path | None:
        mime = event.mimeData()
        if not mime or not mime.hasUrls():
            return None
        for url in mime.urls():
            if url.isLocalFile():
                path = Path(url.toLocalFile())
                if path.is_file():
                    return path.resolve()
        return None

    def dragEnterEvent(self, event):
        if self._extract_file_path(event) is not None:
            event.setDropAction(Qt.DropAction.CopyAction)
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if self._extract_file_path(event) is not None:
            event.setDropAction(Qt.DropAction.CopyAction)
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event):
        path = self._extract_file_path(event)
        if path is not None:
            event.setDropAction(Qt.DropAction.CopyAction)
            event.acceptProposedAction()
            self.fileDropped.emit(path)
            self.setFocus()
        else:
            super().dropEvent(event)


class AgentWorker(QObject):
    event = Signal(str, object)
    finished = Signal()

    def __init__(
        self,
        messages: list[dict],
        model: str = DEFAULT_MODEL,
        deep_think: bool = False,
    ):
        super().__init__()
        self.messages = [dict(msg) for msg in messages]
        self.model = model
        self.deep_think = deep_think
        self._cancel = threading.Event()

    def cancel(self):
        self._cancel.set()

    def run(self):
        try:
            for kind, payload in run_turn(
                self.messages,
                model=self.model,
                cancel_check=self._cancel.is_set,
                deep_think=self.deep_think,
            ):
                self.event.emit(kind, payload)
        except Exception as e:
            self.event.emit("error", str(e))
        finally:
            self.finished.emit()


class MainWindow(QMainWindow):
    THINKING_BODY_STATE = 2

    def __init__(self):
        super().__init__()
        self.setWindowTitle("WagnAI")
        self.resize(1160, 720)

        icon_file = resource_path("WagnAI.ico")
        if icon_file.exists():
            self.setWindowIcon(QIcon(str(icon_file)))

        self.messages = [SYSTEM_MSG.copy()]
        self.thread: QThread | None = None
        self.worker: AgentWorker | None = None
        self._mode: str | None = None
        self._mcp_reported = False
        self._last_status_log: str | None = None
        self._restart_required = False
        self.selected_file: Path | None = None

        self._responses: list[dict] = []
        self._copy_icon = make_copy_icon(16, "#93c5fd")
        self._copied_icon = make_copy_icon(16, "#4ade80")

        self._thinking_sections: dict[int, dict] = {}
        self._next_thinking_id = 0
        self._active_thinking_id: int | None = None
        self._turn_thinking_id: int | None = None
        self._thinking_needs_sep = False
        self._dots_frames = [".", "..", "..."]
        self._dots_idx = 0
        self._dots_timer = QTimer(self)
        self._dots_timer.setInterval(350)
        self._dots_timer.timeout.connect(self._tick_thinking_dots)

        # Top: Brand header bar
        header_bar = QFrame()
        header_bar.setObjectName("brandHeader")
        header_bar.setStyleSheet(
            """
            QFrame#brandHeader {
                background: #111827;
                border: 1px solid #24324a;
                border-radius: 8px;
            }
            """
        )
        header_layout = QHBoxLayout(header_bar)
        header_layout.setContentsMargins(14, 8, 14, 8)
        header_layout.setSpacing(10)

        brand_title = QLabel("WagnAI")
        brand_title.setStyleSheet(
            "color: #f8fafc; font-size: 16px; font-weight: 700; letter-spacing: 0.4px; border: none;"
        )

        brand_tag = QLabel("LOCAL CODING AGENT")
        brand_tag.setStyleSheet(
            "color: #60a5fa; font-size: 10px; font-weight: 700; letter-spacing: 1.2px; border: none;"
        )

        self.model_badge = QLabel(DEFAULT_MODEL)
        self.model_badge.setStyleSheet(
            "background: #162030; color: #93c5fd; border: 1px solid #2b3a55;"
            "border-radius: 5px; padding: 2px 8px; font-size: 11px;"
        )

        self.mcp_btn = QPushButton("MCP")
        self.mcp_btn.setObjectName("mcpBtn")
        self.mcp_btn.setToolTip("Click to view connected MCP servers and tools")
        self.mcp_btn.setStyleSheet(
            """
            QPushButton#mcpBtn {
                background: #162030;
                color: #7dd3fc;
                border: 1px solid #2b3a55;
                border-radius: 5px;
                padding: 3px 8px;
                font-size: 11px;
            }
            QPushButton#mcpBtn:hover {
                background: #1f2d44;
                border-color: #3b82f6;
            }
            """
        )
        self.mcp_btn.clicked.connect(self.show_mcp_info)

        header_layout.addWidget(brand_title)
        header_layout.addWidget(brand_tag)
        header_layout.addStretch()
        header_layout.addWidget(self.mcp_btn)
        header_layout.addWidget(self.model_badge)

        # Left: Workspace file tree
        self.fs_model = QFileSystemModel(self)
        self.fs_model.setRootPath(str(WORKSPACE))

        self.tree = QTreeView()
        self.tree.setModel(self.fs_model)
        root_idx = self.fs_model.index(str(WORKSPACE))
        self.tree.setRootIndex(root_idx)
        self.tree.setMinimumWidth(250)
        self.tree.setAlternatingRowColors(False)
        self.tree.setHeaderHidden(True)
        self.tree.setSelectionMode(QTreeView.SelectionMode.SingleSelection)
        self.tree.setDragEnabled(True)
        self.tree.setDragDropMode(QAbstractItemView.DragDropMode.DragOnly)
        for col in range(1, self.fs_model.columnCount()):
            self.tree.hideColumn(col)

        tree_panel = QWidget()
        tree_layout = QVBoxLayout()
        tree_layout.setContentsMargins(0, 0, 0, 0)
        tree_layout.addWidget(QLabel("Files (drag into prompt)"))
        tree_layout.addWidget(self.tree, stretch=1)
        tree_panel.setLayout(tree_layout)

        # Center: Streaming chat + thinking log
        self.transcript = QTextEdit()
        self.transcript.setReadOnly(True)
        self.transcript.setMouseTracking(True)
        self.transcript.viewport().setMouseTracking(True)
        self.transcript.viewport().installEventFilter(self)
        self.transcript.verticalScrollBar().valueChanged.connect(self._position_response_buttons)
        self._formats = self._build_transcript_formats()

        # Right: Tool activity log
        self.tool_log = QListWidget()
        self.tool_log.setMinimumWidth(280)

        self._tool_opacity = QGraphicsOpacityEffect(self.tool_log)
        self._tool_opacity.setOpacity(1.0)
        self.tool_log.setGraphicsEffect(self._tool_opacity)
        self._tool_flash_anim = QPropertyAnimation(self._tool_opacity, b"opacity", self)
        self._tool_flash_anim.setDuration(240)
        self._tool_flash_anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        splitter = QSplitter(Qt.Horizontal)
        splitter.addWidget(tree_panel)
        splitter.addWidget(self.transcript)
        splitter.addWidget(self.tool_log)
        splitter.setSizes([250, 590, 320])
        splitter.splitterMoved.connect(self._position_response_buttons)

        # Attached-file chip bar
        self.attached_bar = QFrame()
        self.attached_bar.setVisible(False)
        self.attached_bar.setStyleSheet(
            "QFrame { background: #162030; border: 1px solid #2b3a55; border-radius: 6px; }"
        )
        attached_layout = QHBoxLayout(self.attached_bar)
        attached_layout.setContentsMargins(10, 4, 6, 4)
        attached_layout.setSpacing(8)

        self.attached_file_label = QLabel("")
        self.attached_file_label.setStyleSheet("color: #93c5fd; font-size: 12px; border: none;")

        self.detach_file_btn = QPushButton("×")
        self.detach_file_btn.setFixedSize(22, 22)
        self.detach_file_btn.setToolTip("Detach file")
        self.detach_file_btn.setStyleSheet(
            """
            QPushButton {
                background: #2563eb;
                color: #ffffff;
                border: 1px solid #3b82f6;
                border-radius: 5px;
                padding: 0px;
                font-size: 14px;
                font-weight: bold;
            }
            QPushButton:hover { background: #3b82f6; }
            QPushButton:pressed { background: #1d4ed8; }
            """
        )
        self.detach_file_btn.clicked.connect(self.clear_selected_file)

        attached_layout.addWidget(self.attached_file_label)
        attached_layout.addStretch()
        attached_layout.addWidget(self.detach_file_btn)

        # Bottom: Prompt bar
        self.prompt_input = DroppablePromptInput()
        self.prompt_input.setPlaceholderText(
            "Ask WagnAI to build, edit, or test something (or drop a file here)..."
        )
        self.prompt_input.fileDropped.connect(self.set_selected_file)
        self.prompt_input.returnPressed.connect(self.send_prompt)

        self.deep_think_btn = QPushButton("Deep Think")
        self.deep_think_btn.setObjectName("deepThinkBtn")
        self.deep_think_btn.setCheckable(True)
        self.deep_think_btn.setToolTip("Enable extensive reasoning & self-checking")
        self.deep_think_btn.setStyleSheet(
            """
            QPushButton#deepThinkBtn {
                background: #162030;
                color: #93c5fd;
                border: 1px solid #2b3a55;
                border-radius: 6px;
                padding: 6px 10px;
            }
            QPushButton#deepThinkBtn:checked {
                background: #1d4ed8;
                color: #ffffff;
                border-color: #60a5fa;
                font-weight: bold;
            }
            """
        )

        self.send_btn = QPushButton("Send")
        self.send_btn.clicked.connect(self.send_prompt)

        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setObjectName("stopBtn")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.stop_agent)

        self.clear_btn = QPushButton("Clear")
        self.clear_btn.setObjectName("clearBtn")
        self.clear_btn.clicked.connect(self.clear_session)

        prompt_row = QHBoxLayout()
        prompt_row.addWidget(self.prompt_input)
        prompt_row.addWidget(self.deep_think_btn)
        prompt_row.addWidget(self.send_btn)
        prompt_row.addWidget(self.stop_btn)
        prompt_row.addWidget(self.clear_btn)

        # Status row
        self.pulse_label = QLabel("")
        self.pulse_label.setFixedWidth(28)
        self.pulse_label.setStyleSheet("color: #3b82f6; font-weight: bold;")
        self._pulse_frames = ["●", "●●", "●●●", "●●"]
        self._pulse_idx = 0
        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(300)
        self._pulse_timer.timeout.connect(self._tick_pulse)

        self.status_label = QLabel(f"Workspace: {WORKSPACE}")

        status_row = QHBoxLayout()
        status_row.addWidget(self.pulse_label)
        status_row.addWidget(self.status_label, stretch=1)

        root_layout = QVBoxLayout()
        root_layout.addWidget(header_bar)
        root_layout.addWidget(splitter, stretch=1)
        root_layout.addWidget(self.attached_bar)
        root_layout.addLayout(prompt_row)
        root_layout.addLayout(status_row)

        container = QWidget()
        container.setLayout(root_layout)
        self.setCentralWidget(container)

        self.load_stylesheet()

    def load_stylesheet(self):
        qss_path = resource_path("style.qss")
        if qss_path.exists():
            self.setStyleSheet(qss_path.read_text(encoding="utf-8"))

    def _create_response_copy_button(self, index: int) -> QPushButton:
        btn = QPushButton(self.transcript.viewport())
        btn.setIcon(self._copy_icon)
        btn.setIconSize(QSize(15, 15))
        btn.setText(" Copy")
        btn.setToolTip("Copy this response")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setStyleSheet(
            """
            QPushButton {
                background: #162030;
                color: #93c5fd;
                border: 1px solid #2b3a55;
                border-radius: 5px;
                padding: 2px 8px;
                font-size: 11px;
            }
            QPushButton:hover {
                background: #1f2d44;
                color: #dbeafe;
                border-color: #3b82f6;
            }
            """
        )
        btn.clicked.connect(lambda _checked=False, idx=index: self.copy_response_at(idx))
        btn.show()
        return btn

    def copy_response_at(self, index: int):
        if not (0 <= index < len(self._responses)):
            return
        entry = self._responses[index]
        cursor = QTextCursor(self.transcript.document())
        cursor.setPosition(entry["start"])
        cursor.setPosition(entry["end"], QTextCursor.MoveMode.KeepAnchor)
        text = cursor.selectedText().replace("\u2029", "\n").strip()
        if not text:
            return
        QApplication.clipboard().setText(text)
        btn: QPushButton = entry["btn"]
        btn.setIcon(self._copied_icon)
        btn.setText(" Copied")
        self.status_label.setText(f"Copied response #{index + 1}.")
        QTimer.singleShot(
            1200,
            lambda b=btn: (b.setIcon(self._copy_icon), b.setText(" Copy")),
        )

    def _position_response_buttons(self, *_args):
        vp = self.transcript.viewport()
        vp_rect = vp.rect()
        doc = self.transcript.document()

        for entry in self._responses:
            btn: QPushButton = entry["btn"]
            end_cursor = QTextCursor(doc)
            end_cursor.setPosition(entry["end"])
            rect = self.transcript.cursorRect(end_cursor)

            x = max(8, vp_rect.width() - btn.sizeHint().width() - 12)
            y = rect.bottom() + 4
            btn.resize(btn.sizeHint())
            btn.move(x, y)
            visible = (y + btn.height() >= 0) and (y <= vp_rect.height())
            btn.setVisible(visible)

    def _rel_target_path(self) -> str | None:
        if self.selected_file is None:
            return None
        try:
            return self.selected_file.resolve().relative_to(Path(WORKSPACE).resolve()).as_posix()
        except ValueError:
            return self.selected_file.name

    def _update_target_ui(self):
        rel = self._rel_target_path()
        if rel and self.selected_file is not None:
            self.attached_file_label.setText(f"📄 {self.selected_file.name}")
            self.attached_file_label.setToolTip(rel)
            self.attached_bar.setVisible(True)
            self.prompt_input.setPlaceholderText(f"Revise, edit, or test {self.selected_file.name}...")
        else:
            self.attached_bar.setVisible(False)
            self.attached_file_label.clear()
            self.attached_file_label.setToolTip("")
            self.prompt_input.setPlaceholderText(
                "Ask WagnAI to build, edit, or test something (or drop a file here)..."
            )

    def set_selected_file(self, path: Path | None):
        if path is not None and path.is_file():
            self.selected_file = path.resolve()
        else:
            self.selected_file = None
        self._update_target_ui()

    def clear_selected_file(self):
        self.selected_file = None
        self.tree.clearSelection()
        self._update_target_ui()

    def _pick_font_family(self, candidates: list[str], fallback: QFont.StyleHint) -> str:
        installed = set(QFontDatabase.families())
        for name in candidates:
            if name in installed:
                return name
        font = QFont()
        font.setStyleHint(fallback)
        return font.family()

    def _build_transcript_formats(self) -> dict[str, tuple[QTextCharFormat, QTextBlockFormat]]:
        ui_family = self._pick_font_family(
            ["Segoe UI Variable", "Inter", "Segoe UI", "SF Pro Text", "Aptos"],
            QFont.StyleHint.SansSerif,
        )
        mono_family = self._pick_font_family(
            ["Cascadia Code", "JetBrains Mono", "Consolas"],
            QFont.StyleHint.Monospace,
        )

        def make_pair(
            family: str,
            size: int,
            color: str,
            *,
            weight: QFont.Weight = QFont.Weight.Normal,
            italic: bool = False,
            bg: str | None = None,
            top_margin: int = 0,
            bottom_margin: int = 0,
            left_margin: int = 0,
        ) -> tuple[QTextCharFormat, QTextBlockFormat]:
            char_fmt = QTextCharFormat()
            font = QFont(family, size)
            font.setWeight(weight)
            font.setItalic(italic)
            char_fmt.setFont(font)
            char_fmt.setForeground(QColor(color))

            block_fmt = QTextBlockFormat()
            block_fmt.setTopMargin(top_margin)
            block_fmt.setBottomMargin(bottom_margin)
            block_fmt.setLeftMargin(left_margin)
            if bg:
                block_fmt.setBackground(QColor(bg))
            return char_fmt, block_fmt

        return {
            "user": make_pair(
                ui_family, 12, "#f8fafc",
                weight=QFont.Weight.DemiBold, top_margin=10, bottom_margin=4,
            ),
            "thinking_hdr": make_pair(
                mono_family, 10, "#7dd3fc",
                weight=QFont.Weight.Bold, bg="#162030", top_margin=6, bottom_margin=2, left_margin=8,
            ),
            "thinking": make_pair(
                ui_family, 11, "#8b9bb4",
                italic=True, left_margin=16, bottom_margin=4,
            ),
            "response_hdr": make_pair(
                ui_family, 10, "#60a5fa",
                weight=QFont.Weight.Bold, bg="#1b2434", top_margin=8, bottom_margin=0, left_margin=8,
            ),
            "response": make_pair(
                ui_family, 13, "#eef4fb",
                weight=QFont.Weight.Normal, bg="#1b2434", left_margin=8, bottom_margin=26,
            ),
            "warn": make_pair(
                mono_family, 11, "#fbbf24",
                top_margin=6, bottom_margin=4, left_margin=8,
            ),
            "error": make_pair(
                mono_family, 11, "#f87171",
                weight=QFont.Weight.Bold, top_margin=6, bottom_margin=4, left_margin=8,
            ),
        }

    def _format_thinking_header(self, expanded: bool, active: bool) -> str:
        arrow = "▴" if expanded else "▾"
        suffix = f"Thinking{self._dots_frames[self._dots_idx]}" if active else "Thinking"
        return f"{arrow} {suffix}"

    def _find_thinking_header_block(self, section_id: int):
        state = self._thinking_sections.get(section_id)
        if state and isinstance(state.get("hdr_block"), object):
            block = state["hdr_block"]
            if block.isValid() and isinstance(block.userData(), ThinkingHeaderData):
                return block
        doc = self.transcript.document()
        block = doc.begin()
        while block.isValid():
            data = block.userData()
            if isinstance(data, ThinkingHeaderData) and data.section_id == section_id:
                return block
            block = block.next()
        return None

    def _set_thinking_header_text(self, section_id: int):
        state = self._thinking_sections.get(section_id)
        if not state:
            return
        block = self._find_thinking_header_block(section_id)
        if block is None:
            return
        char_fmt, _ = self._formats["thinking_hdr"]
        cursor = QTextCursor(block)
        cursor.movePosition(QTextCursor.MoveOperation.StartOfBlock)
        cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor)
        cursor.removeSelectedText()
        cursor.insertText(self._format_thinking_header(state["expanded"], state["active"]), char_fmt)
        block.setUserState(0)

    def _tick_thinking_dots(self):
        if self._active_thinking_id is None:
            return
        self._dots_idx = (self._dots_idx + 1) % len(self._dots_frames)
        self._set_thinking_header_text(self._active_thinking_id)

    def _start_thinking_section(self) -> int:
        self._stop_thinking_dots()
        self._dots_idx = 0
        section_id = self._next_thinking_id
        self._next_thinking_id += 1

        hdr_text = self._format_thinking_header(expanded=False, active=True)
        hdr_block = self._append_text(hdr_text, "thinking_hdr", new_block=True)
        hdr_block.setUserData(ThinkingHeaderData(section_id))
        hdr_block.setUserState(0)

        body_block = self._append_text("", "thinking", new_block=True)
        body_block.setUserState(self.THINKING_BODY_STATE)
        body_block.setVisible(False)

        self._thinking_sections[section_id] = {
            "expanded": False,
            "active": True,
            "hdr_block": hdr_block,
            "end_block": body_block,
        }
        self._active_thinking_id = section_id
        self._turn_thinking_id = section_id
        self._thinking_needs_sep = False
        self._dots_timer.start()
        return section_id

    def _append_thinking_text(self, text: str):
        if self._turn_thinking_id is None:
            self._start_thinking_section()
        section_id = self._turn_thinking_id
        state = self._thinking_sections[section_id]
        expanded = bool(state.get("expanded"))

        if self._active_thinking_id != section_id:
            state["active"] = True
            self._active_thinking_id = section_id
            self._set_thinking_header_text(section_id)
            self._dots_timer.start()

        char_fmt, block_fmt = self._formats["thinking"]
        end_block = state.get("end_block")
        if end_block is not None and end_block.isValid():
            cursor = QTextCursor(end_block)
            cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock)
            if self._thinking_needs_sep and end_block.length() > 1:
                cursor.insertBlock(block_fmt, char_fmt)
        else:
            cursor = self.transcript.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.End)
            cursor.insertBlock(block_fmt, char_fmt)

        self._thinking_needs_sep = False
        start_block_num = cursor.blockNumber()
        cursor.insertText(str(text), char_fmt)
        end_block_num = cursor.blockNumber()

        doc = self.transcript.document()
        last_body_blk = None
        for num in range(start_block_num, end_block_num + 1):
            blk = doc.findBlockByNumber(num)
            if blk.isValid() and not isinstance(blk.userData(), ThinkingHeaderData):
                blk.setUserState(self.THINKING_BODY_STATE)
                blk_cursor = QTextCursor(blk)
                blk_cursor.setBlockFormat(block_fmt)
                blk.setVisible(expanded)
                last_body_blk = blk

        if last_body_blk is not None:
            state["end_block"] = last_body_blk

        doc.markContentsDirty(0, doc.characterCount())
        self.transcript.viewport().update()
        if expanded:
            self.transcript.ensureCursorVisible()
        self._position_response_buttons()

    def _stop_thinking_dots(self):
        self._dots_timer.stop()
        if self._active_thinking_id is not None:
            state = self._thinking_sections.get(self._active_thinking_id)
            if state:
                state["active"] = False
                self._set_thinking_header_text(self._active_thinking_id)
            self._active_thinking_id = None

    def _finish_turn_thinking(self):
        self._stop_thinking_dots()
        self._turn_thinking_id = None
        self._thinking_needs_sep = False

    def _toggle_thinking_section(self, section_id: int):
        state = self._thinking_sections.get(section_id)
        if not state:
            return
        state["expanded"] = not state["expanded"]
        self._set_thinking_header_text(section_id)

        hdr_block = self._find_thinking_header_block(section_id)
        if hdr_block is None:
            return

        block = hdr_block.next()
        while block.isValid() and block.userState() == self.THINKING_BODY_STATE:
            block.setVisible(state["expanded"])
            block = block.next()

        doc = self.transcript.document()
        doc.markContentsDirty(0, doc.characterCount())
        self.transcript.viewport().update()
        self._position_response_buttons()

    def eventFilter(self, obj, event):
        if obj is self.transcript.viewport():
            if event.type() == QEvent.Type.Resize:
                self._position_response_buttons()
            elif event.type() == QEvent.Type.MouseMove:
                cursor = self.transcript.cursorForPosition(event.position().toPoint())
                data = cursor.block().userData()
                is_hdr = isinstance(data, ThinkingHeaderData)
                self.transcript.viewport().setCursor(
                    Qt.CursorShape.PointingHandCursor if is_hdr else Qt.CursorShape.IBeamCursor
                )
            elif (
                event.type() == QEvent.Type.MouseButtonRelease
                and event.button() == Qt.MouseButton.LeftButton
                and not self.transcript.textCursor().hasSelection()
            ):
                cursor = self.transcript.cursorForPosition(event.position().toPoint())
                data = cursor.block().userData()
                if isinstance(data, ThinkingHeaderData):
                    self._toggle_thinking_section(data.section_id)
                    return True
        return super().eventFilter(obj, event)

    def _tick_pulse(self):
        self.pulse_label.setText(self._pulse_frames[self._pulse_idx])
        self._pulse_idx = (self._pulse_idx + 1) % len(self._pulse_frames)

    def _start_pulse(self):
        self._pulse_idx = 0
        self._tick_pulse()
        self._pulse_timer.start()

    def _stop_pulse(self):
        self._pulse_timer.stop()
        self.pulse_label.clear()

    def _flash_tool_log(self):
        self._tool_flash_anim.stop()
        self._tool_flash_anim.setStartValue(0.65)
        self._tool_flash_anim.setEndValue(1.0)
        self._tool_flash_anim.start()

    def _append_text(self, text: str, style: str = "response", *, new_block: bool = False):
        cursor = self.transcript.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        char_fmt, block_fmt = self._formats.get(style, self._formats["response"])
        if new_block:
            cursor.insertBlock(block_fmt, char_fmt)
        cursor.insertText(text, char_fmt)
        block = cursor.block()
        if block.userState() == self.THINKING_BODY_STATE and style != "thinking":
            block.setUserState(0)
            block.setVisible(True)
        self.transcript.setTextCursor(cursor)
        self.transcript.ensureCursorVisible()
        return block

    def send_prompt(self):
        prompt = self.prompt_input.text().strip()
        if not prompt or self.thread is not None or self._restart_required:
            return

        self.prompt_input.clear()
        rel = self._rel_target_path()
        effective_prompt = f"[Target file: {rel}]\n{prompt}" if rel else prompt
        deep_think = self.deep_think_btn.isChecked()

        self.messages.append({"role": "user", "content": effective_prompt})
        self._mode = None
        self._turn_thinking_id = None
        self._thinking_needs_sep = False
        self._last_status_log = None
        prefix = f"You ({rel})" if rel else "You"
        tag = " [Deep Think]" if deep_think else ""
        self._append_text(f"{prefix}{tag}: {prompt}", "user", new_block=True)

        self.send_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.status_label.setText("Running (Deep Think)..." if deep_think else "Running...")
        self._start_pulse()

        self.thread = QThread(self)
        self.worker = AgentWorker(self.messages, deep_think=deep_think)
        self.worker.moveToThread(self.thread)

        self.thread.started.connect(self.worker.run)
        self.worker.event.connect(self.on_agent_event)
        self.worker.finished.connect(self.on_worker_finished)
        self.worker.finished.connect(self.thread.quit)
        self.worker.finished.connect(self.thread.deleteLater)

        self.thread.start()

    def stop_agent(self):
        if self.worker:
            self.worker.cancel()
            self.status_label.setText("Stopping...")

    def clear_session(self):
        if self.thread is not None:
            return
        self._finish_turn_thinking()
        self._thinking_sections.clear()
        self._last_status_log = None
        for entry in self._responses:
            entry["btn"].deleteLater()
        self._responses.clear()
        self.messages = [SYSTEM_MSG.copy()]
        self.transcript.clear()
        self.tool_log.clear()
        self.status_label.setText("Conversation memory cleared.")

    def show_mcp_info(self):
        try:
            ensure_mcp()
            details = mcp_describe()
        except Exception as exc:
            details = f"MCP status unavailable: {exc}"
        QMessageBox.information(self, "MCP Servers & Tools", details)

    def on_agent_event(self, kind: str, payload: object):
        if kind == "model":
            self.model_badge.setText(str(payload))
        elif kind == "mcp_status":
            msg = str(payload)
            self.mcp_btn.setText(msg)
            self.mcp_btn.setToolTip(f"{msg}\nClick to view servers and tools")
            if not self._mcp_reported:
                self._mcp_reported = True
                self.tool_log.addItem(msg)
                self._flash_tool_log()
        elif kind == "status":
            msg = str(payload)
            self.status_label.setText(msg)
            bucket = msg.split("(")[0].strip() if "Pulling " in msg else msg
            if bucket != self._last_status_log:
                self._last_status_log = bucket
                self._append_text(f"[Setup] {msg}", "warn", new_block=True)
                self.tool_log.addItem(f"Setup: {bucket}")
                self._flash_tool_log()
        elif kind == "restart_required":
            self._finish_turn_thinking()
            self._mode = None
            self._restart_required = True
            msg = str(payload) or (
                "Ollama has been installed and started. Please restart WagnAI to finish setup."
            )
            self._append_text(f"[Restart Required] {msg}", "warn", new_block=True)
            self.tool_log.addItem("Setup: Restart required")
            self._flash_tool_log()
            self.status_label.setText("Restart required.")
            QMessageBox.information(self, "Restart Required", msg)
        elif kind == "thinking":
            self._mode = "thinking"
            self._append_thinking_text(str(payload))
        elif kind == "content":
            self._stop_thinking_dots()
            if self._mode != "content":
                self._append_text("✦ WAGNAI", "response_hdr", new_block=True)
                self._append_text("\n", "response")
                start_pos = self.transcript.textCursor().position()
                idx = len(self._responses)
                btn = self._create_response_copy_button(idx)
                self._responses.append({"start": start_pos, "end": start_pos, "btn": btn})
                self._mode = "content"
            self._append_text(str(payload), "response")
            end_pos = self.transcript.textCursor().position()
            self._responses[-1]["end"] = end_pos
            self._position_response_buttons()
        elif kind == "json_retry":
            self._stop_thinking_dots()
            self._thinking_needs_sep = True
            self._mode = None
            self._append_text(f"[JSON Retry] {payload}", "warn", new_block=True)
            self.tool_log.addItem(f"JSON retry: {payload}")
            self._flash_tool_log()
        elif kind == "tool_call":
            self._stop_thinking_dots()
            self._thinking_needs_sep = True
            info = payload
            self.tool_log.addItem(f"Step {info['step']} -> {info['name']}({info['args']})")
            self._flash_tool_log()
        elif kind == "tool_result":
            info = payload
            summary = info["result"].splitlines()[0] if info["result"] else ""
            self.tool_log.addItem(f"  Result [{info['name']}]: {summary}")
            self._flash_tool_log()
        elif kind == "done":
            self._finish_turn_thinking()
            self._mode = None
            self.status_label.setText(f"Ready — files in {payload}")
        elif kind == "cancelled":
            self._finish_turn_thinking()
            self._mode = None
            self._append_text("[Cancelled]", "warn", new_block=True)
            self.status_label.setText("Cancelled.")
        elif kind == "max_steps":
            self._finish_turn_thinking()
            self._mode = None
            self._append_text(f"[Paused at {payload} steps]", "warn", new_block=True)
            self.status_label.setText("Reached max_steps. Send another prompt to continue.")
        elif kind == "error":
            self._finish_turn_thinking()
            self._mode = None
            self._append_text(f"[Error] {payload}", "error", new_block=True)
            self.status_label.setText("Error occurred.")

    def on_worker_finished(self):
        if self.worker is not None:
            self.messages = self.worker.messages
        self._finish_turn_thinking()
        self._stop_pulse()
        self.worker = None
        self.thread = None
        self.send_btn.setEnabled(not self._restart_required)
        self.prompt_input.setEnabled(not self._restart_required)
        self.stop_btn.setEnabled(False)

    def closeEvent(self, event):
        self._finish_turn_thinking()
        self._stop_pulse()
        self._tool_flash_anim.stop()
        if self.worker:
            self.worker.cancel()
        shutdown_mcp()
        super().closeEvent(event)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    icon_file = resource_path("WagnAI.ico")
    if icon_file.exists():
        app.setWindowIcon(QIcon(str(icon_file)))
    win = MainWindow()
    win.show()
    sys.exit(app.exec())

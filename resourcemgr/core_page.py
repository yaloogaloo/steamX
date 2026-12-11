"""Core-component presentation using the existing deployment snapshot and commands."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QFrame, QGridLayout, QHBoxLayout, QMenu, QPushButton, QScrollArea, QVBoxLayout, QWidget

from .product_widgets import ElidedLabel, grid, panel, readable_size, set_cell, text, tone
from .steam_process import RUNNING, STOPPED, UNKNOWN
from .theme import icon


DEPLOYMENT = {"ok": "已部署", "missing": "文件缺失", "changed": "文件已变更",
              "unreadable": "无法读取", "untracked": "未登记", "inactive": "未部署"}
CACHE = {"ready": "在库", "missing": "缺失", "changed": "大小不符", "unreadable": "无法读取"}


class CorePage(QScrollArea):
    def __init__(self, window):
        super().__init__()
        self.window = window
        self.mode = "import"
        self.files = None
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 1, 0)
        layout.setSpacing(12)
        self.setWidget(page)

        summary, content = panel()
        heading = QHBoxLayout()
        self.emblem = text(role="pageEmblem")
        self.emblem.setFixedSize(42, 42)
        self.emblem.setAlignment(Qt.AlignmentFlag.AlignCenter)
        heading.addWidget(self.emblem)
        title = QVBoxLayout()
        title.setSpacing(3)
        self.name = ElidedLabel()
        self.name.setObjectName("productTitle")
        self.subtitle = text(role="muted")
        title.addWidget(self.name)
        title.addWidget(self.subtitle)
        heading.addLayout(title, 1)
        content.addLayout(heading)

        tiles = QHBoxLayout()
        self.tile_icons = []
        self.component = self.tile(tiles, "组件状态", "core")
        self.steam = self.tile(tiles, "Steam 状态", "monitor")
        self.cache = self.tile(tiles, "本地缓存", "archive")
        content.addLayout(tiles)
        actions = QHBoxLayout()
        self.main = QPushButton()
        self.main.setProperty("primary", True)
        self.main.clicked.connect(self.activate)
        actions.addWidget(self.main)
        actions.addStretch(1)
        self.manage = QPushButton("组件管理")
        self.menu = QMenu(self.manage)
        self.manage.setMenu(self.menu)
        self.replace_action = self.menu.addAction("更换核心包", lambda: window.choose_core(True))
        self.attach_action = self.menu.addAction("补充原始 ZIP", self.supplement)
        actions.addWidget(self.manage)
        content.addLayout(actions)
        layout.addWidget(summary)

        self.information, contents = panel()
        contents.addWidget(text("组件信息", "sectionTitle"))
        info = QGridLayout()
        info.setHorizontalSpacing(12)
        info.setVerticalSpacing(8)
        self.path = ElidedLabel()
        self.original = ElidedLabel()
        self.date = text()
        self.count = text()
        self.archive = text()
        for row, (name, widget) in enumerate((("目标目录", self.path), ("导入日期", self.date),
                                             ("包含文件", self.count), ("原始 ZIP", self.original),
                                             ("保管状态", self.archive))):
            info.addWidget(text(name, "muted"), row, 0)
            info.addWidget(widget, row, 1)
        info.setColumnStretch(1, 1)
        self.copy = QPushButton("复制")
        self.copy.setProperty("compactAction", True)
        self.copy.clicked.connect(self.copy_path)
        info.addWidget(self.copy, 0, 2)
        contents.addLayout(info)
        self.alert = QFrame(objectName="statusTile")
        warning = QHBoxLayout(self.alert)
        warning.setContentsMargins(10, 7, 10, 7)
        self.warning = text()
        self.warning.setWordWrap(True)
        tone(self.warning, "warning")
        warning.addWidget(self.warning, 1)
        self.attach = QPushButton("补充 ZIP")
        self.attach.clicked.connect(self.supplement)
        warning.addWidget(self.attach)
        contents.addWidget(self.alert)
        layout.addWidget(self.information)

        self.manifest, files = panel(compact=True)
        self.expand = QPushButton()
        self.expand.setProperty("disclosure", True)
        self.expand.setCheckable(True)
        self.expand.toggled.connect(self.toggle_files)
        files.addWidget(self.expand)
        self.table = grid(("文件相对路径", "大小", "本地缓存", "实际部署"))
        self.table.setFixedHeight(225)
        self.table.hide()
        files.addWidget(self.table)
        layout.addWidget(self.manifest)
        layout.addStretch(1)
        self.refresh_icons()
        self.render(None, "")
        self.steam_state(UNKNOWN)

    def tile(self, layout, title, symbol):
        frame = QFrame(objectName="statusTile")
        card = QGridLayout(frame)
        card.setContentsMargins(9, 8, 9, 8)
        card.setVerticalSpacing(3)
        image = text()
        self.tile_icons.append((image, symbol))
        card.addWidget(image, 0, 0)
        card.addWidget(text(title, "muted"), 0, 1)
        value = text(role="stateValue")
        card.addWidget(value, 1, 1)
        card.setColumnStretch(1, 1)
        layout.addWidget(frame, 1)
        return value

    def refresh_icons(self):
        self.emblem.setPixmap(icon("core").pixmap(24, 24))
        for image, symbol in self.tile_icons:
            image.setPixmap(icon(symbol).pixmap(16, 16))
        self.expand.setIcon(icon("down" if self.expand.isChecked() else "right"))

    def toggle_files(self, expanded):
        self.table.setVisible(expanded)
        self.expand.setIcon(icon("down" if expanded else "right"))

    def copy_path(self):
        QApplication.clipboard().setText(self.path.value)
        self.window.record_feedback("已复制组件目标目录")

    def supplement(self):
        self.window.choose_original(self.window.snapshot["core"])

    def activate(self):
        if self.mode == "disable":
            self.window.uninstall_core()
        elif self.mode == "enable":
            self.window.install_core()
        else:
            self.window.choose_core(False)

    def steam_state(self, status, detail=""):
        self.steam.setText(status)
        self.steam.setToolTip(detail)
        tone(self.steam, "success" if status == RUNNING else "neutral" if status == STOPPED else "warning")

    def render(self, core, fallback):
        self.name.set_value(core["name"] if core else "尚未导入核心包")
        self.subtitle.setText((core.get("description") or core.get("url") or "") if core
                              else "导入 ZIP 后可从本地缓存开启组件。")
        self.subtitle.setVisible(bool(self.subtitle.text()))
        self.information.setVisible(bool(core or fallback))
        self.manifest.setVisible(bool(core))
        self.path.set_value((core["directory"] if core else fallback) or "尚未设置")
        self.copy.setVisible(self.path.value != "尚未设置")
        self.date.setText(core["created_at"][:10] if core else "—")
        self.count.setText(f"{core['count']} 个文件" if core else "—")
        self.original.set_value((core["original_name"] or "未知") if core else "—")
        self.archive.setText(core["archive_status"] if core else "—")
        problem = ""
        if core:
            group = core["groups"]["C"]
            self.component.setText(self.window.core_state_text(core))
            tone(self.component, "success" if group["state"] == "installed" else
                 "neutral" if group["state"] == "inactive" else "warning")
            self.cache.setText("可用" if core["cache_ready"] else "需重建" if core["installable"] else "不可用")
            tone(self.cache, "success" if core["cache_ready"] else "warning")
            if not core["cache_ready"]:
                problem = "缓存缺失、损坏或无法读取。" + ("开启时可由原始 ZIP 重建。" if core["installable"] else "")
            elif core["archive_status"] != "已保管":
                problem = "原始 ZIP 当前不可用。本地缓存仍可用于开启组件。"
            files = core.get("file_records", ())
            self.expand.setText(f"组件文件清单 · {len(files)} 个文件")
            if self.files != files:
                self.files = files
                self.table.setRowCount(len(files))
                for row, item in enumerate(files):
                    for column, value in enumerate((item["relative"], readable_size(item["size"]),
                                                    CACHE[item["cache"]], DEPLOYMENT[item["deployment"]])):
                        set_cell(self.table, row, column, value)
        else:
            self.component.setText("尚未导入")
            self.cache.setText("无缓存")
            tone(self.component, "neutral")
            tone(self.cache, "neutral")
        self.warning.setText(problem)
        self.alert.setVisible(bool(problem or core and core["can_attach_archive"]))

    def update_actions(self, core, enabled, operation):
        expected = bool(core and core["groups"]["C"]["expected"])
        self.mode = "disable" if expected else "enable" if core else "import"
        self.main.setText(operation or {"disable": "关闭核心组件", "enable": "开启核心组件",
                                        "import": "导入核心包"}[self.mode])
        self.main.setEnabled(enabled and not operation and (expected or not core or core["installable"]))
        self.replace_action.setVisible(bool(core) and not expected)
        self.attach_action.setVisible(bool(core and core["can_attach_archive"]))
        self.manage.setVisible(self.replace_action.isVisible() or self.attach_action.isVisible())
        self.manage.setEnabled(enabled and not operation)
        self.attach.setVisible(self.attach_action.isVisible())
        self.attach.setEnabled(enabled and not operation)

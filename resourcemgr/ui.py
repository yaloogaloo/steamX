from __future__ import annotations

from argparse import SUPPRESS, ArgumentParser
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile
import errno
import json
import os
import sqlite3
import sys

from PySide6.QtCore import (
    QByteArray, QFileSystemWatcher, QItemSelectionModel, QPointF, QRect, QSignalBlocker, QSize, Qt, QTimer, QUrl,
    Signal,
)
from PySide6.QtGui import QColor, QDesktopServices, QFont, QIcon, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QComboBox, QDialog, QFileDialog,
    QFrame, QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMenu, QPushButton,
    QScrollArea, QSizePolicy, QStackedWidget, QTextEdit, QVBoxLayout, QWidget,
)

from .core_lifecycle import close_core, enable_core, steam_state
from .cover_cache import CoverCache
from .data_location import Location, choose_location, open_library, record_location, startup_file
from .dialogs import AppDialog, acknowledge, confirm, show_details, text_input
from .filesystem import ManagerError
from .game_dialogs import Assignment, AssignmentDialog, MergeDialog, MoveDialog, game_choice
from .game_matcher import Match
from .library_view import ACTION, DropTable, ENTRY, GameFilter, GameModel
from .save_dialogs import SaveResponse, SaveUi
from .save_paths import safe_directory
from .service import ABNORMAL, DuplicateArchive, Manager, SLOT_LABELS, matching_games, read_persisted_theme
from .steam_association import IntakeBatch, Report, finish_history, finish_intake, inspect_history, inspect_intake, stage_intake
from .steam_metadata import STORE, SteamCatalog
from .steam_metadata_page import MetadataJobs, SteamReceipt, SteamSearchDialog
from .steam_process import RUNNING, UNKNOWN, SteamProcess, SteamState
from .theme import apply_theme, icon, token
from .website_page import WebsiteChange, WebsitePage


VERSION = "0.7.3-rc.1"
BRAND_ICON = Path(__file__).with_name('assets') / 'brand' / 'steamX.ico'
BUSINESS_PAGES = (("游戏库", "library"), ("核心组件管理", "core"), ("云端备份", "cloud"),
                  ("资源网站", "globe"))
PAGES = tuple(name for name, _ in BUSINESS_PAGES) + ("设置",)
CLOUD_PAGE = PAGES.index("云端备份")
WEBSITE_PAGE = PAGES.index("资源网站")
SETTINGS_PAGE = len(BUSINESS_PAGES)
DIRECTORIES = {"A": "Lua 文件目录", "B": "Manifest 文件目录", "C": "核心组件目录"}


def add_menu_group(menu, title, symbol, commands):
    if not commands:
        return
    if len(commands) > 1:
        submenu = menu.addMenu(icon(symbol), title)
        submenu.setObjectName(menu.objectName())
        menu = submenu
        symbol = None
    for text, callback, *override in commands:
        item_icon = override[0] if override else symbol
        if item_icon == "trash" and len(commands) > 1:
            menu.addSeparator()
        if item_icon:
            action = menu.addAction(icon(item_icon, token("error") if item_icon == "trash" else None), text)
        else:
            action = menu.addAction(text)
        action.triggered.connect(callback)


@dataclass(frozen=True)
class ImportReport:
    message: str
    assignments: tuple[tuple[str, str], ...]
    problems: list[str]


@dataclass(frozen=True)
class AssociationChange:
    message: str
    target: str
    moved: tuple[str, ...] = ()
    merged: tuple[str, ...] = ()
    empty: tuple[dict, ...] = ()


def error_message(exc: Exception) -> str:
    if isinstance(exc, ManagerError):
        return str(exc)
    if isinstance(exc, PermissionError):
        return f"无法访问文件或目录。请检查权限并关闭占用文件的程序。\n{exc.filename or exc}"
    if isinstance(exc, FileNotFoundError):
        return f"找不到文件或目录。\n{exc.filename or exc}"
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        return "磁盘空间不足。请释放空间后重试。"
    if isinstance(exc, sqlite3.Error):
        return f"无法读取或保存本地记录。\n{exc}"
    return f"操作未能完成。\n{exc}"


def label(text="", name=""):
    widget = QLabel(text)
    widget.setObjectName(name)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    return widget


def button(text, callback, *, primary=False, pictogram=None):
    widget = QPushButton(text)
    widget.setProperty("primary", primary)
    widget.clicked.connect(callback)
    if pictogram:
        widget.setProperty("pictogram", pictogram)
        widget.setIcon(icon(pictogram, token("on_accent") if primary else None))
    return widget


def surface():
    frame = QFrame()
    frame.setObjectName("surface")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(18, 16, 18, 16)
    layout.setSpacing(10)
    return frame, layout


def batch(entries, operation, verb):
    successes = files = duplicates = 0
    problems = []
    for name, value in entries:
        try:
            result = operation(value)
            successes += 1
            files += result.count
            if result.protected:
                problems.extend(f"{name} · 保留：{path}" for path in result.protected)
        except DuplicateArchive:
            duplicates += 1
        except Exception as exc:
            problems.append(f"{name} · {error_message(exc)}")
    summary = f"{verb} · {successes}/{len(entries)} 项，{files} 个文件"
    if duplicates:
        summary += f" · 跳过 {duplicates} 个重复 ZIP"
    return summary, problems


def default_window_size(available: QRect) -> tuple[int, int]:
    width_limit = max(1, available.width() - 16)
    height_limit = max(1, available.height() - 16)
    # A 1280px-wide work area lands near 1100–1200. Larger desks keep the same ratio.
    width = min(width_limit, max(min(1120, width_limit), round(available.width() * 0.90)))
    height = min(height_limit, max(min(660, height_limit), round(available.height() * 0.94)))
    return width, height


def minimum_window_size(available: QRect) -> tuple[int, int]:
    return (min(850, max(640, available.width() - 8)), min(530, max(400, available.height() - 8)))


def _window_state_path(directory: Path) -> Path:
    return Path(directory) / "window.json"


def load_window_geometry(directory: Path) -> QByteArray | None:
    try:
        payload = json.loads(_window_state_path(directory).read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("version") != 1:
            return None
        geometry = QByteArray(bytes.fromhex(payload["geometry"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return None if geometry.isEmpty() else geometry


class StatusFilter(QComboBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(token("arrow")), 1.4, Qt.PenStyle.SolidLine,
                            Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        x, y = self.width() - 15, self.height() / 2
        painter.drawPolyline(QPolygonF([QPointF(x - 4, y - 2), QPointF(x, y + 2), QPointF(x + 4, y - 2)]))


class MainWindow(QMainWindow):
    core_progress = Signal(str, str)

    def __init__(self, data_directory: Path, *, steam=None, catalog=None, startup_config=None,
                 location_source="command", save_manifest=None, save_resolver=None, initial_theme=None):
        super().__init__()
        self.data_directory = data_directory
        self.theme = initial_theme if initial_theme in ("light", "dark") else read_persisted_theme(data_directory)
        application = QApplication.instance()
        if application is not None and application.property("steamxTheme") != self.theme:
            apply_theme(application, self.theme)
        self.manager = None
        self.steam = steam if steam is not None else SteamProcess()
        self.covers = CoverCache(data_directory)
        self.metadata = (MetadataJobs(self, catalog if catalog is not None else SteamCatalog(self.covers), self.covers)
                         if catalog is not False else None)
        save_options = {"resolver": save_resolver} if save_resolver is not None else {}
        self.save_ui = SaveUi(self, startup_config, location_source, manifest=save_manifest, **save_options)
        from .cloud_dialogs import CloudUi
        self.cloud_ui = CloudUi(self)
        self.history_pending = False
        self.steam_refreshes = set()
        self.core_closing = False
        self.core_progress.connect(self.show_core_progress, Qt.ConnectionType.QueuedConnection)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="steamx")
        self.actions = deque()
        self.future = None
        self.current = None
        self.pending_monitor = 0
        self.ready = False
        self.snapshot = {"resources": [], "games": [], "core": None, "settings": dict.fromkeys(DIRECTORIES, "")}
        self.expanded_games = set()
        self.page_messages = [""] * len(PAGES)
        self.page_details = {}
        self.page = 0
        self.setWindowTitle("steamX · 资源包与运行环境管理")
        self.setWindowIcon(QIcon(str(BRAND_ICON)))
        self._build()
        with QSignalBlocker(self.appearance):
            self.appearance.setCurrentIndex(max(0, self.appearance.findData(self.theme)))

        self.watcher = QFileSystemWatcher(self)
        self.watcher.directoryChanged.connect(self._directory_changed)
        self.debounce = QTimer(self, singleShot=True, interval=350)
        self.debounce.timeout.connect(lambda: self.request_monitor(1))
        self.audit = QTimer(self, interval=12_000)
        self.audit.timeout.connect(lambda: self.request_monitor(2))
        self.audit.start()
        self.poll = QTimer(self, interval=35)
        self.poll.timeout.connect(self._poll)
        self._apply_initial_placement()
        self.table.set_library_phase("loading")
        self.submit("正在读取本地记录…", reload_settings=True, mode="full")

    def _build(self):
        root = QWidget()
        self.setCentralWidget(root)
        row = QHBoxLayout(root)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        sidebar = QFrame(objectName="sidebar")
        sidebar.setFixedWidth(176)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(13, 23, 13, 16)
        side.setSpacing(6)
        side.addWidget(label("  steamX", "brand"))
        side.addWidget(label("   资源与运行环境", "brandSubtitle"))
        side.addSpacing(24)
        self.nav = QButtonGroup(self)
        for index, (name, symbol) in enumerate((*BUSINESS_PAGES, ("设置", "settings"))):
            if index == SETTINGS_PAGE:
                side.addStretch(1)
            control = QPushButton(name)
            control.setProperty("nav", True)
            control.setCheckable(True)
            control.setFixedHeight(39)
            control.setIcon(icon(symbol, "#c6d9e8"))
            control.setIconSize(QSize(16, 16))
            self.nav.addButton(control, index)
            side.addWidget(control)
        self.nav.button(0).setChecked(True)
        self.nav.idClicked.connect(self.show_page)
        side.addWidget(label("   v" + VERSION, "version"))
        row.addWidget(sidebar)

        content = QWidget()
        right = QVBoxLayout(content)
        right.setContentsMargins(22, 20, 22, 12)
        right.setSpacing(12)
        self.title = label(PAGES[0], "pageTitle")
        page_heading = QHBoxLayout()
        page_heading.addWidget(self.title, 1)
        self.core_refresh = button("刷新状态", self.refresh, pictogram="refresh")
        self.core_refresh.hide()
        page_heading.addWidget(self.core_refresh)
        right.addLayout(page_heading)
        self.pages = QStackedWidget()
        self.pages.addWidget(self._resource_page())
        self.pages.addWidget(self._core_page())
        cloud = QWidget()
        cloud_layout = QVBoxLayout(cloud)
        cloud_layout.setContentsMargins(0, 0, 0, 0)
        self.cloud_ui.settings(cloud_layout)
        self.pages.addWidget(cloud)
        self.website_page = WebsitePage(self.submit, self.website_feedback)
        self.website_page.changed.connect(self.update_status)
        self.pages.addWidget(self.website_page)
        self.pages.addWidget(self._settings_page())
        right.addWidget(self.pages, 1)
        bar = QFrame(objectName="statusBar")
        status = QHBoxLayout(bar)
        status.setContentsMargins(0, 8, 0, 0)
        self.status_meta = label("", "statusMeta")
        self.status_message = label("", "muted")
        self.status_message.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status_message.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        status.addWidget(self.status_meta)
        status.addWidget(self.status_message, 1)
        self.status_details = button("查看详情", self.open_status_details)
        self.status_cancel = button("取消备份", self.save_ui.cancel_backup)
        for control in (self.status_details, self.status_cancel):
            control.setProperty("statusAction", True)
            control.hide()
            status.addWidget(control)
        right.addWidget(bar)
        self.cloud_ui.view.summary_changed.connect(self.update_cloud_status)
        row.addWidget(content, 1)
        self.update_actions()

    def _resource_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        toolbar = QHBoxLayout()
        self.import_button = button("导入 ZIP", lambda: self.choose_resources(), primary=True, pictogram="add")
        self.refresh_button = button("刷新状态", self.refresh, pictogram="refresh")
        self.search = QLineEdit(placeholderText="搜索游戏、AppID 或资源包")
        self.search.setClearButtonEnabled(True)
        self.search_icon = self.search.addAction(icon("search"), QLineEdit.ActionPosition.LeadingPosition)
        self.search.setAccessibleName("搜索游戏、AppID 或资源包")
        self.filter = StatusFilter()
        self.filter.setAccessibleName("安装状态筛选")
        self.filter.setMinimumWidth(115)
        for text, key in (("全部状态", "all"), ("存在异常", "abnormal"),
                          ("未安装", "inactive"), ("部分安装", "partial"), ("已安装", "installed"),
                          ("多个资源包", "multiple"), ("未关联 Steam", "unlinked")):
            self.filter.addItem(text, key)
        toolbar.addWidget(self.import_button)
        toolbar.addSpacing(4)
        toolbar.addWidget(self.search, 1)
        toolbar.addWidget(self.filter)
        toolbar.addWidget(self.refresh_button)
        if self.metadata:
            self.metadata_button = QPushButton("补全信息", clicked=self.complete_history)
            self.metadata_button.setToolTip("批量补全历史游戏的 Steam 信息")
            toolbar.addWidget(self.metadata_button)
        layout.addLayout(toolbar)

        self.model = GameModel(self)
        self.proxy = GameFilter(self)
        self.proxy.setSourceModel(self.model)
        self.table = DropTable(covers=self.covers)
        self.table.setAccessibleName("游戏库列表")
        self.table.setModel(self.proxy)
        self.table.setup_columns()
        self.table.archives_dropped.connect(self.enqueue_import)
        self.table.drop_target_changed.connect(self.report_changed_drop)
        self.table.primary_action.connect(self.row_menu)
        self.table.doubleClicked.connect(self.open_details)
        self.table.detail_action.connect(self.open_details)
        self.table.source_requested.connect(self.choose_source)
        self.table.expanded.connect(lambda index: self.expansion_changed(index, True))
        self.table.collapsed.connect(lambda index: self.expansion_changed(index, False))
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.table_menu)
        self.table.selectionModel().selectionChanged.connect(lambda *_: self.update_actions())
        self.search.textChanged.connect(self.apply_filter)
        self.filter.currentIndexChanged.connect(self.apply_filter)
        layout.addWidget(self.table, 1)

        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.selection_count = label("未选择", "muted")
        self.selection_count.setWordWrap(True)
        self.install_selected = button("安装所选", lambda: self.install_entries())
        self.uninstall_selected = button("卸载所选", lambda: self.uninstall_entries())
        self.backup_selected = button("备份所选存档", self.backup_selected_saves)
        footer.addWidget(self.selection_count)
        footer.addStretch(1)
        for control in (self.install_selected, self.uninstall_selected, self.backup_selected):
            control.setProperty("footerAction", True)
            footer.addWidget(control)
        layout.addLayout(footer)
        return page

    def _core_page(self):
        from .core_page import CorePage

        self.core_page = CorePage(self)
        return self.core_page

    def _settings_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        panel, form = surface()
        form.addWidget(label("部署目录", "sectionTitle"))
        self.settings_fields = {}
        for slot, title in DIRECTORIES.items():
            field = QLineEdit(placeholderText="选择或输入绝对路径")
            field.setAccessibleName(title)
            self.settings_fields[slot] = field
            form.addWidget(label(title))
            row = QHBoxLayout()
            row.addWidget(field, 1)
            row.addWidget(button("浏览…", partial(self.browse, slot)))
            form.addLayout(row)
        note = label("新设置用于后续安装。已有安装继续使用登记的路径。", "muted")
        note.setWordWrap(True)
        form.addSpacing(3)
        form.addWidget(note)
        self.save = button("保存设置", self.save_settings, primary=True)
        form.addWidget(self.save, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(panel)
        appearance, appearance_layout = surface()
        row = QHBoxLayout()
        row.addWidget(label("外观", "sectionTitle"))
        row.addStretch(1)
        self.appearance = StatusFilter()
        self.appearance.setAccessibleName("主题")
        self.appearance.setMinimumWidth(145)
        self.appearance.addItem("亮色主题", "light")
        self.appearance.addItem("深色主题", "dark")
        self.appearance.currentIndexChanged.connect(self.change_theme)
        row.addWidget(self.appearance)
        appearance_layout.addLayout(row)
        layout.addWidget(appearance)
        self.save_ui.settings(layout)
        layout.addStretch(1)
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setWidget(page)
        return scroll

    def show_page(self, index):
        self.page = index
        self.pages.setCurrentIndex(index)
        self.nav.button(index).setChecked(True)
        self.title.setText(PAGES[index])
        self.core_refresh.setVisible(index == 1)
        if index == CLOUD_PAGE:
            self.cloud_ui.show_page()
        self.update_status()

    def apply_filter(self):
        self.update_library_view()
        self.table.show_overlay(bool(self.proxy.query or self.proxy.state != "all"))
        self.update_actions()

    def expansion_changed(self, index, expanded):
        game = index.data(ENTRY)
        if not game or "packages" not in game:
            return
        if expanded:
            self.expanded_games.add(game["id"])
        else:
            self.expanded_games.discard(game["id"])

    def update_library_view(self, games=None, change=None):
        selection = self.table.selectionModel()
        previous = [index.data(ENTRY) for index in selection.selectedRows(0)]
        game_ids = {row["id"] for row in previous if "packages" in row}
        package_ids = {row["id"] for row in previous if "packages" not in row}
        current = selection.currentIndex()
        current_key = current.data(ENTRY)["id"] if current.isValid() else None
        if change:
            moved = set(change.moved)
            for entry in previous:
                if "packages" not in entry:
                    continue
                if entry["id"] in change.merged:
                    game_ids.discard(entry["id"])
                    game_ids.add(change.target)
                    if current_key == entry["id"]:
                        current_key = change.target
                else:
                    scope = {pack["id"] for pack in self.proxy.matching_packages(entry)}
                    if scope and scope <= moved:
                        game_ids.discard(entry["id"])
                        package_ids.update(scope)
                        if current_key == entry["id"]:
                            current_key = next(pack["id"] for pack in entry["packages"] if pack["id"] in scope)
        vertical = self.table.verticalScrollBar()
        scroll = vertical.value()
        with QSignalBlocker(self.table), QSignalBlocker(selection):
            if games is not None:
                self.model.replace(games)
                self.expanded_games.intersection_update(game["id"] for game in games)
            self.proxy.update_filter(self.search.text(), self.filter.currentData())
            if change:
                selection.clearSelection()
            flags = QItemSelectionModel.SelectionFlag
            for row in range(self.proxy.rowCount()):
                index = self.proxy.index(row, 0)
                game = index.data(ENTRY)
                packages = self.proxy.matching_packages(game)
                if self.proxy.hasChildren(index):
                    self.table.setExpanded(index, game["id"] in self.expanded_games
                                           or self.proxy.show_searched_children(game))
                single = len(game["packages"]) == 1 and packages
                single_id = packages[0]["id"] if single else None
                if game["id"] in game_ids or single_id in package_ids:
                    selection.select(index, flags.Select | flags.Rows)
                if current_key is not None and current_key in (game["id"], single_id):
                    selection.setCurrentIndex(index, flags.NoUpdate)
                for at in range(self.proxy.rowCount(index)):
                    child = self.proxy.index(at, 0, index)
                    package_id = child.data(ENTRY)["id"]
                    if package_id in package_ids:
                        selection.select(child, flags.Select | flags.Rows)
                    if current_key == package_id:
                        selection.setCurrentIndex(child, flags.NoUpdate)
        vertical.setValue(scroll)

    def selected(self):
        keys = set()
        for index in self.table.selectionModel().selectedRows(0):
            entry = index.data(ENTRY)
            if "packages" in entry:
                keys.update(package["id"] for package in self.proxy.matching_packages(entry))
            else:
                keys.add(entry["id"])
        # Each selected package runs once in the same order as the library.
        return [package for game in self.snapshot["games"] for package in game["packages"]
                if package["id"] in keys]

    def update_actions(self):
        selected = self.selected()
        rows = [index.data(ENTRY) for index in self.table.selectionModel().selectedRows(0)]
        games = {entry["id"] if "packages" in entry else entry["game_id"] for entry in rows}
        self.selection_count.setText(f"{len(games)} 游戏 · {len(selected)} 包" if games else "未选择")
        self.selection_count.setAccessibleName(f"已选择 {len(games)} 个游戏 · {len(selected)} 个资源包")
        busy = bool(self.actions or (self.current and self.current[0]))
        enabled = self.ready and not busy and not self.save_ui.restarting
        self.website_page.set_editable(enabled)
        self.import_button.setEnabled(enabled)
        self.refresh_button.setEnabled(not busy)
        self.core_refresh.setEnabled(not busy)
        self.save.setEnabled(enabled)
        self.appearance.setEnabled(enabled)
        self.backup_selected.setEnabled(enabled and bool(games) and not self.save_ui.batch_active)
        scope, _ = self.deployment_scope(rows)
        self.install_selected.setEnabled(enabled and any(game["packages"] for game in scope))
        self.uninstall_selected.setEnabled(enabled and any(game["active_package_id"] for game in scope))
        core = self.snapshot["core"]
        operation = ("正在关闭…" if self.core_closing else
                     "正在开启…" if self.current and self.current[3] == "core-enable" else "")
        self.core_page.update_actions(core, enabled, operation)

    @staticmethod
    def can_recover(entry):
        group = entry["groups"]["B"]
        return group.get("expected", False) and group["state"] in ABNORMAL

    def update_cloud_status(self):
        if self.page == CLOUD_PAGE:
            self.update_status()

    def update_status(self):
        activity = ""
        fallback = ""
        if self.page == 0:
            phase = self.table.library_phase
            if phase == "loading":
                meta = "正在读取本地记录"
            elif phase == "error" and not self.ready:
                meta = "游戏记录读取失败"
            else:
                games = self.snapshot["games"]
                abnormal = sum(any(group["abnormal"] for group in game["groups"].values()) for game in games)
                meta = f"{len(games)} 个游戏 · {len(self.snapshot['resources'])} 个资源包 · {abnormal} 个异常游戏"
        elif self.page == 1:
            meta = ""
        elif self.page == CLOUD_PAGE:
            cloud = self.cloud_ui.view
            meta, activity = cloud.summary(), cloud.activity
            fallback = "当前无传输任务" if cloud.connected else ""
        elif self.page == WEBSITE_PAGE:
            meta = f"{self.website_page.proxy.rowCount()} 个网站"
            fallback = "就绪" if self.ready else ""
        else:
            count = sum(bool(path) for path in self.snapshot["settings"].values())
            meta = f"已配置 {count} / {len(DIRECTORIES)} 个目录"
        self.status_meta.setText(meta)
        message = activity or self.page_messages[self.page]
        if self.page == 1 and message and not (self.core_closing or self.current and self.current[0]):
            message = f"上次操作 · {message}"
        self.status_message.setToolTip(message)
        self.status_message.setText(message or fallback)
        self.status_details.setVisible(self.page in self.page_details)
        self.status_cancel.setVisible(self.save_ui.batch_active)
        self.status_cancel.setEnabled(not self.save_ui.cancel or not self.save_ui.cancel.is_set())

    def record_feedback(self, message, *, page=None, details=None):
        page = self.page if page is None else page
        self.page_messages[page] = message
        if details:
            self.page_details[page] = details
        self.update_status()

    def open_status_details(self):
        details = self.page_details.get(self.page)
        if details:
            details()

    def website_feedback(self, message):
        self.page_messages[WEBSITE_PAGE] = message
        self.update_status()

    def render(self, snapshot, reload_settings, change=None):
        self.snapshot = snapshot
        self.update_library_view(snapshot["games"], change)
        self.table.show_overlay(bool(self.proxy.query or self.proxy.state != "all"))
        self.core_page.render(snapshot["core"], snapshot["settings"]["C"])
        if "steam" in snapshot:
            self.set_steam_state(snapshot["steam"])
        if reload_settings:
            self.set_theme(snapshot["theme"])
            for slot, field in self.settings_fields.items():
                field.setText(snapshot["settings"][slot])
        self.save_ui.render(snapshot, reload_settings)
        paths = set(snapshot["watch_paths"])
        active = set(self.watcher.directories())
        if active - paths:
            self.watcher.removePaths(sorted(active - paths))
        if paths - active:
            self.watcher.addPaths(sorted(paths - active))
        self.update_status()

    def _directory_changed(self, _path):
        if self.ready:
            self.debounce.start()

    def request_monitor(self, level):
        if self.ready and not (self.save_ui.relocating or self.save_ui.restarting):
            self.pending_monitor = max(level, self.pending_monitor)
            self._next_task()

    def submit(self, status, action=None, *, reload_settings=False, mode="cached", completion=None):
        if self.save_ui.restarting or (self.save_ui.relocating and mode != "relocate"):
            return
        if not self.ready:
            self.table.set_library_phase("loading")
        self.actions.append((status, action, reload_settings, mode, 1 if mode.startswith("core-") else self.page,
                             completion))
        self._next_task()

    def _next_task(self):
        if self.future is not None:
            self.update_actions()
            return
        if self.actions:
            self.current = self.actions.popleft()
        elif self.pending_monitor:
            mode = "audit" if self.pending_monitor == 2 else "watch"
            self.current = ("", None, False, mode, self.page, None)
            self.pending_monitor = 0
        else:
            self.current = None
            self.poll.stop()
            self.update_actions()
            return
        status, action, _, mode, page, _ = self.current
        if status:
            self.page_messages[page] = status
            self.update_status()
        self.future = self.executor.submit(self._run, action, mode)
        self.poll.start()
        self.update_actions()

    def _run(self, action, mode):
        first = self.manager is None
        if first:
            self.manager = Manager(self.data_directory)
        result = error = snapshot = None
        try:
            if action is not None:
                result = action(self.manager)
        except Exception as exc:
            error = exc
        if mode not in ("websites", "core-prepare") and (mode != "appearance" or error is not None):
            try:
                scan = "full" if first else "cached" if mode in ("appearance", "core-enable", "core-close") else mode
                snapshot = self.manager.dashboard(scan)
                if first:
                    snapshot["websites"] = self.manager.websites.list()
                if first or scan in ("audit", "full") or mode in ("core-enable", "core-close"):
                    core = snapshot["core"]
                    snapshot["steam"] = steam_state(self.manager, self.steam, core["directory"] if core else "")
            except Exception as exc:
                error = error or exc
        return result, snapshot, error

    def _poll(self):
        if self.future is None or not self.future.done():
            return
        future = self.future
        status, _, reload_settings, mode, page, completion = self.current
        try:
            result, snapshot, error = future.result()
        except Exception as exc:
            result, snapshot, error = None, None, exc
        change = result if isinstance(result, AssociationChange) and error is None else None
        if snapshot is not None:
            first = not self.ready
            self.ready = True
            if first:
                self.website_page.model.load(snapshot.get("websites", []))
            if mode == "appearance":
                self.set_theme(snapshot["theme"])
            else:
                self.render(snapshot, reload_settings or first, change)
            self.table.set_library_phase("empty" if not snapshot.get("games") else "ready")
            if first:
                self.cloud_ui.start()
        elif not self.ready:
            detail = error_message(error) if error else "无法读取本地游戏记录。"
            self.table.set_library_phase("error", detail)
        problems = []
        if error:
            self.page_messages[page] = "操作出现错误" if status else "监控检查失败，可手动刷新"
            if status and completion is None:
                problems = [error_message(error)]
        elif status:
            if isinstance(result, SteamState):
                self.set_steam_state(result)
                message = "正在准备关闭核心组件…"
            elif isinstance(result, WebsiteChange):
                self.website_page.apply_change(result)
                message = result.message
            elif isinstance(result, (ImportReport, AssociationChange, IntakeBatch, Report, SaveResponse)):
                message = result.message
            else:
                message, problems = result or ("状态已更新", [])
            self.page_messages[page] = message
        self.future = self.current = None
        if mode == "core-close" or (mode == "core-prepare" and error):
            self.core_closing = False
        self.update_status()
        self._next_task()
        if mode == "core-prepare" and error is None:
            self.finish_core_preparation(result)
        if problems:
            self.show_problems(problems, page=page, summary=None if error else message)
        if isinstance(result, ImportReport) and error is None:
            self.show_import_result(result)
        if isinstance(result, IntakeBatch) and error is None:
            self.identify_intake(result)
        if isinstance(result, Report) and error is None:
            self.show_steam_receipt(result)
        if change and change.empty:
            self.offer_delete_empty_games(change.empty)
        if completion:
            completion(result, error)
        if status and error is None and self.page == CLOUD_PAGE:
            self.cloud_ui.refresh_local()

    def show_problems(self, problems, *, page=None, summary=None):
        messages = tuple(problems)
        if not messages:
            return
        summary = summary or messages[0].splitlines()[0]
        self.record_feedback(summary, page=page, details=lambda: show_details(
            self, "操作详情", summary, messages if messages != (summary,) else (), tone="warning",
        ))

    def refresh(self):
        self.submit("正在核验文件…", mode="full")

    def browse(self, slot):
        field = self.settings_fields[slot]
        path = QFileDialog.getExistingDirectory(
            self, DIRECTORIES[slot], field.text() or str(Path.home()),
            options=QFileDialog.Option.ShowDirsOnly | self.file_dialog_options()
        )
        if path:
            field.setText(str(Path(path)))

    def save_settings(self):
        values = {slot: field.text() for slot, field in self.settings_fields.items()}

        def save(manager):
            manager.save_settings(values)
            return "设置已保存", []

        self.submit("正在保存设置…", save, reload_settings=True)

    def set_theme(self, theme):
        self.theme = theme
        with QSignalBlocker(self.appearance):
            self.appearance.setCurrentIndex(self.appearance.findData(theme))
        application = QApplication.instance()
        if application.property("steamxTheme") == theme:
            return
        bars = self.table.verticalScrollBar(), self.table.horizontalScrollBar()
        positions = [bar.value() for bar in bars]
        apply_theme(application, theme)
        self.search_icon.setIcon(icon("search"))
        self.website_page.refresh_icons()
        self.core_page.refresh_icons()
        self.cloud_ui.view.refresh_icons()
        for control in self.findChildren(QPushButton):
            image = control.property("pictogram")
            if image:
                control.setIcon(icon(image, token("on_accent") if control.property("primary") else None))
        for bar, position in zip(bars, positions):
            bar.setValue(position)
        self.table.viewport().update()

    def change_theme(self):
        theme = self.appearance.currentData()
        if theme == self.theme:
            return
        self.set_theme(theme)

        def save(manager):
            manager.save_theme(theme)
            return "主题已保存", []

        self.submit("正在保存主题…", save, mode="appearance")

    def file_dialog_options(self):
        return QFileDialog.Option(0)

    def choose_resources(self, game_id=None):
        files, _ = QFileDialog.getOpenFileNames(self, "导入 ZIP 资源包", "", "ZIP 压缩包 (*.zip *.ZIP)",
                                               options=self.file_dialog_options())
        if files:
            self.enqueue_import([Path(path) for path in files], game_id)

    def report_changed_drop(self):
        self.page_messages[0] = "拖放目标已变化，请重新拖放。"
        self.update_status()

    def enqueue_import(self, paths, game_id=None):
        if not self.ready or not paths or self.actions or (self.current and self.current[0]):
            return
        if self.metadata:
            self.submit("正在保管 ZIP…", lambda manager: stage_intake(manager, paths, game_id))
            return
        shared = False
        if game_id is None:
            dialog = AssignmentDialog(self, self.snapshot["games"],
                                      [(path.name, path.stem) for path in paths])
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            assignments = dialog.assignments()
            shared = dialog.shared.isChecked()
        else:
            assignments = [Assignment(game_id=game_id)] * len(paths)
        self.submit("正在导入 ZIP…", partial(self.import_packages, paths, assignments, shared))

    @staticmethod
    def import_packages(paths, assignments, shared, manager):
        shared_id = None
        destinations = []

        def import_one(value):
            nonlocal shared_id
            path, target = value
            if path.suffix.casefold() != ".zip":
                raise ManagerError("请选择 ZIP 压缩包。")
            result = manager.import_resource(
                path, game_id=shared_id or target.game_id,
                game_name=None if shared_id else target.game_name,
            )
            if shared:
                shared_id = result.game_id
            destinations.append((path.name, manager.game_name(result.game_id)))
            return result

        summary, problems = batch(
            [(path.name, (path, target)) for path, target in zip(paths, assignments, strict=True)],
            import_one, "导入完成",
        )
        return ImportReport(summary, tuple(destinations), problems)

    def show_import_result(self, report):
        rows = [f"{archive}  →  {game}" for archive, game in report.assignments]
        rows.extend(report.problems)
        self.record_feedback(report.message, page=0, details=lambda: show_details(
            self, "ZIP 导入结果", report.message, rows,
        ))

    def linked_steam_games(self):
        return {game["appid"]: game["steam"] for game in self.snapshot["games"] if game.get("appid")}

    def identify_intake(self, batch):
        if not batch.items:
            self.show_steam_receipt(batch.report)
            return
        known = self.linked_steam_games()

        def complete(matches, error):
            if error:
                matches = [(item, Match(reason=error_message(error))) for item in batch.items]
            self.submit("正在保存资源关联…", lambda manager: finish_intake(manager, matches, batch.report))

        self.metadata.submit(lambda catalog: inspect_intake(batch, catalog, known), complete)

    def complete_history(self):
        if not self.ready or self.history_pending:
            return
        games = [game for game in self.snapshot["games"] if not game.get("appid")]
        if not games:
            self.page_messages[0] = "没有需要补全的游戏"
            self.update_status()
            return
        known = self.linked_steam_games()
        self.history_pending = True
        self.metadata_button.setEnabled(False)
        self.page_messages[0] = f"正在后台识别 {len(games)} 个历史游戏…"
        self.update_status()

        def complete(matches, error):
            self.history_pending = False
            self.metadata_button.setEnabled(True)
            if error:
                self.page_messages[0] = "Steam 信息补全失败"
                self.update_status()
                self.show_problems([error_message(error)])
            else:
                self.submit("正在保存历史游戏信息…", lambda manager: finish_history(manager, matches))

        self.metadata.submit(lambda catalog: inspect_history(games, catalog, known), complete)

    def show_steam_receipt(self, report):
        def associate(row):
            game = next((value for value in self.snapshot["games"] if value["id"] == row.game_id), None)
            if game:
                self.associate_steam(game, row.options)

        def assign(row):
            entry = next((value for value in self.snapshot["resources"] if value["id"] == row.package_id), None)
            if entry:
                self.move_entries([entry])

        self.record_feedback(report.message, page=0, details=lambda: SteamReceipt(
            self, report, associate, assign,
        ).show())

    def associate_steam(self, game, options=()):
        query = str(game["appid"]) if game.get("appid") else game["name"]
        dialog = SteamSearchDialog(self, self.metadata, query, options, known=self.linked_steam_games())
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        chosen = dialog.result_game
        dialog.deleteLater()
        if not accepted:
            return
        owner = next((entry for entry in self.snapshot["games"] if entry.get("appid") == chosen.appid
                      and entry["id"] != game["id"]), None)
        if owner:
            self.merge_entries([game], same_name_targets=[owner], steam=chosen)
        else:
            self.save_steam(game, chosen)

    def save_steam(self, game, chosen):
        def save(manager):
            previous = manager.identity.get(game["id"])
            if (previous["appid"] if previous else None) != game.get("appid"):
                raise ManagerError("Steam 关联已变化，请重新确认。")
            manager.link_steam(game["id"], chosen)
            return "Steam 游戏信息已保存", []

        self.submit("正在保存 Steam 信息…", save)

    def refresh_steam(self, game):
        if game["appid"] in self.steam_refreshes:
            return
        self.steam_refreshes.add(game["appid"])
        self.page_messages[0] = "正在后台刷新 Steam 游戏信息…"
        self.update_status()

        def lookup(catalog):
            result = catalog.detail(game["appid"], refresh=True)
            if not result or result.app_type != "game":
                raise ManagerError("Steam 当前未返回有效的游戏本体信息。")
            return catalog.with_cover(result)

        def complete(result, error):
            self.steam_refreshes.discard(game["appid"])
            if error:
                self.page_messages[0] = "Steam 信息刷新失败"
                self.update_status()
                self.show_problems([error_message(error)])
            else:
                self.save_steam(game, result)

        self.metadata.submit(lookup, complete)

    def steam_commands(self, game):
        if not game.get("appid"):
            return [("关联 Steam 游戏…", lambda: self.associate_steam(game))]
        commands = [
            ("修改 Steam 关联…", lambda: self.associate_steam(game)),
            ("刷新游戏信息", lambda: self.refresh_steam(game)),
            ("打开 Steam 商店页面", lambda: self.open_steam_page(game["appid"])),
            ("复制 AppID", lambda: self.copy_appid(game["appid"])),
        ]
        if game.get("display_name") != game.get("official_name"):
            commands.append(("使用 Steam 官方名称", lambda: self.submit(
                "正在更新显示名称…",
                lambda manager: self.apply_official_name(manager, game["id"]),
            )))
        return commands

    @staticmethod
    def apply_official_name(manager, game_id):
        manager.use_official_name(game_id)
        return "已使用 Steam 官方名称", []

    def open_steam_page(self, appid):
        if not QDesktopServices.openUrl(QUrl(f"{STORE}/app/{appid}/")):
            self.show_problems(["无法向默认浏览器发出打开请求。"])

    def copy_appid(self, appid):
        QApplication.clipboard().setText(str(appid))
        self.page_messages[0] = "已复制 Steam AppID"
        self.update_status()

    def choose_core(self, replace):
        name, _ = QFileDialog.getOpenFileName(self, "选择核心组件 ZIP", "", "ZIP 压缩包 (*.zip *.ZIP)",
                                             options=self.file_dialog_options())
        if name:
            filepath = Path(name)
            self.submit("正在保存核心包…", lambda manager: batch(
                [(filepath.name, filepath)], partial(manager.import_core, replace=replace), "核心包已入库"
            ))

    def choose_original(self, entry):
        if not entry or not entry["can_attach_archive"]:
            return
        name, _ = QFileDialog.getOpenFileName(self, "补充原始 ZIP", "", "ZIP 压缩包 (*.zip *.ZIP)",
                                             options=self.file_dialog_options())
        if name:
            self.submit("正在核验原始 ZIP…", lambda manager: batch(
                [(entry["name"], entry["id"])],
                lambda key: manager.attach_archive(key, Path(name)), "归档补充完成"
            ))

    def archive_description(self, entry):
        lines = [entry["archive_status"]]
        if entry["original_name"]:
            lines.append(entry["original_name"])
        if entry["archive_path"]:
            lines.extend((str(self.data_directory.resolve() / entry["archive_path"]),
                          f"{entry['archive_size']:,} 字节"))
        if entry["archive_digest"]:
            lines.append(f"SHA-256 {entry['archive_digest']}")
        return "\n".join(lines)

    def install_core(self):
        if self.core_page.main.isEnabled() and self.core_page.mode == "enable":
            self.submit("正在开启核心组件…", enable_core, mode="core-enable")

    def uninstall_core(self):
        if self.core_closing or not self.core_page.main.isEnabled() or self.core_page.mode != "disable":
            return
        self.core_closing = True
        self.submit("正在核验 Steam 状态…", lambda manager: steam_state(
            manager, self.steam, manager.core_deployment()[1].get("C", "")
        ), mode="core-prepare")

    @staticmethod
    def core_state_text(core):
        group = core["groups"]["C"]
        return {"installed": "已开启", "inactive": "已关闭"}.get(group["state"], group["label"])

    def set_steam_state(self, state):
        self.core_page.steam_state(state.status, state.detail or (str(state.executable) if state.executable else ""))

    def show_core_progress(self, message, state):
        if self.core_closing:
            self.set_steam_state(SteamState(state))
            self.page_messages[1] = message
            self.update_status()

    def confirm_steam_shutdown(self):
        return confirm(
            self, "关闭核心组件",
            "关闭核心组件需要暂时退出 Steam，移除组件文件后将自动重新启动 Steam。\n\n"
            "请先结束正在运行的游戏及重要下载任务。",
            "退出 Steam 并关闭组件",
        )

    def finish_core_preparation(self, state):
        cancelled = state.status == RUNNING and not self.confirm_steam_shutdown()
        if cancelled or state.status == UNKNOWN:
            self.core_closing = False
            self.page_messages[1] = "已取消关闭" if cancelled else "无法确认 Steam 客户端"
            self.update_status()
            self.update_actions()
            if state.status == UNKNOWN:
                self.show_problems([state.detail or "无法确认 Steam 客户端。"])
            return
        self.submit("正在关闭核心组件……", lambda manager: close_core(
            manager, self.steam, state, self.core_progress.emit
        ), mode="core-close")

    def row_menu(self, index, position):
        if not self.ready or self.actions or (self.current and self.current[0]):
            return
        menu = self.row_actions(index)
        try:
            if not menu.isEmpty():
                menu.exec(position)
        finally:
            menu.deleteLater()

    def table_menu(self, position):
        index = self.table.indexAt(position)
        if index.isValid():
            self.row_menu(index, self.table.viewport().mapToGlobal(position))

    def row_actions(self, index):
        entry = index.data(ENTRY)
        menu = QMenu(self)
        menu.setObjectName("libraryMenu")
        if entry is None:
            return menu
        index = index.siblingAtColumn(0)
        is_game = "packages" in entry
        game = entry if is_game else index.parent().data(ENTRY)
        packages = game["packages"]
        by_id = {package["id"]: package for package in packages}
        selected = by_id.get(game["selected_package_id"])
        active = by_id.get(game["active_package_id"])
        package = packages[0] if is_game and len(packages) == 1 else None
        if not is_game:
            package = entry
            selected = package if selected and selected["id"] == package["id"] else None
            active = package if active and active["id"] == package["id"] else None
        resources = []
        if is_game:
            resources.append(("添加资源包", lambda: self.choose_resources(game["id"])))
            if len(by_id) > 1:
                expanded = self.table.isExpanded(index)
                resources.append(("折叠资源包" if expanded else "展开资源包",
                                  lambda: self.table.setExpanded(index, not expanded)))
        elif selected is None:
            resources.append(("选为部署来源", lambda: self.choose_source(game["id"], package["id"])))
        if game["mixed"]:
            resources.append(("整理来源…", lambda: self.organize_source(game)))
        else:
            if selected:
                resources.append(("安装选定来源" if is_game and package is None else "安装资源包",
                                  lambda: self.install_entries([selected])))
            if active:
                resources.append(("卸载正在使用的来源" if is_game and package is None else "卸载资源包",
                                  lambda: self.uninstall_entries([active])))
        if package:
            resources.append(("查看资源包详情 / 编辑", lambda: self.details(package)))
            if package["can_attach_archive"]:
                resources.append(("补充原始 ZIP", lambda: self.choose_original(package)))
            resources.append(("移动资源包…", lambda: self.move_entries([package])))
        selection = self.table.selectionModel()
        if selection.isSelected(index):
            games = [row.data(ENTRY) for row in selection.selectedRows(0) if not row.parent().isValid()]
            selected_assets = self.selected()
            if is_game and len(games) > 1:
                resources.append(("合并游戏…", lambda: self.merge_entries(games)))
            if len(selected_assets) > 1:
                resources.append((f"移动所选资源包（{len(selected_assets)}）…",
                                  lambda: self.move_entries(selected_assets)))
        if package:
            resources.append(("删除本地资源包…", lambda: self.delete_entry(package), "trash"))
        if is_game and not by_id:
            resources.append(("删除空游戏…", lambda: self.delete_game(game), "trash"))
        add_menu_group(menu, "资源包管理", "core", resources)
        if not game["mixed"]:
            switching = selected is not None and game["active_package_id"] not in (None, selected["id"])
            for slot, symbol in (("A", "code"), ("B", "document")):
                add_menu_group(menu, f"{SLOT_LABELS[slot]} 操作", symbol,
                               self.file_commands(slot, selected, active, switching))
        if is_game:
            add_menu_group(menu, "存档", "save", [("存档管理…", lambda: self.save_ui.management(game))])
            info = [("编辑游戏名称", lambda: self.rename_game(game))]
            if self.metadata:
                info.extend(self.steam_commands(game))
            add_menu_group(menu, "游戏信息", "info", info)
        return menu

    def file_commands(self, slot, selected, active, switching):
        title = SLOT_LABELS[slot]
        commands = []
        if slot == "B" and active and self.can_recover(active):
            commands.append(("恢复 Manifest", lambda: self.recover_entries([active])))
        if selected:
            group = selected["groups"][slot]
            if group["count"] and group["state"] != "installed":
                install = f"安装 {title}"
                if switching:
                    install = f"切换来源并安装 {title}"
                elif group["expected"]:
                    install = f"重新安装 {title}"
                commands.append((install, partial(self.install_entries, [selected], (slot,))))
        if active and active["groups"][slot]["expected"]:
            commands.append((f"移除 {title}", partial(self.remove_group, active, slot)))
        return commands

    def open_details(self, index):
        if index.column() == ACTION:
            return
        entry = index.data(ENTRY)
        if "packages" not in entry:
            self.details(entry)
        elif len(entry["packages"]) == 1:
            self.details(entry["packages"][0])
        elif entry["packages"]:
            row = index.siblingAtColumn(0)
            self.table.setExpanded(row, not self.table.isExpanded(row))

    def rename_game(self, game):
        name, accepted = text_input(self, "编辑游戏名称", "游戏名称", game["name"])
        if not accepted:
            return
        matches = matching_games(self.snapshot["games"], name, excluding=(game["id"],))
        if matches:
            self.merge_entries([game], same_name_targets=matches)
            return

        def rename(manager):
            manager.rename_game(game["id"], name)
            return "游戏名称已保存", []

        self.submit("正在保存游戏名称…", rename)

    def merge_entries(self, games, *, same_name_targets=None, steam=None):
        dialog = MergeDialog(self, self.snapshot["games"], games, same_name_targets=same_name_targets, steam=steam)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            target, scope, name = dialog.scope()
            target_id = target["id"]
            expected = {game["id"]: {package["id"] for package in game["packages"]} for game in scope}
            removed = tuple(key for key in expected if key != target_id)

            def merge(manager):
                count = manager.merge_games(expected, target_id, name=name, expected_packages=expected, steam=steam)
                return AssociationChange(f"已合并 {len(expected)} 个游戏 · {count} 包", target_id, merged=removed)

            self.submit("正在合并游戏…", merge)

    def move_entries(self, entries):
        dialog = MoveDialog(self, self.snapshot["games"], entries)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        assignment = dialog.field.value()
        origins = {entry["id"]: entry["game_id"] for entry in entries}

        def move(manager):
            target, empty = manager.move_resources(
                origins, game_id=assignment.game_id, game_name=assignment.game_name, expected_origins=origins
            )
            moved = tuple(key for key, source in origins.items() if source != target)
            message = f"已移动 {len(moved)} 个资源包"
            if empty:
                message += f" · {len(empty)} 个来源游戏已空"
            return AssociationChange(message, target, moved=moved, empty=empty)

        self.submit("正在移动资源包…", move)

    def offer_delete_empty_games(self, games):
        names = [game_choice({**game, "packages": []}) for game in games]
        self.record_feedback(self.page_messages[0], page=0, details=lambda: show_details(
            self, "来源游戏已空", "可保留空游戏以便日后添加资源。需要移除时，可在游戏行选择「删除空游戏」。", names,
        ))

    def delete_game(self, game):
        if confirm(self, "删除空游戏", f"删除「{game['name']}」的游戏记录？历史存档备份会保留。", "删除游戏"):
            def remove(manager):
                manager.delete_game(game["id"])
                return "空游戏已删除", []

            self.submit("正在删除空游戏…", remove)

    def details(self, entry):
        dialog = AppDialog(self, scroll=True)
        dialog.setWindowTitle("资源详情")
        dialog.setMinimumWidth(490)
        dialog.resize(560, 510)
        form = dialog.form()
        name = QLineEdit(entry["name"])
        url = QLineEdit(entry["url"])
        description = QTextEdit()
        description.setPlainText(entry["description"])
        description.setFixedHeight(84)
        form.addRow("资源名称", name)
        form.addRow("源链接", url)
        form.addRow("说明", description)
        archive = label(entry["archive_status"])
        archive.setToolTip(self.archive_description(entry))
        form.addRow("原始 ZIP", archive)
        cloud = QPushButton(self.cloud_ui.asset_status("resource", entry["id"]))
        cloud.clicked.connect(lambda: self.cloud_ui.asset_menu(dialog, "resource", entry["id"]).exec(
            cloud.mapToGlobal(cloud.rect().bottomLeft())))
        form.addRow("Google Drive", cloud)
        health = label("正在核验收藏文件…")
        health.setWordWrap(True)
        form.addRow("收藏完整性", health)
        check = self.executor.submit(self.manager.asset_health, entry["id"]) if self.manager else None
        if check is not None:
            timer = QTimer(dialog, interval=80)

            def check_assets():
                if check.done():
                    timer.stop()
                    try:
                        health.setText(check.result())
                    except Exception as exc:
                        health.setText(error_message(exc))

            timer.timeout.connect(check_assets)
            timer.start()
        for slot, group in entry["groups"].items():
            line = label(f"{group['label']} · {group['count']} 个文件\n{group['root'] or ''}".rstrip())
            line.setWordWrap(True)
            form.addRow(SLOT_LABELS[slot], line)
        inventory = QTextEdit()
        inventory.setReadOnly(True)
        inventory.setFixedHeight(88)
        inventory.setPlainText("\n".join(name for files in entry["files"].values() for name in files))
        form.addRow("文件清单", inventory)
        actions, _ = dialog.actions("保存资源信息")
        dialog.footer(actions)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        if check is not None:
            timer.stop()
        if accepted:
            values = name.text(), url.text(), description.toPlainText()

            def edit(manager):
                manager.edit(entry["id"], *values)
                return "资源信息已保存", []

            self.submit("正在保存资源信息…", edit)

    def choose_source(self, game_id, package_id):
        if not self.ready or self.actions or (self.current and self.current[0]):
            return

        def choose(manager):
            manager.select_source(game_id, package_id)
            return "已选定来源。安装后生效。", []

        self.submit("正在保存来源…", choose)

    def deployment_scope(self, entries=None):
        if entries is None:
            entries = [index.data(ENTRY) for index in self.table.selectionModel().selectedRows(0)]
        game_ids = set()
        explicit_packages = {}
        for entry in entries:
            if "packages" in entry:
                game_ids.add(entry["id"])
            else:
                game_id = entry["game_id"]
                game_ids.add(game_id)
                explicit_packages.setdefault(game_id, set()).add(entry["id"])
        return [game for game in self.snapshot["games"] if game["id"] in game_ids], explicit_packages

    def install_entries(self, entries=None, slots=("A", "B")):
        games, children = self.deployment_scope(entries)
        intended = []
        problems = []
        switches = []
        for game in games:
            key = game["id"]
            chosen = game["selected_package_id"]
            if game["mixed"]:
                problems.append(f"{game['name']} · 请先整理来源。")
            elif chosen is None or children.get(key, {chosen}) != {chosen}:
                problems.append(f"{game['name']} · 请选定唯一的部署来源。安装时选中游戏行或该资源包。")
            else:
                intended.append((game["name"], (key, chosen)))
                active = game["active_package_id"]
                if active and active != chosen:
                    names = {package["id"]: package["name"] for package in game["packages"]}
                    switches.append(f"{game['name']}：{names[active]} → {names[chosen]}")
        if problems:
            self.show_problems(problems)
            return
        if switches:
            scope = "、".join(SLOT_LABELS[slot] for slot in slots)
            prompt = "\n".join(switches) + f"\n\n将移除旧来源的部署，并仅安装所选来源的 {scope} 文件。"
            if not self.confirm_source_change("切换部署来源", prompt):
                return
        if intended:
            self.submit("正在安装选定来源…", lambda manager: batch(
                intended, lambda choice: manager.install_game(choice[0], slots, expected_source=choice[1]),
                "安装完成"
            ))

    def confirm_source_change(self, title, text):
        return confirm(self, title, text, title)

    def organize_source(self, game):
        key = game["selected_package_id"]
        if key is None:
            self.show_problems(["请展开游戏并单选要保留的资源包，再点击「整理来源」。"])
            return
        package = next(package for package in game["packages"] if package["id"] == key)
        slots = [SLOT_LABELS[slot] for slot, group in package["groups"].items() if group["expected"]]
        scope = "、".join(slots) if slots else "Lua、Manifest（只安装该包包含的分组）"
        prompt = (f"保留「{package['name']}」作为唯一来源。\n\n"
                  f"将移除其他来源的旧部署，并按 {scope} 整理所选资源。收藏文件继续保留。")
        if self.confirm_source_change("整理来源", prompt):
            self.submit("正在整理来源…", lambda manager: batch(
                [(game["name"], key)], lambda chosen: manager.organize_game(game["id"], chosen), "整理完成"
            ))

    def uninstall_entries(self, packages=None):
        games, _ = self.deployment_scope(packages)
        entries = self._named([game for game in games if game["active_package_id"]])
        if entries:
            self.submit("正在卸载资源…", lambda manager: batch(
                entries, manager.uninstall_game, "卸载完成"
            ))

    def recover_entries(self, entries=None):
        games, _ = self.deployment_scope(entries)
        expected = [game for game in games if self.can_recover(game)]
        self.submit("正在恢复 Manifest…", lambda manager: batch(
            self._named(expected), manager.recover_game_manifest, "恢复完成"
        ))

    def recover_all_manifests(self):
        active = {game["active_package_id"]: game["name"] for game in self.snapshot["games"]
                  if game["active_package_id"]}

        def restore(manager):
            return batch(
                [(active.get(key, key), key) for key in manager.manifest_deployments()],
                partial(manager.recover_manifests, owned_only=True), "恢复完成"
            )

        self.submit("正在恢复全部 Manifest…", restore)

    def remove_group(self, entry, slot):
        self.submit(f"正在移除 {SLOT_LABELS[slot]}…", lambda manager: batch(
            self._named([entry]), lambda key: manager.remove_resource(key, (slot,)), "移除完成"
        ))

    def delete_entry(self, entry):
        prompt = f"删除「{entry['name']}」及其登记的安装文件？"
        if confirm(self, "删除本地资源包", prompt + "\n原始 ZIP 也会永久移除。", "删除资源包"):
            self.submit("正在删除资源包…", lambda manager: batch(
                self._named([entry]), manager.delete_resource, "删除完成"
            ))

    @staticmethod
    def _named(entries):
        return [(entry["name"], entry["id"]) for entry in entries]

    def _apply_initial_placement(self):
        screen = QApplication.primaryScreen()
        if screen is None:
            self.setMinimumSize(850, 530)
            self.resize(1160, 680)
            return
        self.setMinimumSize(*minimum_window_size(screen.availableGeometry()))
        geometry = load_window_geometry(self.data_directory)
        if geometry is not None and self.restoreGeometry(geometry) and self._placement_visible():
            self._clamp_to_available()
            return
        self.setWindowState(Qt.WindowState.WindowNoState)
        self._place_default()

    def _placement_visible(self) -> bool:
        frame = self.frameGeometry()
        title = QRect(frame.x(), frame.y(), max(frame.width(), 1), min(40, max(frame.height(), 1)))
        return any(
            screen.availableGeometry().intersected(title).width() >= 64
            and screen.availableGeometry().intersected(title).height() >= 16
            for screen in QApplication.screens()
        )

    def _clamp_to_available(self):
        if self.windowState() & Qt.WindowState.WindowMaximized:
            return
        screen = QApplication.screenAt(self.frameGeometry().center()) or QApplication.primaryScreen()
        if screen is None:
            return
        available = screen.availableGeometry()
        self.setMinimumSize(*minimum_window_size(available))
        width = min(self.width(), max(1, available.width()))
        height = min(self.height(), max(1, available.height()))
        if (width, height) != (self.width(), self.height()):
            self.resize(width, height)
        frame = self.frameGeometry()
        x = min(max(frame.x(), available.left()), available.left() + max(0, available.width() - frame.width()))
        y = min(max(frame.y(), available.top()), available.top() + max(0, available.height() - frame.height()))
        if (x, y) != (frame.x(), frame.y()):
            self.move(x, y)

    def _place_default(self):
        screen = QApplication.primaryScreen()
        if screen is None:
            self.resize(1160, 680)
            return
        available = screen.availableGeometry()
        self.setMinimumSize(*minimum_window_size(available))
        width, height = default_window_size(available)
        self.resize(width, height)
        self.move(
            available.x() + max(0, (available.width() - width) // 2),
            available.y() + max(0, (available.height() - height) // 2),
        )

    def _save_window_state(self):
        path = _window_state_path(self.data_directory)
        payload = {"version": 1, "geometry": bytes(self.saveGeometry()).hex()}
        pending = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=".window-", delete=False) as stream:
                pending = Path(stream.name)
                json.dump(payload, stream)
                stream.flush()
                os.fsync(stream.fileno())
            pending.replace(path)
            pending = None
        except OSError:
            return
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)

    def backup_selected_saves(self):
        ids = {entry["id"] if "packages" in entry else entry["game_id"]
               for index in self.table.selectionModel().selectedRows(0) if (entry := index.data(ENTRY))}
        self.save_ui.start_backup([game for game in self.snapshot["games"] if game["id"] in ids])

    def closeEvent(self, event):
        if self.save_ui.batch_active and self.save_ui.cancel:
            self.save_ui.cancel.set()
        if self.core_closing or self.save_ui.batch_active or self.actions or (self.current and self.current[0]):
            self.page_messages[self.page] = "正在处理文件，请等待当前操作完成。"
            self.update_status()
            event.ignore()
            return
        self._save_window_state()
        self.ready = False
        if self.metadata:
            self.metadata.close()
        self.save_ui.network.close()
        self.cloud_ui.close()
        self.audit.stop()
        self.debounce.stop()
        self.poll.stop()
        if self.manager:
            self.executor.submit(self.manager.close)
        self.executor.shutdown(wait=True)
        super().closeEvent(event)


def create_application(theme="light") -> QApplication:
    application = QApplication(sys.argv)
    application.setApplicationName("steamX")
    application.setWindowIcon(QIcon(str(BRAND_ICON)))
    application.setApplicationVersion(VERSION)
    application.setStyle("Fusion")
    font = QFont("Microsoft YaHei UI")
    font.setPixelSize(13)
    application.setFont(font)
    apply_theme(application, theme if theme in ("light", "dark") else "light")
    return application


def main() -> None:
    parser = ArgumentParser(description="steamX")
    parser.add_argument("--data-dir", type=Path, help="Use an isolated local data directory.")
    parser.add_argument("--verify-save-backup", type=int, nargs="+", help=SUPPRESS)
    parser.add_argument("--verify-save-restore-fixture", action="store_true", help=SUPPRESS)
    parser.add_argument("--verify-drive-fixture", action="store_true", help=SUPPRESS)
    args = parser.parse_args()
    if args.verify_drive_fixture:
        if args.data_dir is None or args.verify_save_restore_fixture or args.verify_save_backup:
            parser.error("--verify-drive-fixture requires a dedicated --data-dir")
        from .cloud_acceptance import verify_drive_fixture
        sys.exit(verify_drive_fixture(args.data_dir))
    if args.verify_save_restore_fixture:
        if args.data_dir is None or args.verify_save_backup:
            parser.error("--verify-save-restore-fixture requires a dedicated --data-dir")
        from .save_acceptance import verify_restore_fixture

        try:
            sys.exit(verify_restore_fixture(args.data_dir))
        except (ManagerError, OSError):
            sys.exit(2)
    if args.verify_save_backup:
        if args.data_dir is None:
            parser.error("--verify-save-backup requires --data-dir")
        from .save_dialogs import verify_save_backups

        sys.exit(verify_save_backups(args.data_dir, args.verify_save_backup))
    application = create_application()
    config = startup_file()
    try:
        location = choose_location(args.data_dir, config)
    except (ManagerError, OSError) as exc:
        if args.data_dir is not None:
            acknowledge(None, "数据目录不可用", error_message(exc), tone="error")
            return
        location = recover_startup_location(config, exc)
        if location is None:
            return
    theme = read_persisted_theme(location.path)
    if application.property("steamxTheme") != theme:
        apply_theme(application, theme)
    window = MainWindow(location.path, startup_config=config, location_source=location.source, initial_theme=theme)
    window.show()
    sys.exit(application.exec())


def recover_startup_location(config, error):
    while True:
        if not confirm(None, "数据目录不可用", error_message(error), "选择已有数据目录…"):
            return None
        result = QFileDialog.getExistingDirectory(None, "选择含 steamX 数据库的目录")
        if not result:
            return None
        try:
            folder = safe_directory(result)
            open_library(folder)
            if os.getenv("RESOURCE_MANAGER_DATA_DIR"):
                return Location(folder, "environment")
            record_location(config, folder)
            return Location(folder, "configured")
        except (ManagerError, OSError) as exc:
            error = exc

"""Qt adapters for Steam lookup and association receipts."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

from PySide6.QtCore import QObject, QSize, Qt, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QDialogButtonBox, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QPushButton,
)

from .dialogs import AppDialog, plain_label
from .game_matcher import lookup_candidates, manual_search
from .steam_metadata import metadata_request


class MetadataJobs(QObject):
    completed = Signal(object, object, object)

    def __init__(self, parent, catalog, covers):
        super().__init__(parent)
        self.catalog = catalog
        self.covers = covers
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="steamx-store")
        self.closed = False
        self.pending = 0
        self.completed.connect(self._complete, Qt.ConnectionType.QueuedConnection)

    def submit(self, job, callback, *, cancel=None):
        if self.closed:
            return
        self.pending += 1

        def finish(future):
            if not self.closed and not future.cancelled():
                try:
                    result = future.result()
                except Exception as exc:
                    self.completed.emit(callback, None, exc)
                else:
                    self.completed.emit(callback, result, None)

        def lookup():
            with metadata_request(cancel):
                return job(self.catalog)

        self.pool.submit(lookup).add_done_callback(finish)

    def _complete(self, callback, result, error):
        if not self.closed:
            self.pending -= 1
            callback(result, error)

    def close(self):
        self.closed = True
        cancel = getattr(self.catalog, "cancel", None)
        if cancel:
            cancel()
        self.pool.shutdown(wait=False, cancel_futures=True)


class SteamSearchDialog(AppDialog):
    def __init__(self, parent, jobs, query, suggestions=(), *, known=None):
        super().__init__(parent)
        self.setWindowTitle("关联 Steam 游戏")
        self.resize(510, 390)
        self.jobs = jobs
        self.known = known or {}
        self.result_game = None
        self.done_searching = False
        self.cancel_lookup = Event()
        self.finished.connect(self._finished)
        layout = self.body
        toolbar = QHBoxLayout()
        self.query = QLineEdit(query, placeholderText="输入游戏名称或 Steam AppID")
        self.query.setMaxLength(160)
        self.query.returnPressed.connect(self.search)
        self.search_button = QPushButton("搜索")
        self.search_button.clicked.connect(self.search)
        toolbar.addWidget(self.query, 1)
        toolbar.addWidget(self.search_button)
        layout.addLayout(toolbar)
        self.list = QListWidget()
        self.list.setIconSize(QSize(76, 36))
        self.list.itemDoubleClicked.connect(lambda _: self.confirm())
        layout.addWidget(self.list)
        self.message = QLabel("输入名称或 AppID 进行搜索。")
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        bottom = QDialogButtonBox()
        cancel = bottom.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        cancel.clicked.connect(self.reject)
        self.confirm_button = bottom.addButton("关联游戏", QDialogButtonBox.ButtonRole.AcceptRole)
        self.confirm_button.setProperty("primary", True)
        self.confirm_button.setEnabled(False)
        self.confirm_button.clicked.connect(self.confirm)
        self.list.currentItemChanged.connect(self.selection_changed)
        self.footer(bottom)
        self.suggestions = tuple(dict.fromkeys(hit.appid for hit in suggestions))[:8]

    def showEvent(self, event):
        super().showEvent(event)
        if self.suggestions:
            suggestions, self.suggestions = self.suggestions, ()
            self._lookup(lambda catalog: lookup_candidates(suggestions, catalog, known=self.known))

    def _finished(self, _):
        self.done_searching = True
        self.cancel_lookup.set()

    def search(self):
        query = self.query.text().strip()
        if query:
            self._lookup(lambda catalog: manual_search(query, catalog, known=self.known))

    def _lookup(self, job):
        if not self.search_button.isEnabled():
            return
        self.list.clear()
        self.search_button.setEnabled(False)
        self.message.setText("正在查询 Steam 游戏信息…")
        self.jobs.submit(job, self.populate, cancel=self.cancel_lookup)

    def populate(self, games, error):
        if self.done_searching:
            return
        self.search_button.setEnabled(True)
        if error:
            self.message.setText(str(error))
            return
        if not games:
            self.message.setText("未找到匹配游戏。可尝试使用官方名称或 AppID。")
        elif len(games) > 1:
            self.message.setText(f"找到 {len(games)} 个候选，请选择要关联的游戏。")
        else:
            self.message.setText(games[0].diagnostic or "请选择要关联的 Steam 游戏。")
        for game in games:
            text = f"{game.name}    ·    AppID {game.appid}"
            if game.app_type != "game":
                text += f"    ·    {game.app_type}"
            item = QListWidgetItem(text)
            path = self.jobs.covers.path(game.cover_ref)
            if path:
                item.setIcon(QIcon(str(path)))
            item.setToolTip("\n".join(filter(None, (text, game.source, game.diagnostic))))
            item.setData(Qt.ItemDataRole.UserRole, game)
            item.setSizeHint(QSize(0, 43))
            self.list.addItem(item)

    def selection_changed(self, current, _previous):
        game = current.data(Qt.ItemDataRole.UserRole) if current else None
        self.confirm_button.setEnabled(bool(game and game.app_type == "game"))
        if game:
            message = f"此 AppID 的应用类型为 {game.app_type}。" if game.app_type != "game" else ""
            self.message.setText(message or game.diagnostic or "请选择要关联的 Steam 游戏。")

    def confirm(self):
        if self.confirm_button.isEnabled():
            self.result_game = self.list.currentItem().data(Qt.ItemDataRole.UserRole)
            self.accept()


class SteamReceipt(AppDialog):
    def __init__(self, parent, report, associate, assign):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("历史游戏信息补全" if report.history else "ZIP 导入结果")
        self.resize(635, 385)
        layout = self.body
        summary = plain_label(report.message)
        layout.addWidget(summary)
        self.list = QListWidget()
        for row in report.rows:
            text = f"{row.label}  →  {row.result}"
            item = QListWidgetItem(text)
            item.setToolTip(text)
            item.setData(Qt.ItemDataRole.UserRole, row)
            self.list.addItem(item)
        layout.addWidget(self.list)
        bottom, _ = self.actions(cancel="关闭")
        link = bottom.addButton("核对 Steam 关联", QDialogButtonBox.ButtonRole.ActionRole)
        move = bottom.addButton("调整资源归属", QDialogButtonBox.ButtonRole.ActionRole)
        self.footer(bottom)

        def selection():
            item = self.list.currentItem()
            return item.data(Qt.ItemDataRole.UserRole) if item else None

        def state():
            row = selection()
            link.setEnabled(bool(row and row.game_id and row.pending))
            move.setEnabled(bool(row and row.package_id and row.pending))

        self.list.currentItemChanged.connect(lambda *_: state())
        link.clicked.connect(lambda: associate(selection()))
        move.clicked.connect(lambda: assign(selection()))
        state()

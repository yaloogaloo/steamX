from dataclasses import dataclass
from html import escape

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QRect, QSize, QSortFilterProxyModel, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMenu, QPushButton, QStyledItemDelegate,
    QTableView, QTextEdit, QToolTip, QVBoxLayout, QWidget,
)

from .dialogs import AppDialog, confirm
from .filesystem import ManagerError
from .theme import icon, token
from .websites import Website, website_fields, website_url


SITE = Qt.ItemDataRole.UserRole
HEADINGS = ("网站名称", "网址", "说明", "操作")
ROW_ACTIONS = (("open_link", "打开网站"), ("copy_link", "复制链接"), ("more", "更多操作"))


def tooltip(text):
    content = escape(text).replace("\n", "<br>")
    return f"<qt>{content}</qt>"


@dataclass(frozen=True)
class WebsiteChange:
    message: str
    saved: Website | None = None
    deleted_id: str | None = None


class WebsiteModel(QAbstractTableModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows = []

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(HEADINGS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal:
            if role == Qt.ItemDataRole.DisplayRole:
                return HEADINGS[section]
            if role == Qt.ItemDataRole.TextAlignmentRole:
                return Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        website = self.rows[index.row()]
        if role == SITE:
            return website
        value = (website.name, website.url, website.description.replace("\n", " "), "")[index.column()]
        if role == Qt.ItemDataRole.DisplayRole:
            return value
        if role == Qt.ItemDataRole.ToolTipRole and value:
            return tooltip(website.description if index.column() == 2 else value)
        return None

    def load(self, rows):
        if rows:
            self.beginInsertRows(QModelIndex(), 0, len(rows) - 1)
            self.rows.extend(rows)
            self.endInsertRows()

    def save(self, website):
        for row, value in enumerate(self.rows):
            if value.id == website.id:
                self.rows[row] = website
                self.dataChanged.emit(self.index(row, 0), self.index(row, 3))
                return self.index(row, 0)
        row = len(self.rows)
        self.beginInsertRows(QModelIndex(), row, row)
        self.rows.append(website)
        self.endInsertRows()
        return self.index(row, 0)

    def delete(self, website_id):
        for row, website in enumerate(self.rows):
            if website.id == website_id:
                self.beginRemoveRows(QModelIndex(), row, row)
                self.rows.pop(row)
                self.endRemoveRows()
                return


class WebsiteActions(QStyledItemDelegate):
    def __init__(self, parent):
        super().__init__(parent)
        self.refresh_icons()

    def refresh_icons(self):
        self.icons = {key: icon(key) for key, _ in ROW_ACTIONS}

    @staticmethod
    def button_rect(rect, offset):
        return QRect(rect.x() + 8 + 34 * offset, rect.center().y() - 14, 28, 28)

    def action_at(self, rect, position):
        return next((key for at, (key, _) in enumerate(ROW_ACTIONS)
                     if self.button_rect(rect, at).contains(position)), None)

    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        for at, (key, _) in enumerate(ROW_ACTIONS):
            self.icons[key].paint(painter, self.button_rect(option.rect, at).adjusted(6, 6, -6, -6))

    def helpEvent(self, event, view, option, index):
        action = self.action_at(option.rect, event.pos())
        if action:
            QToolTip.showText(event.globalPos(), dict(ROW_ACTIONS)[action], view)
            return True
        return super().helpEvent(event, view, option, index)


class WebsiteTable(QTableView):
    action_requested = Signal(str, object, object)

    def __init__(self):
        super().__init__(objectName="websiteTable")
        self.setAccessibleName("资源网站列表")
        self.setAlternatingRowColors(True)
        self.setShowGrid(False)
        self.setWordWrap(False)
        self.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setMouseTracking(True)
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(41)
        self.horizontalHeader().setMinimumHeight(37)
        self.actions = WebsiteActions(self)
        self.setItemDelegateForColumn(3, self.actions)
        self.pressed_action = None

    def row_action(self, position):
        index = self.indexAt(position)
        if index.isValid() and index.column() == 3:
            action = self.actions.action_at(self.visualRect(index), position)
            if action:
                return action, index.data(SITE)
        return None

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.pressed_action = self.row_action(event.position().toPoint())
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        activated = None
        if event.button() == Qt.MouseButton.LeftButton:
            pressed, self.pressed_action = self.pressed_action, None
            position = event.position().toPoint()
            if pressed and pressed == self.row_action(position):
                activated = pressed, self.viewport().mapToGlobal(position)
        super().mouseReleaseEvent(event)
        if activated:
            action, position = activated
            self.action_requested.emit(*action, position)


class WebsiteDialog(AppDialog):
    def __init__(self, parent, records, website=None):
        super().__init__(parent)
        self.setWindowTitle("编辑网站" if website else "新增网站")
        self.setMinimumWidth(410)
        self.other_keys = {record.url_key for record in records if website is None or record.id != website.id}
        self.values = None
        form = self.form()
        self.name = QLineEdit(website.name if website else "")
        self.url = QLineEdit(website.url if website else "", placeholderText="https://")
        self.description = QTextEdit()
        self.description.setAcceptRichText(False)
        self.description.setPlainText(website.description if website else "")
        self.description.setFixedHeight(78)
        form.addRow("网站名称", self.name)
        form.addRow("网站链接", self.url)
        self.preview = QLineEdit(readOnly=True)
        self.preview_label = QLabel("将保存为")
        form.addRow(self.preview_label, self.preview)
        form.addRow("说明（选填）", self.description)
        self.error = QLabel(objectName="statusError")
        self.error.setTextFormat(Qt.TextFormat.PlainText)
        self.error.setWordWrap(True)
        self.error.hide()
        form.addRow(self.error)
        buttons, _ = self.actions("保存网站")
        self.footer(buttons)
        self.url.textChanged.connect(self.update_preview)
        self.name.textChanged.connect(self.error.hide)
        self.update_preview()

    def update_preview(self):
        self.error.hide()
        raw = self.url.text()
        try:
            value, _ = website_url(raw)
        except ManagerError:
            value = raw
        changed = value != raw
        self.preview_label.setVisible(changed)
        self.preview.setVisible(changed)
        if changed:
            self.preview.setText(value)
            self.preview.setCursorPosition(0)
            self.preview.setToolTip(tooltip(value))

    def accept(self):
        try:
            name, url, description, key = website_fields(self.name.text(), self.url.text(),
                                                        self.description.toPlainText())
            if key in self.other_keys:
                raise ManagerError("此网站链接已收藏。")
        except ManagerError as exc:
            self.error.setText(str(exc))
            self.error.show()
            return
        self.values = name, url, description
        super().accept()


class WebsitePage(QWidget):
    changed = Signal()

    def __init__(self, submit, feedback):
        super().__init__()
        self.submit = submit
        self.feedback = feedback
        self.editable = False
        self.model = WebsiteModel(self)
        self.proxy = QSortFilterProxyModel(self)
        self.proxy.setSourceModel(self.model)
        self.proxy.setFilterKeyColumn(-1)
        self.proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        toolbar = QHBoxLayout()
        self.add_button = QPushButton("新增网站")
        self.add_button.setProperty("primary", True)
        self.add_button.setProperty("pictogram", "add")
        self.add_button.setIcon(icon("add", token("on_accent")))
        self.add_button.clicked.connect(lambda: self.edit())
        self.search = QLineEdit(placeholderText="搜索网站名称、网址或说明")
        self.search.setClearButtonEnabled(True)
        self.search_icon = self.search.addAction(icon("search"), QLineEdit.ActionPosition.LeadingPosition)
        self.search.textChanged.connect(self.apply_search)
        toolbar.addWidget(self.add_button)
        toolbar.addSpacing(4)
        toolbar.addWidget(self.search, 1)
        layout.addLayout(toolbar)

        self.table = WebsiteTable()
        self.table.setModel(self.proxy)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for column, width in ((0, 146), (2, 126), (3, 120)):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            header.resizeSection(column, width)
        self.table.action_requested.connect(self.row_action)
        self.table.doubleClicked.connect(lambda index: self.open(index.data(SITE)) if index.column() != 3 else None)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.context_menu)
        self.table.selectionModel().selectionChanged.connect(self.update_actions)
        layout.addWidget(self.table, 1)

        footer = QHBoxLayout()
        footer.addStretch(1)
        self.open_button = QPushButton("打开网站")
        self.copy_button = QPushButton("复制链接")
        self.open_button.clicked.connect(lambda: self.open(self.selected()))
        self.copy_button.clicked.connect(lambda: self.copy(self.selected()))
        for control, pictogram in ((self.open_button, "open_link"), (self.copy_button, "copy_link")):
            control.setProperty("footerAction", True)
            control.setProperty("pictogram", pictogram)
            control.setIcon(icon(pictogram))
            footer.addWidget(control)
        layout.addLayout(footer)
        self.update_actions()

    def apply_search(self, query):
        self.proxy.setFilterFixedString(query.strip())
        self.update_actions()
        self.changed.emit()

    def selected(self):
        indexes = self.table.selectionModel().selectedRows()
        return indexes[0].data(SITE) if indexes else None

    def update_actions(self):
        has_selection = self.selected() is not None
        self.open_button.setEnabled(has_selection)
        self.copy_button.setEnabled(has_selection)
        self.add_button.setEnabled(self.editable)

    def set_editable(self, editable):
        self.editable = editable
        self.update_actions()

    def refresh_icons(self):
        self.search_icon.setIcon(icon("search"))
        self.table.actions.refresh_icons()
        self.table.viewport().update()

    def apply_change(self, result):
        if result.saved:
            index = self.proxy.mapFromSource(self.model.save(result.saved))
            if index.isValid() and self.selected() is None:
                self.table.selectRow(index.row())
                self.table.scrollTo(index)
        else:
            self.model.delete(result.deleted_id)
        self.update_actions()
        self.changed.emit()

    def edit(self, website=None):
        if not self.editable:
            return
        dialog = WebsiteDialog(self, self.model.rows, website)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        values = dialog.values

        def save(manager):
            record = manager.websites.save(*values, website_id=website.id if website else None)
            return WebsiteChange("已保存网站" if website else "已新增网站", saved=record)

        self.submit("正在保存网站…", save, mode="websites")

    def delete(self, website):
        if not self.editable or not self.confirm_delete(website):
            return

        def remove(manager):
            manager.websites.delete(website.id)
            return WebsiteChange("已删除网站", deleted_id=website.id)

        self.submit("正在删除网站…", remove, mode="websites")

    def confirm_delete(self, website):
        return confirm(self, "删除网站", f"删除网站「{website.name}」？", "删除网站")

    def context_menu(self, position):
        index = self.table.indexAt(position)
        if index.isValid():
            self.menu(index.data(SITE), self.table.viewport().mapToGlobal(position))

    def menu(self, website, position):
        menu = QMenu(self)
        menu.addAction("编辑网站", lambda: self.edit(website)).setEnabled(self.editable)
        menu.addAction("删除网站", lambda: self.delete(website)).setEnabled(self.editable)
        menu.exec(position)
        menu.deleteLater()

    def row_action(self, action, website, position):
        if action == "open_link":
            self.open(website)
        elif action == "copy_link":
            self.copy(website)
        else:
            self.menu(website, position)

    def open(self, website):
        if website is None:
            return
        try:
            value, _ = website_url(website.url)
        except ManagerError as exc:
            self.feedback(str(exc))
            return
        address = QUrl(value, QUrl.ParsingMode.StrictMode)
        if not address.isValid() or not QDesktopServices.openUrl(address):
            self.feedback("无法打开网站，请检查默认浏览器设置和网址。")
            return
        self.feedback("已请求通过默认浏览器打开")

    def copy(self, website):
        if website:
            QApplication.clipboard().setText(website.url)
            self.feedback("已复制网站链接")
